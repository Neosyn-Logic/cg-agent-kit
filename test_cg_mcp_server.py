#!/usr/bin/env python3
"""Stdlib-unittest suite for cg_mcp_server.

Two groups:

  * FAST unit tests on the pure helpers (no external process) — always run.
  * INTEGRATION tests that spawn the compiler jar / yosys / iverilog — each
    skips gracefully via `unittest.skipUnless` when its dependency is absent.

Run:
    cd tools/cg-agent-kit
    NEOSYN_CG_DEV=1 .venv/bin/python -m unittest test_cg_mcp_server -v
    # (or `python3 -m unittest ...` if the venv python is missing)

Exact values (cell counts, sim numbers) are intentionally NOT hard-coded — they
drift with the compiler/yosys; the tests assert types, shapes, ok-flags, and
error substrings instead.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import pathlib
import shutil
import unittest
from unittest import mock

from neosyn_fpga_mcp import cg_mcp_server as cg

# Dependency gates for the integration tests.
JAR_OK = cg.JAR.is_file()
YOSYS_OK = shutil.which("yosys") is not None
IVERILOG_OK = shutil.which("iverilog") is not None and shutil.which("vvp") is not None
# The open-source compiler jar, when a checkout of it is present. It has no
# `simulate` verb, which makes it the only honest control for the probe: it is
# the OTHER environment this kit runs in, not a simulation of it.
OSS_JAR = cg.Path.home() / "neosyn/cg-compiler/releng/lsp-server/target/cg-language-server.jar"
OSS_JAR_OK = OSS_JAR.is_file()

# Which jar is this? The kit supports BOTH compilers, and the two differ in ways
# that are features of the build, not faults of the kit:
#   * the fast bytecode simulator ships only with the commercial distribution;
#   * file-scope `const`/`typedef`/`struct`/`enum` are commercial-only too --
#     the open build answers `missing EOF at 'const'`, which the kit's own hint
#     text already explains to users.
# Tests that depend on either must SKIP on a jar that lacks it, not fail: CI's
# integration job runs the OPEN jar on purpose, and a red suite there says
# "the kit is broken" when it means "this compiler does not do that".
# Probed, never assumed from a jar path or a version string.
BYTECODE_OK = bool(cg.probe_bytecode().get("available")) if JAR_OK else False


def _file_scope_supported() -> bool:
    if not JAR_OK:
        return False
    try:
        return bool(cg.check("package t;\nconst int N = 4;\n"
                             "task Foo { out push u8 y; void loop() { y.write(N); } }\n")["ok"])
    except Exception:
        return False


FILE_SCOPE_OK = _file_scope_supported()

try:  # the `mcp` package is only needed to RUN as a server, not to test the core
    import mcp  # noqa: F401
    MCP_OK = True
except ImportError:
    MCP_OK = False

# A self-contained DUT + a CAPITAL-`Test` network. The HDL backend only emits a
# `<Name>.tb.v` when the network name contains "Test" (capital T); a `source`
# task drives the DUT and a `monitor` reads it back so the testbench has a real
# datapath. `terminate: "monitor.finished"` is the bytecode-sim terminate hook.
TEST_NETWORK_SRC = """package com.example;

task Dut {
  in push u8 x;
  out push u8 y;
  void loop() {
    u8 v = x.read();
    y.write(v);
  }
}

network TestDut {
  properties { test: { terminate: "monitor.finished" } }
  source = new task {
    out push u8 x;
    u8 n = 0;
    void loop() {
      x.write(n);
      n = n + 1;
    }
  };
  dut = new Dut();
  monitor = new task {
    in push u8 y;
    bool finished = false;
    void setup() {
      u8 a = y.read();
      print("y = ", a, "\\n");
      finished = true;
    }
  };
  dut.reads(source.x);
  monitor.reads(dut.y);
}
"""


def _counter_src():
    return (cg._EXAMPLES_DIR / "Counter.cg").read_text()


# ============================================================ FAST UNIT TESTS
class TestEntityHelpers(unittest.TestCase):
    """_entity_name / _test_entity / _synth_top on representative sources."""

    SRC = (
        "package com.example;\n"
        "task Foo {\n"
        "  out push u8 c;\n"
        "  u8 v = 0;\n"
        "  void loop() { c.write(v); v = v + 1; }\n"
        "}\n"
        "network Foo_test {\n"
        "  properties { test: { terminate: \"monitor.finished\" } }\n"
        "  dut = new Foo();\n"
        "  monitor = new task { in push u8 c; bool finished = false;\n"
        "    void setup() { u8 a = c.read(); finished = true; } };\n"
        "  monitor.reads(dut.c);\n"
        "}\n"
    )

    def test_entity_name_first_entity(self):
        # _entity_name picks the first network/task/bundle declared.
        self.assertEqual(cg._entity_name(self.SRC), "Foo")

    def test_entity_name_fallback_main(self):
        self.assertEqual(cg._entity_name("// nothing here\n"), "Main")

    def test_test_entity_picks_test_network(self):
        # The `task Foo` + `network Foo_test` layout -> simulate Foo_test.
        self.assertEqual(cg._test_entity(self.SRC), "Foo_test")

    def test_test_entity_via_test_property(self):
        # A network carrying a `test` property wins even without a `_test` suffix.
        self.assertEqual(cg._test_entity(TEST_NETWORK_SRC), "TestDut")

    def test_test_entity_none_single_entity(self):
        single = "task Lonely {\n  out push u8 c;\n  void loop() { c.write(0); }\n}\n"
        self.assertIsNone(cg._test_entity(single))

    def test_synth_top_skips_testbench(self):
        # Synth top is the non-testbench DUT, i.e. Foo (not Foo_test).
        self.assertEqual(cg._synth_top(self.SRC), "Foo")

    def test_synth_top_test_network_dut(self):
        self.assertEqual(cg._synth_top(TEST_NETWORK_SRC), "Dut")


class TestDiagnostics(unittest.TestCase):
    """_diagnostics de-dup + transform-error fallback regex."""

    def test_dedup_identical_lines(self):
        out = ("[neosyn] Foo.cg:12: mismatched input\n"
               "[neosyn] Foo.cg:12: mismatched input\n"
               "[neosyn] Bar.cg:3: bad thing\n")
        diags = cg._diagnostics(out)
        self.assertEqual(len(diags), 2)
        self.assertEqual(diags[0], {"file": "Foo.cg", "line": 12,
                                    "message": "mismatched input"})
        self.assertEqual(diags[1], {"file": "Bar.cg", "line": 3,
                                    "message": "bad thing"})

    def test_transform_error_fallback(self):
        out = ("[neosyn] Transform error in test.N_c: "
               "IllegalArgumentException — modulo by 3 not supported "
               "(re-run with --verbose)\n")
        diags = cg._diagnostics(out)
        self.assertEqual(len(diags), 1)
        d = diags[0]
        self.assertIsNone(d["file"])
        self.assertIsNone(d["line"])
        self.assertEqual(d["entity"], "test.N_c")
        # Exception prefix and trailing "(re-run with ...)" are stripped.
        self.assertEqual(d["message"], "modulo by 3 not supported")

    def test_hdl_emit_error_fallback(self):
        out = "[neosyn] HDL emit error in Foo.bar: NullPointerException — boom\n"
        diags = cg._diagnostics(out)
        self.assertEqual(len(diags), 1)
        self.assertEqual(diags[0]["entity"], "Foo.bar")
        self.assertEqual(diags[0]["message"], "boom")

    def test_no_diagnostics_clean_output(self):
        self.assertEqual(cg._diagnostics("all good, nothing to see\n"), [])


def _input_schema(tool):
    """`Tool.input_schema` in older `mcp`, `Tool.inputSchema` in newer ones.
    Accept both: pinning one spelling makes the suite fail on a library version
    the server itself is perfectly happy with."""
    for attr in ("inputSchema", "input_schema"):
        if hasattr(tool, attr):
            return getattr(tool, attr)
    raise AttributeError(f"no input-schema attribute on {type(tool).__name__}")


class TestTheShimActuallyRunsTheServer(unittest.TestCase):
    """`python -m <name>.cg_mcp_server` must START THE SERVER, under both names.

    This is the invocation MCP host configs use, and it shipped broken: under
    `-m`, runpy runs the shim file with `__name__ == "__main__"`, and importing
    the real module does NOT fire its own `if __name__ == "__main__"` guard,
    because at import time its `__name__` is the real dotted path. The shim
    imported, rebound sys.modules, and fell off the end. No output, exit 0, and
    two AccelOne turns ran with zero cg tools.

    ⚠️ Why this class exists alongside the import test: that one checks
    IMPORTABILITY and passes cleanly in exactly this broken state --
    `import cg_agent_kit.cg_mcp_server` works fine when `-m` starts nothing.
    Importability does not imply executability, and only running the entry point
    tells them apart.
    """

    INIT = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "probe", "version": "1"}},
    })

    def _handshake(self, module, cwd):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.setdefault("NEOSYN_CG_DEV", "1")
        return subprocess.run(
            [sys.executable, "-m", module],
            input=self.INIT + "\n", cwd=cwd, env=env,
            capture_output=True, text=True, timeout=120)

    def test_both_module_paths_answer_an_initialize(self):
        with tempfile.TemporaryDirectory() as neutral:
            probe = subprocess.run(
                [sys.executable, "-c", "import mcp, neosyn_fpga_mcp.cg_mcp_server"],
                cwd=neutral, capture_output=True, text=True, timeout=120)
            if probe.returncode != 0:
                self.skipTest("package or `mcp` not installed in this interpreter")
            for module in ("neosyn_fpga_mcp.cg_mcp_server",
                           "cg_agent_kit.cg_mcp_server"):
                r = self._handshake(module, neutral)
                self.assertIn(
                    '"result"', r.stdout,
                    f"`python -m {module}` started no server -- it produced no "
                    f"JSON-RPC result. Import working is NOT enough; the entry "
                    f"point must run.\nstdout={r.stdout[:200]!r}\n"
                    f"stderr={r.stderr.strip()[-300:]}")


class TestBothPackageNamesResolveWhenInstalled(unittest.TestCase):
    """The rename's compatibility claim, CHECKED rather than asserted in a docstring.

    1.1.0 renamed `cg_agent_kit` -> `neosyn_fpga_mcp` and left a shim so that
    `python -m cg_agent_kit.cg_mcp_server` keeps working -- which is exactly how
    the AccelOne MCP host launches it. That promise was verified from the repo
    root, where BOTH names import as plain directories on `sys.path`, and was
    broken everywhere else: a stale editable install mapped only the old name,
    the shim imported a package its finder had never heard of, and the server
    died on start. A model then gets zero tools.

    Two things this has to get right, both learned the hard way:

    * run in a SUBPROCESS from a NEUTRAL cwd with the repo off the path -- the
      repo-root cwd is what masked the fault in the first place;
    * key the requirement on an installed DISTRIBUTION, not on whether an import
      succeeds. In the broken state BOTH imports failed (the shim raises while
      resolving the new name), so an "if either imports, require both" rule
      would have SKIPPED exactly when it mattered. The `.dist-info` was present
      throughout, which is the signal that actually distinguishes "not installed"
      from "installed one-sidedly".
    """

    NAMES = ("neosyn_fpga_mcp", "cg_agent_kit")
    DISTS = ("neosyn-fpga-mcp", "cg-agent-kit")

    def _run(self, code, cwd):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_an_installed_distribution_exposes_BOTH_import_names(self):
        with tempfile.TemporaryDirectory() as neutral:
            probe = self._run(
                "import importlib.metadata as m, json\n"
                "found = []\n"
                "for d in ('neosyn-fpga-mcp','cg-agent-kit'):\n"
                "    try:\n"
                "        m.version(d); found.append(d)\n"
                "    except Exception: pass\n"
                "print(json.dumps(found))", neutral)
            self.assertEqual(probe.returncode, 0, probe.stderr[-300:])
            installed = json.loads(probe.stdout.strip() or "[]")
            if not installed:
                self.skipTest("neither distribution is installed in this interpreter")
            for name in self.NAMES:
                r = self._run(f"import {name}.cg_mcp_server", neutral)
                self.assertEqual(
                    r.returncode, 0,
                    f"{installed} is installed but `import {name}.cg_mcp_server` "
                    f"fails -- a one-sided install. Re-run `pip install -e .` "
                    f"after a rename.\n{r.stderr.strip()[-400:]}")

    def test_the_two_names_are_the_same_module_object(self):
        """Two copies of the module would mean two copies of its state."""
        with tempfile.TemporaryDirectory() as neutral:
            if self._run("import neosyn_fpga_mcp.cg_mcp_server", neutral).returncode != 0:
                self.skipTest("package not installed in this interpreter")
            probe = self._run(
                "import cg_agent_kit.cg_mcp_server as a, "
                "neosyn_fpga_mcp.cg_mcp_server as b; "
                "raise SystemExit(0 if a is b else 1)", neutral)
        self.assertEqual(probe.returncode, 0,
                         f"the shim is a second module object, not an alias: "
                         f"{probe.stderr.strip()[-300:]}")


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestPackageDirHoldingTheSourceItself(unittest.TestCase):
    """T194: an oracle (AccelOne #186) read `nn_tile.cg`, then called check(text,
    package_dir=<its folder>). The kit dropped only `<Entity>.cg`, so the file went
    in twice and a correct design failed: "'Dense8x4' is also defined in nn_tile.cg"."""

    SRC = ("package t;\n"
           "task Dense8x4 { in push u8 a; out push u8 y; void loop() { y.write(a.read()); } }\n")

    def test_the_file_itself_is_not_a_sibling(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "nn_tile.cg").write_text(self.SRC)
            r = cg.check(pathlib.Path(d, "nn_tile.cg").read_text(), package_dir=d)
            self.assertTrue(r["ok"], r)

    def test_a_real_duplicate_in_another_file_is_still_refused(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "nn_tile.cg").write_text(self.SRC)
            pathlib.Path(d, "copy.cg").write_text(self.SRC.replace("y.write(a.read())", "y.write(a.read() + 1)"))
            r = cg.check(self.SRC, package_dir=d)
            self.assertFalse(r["ok"], r)
            self.assertTrue(any("also defined" in x.get("message", "") for x in r["diagnostics"]), r)


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestDocsCanBeReadOneSectionAtATime(unittest.TestCase):
    """F88. `context` (~24,000 chars) could only be fetched whole; after each
    compaction a trial model re-fetched ALL of it, three times in one turn. A
    section must be addressable, and a full fetch must SAY that it is."""

    def test_the_full_fetch_is_unchanged_but_lists_its_sections(self):
        r = cg.docs("context")
        self.assertTrue(r["ok"])
        self.assertGreater(len(r["content"]), 10000, "the whole-document default is kept")
        self.assertIn("Types", r["sections"])

    def test_one_section_is_much_smaller_than_the_whole(self):
        whole = len(cg.docs("context")["content"])
        r = cg.docs("context", "types")
        self.assertTrue(r["ok"])
        self.assertEqual(r["section"], "Types")
        self.assertLess(len(r["content"]) * 4, whole, "a section should be a small slice")

    def test_a_bad_name_returns_the_names_to_pick_from(self):
        for q in ("nonsense", "a"):           # none, and ambiguous
            with self.subTest(q=q):
                r = cg.docs("context", q)
                self.assertFalse(r["ok"])
                self.assertTrue(r["error"])
                self.assertIn("Types", r["sections"])

    def test_a_topic_guess_is_case_insensitive_and_finds_a_section(self):
        """T366: cg_docs('Types') and cg_docs('arrays') were 'unknown topic'."""
        r = cg.docs("Types")
        self.assertTrue(r["ok"])
        self.assertEqual(r["section"], "Types")
        self.assertTrue(cg.docs("CONTEXT")["ok"])

    def test_a_topic_miss_says_what_is_close(self):
        r = cg.docs("arrays")
        self.assertFalse(r["ok"])
        self.assertIn("context/Types", r["mentions"])
        r = cg.docs("Contxt")
        self.assertEqual(r["did_you_mean"][0], "context")
        self.assertIn("context", r["topics"])

    def test_a_section_keyword_miss_names_close_sections(self):
        r = cg.docs("context", "arrays")
        self.assertFalse(r["ok"])
        self.assertIn("Types", r["mentions"])
        self.assertIn("Types", r["sections"])
        self.assertIn("arrays", r["error"])

    def test_the_index_lists_sections_for_every_topic(self):
        for t in cg.docs()["topics"]:
            with self.subTest(topic=t["topic"]):
                self.assertTrue(t.get("sections"), f"{t['topic']} lists no sections")


class TestBuildIdentity(unittest.TestCase):
    """AccelOne F90. A trial could not tell which kit or jar had run: cg_capabilities gave the jar
    as a path only. It now reports both builds by version AND content hash."""

    def test_the_kit_reports_its_version_and_source_fingerprint(self):
        import neosyn_fpga_mcp
        kit = cg.capabilities()["build"]["kit"]
        self.assertEqual(kit["version"], neosyn_fpga_mcp.__version__)
        self.assertRegex(kit["source_sha256"], r"^[0-9a-f]{64}$")

    def test_the_jar_is_identified_by_hash_and_reported_version(self):
        import hashlib
        from unittest import mock
        with tempfile.NamedTemporaryFile(suffix=".jar", delete=False) as f:
            f.write(b"not really a jar")
        try:
            fake = subprocess.CompletedProcess([], 0, stdout="Neosyn C? Language Server v9.8.7\n", stderr="")
            with mock.patch.object(cg, "JAR", pathlib.Path(f.name)), \
                    mock.patch.object(cg, "_JAR_VERSION", {}), \
                    mock.patch.object(cg, "_run_cmd", return_value=fake):
                jar = cg.jar_identity()
            self.assertEqual(jar["sha256"], hashlib.sha256(b"not really a jar").hexdigest())
            self.assertEqual(jar["version"], "9.8.7")
            self.assertEqual(jar["path"], f.name)
        finally:
            os.unlink(f.name)


class TestJarFeatureReporting(unittest.TestCase):
    """T374 (AccelOne): an old jar must be visible at once -- path, build and features named."""

    def _ident(self, out):
        from unittest import mock
        with tempfile.NamedTemporaryFile(suffix=".jar", delete=False) as f:
            f.write(b"x")
        try:
            fake = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
            with mock.patch.object(cg, "JAR", pathlib.Path(f.name)), \
                    mock.patch.object(cg, "_JAR_VERSION", {}), \
                    mock.patch.object(cg, "_run_cmd", return_value=fake):
                j = cg.jar_identity()
                return j, cg.jar_line(j), cg._jar_hint({"ok": False}, 'x = file("w.hex");'), f.name
        finally:
            os.unlink(f.name)

    def test_old_jar_says_it_predates_feature_reporting(self):
        j, line, res, path = self._ident("Neosyn C? Language Server v3.6.0\n")
        self.assertIsNone(j["features"])
        self.assertIn(path, line)
        self.assertIn("predates feature reporting", line)
        self.assertIn("file() needs a jar from 2026-12-20 or later", line)
        self.assertEqual(res.get("jar_hint"), line)

    def test_new_jar_lists_features_and_gives_no_hint(self):
        j, line, res, _ = self._ident(
            "Neosyn C? Language Server v3.6.0\nfeatures: file-input,cg-allow (as of 2026-12-21)\n")
        self.assertEqual(j["features"], ["file-input", "cg-allow"])
        self.assertIn("features: file-input,cg-allow (as of 2026-12-21)", line)
        self.assertNotIn("jar_hint", res)



class TestNoLicenceBypass(unittest.TestCase):
    """2026-09-27. The kit defaulted NEOSYN_CG_DEV to "1" -- the commercial jar's internal
    licence bypass -- so the free extension's jar plus this package ran the paid simulator
    unlicensed, from the 0.x line on. Nothing asserted its ABSENCE, which is how it survived.
    And without it the jar refuses with exit 78 and a `License:` line that _NOISE strips, so a
    bare flip would leave every tool failing with no reason. Both halves are pinned here."""

    # The jar's real refusal, captured from vscode-cg 3.3.0 with no licence (the `?` is the em
    # dash printed without UTF-8, exactly as it arrives).
    REFUSAL = ("[CgLanguageServer] License: FILE_MISSING ? No license file found at /nonexistent. "
               "Set NEOSYN_CG_LICENSE or place the license at the default path. Contact your "
               "Neosyn account manager to obtain one.\n")
    SRC = "package t;\ntask T {\n  in stream u8 a;\n  out stream u8 b;\n  void loop() { b.write(a.read()); }\n}\n"

    def _import_env(self, extra):
        env = {k: v for k, v in os.environ.items() if k != "NEOSYN_CG_DEV"}
        env.update(extra)
        env["PYTHONPATH"] = str(pathlib.Path(__file__).resolve().parent)
        return subprocess.run([sys.executable, "-c",
                               "from neosyn_fpga_mcp import cg_mcp_server as cg;"
                               "print(repr(cg.ENV.get('NEOSYN_CG_DEV')))"],
                              env=env, capture_output=True, text=True, timeout=120).stdout.strip()

    def test_the_bypass_is_never_injected(self):
        self.assertEqual(self._import_env({}), "None",
                         "the kit must not set NEOSYN_CG_DEV when the operator did not")

    def test_an_operator_setting_is_passed_through(self):
        self.assertEqual(self._import_env({"NEOSYN_CG_DEV": "1"}), "'1'")

    def _refused(self, *a, **k):
        return subprocess.CompletedProcess(a[0], 78, stdout="", stderr=self.REFUSAL)

    def _with_refusing_jar(self, fn):
        from unittest import mock
        with tempfile.NamedTemporaryFile(suffix=".jar") as fake, \
                mock.patch.object(cg, "JAR", pathlib.Path(fake.name)), \
                mock.patch.object(cg, "_run_cmd", side_effect=self._refused):
            return fn()

    def test_a_licence_refusal_is_a_diagnostic_not_silence(self):
        r = self._with_refusing_jar(lambda: cg.check(self.SRC))
        self.assertFalse(r["ok"])
        msgs = " | ".join(d["message"] for d in r["diagnostics"])
        self.assertIn("no valid licence (FILE_MISSING", msgs, r)
        self.assertIn("NEOSYN_CG_LICENSE", msgs)
        self.assertIn("open-source compiler", msgs)

    def test_the_probe_says_unlicensed(self):
        r = self._with_refusing_jar(lambda: cg.probe_bytecode(force=True))
        self.assertEqual(r["reason"], "unlicensed", r)
        self.assertIn("FILE_MISSING", r["detail"])

    def tearDown(self):
        cg._BYTECODE_PROBE = None   # never leave the faked probe cached for other tests


class TestBracelessBodyGetsTheBraceRule(unittest.TestCase):
    """F103(a). `for (...) v.write(x);` is a parse error the compiler reports as
    "missing '{' at '<token>'" -- naming the wrong thing. A model hit it four times
    and abandoned a real test. The rule must be PUSHED on the failing check, not
    only available to a model that thinks to ask."""

    BRACELESS = ("package com.example;\ntask T {\n    out push u8 y;\n"
                 "    void loop() {\n        u8 acc = 0;\n"
                 "        for (u3 i = 1; i < 4; i++)\n"
                 "            acc = (u8) (acc + i);\n"
                 "        y.write(acc);\n    }\n}\n")

    def test_the_failing_check_carries_the_brace_rule(self):
        r = cg.check(self.BRACELESS)
        if r["ok"]:
            return  # after compiler 3.5.2 a one-statement body is legal (studio Redesign #4b)
        self.assertFalse(r["ok"])
        self.assertIn("suggestion", r, f"no hint pushed on the failing check: {r}")
        self.assertIn("BRACES", r["suggestion"]["hint"])

    def test_a_direct_lookup_matches_too(self):
        self.assertTrue(cg.suggest_for_error("missing '{' at 'v'")["ok"])

    def test_the_context_pack_states_the_rule(self):
        self.assertIn("Braces around EVERY loop and branch body, even one statement — on a compiler of",
                      (cg._HERE / "cg_context.md").read_text())


class TestAnUnmatchedSuggestionStillSaysSomething(unittest.TestCase):
    """F103(b). An unmatched lookup returned a bare {"ok": false}. A model hit one
    parse error four times, asked this tool, got that, and abandoned a genuine test
    that was one brace pair from passing. Never a bare reply: say what is known and
    where to look -- in `error`, the field every orchestrator shows the model."""

    def test_unmatched_is_never_bare(self):
        # Chosen to be UNMATCHED. It used "missing '{' at 'v'" -- until F103(a) gave
        # that message a rule of its own, which is exactly the kind of drift that
        # makes a fixture assert the opposite of what it was written to test.
        for m in ("extraneous input 'qqq' expecting ';'",
                  "some complaint no rule has ever seen", ""):
            with self.subTest(m=m):
                r = cg.suggest_for_error(m)
                self.assertFalse(r["ok"])
                self.assertTrue(r.get("error"), f"bare reply for {m!r}: {r}")

    def test_array_syntax_messages_have_a_recipe(self):
        """T363/T365: the old trailing-comma text and the bare `[` error get a fix."""
        r = cg.suggest_for_error("Syntax error: expected curly braces { } for array")
        self.assertTrue(r["ok"])
        self.assertIn("TRAILING COMMA", r["hint"])
        r = cg.suggest_for_error("no viable alternative at input '['")
        self.assertTrue(r["ok"])
        self.assertIn("after the NAME", r["hint"])
        r = cg.suggest_for_error("Syntax error: the array size goes after the NAME, not after the type")
        self.assertTrue(r["ok"])

    def test_a_parse_error_gets_the_parse_advice(self):
        r = cg.suggest_for_error("mismatched input 'foo' expecting ';'")
        if r["ok"]:
            self.skipTest("a rule now matches this exact text; the generic path is not reached")
        self.assertIn("PARSE error", r["error"])
        self.assertIn("FIRST", r["error"])

    def test_a_real_match_is_unaffected(self):
        self.assertTrue(cg.suggest_for_error("right operand of '/'")["ok"])

    def test_auto_attach_still_attaches_nothing_on_no_match(self):
        """The internal auto-attach acts only on ok:true; an unmatched reply must not
        start riding along on every failing check."""
        r = cg._attach_suggestion({"ok": False, "diagnostics": [
            {"file": "x.cg", "line": 1, "message": "some complaint no rule has ever seen"}]})
        self.assertNotIn("suggestion", r)


class TestLintNeverCertifiesWhatItCouldNotRead(unittest.TestCase):
    """F102. lint's `checked` was hard-wired True, so it returned a CLEAN result for a
    filename, the word "hello" and a nonexistent path -- it found nothing to object to
    because it found nothing at all. A model linted a path in the AccelOne trial and
    got a clean bill of health in the same second cg_check rejected it."""

    BAD = ("fpga/src/main/cg/IntakeSum.cg", "hello", "/does/not/exist.cg",
           "this is not\nC-ground at all\njust text", "")

    def test_nothing_readable_is_never_checked_or_ok(self):
        for src in self.BAD:
            with self.subTest(src=src[:30]):
                r = cg.lint(src)
                self.assertFalse(r["checked"], f"lint claimed to check {src!r}")
                self.assertFalse(r["ok"], f"lint certified {src!r} as clean")
                self.assertTrue(r.get("error"), "an unchecked result must say WHY")

    def test_a_real_design_is_still_checked_and_names_what_it_checked(self):
        r = cg.lint((cg._EXAMPLES_DIR / "Counter.cg").read_text())
        self.assertTrue(r["checked"])
        self.assertIn("Counter", r["entities_checked"])


class TestSourceUsageGuard(unittest.TestCase):
    """`source` takes C⏚ TEXT. A path, or an expression that would read one,
    must be REJECTED rather than compiled as if it were source.

    The regression this pins (AccelOne trial, 2026-09-20): passing a path
    compiled the path string and produced `Main.cg:1 missing 'package' at
    'fpga'`. A model read that, concluded the compiler wanted a `Main.cg` entry
    point, and spent its last ten minutes hunting a file that does not exist.
    The diagnostic must therefore name the RECEIVED VALUE and carry NO file
    name, or it invites the same inference."""

    def test_path_rejected_and_names_the_value(self):
        msg = cg._source_usage_error("fpga/src/main/cg/IntSum64.cg")
        self.assertIsNotNone(msg)
        self.assertIn("fpga/src/main/cg/IntSum64.cg", msg)
        self.assertIn("package_dir", msg)
        self.assertNotIn("Main.cg", msg)

    def test_python_expression_rejected(self):
        msg = cg._source_usage_error('open("x/y/IntSum64.cg").read()')
        self.assertIsNotNone(msg)
        self.assertIn("IntSum64.cg", msg)

    def test_bare_word_without_package_rejected(self):
        self.assertIsNotNone(cg._source_usage_error("IntSum64"))

    def test_empty_rejected(self):
        self.assertIsNotNone(cg._source_usage_error("   "))

    def test_real_source_accepted(self):
        src = ("package com.example;\n"
               "task Counter {\n"
               "  out push u8 o;\n"
               "  void loop() { o.write(1); }\n"
               "}\n")
        self.assertIsNone(cg._source_usage_error(src))

    def test_one_line_task_without_package_accepted(self):
        # `package` is optional after compiler 3.5.2 (Redesign #3), so a one-liner can be C\u23da
        self.assertIsNone(cg._source_usage_error(
            "task T { out push u8 o; void loop() { o.write(1); } }"))
        self.assertIsNotNone(cg._source_usage_error("fpga/src/main/cg/T.cg"))

    def test_guard_surfaces_as_a_fileless_diagnostic(self):
        diags = cg._diagnostics("[cg-kit] source looks like a path: 'a/b.cg'. ...")
        self.assertEqual(len(diags), 1)
        self.assertIsNone(diags[0]["file"])
        self.assertIsNone(diags[0]["line"])
        self.assertIn("looks like a path", diags[0]["message"])

    def test_check_rejects_a_path_without_inventing_a_file(self):
        """End to end through check(): no compiler run, no phantom Main.cg."""
        r = cg.check("fpga/src/main/cg/IntSum64.cg")
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["diagnostics"]), 1)
        self.assertIsNone(r["diagnostics"][0]["file"])
        self.assertIn("IntSum64.cg", r["diagnostics"][0]["message"])


class TestClean(unittest.TestCase):
    """_clean noise-stripping + line cap."""

    def test_strips_noise(self):
        noisy = ("[CgLanguageServer] starting\n"
                 "Running simulation: Foo\n"
                 "License: ok\n"
                 "  at java.base/foo.Bar\n"
                 "Caused by: whatever\n"
                 "Real line\n"
                 "\n"
                 "Another real line\n")
        cleaned = cg._clean(noisy)
        self.assertEqual(cleaned, "Real line\nAnother real line")

    def test_line_cap(self):
        many = "\n".join(f"L{i}" for i in range(10))
        capped = cg._clean(many, limit=3)
        lines = capped.splitlines()
        self.assertEqual(lines[:3], ["L0", "L1", "L2"])
        self.assertIn("7 lines dropped", lines[3])
        self.assertEqual(len(lines), 4)

    def test_cut_says_what_was_dropped_and_keeps_the_verdict(self):
        """T378: a long monitor printout must not silently lose lines or the verdict."""
        many = "\n".join([f"sample {i}" for i in range(400)] + ["Checks executed: 12"])
        out = cg._clean(many)
        lines = out.splitlines()
        self.assertEqual(len(lines), 121)
        self.assertTrue(any(l.startswith("[281 lines dropped") and "limit 120" in l
                            for l in lines), out)
        self.assertEqual(lines[0], "sample 0")
        self.assertEqual(lines[-1], "Checks executed: 12")

    def test_exact_limit_no_notice(self):
        out = cg._clean("\n".join(f"L{i}" for i in range(120)))
        self.assertNotIn("dropped", out)

    def test_under_cap_no_marker(self):
        out = cg._clean("a\nb\nc", limit=10)
        self.assertEqual(out, "a\nb\nc")
        self.assertNotIn("dropped", out)


class TestFlowAndSimulatorGuards(unittest.TestCase):
    """Bad-flow / bad-simulator guards. These don't need a successful toolchain
    run — they only need the up-front presence/validation checks to fire."""

    @unittest.skipUnless(YOSYS_OK, "yosys not installed")
    def test_synth_bogus_flow(self):
        # yosys-presence check runs first; with yosys present we reach the flow
        # check, which rejects an unknown flow before any synthesis.
        r = cg.synth(_counter_src() if JAR_OK else "task X {}\n", flow="bogus")
        self.assertFalse(r["ok"])
        self.assertIn("unknown flow", r["error"])

    def test_simulate_unknown_simulator(self):
        r = cg.simulate("task X {}\n", simulator="ghdl")
        self.assertFalse(r["ok"])
        self.assertIn("unknown simulator", r["error"])

    def test_simulate_verilator_unavailable(self):
        # verilator is not installed on this host -> graceful unavailable error.
        r = cg.simulate("task X {}\n", simulator="verilator")
        self.assertFalse(r["ok"])
        self.assertEqual(r["simulator"], "verilator")
        self.assertIn("verilator", r["error"])
        if shutil.which("verilator") is None:
            self.assertIn("not installed", r["error"])


class TestExampleLibrary(unittest.TestCase):
    """example() recipe routing — pure (reads examples/ off disk, no process)."""

    def test_list_index(self):
        r = cg.example("")
        self.assertTrue(r["ok"])
        names = {rec["name"] for rec in r["index"]}
        self.assertIn("Counter", names)
        # the index carries kind + tags for lazy browsing
        self.assertTrue(all("kind" in rec and "tags" in rec for rec in r["index"]))

    def test_exact_name(self):
        r = cg.example("Counter")
        self.assertTrue(r["ok"])
        self.assertEqual(r["name"], "Counter")
        self.assertIn("task Counter", r["source"])

    def test_intent_routing_sqrt(self):
        # bare "sqrt" must route to FixedSqrt, NOT RSqrt (whose tags are all
        # 1/sqrt-family). The specificity scoring must not let RSqrt's three
        # *sqrt* tags out-stack FixedSqrt's exact `sqrt` tag.
        r = cg.example("sqrt")
        self.assertTrue(r["ok"])
        self.assertEqual(r["name"], "FixedSqrt", r)

    def test_specificity_one_over_sqrt(self):
        # "1/sqrt" must beat a bare sqrt → RSqrt, with FixedSqrt as a runner-up.
        r = cg.example("1/sqrt")
        self.assertEqual(r["name"], "RSqrt", r)
        self.assertIn("FixedSqrt", [x["name"] for x in r.get("runners_up", [])])

    def test_runners_up_on_ambiguous(self):
        r = cg.example("squared distance")
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("runners_up"), "expected runners-up on an ambiguous query")

    def test_no_match(self):
        r = cg.example("definitely-not-a-recipe-xyz")
        self.assertFalse(r["ok"])
        self.assertIn("available", r)

    def test_suggest_for_error_div_by_var(self):
        # the real compiler message shares a "(no hardware divider/variable-
        # shifter is generated)" tail with the shift message — only the operator
        # token disambiguates, so a '/' error must still route to Recip.
        s = cg.suggest_for_error("the right operand of '/' must be a compile-time "
                                 "constant (no hardware divider/variable-shifter is generated)")
        self.assertTrue(s["ok"])
        self.assertEqual(s["recipe"], "Recip")

    def test_suggest_for_error_variable_shift(self):
        # a '<<' / '>>' error routes to BarrelShift, NOT Recip, despite the
        # shared "divider/variable-shifter" tail.
        for op in ("<<", ">>"):
            s = cg.suggest_for_error(
                "the right operand of '%s' must be a compile-time constant "
                "(no hardware divider/variable-shifter is generated)" % op)
            self.assertTrue(s["ok"], op)
            self.assertEqual(s["recipe"], "BarrelShift", op)

    def test_suggest_for_error_operator_wording(self):
        # since the T307 compiler (studio main 8de675f) the message says "operator /" with
        # no quotes; the old quoted wording must keep matching for older jars. Messages
        # below are copied verbatim from that jar.
        tail_div = " must be a compile-time constant (use the std.math.Divide built-in for a variable divisor)"
        tail_sh = (" must be a compile-time constant (a variable shift amount is not directly "
                   "synthesizable — mux the input across the constant power-of-two shifts, "
                   "i.e. a barrel shifter)")
        for msg, recipe in (("The right operand of operator /" + tail_div, "Recip"),
                            ("The right operand of operator %" + tail_div, "RasterCounters"),
                            ("The right operand of operator <<" + tail_sh, "BarrelShift"),
                            ("The right operand of operator >>" + tail_sh, "BarrelShift")):
            s = cg.suggest_for_error(msg)
            self.assertTrue(s["ok"], msg)
            self.assertEqual(s["recipe"], recipe, msg)
            if recipe == "Recip":
                # the compiler's own message names the built-in: the kit must not contradict it
                self.assertIn("std.math.Divide", s["hint"])

    def test_example_new_dictionary_entries(self):
        # the session-132 additions resolve by intent.
        self.assertEqual(cg.example("barrel shift")["name"], "BarrelShift")
        self.assertEqual(cg.example("register file")["name"], "RegisterFile")
        self.assertEqual(cg.example("sign extend")["name"], "BitFieldDecode")

    def test_suggest_for_error_runtime_loop(self):
        s = cg.suggest_for_error("a data-dependent loop bound cannot unroll (while)")
        self.assertTrue(s["ok"])
        self.assertEqual(s["recipe"], "SeqDiv")

    def test_suggest_for_error_no_match(self):
        self.assertFalse(cg.suggest_for_error("totally unrelated message")["ok"])


# ------------------------------------------- authoring/wiring hints (S166, P1)
# Every message string below is VERBATIM compiler output, captured by running
# the failing program against the real jar — not a paraphrase. If the compiler
# rewords a diagnostic these tests fail, which is the point: a hint table keyed
# on text that no longer appears is worse than no table, because the model
# silently gets nothing. The matching integration tests re-derive the same
# strings from the live compiler.
class TestAuthoringHints(unittest.TestCase):
    def _hint(self, msg):
        s = cg.suggest_for_error(msg)
        self.assertTrue(s["ok"], f"no hint matched: {msg!r}")
        return s

    def test_misplaced_declaration(self):
        # The bare `missing EOF at '<tok>'` is what the OPEN-SOURCE compiler says: it
        # has no file scope at all. A recent Neosyn compiler accepts file-scope
        # declarations and instead complains about their ORDER. Both spellings must
        # reach the same hint, which covers both compilers.
        for msg in ("missing EOF at 'const'", "missing EOF at 'typedef'",
                    "a file-scope declaration must come BEFORE the first `task`"):
            s = self._hint(msg)
            self.assertIsNone(s["recipe"])
            self.assertIsNone(s["source"])
            self.assertIn("file scope", s["hint"])
            self.assertIn("bundle", s["hint"])

    def test_non_ascii_character(self):
        # A schwa in an identifier. The compiler quotes the offending char.
        s = self._hint("no viable alternative at character '\u0259'")
        self.assertIsNone(s["recipe"])
        self.assertIn("ASCII", s["hint"])

    def test_angle_bracket_width(self):
        # `u<8>` instead of `u8` / `uint<W>`.
        s = self._hint("mismatched input '<' expecting ';'")
        self.assertIn("uint<W>", s["hint"])

    def test_unresolved_instantiable(self):
        s = self._hint("Couldn't resolve reference to Instantiable 'MissingSibling'.")
        self.assertIn("package_dir", s["hint"])

    def test_hdl_generation_blocked_by_compile_errors(self):
        # Both spellings: the CLI's and the LSP handler's.
        for msg in ("Error: Cannot generate HDL for Foo.cg: 2 compile error(s) "
                    "\u2014 fix them first (a parse error silently drops the "
                    "design body).",
                    "No IR files generated - check for compilation errors"):
            s = self._hint(msg)
            self.assertIn("cg_check", s["hint"])

    def test_toolchain_fault_is_not_blamed_on_the_source(self):
        # The model must be told NOT to rewrite working C⏚ over a jar fault.
        s = self._hint("java.lang.NoClassDefFoundError: com/neosyn/models/ir/Var")
        self.assertIn("TOOLCHAIN", s["hint"])
        self.assertIn("do not", s["hint"].lower())

    def test_no_switch_statement(self):
        for msg in ("missing '}' at 'case'",
                    "no viable alternative at input 'case'",
                    "switch cannot be resolved"):
            s = self._hint(msg)
            self.assertIn("if / else-if", s["hint"], msg)

    def test_port_cannot_be_an_array(self):
        # The RAW parser text, which jars older than S170 still emit -- the hint
        # must keep firing against those, which is why the regex matches both
        # spellings rather than being retargeted at the new message alone.
        s = self._hint("mismatched input '[' expecting ';'")
        self.assertIn("array dimensions are not accepted here", s["hint"])

    def test_array_dimensions_hint_matches_the_current_message(self):
        # The message the compiler emits SINCE S170 (7316b31). Without this the
        # hint could silently stop firing on current jars while this file still
        # passed against the legacy spelling above.
        s = self._hint("Syntax error: array dimensions are not allowed in this "
                       "declaration. `[...]` is accepted on a state variable")
        self.assertIn("array dimensions are not accepted here", s["hint"])
        self.assertNotIn("only ports may not", s["hint"])

    def test_name_not_in_scope_is_the_last_resort(self):
        s = self._hint("N cannot be resolved")
        self.assertIn("not visible", s["hint"])
        # ...but it must not shadow the more specific instantiable rule, whose
        # message uses different wording and carries the package_dir fix.
        inst = self._hint("Couldn't resolve reference to Instantiable 'Sib'.")
        self.assertIn("package_dir", inst["hint"])
        self.assertNotIn("no globals", inst["hint"])

    def test_cascade_guard_on_missing_eof(self):
        # A real top-level declaration is always error #1. The SAME text later
        # in the run is cascade from an earlier parse failure, and there the
        # "move it inside a task" advice is wrong -- it usually already is.
        msg = "missing EOF at 'xCount'"
        self.assertTrue(cg.suggest_for_error(msg, is_first=True)["ok"])
        self.assertFalse(cg.suggest_for_error(msg, is_first=False)["ok"])

    def test_authoring_rules_win_over_synthesizability_rules(self):
        # ORDER: the SeqDiv rule matches a bare `while`, so a parse error that
        # happens to contain the word must NOT be routed to a divider recipe.
        s = self._hint("missing EOF at 'const' while parsing")
        self.assertIsNone(s["recipe"], "a parse error was routed to a recipe")

    def test_synthesizability_rules_still_carry_a_recipe(self):
        # The family-2 rows must keep returning recipe + source after the
        # None-recipe rows were added above them.
        s = self._hint("the right operand of '/' must be a compile-time constant")
        self.assertEqual(s["recipe"], "Recip")
        self.assertTrue(s["source"], "recipe source went missing")


# ============================================================ INTEGRATION TESTS
@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestCheck(unittest.TestCase):
    def test_clean_recipe_ok(self):
        r = cg.check(_counter_src())
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["diagnostics"], [])

    def test_parse_error_not_ok(self):
        bad = _counter_src().replace("void loop()", "void loop() @@@", 1)
        r = cg.check(bad)
        self.assertFalse(r["ok"])
        self.assertTrue(r["diagnostics"], "expected diagnostics on a parse error")


@unittest.skipUnless(MCP_OK, "mcp package not installed")
class TestServerBuilds(unittest.TestCase):
    """The server must actually START, and every tool must be reachable on it.

    `mcp` 2.0 renamed FastMCP -> MCPServer and deleted mcp.server.fastmcp, while
    requirements.txt says `mcp>=1.0` — so a fresh install got 2.x and the server
    failed to boot, taking every tool in the file with it. Nothing in the suite
    noticed, because the core functions are import-free. This test is that gap."""

    def test_build_server_registers_every_tool(self):
        import asyncio
        srv = cg.build_server()
        names = sorted(t.name for t in asyncio.run(srv.list_tools()))
        for expected in ("cg_check", "cg_simulate", "cg_generate_verilog",
                         "cg_synth", "cg_scaffold", "cg_capabilities",
                         "cg_example",
                         "cg_suggest_for_error", "cg_fsm", "cg_graph", "cg_docs"):
            self.assertIn(expected, names)


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestCapabilities(unittest.TestCase):
    """The kit runs against two different compilers and the right guidance
    differs between them, so it must PROBE rather than assert. Both halves are
    covered here — the commercial jar, and (when present) the real OSS one."""

    def setUp(self):
        self._jar, self._probe = cg.JAR, cg._BYTECODE_PROBE

    def tearDown(self):
        cg.JAR, cg._BYTECODE_PROBE = self._jar, self._probe

    @unittest.skipUnless(BYTECODE_OK, "by its own name: only meaningful on the commercial jar")
    def test_probe_finds_the_bytecode_simulator_on_the_commercial_jar(self):
        cg._BYTECODE_PROBE = None
        r = cg.probe_bytecode(force=True)
        self.assertTrue(r["available"], r)
        self.assertEqual(r["reason"], "ok")

    def test_probe_is_cached(self):
        cg._BYTECODE_PROBE = {"available": False, "reason": "sentinel", "detail": ""}
        self.assertEqual(cg.probe_bytecode()["reason"], "sentinel")

    @unittest.skipUnless(BYTECODE_OK, "asserts the bytecode backend is listed")
    def test_capabilities_reports_what_is_here(self):
        cg._BYTECODE_PROBE = None
        c = cg.capabilities()
        self.assertTrue(c["ok"])
        self.assertTrue(c["jar_present"])
        self.assertIn("bytecode", c["simulators"])
        self.assertIn("bytecode", c["advice"])
        for tool in ("iverilog", "vvp", "verilator", "yosys", "ghdl"):
            self.assertIn(tool, c["tools"])

    def test_missing_jar_is_reported_as_such(self):
        cg.JAR, cg._BYTECODE_PROBE = cg.Path("/nonexistent/cg.jar"), None
        r = cg.probe_bytecode(force=True)
        self.assertFalse(r["available"])
        self.assertEqual(r["reason"], "jar-missing")

    @unittest.skipUnless(OSS_JAR_OK, "no open-source compiler checkout")
    def test_open_source_jar_is_detected_and_explained(self):
        # The control. Against the OSS build the probe must say not-in-jar...
        cg.JAR, cg._BYTECODE_PROBE = OSS_JAR, None
        r = cg.probe_bytecode(force=True)
        self.assertFalse(r["available"], r)
        self.assertEqual(r["reason"], "not-in-jar")
        # ...capabilities must steer to iverilog instead of the missing one...
        c = cg.capabilities()
        self.assertNotIn("bytecode", c["simulators"])
        self.assertIn("iverilog", c["advice"])
        # ...and a cg_simulate call must not read as "your design is wrong".
        r = cg.simulate("package t;\ntask F { in push u8 a; out push u8 y;\n"
                        "  void loop() { y.write(a.read()); } }\n", timeout=60)
        self.assertFalse(r["ok"])
        self.assertFalse(r["available"])
        self.assertEqual(r["reason"], "not-in-jar")
        self.assertIn("not the problem", r["error"])
        self.assertEqual(r.get("diagnostics", []), [],
                         "an absent simulator must not be reported as diagnostics")


class TestJarCheckSaysWhy(unittest.TestCase):
    """Plane #287 (AccelOne 11-30): `jar_present: false` with no reason sent the
    model hunting -- the jar existed, the sandbox hid the path. Each failure
    shape must name itself, and capabilities must carry it into `advice`."""

    def setUp(self):
        self._jar, self._probe = cg.JAR, cg._BYTECODE_PROBE
        self.d = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.d.name)

    def tearDown(self):
        cg.JAR, cg._BYTECODE_PROBE = self._jar, self._probe
        self.d.cleanup()

    def _reason(self, path):
        cg.JAR = path
        return cg.jar_check()

    def test_missing(self):
        r = self._reason(self.root / "nope" / "cg.jar")
        self.assertEqual(r["reason"], "missing")
        self.assertIn("CG_JAR", r["detail"])

    def test_a_directory_is_not_a_file(self):
        self.assertEqual(self._reason(self.root)["reason"], "not-a-file")

    def test_not_a_jar(self):
        f = self.root / "cg.jar"
        f.write_text("<html>404</html>")
        self.assertEqual(self._reason(f)["reason"], "not-a-jar")

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_not_readable(self):
        f = self.root / "cg.jar"
        f.write_bytes(b"PK\x03\x04rest")
        f.chmod(0)
        self.assertEqual(self._reason(f)["reason"], "not-readable")
        hidden = self.root / "locked"
        hidden.mkdir()
        self.root.joinpath("locked").chmod(0)
        try:
            self.assertEqual(self._reason(hidden / "cg.jar")["reason"], "not-readable")
        finally:
            hidden.chmod(0o700)

    def test_a_zip_header_is_ok(self):
        f = self.root / "cg.jar"
        f.write_bytes(b"PK\x03\x04rest")
        self.assertTrue(self._reason(f)["ok"])

    def test_capabilities_carries_the_reason_into_advice(self):
        cg.JAR = self.root / "nope.jar"
        cg._BYTECODE_PROBE = None
        c = cg.capabilities()
        self.assertFalse(c["jar_present"])
        self.assertEqual(c["jar_check"]["reason"], "missing")
        self.assertIn("not usable (missing)", c["advice"])
        self.assertIn("no file at", c["bytecode_simulator"]["detail"])


class TestScaffoldShape(unittest.TestCase):
    """Pure-shape checks on cg_scaffold — no compiler needed."""

    def test_every_kind_produces_holes_and_a_package(self):
        for kind in cg._SCAFFOLD_KINDS:
            r = cg.scaffold(kind=kind, name="Thing", package="a.b", verify=False)
            self.assertTrue(r["ok"], r)
            self.assertTrue(r["source"].startswith("package a.b;"), kind)
            self.assertIn("Thing", r["source"], kind)
            self.assertTrue(r["holes"], f"{kind} scaffold has nothing to fill in")
            for h in r["holes"]:
                self.assertIn(cg.FILL, r["source"].splitlines()[h["line"] - 1])

    def test_unknown_kind_rejected(self):
        r = cg.scaffold(kind="nonsense", verify=False)
        self.assertFalse(r["ok"])
        self.assertIn("unknown kind", r["error"])

    def test_invalid_names_rejected(self):
        # An entity name reaches the generated source verbatim; rejecting it here
        # beats emitting a file that cannot parse.
        for bad in ("9lives", "has space", "has-dash", ""):
            self.assertFalse(cg.scaffold(name=bad, verify=False)["ok"], bad)
        self.assertFalse(cg.scaffold(package="1.bad", verify=False)["ok"])

    def test_port_spec_parsing(self):
        self.assertEqual(cg._ports(["a:u8", "b:i16"], []), [("a", "u8"), ("b", "i16")])
        self.assertEqual(cg._ports(["a"], []), [("a", "u8")])       # bare name -> u8
        self.assertEqual(cg._ports(None, [("z", "u4")]), [("z", "u4")])

    def test_ports_applied_to_task_and_stream(self):
        for kind in ("task", "stream"):
            r = cg.scaffold(kind=kind, inputs=["sig:u12"], outputs=["res:i20"],
                            verify=False)
            self.assertIn("u12 sig", r["source"], kind)
            self.assertIn("i20 res", r["source"], kind)
            self.assertFalse(r["notes"], kind)

    def test_one_bit_integer_ports_become_bool(self):
        # T177 (AccelOne probe F172): `mask:u1` gave `out u1 mask` and vectors
        # [1, 2, 3] -- refused by the compiler, and 2 does not fit one bit.
        for kind in ("task", "stream"):
            r = cg.scaffold(kind=kind, inputs=["p:u16"], outputs=["m:u1", "n:uint<1>"],
                            verify=False)
            self.assertIn("bool m", r["source"], kind)
            self.assertIn("bool n", r["source"], kind)
            self.assertNotRegex(r["source"], r"\bu1\b", kind)
            self.assertIn("declared as bool", r["notes"][0], kind)

    def test_vectors_fit_each_port_type(self):
        self.assertEqual(cg._fit(2, "bool"), 1)
        self.assertEqual(cg._fit(3, "u2"), 3)
        self.assertEqual(cg._fit(2, "i2"), -2)
        self.assertEqual(cg._fit(300, "uint<8>"), 44)
        self.assertEqual(cg._vector("bool"), (1, 0, 1))

    def test_fixed_kinds_say_ports_were_ignored(self):
        # Silently dropping them would leave the model editing a file that does
        # not have the ports it asked for, with no clue why.
        r = cg.scaffold(kind="fsm", inputs=["z:u3"], verify=False)
        self.assertTrue(r["notes"])
        self.assertIn("not applied", r["notes"][0])

    # Plane #286 (AccelOne 11-30): the scaffold came back inline only and the
    # model believed it had been saved. Without `path` it must SAY not saved;
    # with `path` it must land on disk, under $PROJECT_ROOT, never clobbering.
    def test_without_path_says_not_saved(self):
        r = cg.scaffold(verify=False)
        self.assertIsNone(r["saved"])
        self.assertIn("NOT saved", r["message"])

    def test_path_saves_under_project_root(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PROJECT_ROOT": d}):
            r = cg.scaffold(name="Acc", verify=False, path="src/acc/Acc.cg")
            want = pathlib.Path(d).resolve() / "src/acc/Acc.cg"
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["saved"], str(want))
            self.assertEqual(want.read_text(), r["source"])
            self.assertIn("SAVED to", r["message"])

    def test_existing_file_is_never_replaced_silently(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PROJECT_ROOT": d}):
            f = pathlib.Path(d) / "Mine.cg"
            f.write_text("// my work\n")
            r = cg.scaffold(verify=False, path="Mine.cg")
            self.assertFalse(r["ok"])
            self.assertIn("overwrite=True", r["error"])
            self.assertEqual(f.read_text(), "// my work\n")
            r = cg.scaffold(verify=False, path="Mine.cg", overwrite=True)
            self.assertTrue(r["ok"], r)
            self.assertEqual(f.read_text(), r["source"])

    def test_bad_path_is_refused_before_any_work(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PROJECT_ROOT": d}):
            for bad in ("Acc.txt", "Acc", "."):
                r = cg.scaffold(verify=False, path=bad)
                self.assertFalse(r["ok"], bad)
                self.assertTrue(r["error"].startswith("not saved:"), r["error"])
            self.assertEqual(list(pathlib.Path(d).iterdir()), [])


class TestRefusedSimulationDiagnostics(unittest.TestCase):
    """T179: a refused simulation prints its compile errors without the `[neosyn]`
    prefix; they must still become diagnostics, not an empty list."""

    def test_unprefixed_errors_are_parsed(self):
        out = ("Simulation failed: Cannot simulate <source>.cg: 2 compile error(s) — fix them first.\n"
               "Output:\n"
               "<source>.cg:56: Port mismatch: incompatible interface type between 'gen.pm' and 'mask'\n"
               "[neosyn] <source>.cg:57: another\n")
        d = cg._diagnostics(out)
        self.assertEqual([(x["line"], x["message"][:13]) for x in d],
                         [(56, "Port mismatch"), (57, "another")])


class TestVectorFailureHint(unittest.TestCase):
    """T178 (AccelOne probe F174): a vector failure must say outputs are matched in
    WRITE order, or a model with a latency design blames the test form."""

    def test_vector_failure_gets_the_write_order_hint(self):
        s = cg.suggest_for_error("test failure: port n vector 0 expected 3 (0x3) but got 2 (0x2)")
        self.assertTrue(s["ok"], s)
        self.assertIn("WRITE order", s["hint"])
        self.assertIn("Window3x3", s["hint"])


@unittest.skipUnless(JAR_OK, "compiler jar not built")
@unittest.skipUnless(BYTECODE_OK, "needs the bytecode simulator")
class TestVectorWriteOrderAgainstTheCompiler(unittest.TestCase):
    """What the hint and cg_context claim, measured: a latency design passes a `test:`
    block whose output vector is SHORTER than its inputs, and a wrong value in it
    comes back with the hint attached."""

    PAIR_SUM = ("package t;\n"
                "task PairSum {\n"
                "    properties { test: { x: [1, 2, 3, 4, 5, 6], y: [3, 7, 11] } }\n"
                "    push { in u8 x; out u8 y; }\n"
                "    u8 prev; bool odd;\n"
                "    void loop() {\n"
                "        u8 v = x.read();\n"
                "        if (odd) { y.write((u8) (prev + v)); }\n"
                "        prev = v; odd = !odd;\n"
                "    }\n"
                "}\n")

    def test_latency_design_passes_with_fewer_outputs(self):
        r = cg.simulate(self.PAIR_SUM, timeout=60)
        self.assertTrue(r["ok"], r.get("diagnostics"))

    def test_wrong_value_carries_the_hint(self):
        r = cg.simulate(self.PAIR_SUM.replace("y: [3, 7, 11]", "y: [3, 8, 11]"), timeout=60)
        self.assertFalse(r["ok"])
        self.assertIn("WRITE order", r.get("suggestion", {}).get("hint", ""), r)


@unittest.skipUnless(JAR_OK, "compiler jar not built")
@unittest.skipUnless(BYTECODE_OK, "scaffold VERIFIES by simulating; needs the bytecode simulator")
class TestScaffoldVerifies(unittest.TestCase):
    """The two invariants the scaffold is only worth shipping WITH.

    1. every kind compiles and its self-test passes as handed over;
    2. every kind's self-test FAILS when the datapath is wrong.

    (2) is the one that matters. A harness that passes no matter what is worse
    than no harness — it is the hollow-fixture shape that hid three shipped
    bugs — and (1) alone cannot tell the two apart."""

    # kind -> (exact text to sabotage, replacement that changes the RESULT)
    SABOTAGE = {
        "task":    ("y.write((u8) v_a);", "y.write((u8) (v_a + 1));"),
        "fsm":     ("found.write(hit);", "found.write(!hit);"),
        "stream":  ("y.write((u8) v_a);", "y.write((u8) (v_a + 1));"),
        "network": ("y.write((u8) (x.read() * 2)); }",
                    "y.write((u8) (x.read() * 3)); }"),
        "generic": ("y.write(x.read() * k);", "y.write(x.read() * (k + 1));"),
    }

    def test_every_kind_is_green_as_delivered(self):
        for kind in cg._SCAFFOLD_KINDS:
            r = cg.scaffold(kind=kind, name="Scaf")
            self.assertTrue(r["ok"], f"{kind}: {r.get('verified')}")
            self.assertTrue(r["verified"]["check"], kind)
            self.assertTrue(r["verified"]["simulate"], kind)

    def test_every_self_test_catches_a_broken_datapath(self):
        for kind, (old, new) in self.SABOTAGE.items():
            src = cg.scaffold(kind=kind, name="Scaf", verify=False)["source"]
            self.assertIn(old, src, f"{kind}: sabotage anchor drifted")
            broken = src.replace(old, new, 1)
            r = cg.simulate(broken, timeout=60)
            self.assertFalse(r["ok"],
                             f"{kind} scaffold PASSES with a broken datapath — "
                             f"its self-test verifies nothing")

    def test_port_variations_compile_and_pass(self):
        # Generated ports are where a template breaks: one input vs several,
        # several outputs, signed types.
        cases = [
            ("task", ["x:u8"], ["y:u8"]),
            ("task", ["a:u16", "b:u16", "c:u16"], ["y:u16"]),
            ("task", ["a:u8"], ["y0:u8", "y1:u16"]),
            ("stream", ["a:u16", "b:u16", "c:u16"], ["y:u32"]),
            ("stream", ["a:u8"], ["y0:u8", "y1:u8"]),
            ("stream", ["a:i32"], ["y:i32"]),
            # T177: the AccelOne probe's exact call, and the other narrow types
            ("task", ["pixel:u16", "width:u16", "height:u16"], ["mask:u1", "frameCount:u32"]),
            ("task", ["b:bool"], ["y:u8"]),
            ("task", ["x:u8"], ["y:i2", "z:int<1>"]),
            ("stream", ["b:bool", "c:u8"], ["y:u4", "z:bool"]),
        ]
        for kind, ins, outs in cases:
            r = cg.scaffold(kind=kind, name="Var", inputs=ins, outputs=outs)
            self.assertTrue(r["ok"], f"{kind} {ins}->{outs}: {r.get('verified')}")

    def test_stream_harness_drives_every_input(self):
        # An undriven `in push` port blocks its task forever and the run dies on
        # the cycle cap — which reads as a hang, not an error. The generated
        # harness must therefore feed every input it declares.
        r = cg.scaffold(kind="stream", name="Multi",
                        inputs=["a:u8", "b:u8"], outputs=["y:u8"])
        self.assertTrue(r["ok"], r.get("verified"))
        self.assertIn("dut.reads(driver.a);", r["source"])
        self.assertIn("dut.reads(driver.b);", r["source"])


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestAuthoringHintsAgainstTheRealCompiler(unittest.TestCase):
    """The other half of TestAuthoringHints: run each broken program through the
    REAL compiler and require a hint to come back attached.

    The unit tests above pin the hint text to a hard-coded message; these pin
    the message to the compiler. Together they fail loudly if the compiler
    rewords a diagnostic — with only the unit tests, a reworded message would
    quietly stop matching and the model would get no hint at all."""

    def _suggestion(self, source):
        r = cg.check(source)
        self.assertFalse(r["ok"], f"expected this to FAIL to compile: {r}")
        self.assertIn("suggestion", r,
                      f"compiler failed but no hint attached: {r['diagnostics']}")
        return r["suggestion"]

    @unittest.skipUnless(FILE_SCOPE_OK, "file-scope declarations are commercial-only")
    def test_file_scope_const_compiles(self):
        # This used to be the canonical PARSE ERROR here: `const` after `package` is
        # what a model writes when it wants a width parameter. It is now LEGAL, so the
        # test inverts into a regression test for the feature.
        r = cg.check(
            "package t;\n"
            "const u8 WIDTH = 8;\n"
            "task Foo { in push u8 a; out push u8 y;\n"
            "  void loop() { y.write(a.read() + WIDTH); } }\n")
        self.assertTrue(r["ok"], f"file-scope const should compile: {r}")

    def test_declaration_after_entity(self):
        # After compiler 3.5.2 (studio eadac58, Redesign #5) declarations come in any order and
        # this compiles; on 3.5.2 or older a declaration trailing an entity is an error whose hint
        # must say "file scope". Both jars are supported, so both outcomes are accepted.
        src = ("package t;\n"
               "task Foo { in push u8 a; out push u8 y;\n"
               "  void loop() { y.write(a.read()); } }\n"
               "const u8 WIDTH = 8;\n")
        if cg.check(src)["ok"]:
            return
        sg = self._suggestion(src)
        self.assertIn("file scope", sg["hint"])

    def test_non_ascii_identifier(self):
        # A schwa inside an identifier. NB a schwa in a // comment compiles
        # CLEANLY — the hint says so, because telling a model to purge all
        # non-ASCII would have it rewrite innocent comments.
        sg = self._suggestion(
            "package t;\n"
            "task Foo { in push u8 a; out push u8 y;\n"
            "  void loop() { u8 v\u0259l = a.read(); y.write(v\u0259l); } }\n")
        self.assertIn("ASCII", sg["hint"])

    def test_non_ascii_in_comment_is_clean(self):
        # The control for the test above: this MUST compile.
        r = cg.check(
            "package t;\n"
            "task Foo { in push u8 a; out push u8 y;\n"
            "  // schwa \u0259, em\u2014dash, smart \u201cquotes\u201d\n"
            "  void loop() { y.write(a.read()); } }\n")
        self.assertTrue(r["ok"], r)

    def test_angle_bracket_width(self):
        sg = self._suggestion(
            "package t;\n"
            "task Foo { in push u<8> a; out push u<8> y;\n"
            "  void loop() { y.write(a.read()); } }\n")
        self.assertIn("uint<W>", sg["hint"])

    def test_missing_sibling_entity(self):
        # The package_dir case: instantiating an entity that lives in another
        # file the caller never sent.
        sg = self._suggestion(
            "package t;\n"
            "network Top {\n"
            "  dut = new MissingSibling();\n"
            "  drv = new task { out push u8 a; void loop() { a.write(1); } };\n"
            "  dut.reads(drv.a);\n"
            "}\n")
        self.assertIn("package_dir", sg["hint"])

    def test_diagnostic_does_not_name_the_internal_temp_file(self):
        # T48: the source was staged as `<FirstEntity>.cg`, and a fault in the SECOND entity came back
        # as `NN_Params.cg:9` -- a file the caller never had. It must read `<source>.cg`, same line.
        r = cg.check("package t;\n\nbundle NN_Params {\n\tconst u8 W = 8;\n}\n\n"
                     "task Tile {\n\tin push u8 a; out push u8 y;\n"
                     "\tvoid loop() { y.write(a.read() + ); }\n}\n")
        self.assertFalse(r["ok"], r)
        files = {d.get("file") for d in r["diagnostics"]}
        self.assertNotIn("NN_Params.cg", files, r["diagnostics"])
        self.assertIn("<source>.cg", files, r["diagnostics"])
        self.assertTrue(any(d.get("line") == 9 for d in r["diagnostics"]), r["diagnostics"])

    def test_switch_statement(self):
        # `switch` compiles after 3.5.2 (neosyn-studio 4c3c29a, Redesign #4); on an older jar it
        # derails the parser, and the hint must say so. Pinning either alone breaks the suite on
        # half the compilers the kit supports (as test_array_port).
        src = ("package t;\n"
               "task Foo { in push u8 a; out push u8 y;\n"
               "  enum St { A, B }\n"
               "  St s;\n"
               "  void loop() { u8 v = a.read();\n"
               "    switch (s) { case A: y.write(v); break; case B: y.write(v); break; }\n"
               "  } }\n")
        r = cg.check(src)
        if r["ok"]:
            return
        sg = self._suggestion(src)
        self.assertIn("if / else-if", sg["hint"])

    def test_array_port(self):
        # Array ports became LEGAL (neosyn-studio 8c46041), so on a current jar
        # this source no longer fails at the declaration -- it fails at the USE,
        # `y.write(...)` on a fan-out that must be indexed. Both faults must
        # produce a hint; which one you get depends on the compiler, and pinning
        # either alone breaks the suite on half the compilers the kit supports.
        sg = self._suggestion(
            "package t;\n"
            "task Foo { in push u8 a; out push u8 y[4];\n"
            "  void loop() { y.write(a.read()); } }\n")
        self.assertTrue(
            "array dimensions are not accepted here" in sg["hint"]
            or "an array port is a FAN-OUT" in sg["hint"],
            f"neither array hint fired: {sg['hint']!r}")
        # The old wording claimed "only ports may not". Measured S170: a struct
        # FIELD array and a `typedef` array hit exactly the same fault, so that
        # claim was wrong two-thirds of the time.
        self.assertNotIn("only ports may not", sg["hint"])

    def test_bundle_const_used_unqualified(self):
        sg = self._suggestion(
            "package t;\n"
            "bundle P { const int N = 4; }\n"
            "task Foo { in push u8 a; out push u8 y;\n"
            "  u8 buf[N];\n"
            "  void loop() { y.write(a.read()); } }\n")
        self.assertIn("not visible", sg["hint"])

    def test_the_two_fixes_that_hint_names_actually_work(self):
        # Never ship advice that was not run. Both routes out of the previous
        # test must really compile.
        for src in (
            # qualify through the bundle
            "package t;\n"
            "bundle P { const int N = 4; }\n"
            "task Foo { in push u8 a; out push u8 y;\n"
            "  u8 buf[P.N];\n"
            "  void loop() { y.write(a.read()); } }\n",
            # or declare it in the entity that uses it
            "package t;\n"
            "task Foo { const int N = 4; in push u8 a; out push u8 y;\n"
            "  u8 buf[N];\n"
            "  void loop() { y.write(a.read()); } }\n",
        ):
            self.assertTrue(cg.check(src)["ok"], src)

    def test_cascade_does_not_produce_a_misleading_hint(self):
        # Distilled from real model-written code (a GEMM+ReLU tile): an array
        # PORT on line 2 and a `switch` on line 6. The parser derails and emits
        # `missing EOF at 'n'` far below, which the top-level-declaration rule
        # used to claim -- telling the model to move a field that was already
        # inside the task, while the two real faults went unmentioned.
        r = cg.check(
            "package t;\n"
            "task Foo { in push u8 a; out push u8 y[4];\n"
            "  enum St { A, B }\n"
            "  St s;\n"
            "  void loop() { u8 v = a.read();\n"
            "    switch (s) { case A: y.write(v); break; }\n"
            "    u8 n = 0;\n"
            "  } }\n")
        self.assertFalse(r["ok"])
        self.assertIn("suggestion", r)
        hint = r["suggestion"]["hint"]
        # On compilers that reject array ports the FIRST real fault is the
        # declaration; on current ones that line is legal and `switch` is the
        # only real fault. Either is correct -- what must never happen is the
        # cascade rule claiming a top-level-declaration problem that is not there.
        self.assertTrue(
            "array dimensions are not accepted here" in hint
            or "an array port is a FAN-OUT" in hint
            or "has no `switch`/`case`" in hint,
            f"the hint must point at a REAL fault, got: {hint!r}")
        self.assertNotIn("top-level declarations", hint)

    def test_synth_on_a_file_that_does_not_parse(self):
        # cg_synth must not read as a SYNTHESIS failure when the compile is what
        # failed — otherwise the model "fixes" the datapath of a file that never
        # parsed. Needs no yosys: it fails before yosys is reached.
        r = cg.synth("package t;\n"
                     "task Foo { in push u8 a; out push u8 y;\n"
                     "  void loop() { y.write(a.read() @@ 1); } }\n")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "generate")
        self.assertIn("cg_check", r["message"])
        self.assertIn("suggestion", r)


@unittest.skipUnless(JAR_OK, "compiler jar not built")
@unittest.skipUnless(BYTECODE_OK, "the bytecode simulator is commercial-only")
class TestSimulateBytecode(unittest.TestCase):
    def test_recipe_passes(self):
        r = cg.simulate(_counter_src())
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["simulator"], "bytecode")
        self.assertFalse(r["timed_out"])


@unittest.skipUnless(JAR_OK and YOSYS_OK, "jar or yosys missing")
class TestSynth(unittest.TestCase):
    def test_generic_counter(self):
        r = cg.synth(_counter_src(), flow="generic")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["flow"], "generic")
        self.assertIsInstance(r["cells"], int)
        self.assertGreater(r["cells"], 0)

    def test_vendor_flow_ice40(self):
        r = cg.synth(_counter_src(), flow="ice40")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["flow"], "ice40")
        self.assertIsInstance(r["cells"], int)
        self.assertGreater(r["cells"], 0)

    def test_flows_can_differ(self):
        # Don't hard-code counts (they drift); just confirm both are positive ints
        # and that mapping to a vendor primitive set is allowed to change the count.
        g = cg.synth(_counter_src(), flow="generic")
        i = cg.synth(_counter_src(), flow="ice40")
        self.assertIsInstance(g["cells"], int)
        self.assertIsInstance(i["cells"], int)
        self.assertGreater(g["cells"], 0)
        self.assertGreater(i["cells"], 0)
        # Different flows MAY give different cell counts; assert the comparison is
        # meaningful (both ints) without pinning exact values.
        self.assertEqual(type(g["cells"]), type(i["cells"]))

    def test_bad_top_reports_error(self):
        r = cg.synth(_counter_src(), top="DoesNotExist")
        self.assertFalse(r["ok"], r)
        self.assertTrue(any("ERROR" in p for p in r.get("problems", [])),
                        f"expected an ERROR in problems, got {r.get('problems')}")

    def test_real_datapath_has_no_degenerate_warning(self):
        # SqrDist is driven by input ports → the datapath survives synthesis.
        r = cg.synth((cg._EXAMPLES_DIR / "SqrDist.cg").read_text())
        self.assertTrue(r["ok"], r)
        self.assertGreater(r["arith_ops"], 0, r)
        self.assertEqual(r["latches"], 0, r)
        self.assertEqual(r["warnings"], [], r)

    def test_constant_inputs_flag_degenerate_datapath(self):
        # A design whose arithmetic is over compile-time constants (task-level
        # fields) folds away; the tool must flag the degenerate datapath.
        # Self-contained so it doesn't depend on any recipe being constant-driven
        # (the library recipes are port-driven, so their datapaths survive).
        src = ("package t;\n"
               "task Folds {\n"
               "  out push int<32> d;\n"
               "  int<32> a = 65536; int<32> b = 32768;\n"
               "  const int<32> fxmul(int<32> x, int<32> y) {\n"
               "    return (int<32>)((((int<64>)x) * ((int<64>)y)) >> 16);\n"
               "  }\n"
               "  void loop() { d.write(fxmul(a, b)); }\n"
               "}\n")
        r = cg.synth(src)
        self.assertEqual(r["arith_ops"], 0, r)
        self.assertEqual(r["verdict"], "FOLDED", r)
        self.assertTrue(any("CONSTANT-FOLDED" in w for w in r["warnings"]),
                        f"expected a degenerate-datapath warning, got {r['warnings']}")

    def test_verdict_real_on_port_driven(self):
        r = cg.synth((cg._EXAMPLES_DIR / "SqrDist.cg").read_text())
        self.assertEqual(r["verdict"], "REAL", r)


_VENDOR_SRC = """package com.example;
task Cnt {
    out u8 q;
    u8 n;
    void loop() { n++; q.write(n); }
}
"""
_VENDOR_TOP = """package com.example;
network Top {
    out u8 a;
    c = new Cnt();
    this.reads(c.q);
}
"""


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestTargetVendor(unittest.TestCase):
    """cg_generate_verilog / cg_synth `vendor` -> the jar's --target-vendor."""

    def _top_v(self, r):
        return next(c for k, c in r["files"].items() if k.endswith("/Top.v"))

    def test_default_is_generic_and_unchanged(self):
        r = cg.generate(_VENDOR_TOP, extra_files={"Cnt.cg": _VENDOR_SRC})
        g = cg.generate(_VENDOR_TOP, extra_files={"Cnt.cg": _VENDOR_SRC}, vendor="generic")
        self.assertTrue(r["ok"], r)
        self.assertNotIn("SynchronizerFF", self._top_v(r))
        self.assertEqual(r["files"], g["files"])

    def test_intel_adds_the_reset_synchronizer(self):
        r = cg.generate(_VENDOR_TOP, extra_files={"Cnt.cg": _VENDOR_SRC}, vendor="intel")
        self.assertTrue(r["ok"], r)
        self.assertIn("SynchronizerFF", self._top_v(r))

    def test_other_listed_vendors_are_accepted(self):
        for v in ("amd", "lattice"):
            r = cg.generate(_VENDOR_TOP, extra_files={"Cnt.cg": _VENDOR_SRC}, vendor=v)
            self.assertTrue(r["ok"], (v, r))

    def test_bad_vendor_is_a_one_line_error(self):
        for fn in (lambda: cg.generate(_VENDOR_SRC, vendor="xilinx"),
                   lambda: cg.synth(_VENDOR_SRC, vendor="xilinx")):
            r = fn()
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"], "vendor must be one of generic, amd, intel, lattice "
                                         "(or omitted for generic), got 'xilinx'")
            self.assertNotIn("\n", r["error"])

    def test_the_tool_passes_vendor_through(self):
        r = cg.cg_generate_verilog(_VENDOR_SRC, vendor="nope")
        self.assertFalse(r["ok"])
        self.assertIn("generic, amd, intel, lattice", r["error"])


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestGenerateOk(unittest.TestCase):
    def test_clean_design_ok_true(self):
        r = cg.generate(_counter_src())
        self.assertTrue(r["ok"], r)
        self.assertGreater(r["file_count"], 0)
        self.assertEqual(r["diagnostics"], [])

    def test_fatal_diagnostic_forces_ok_false(self):
        # divide-by-variable is rejected by the transformer but some unaffected
        # entities still emit .v; ok must reflect the diagnostic, not just files.
        bad = ("package t;\n"
               "task DivVar { in push u8 a, b; out push u8 q;\n"
               "  void loop() { q.write((u8)(a.read() / b.read())); } }\n")
        r = cg.generate(bad)
        self.assertFalse(r["ok"], r)
        self.assertTrue(r["diagnostics"], "expected a fatal diagnostic")
        # the div-by-variable diagnostic must auto-attach a recipe suggestion
        self.assertIn("suggestion", r, r)
        self.assertEqual(r["suggestion"]["recipe"], "Recip")


_TWO_TASKS = ("package tp;\n"
              "task Inc { in push u8 a; out push u8 b; void loop() { b.write(a.read()); } }\n"
              "task Dec { in push u8 a; out push u8 b; void loop() { b.write(a.read()); } }\n")


class TestTraceFolderBound(unittest.TestCase):
    """cg_mcp_traces/ keeps at most 20 run_* folders and none older than 24 h; never the current one."""

    def test_prune_traces(self):
        with tempfile.TemporaryDirectory() as d:
            keep = pathlib.Path(d)
            now = time.time()
            for i in range(25):                      # 0 = oldest ... 24 = newest, all fresh
                r = keep / f"run_{i:02d}"
                r.mkdir()
                os.utime(r, (now - 1000 + i, now - 1000 + i))
            old = keep / "run_old"
            old.mkdir()
            os.utime(old, (now - 25 * 3600, now - 25 * 3600))
            cur = keep / "run_cur"
            cur.mkdir()
            os.utime(cur, (now - 30 * 3600, now - 30 * 3600))   # even an old current run stays
            (keep / "other").mkdir()                 # not a run_* folder: untouched
            cg._prune_traces(keep, cur)
            left = sorted(p.name for p in keep.iterdir())
            self.assertIn("run_cur", left)
            self.assertIn("other", left)
            self.assertNotIn("run_old", left)
            runs = [n for n in left if n.startswith("run_") and n != "run_cur"]
            self.assertEqual(len(runs) + 1, 20)      # 19 kept + the current one
            self.assertEqual(runs[0], "run_06")      # the 6 oldest fresh ones went

    def test_keep_vcd_prunes(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tempfile, "gettempdir", return_value=d):
            keep = pathlib.Path(d) / "cg_mcp_traces"
            keep.mkdir()
            for i in range(30):
                (keep / f"run_old{i:02d}").mkdir()
            vcd = pathlib.Path(d) / "x.vcd"
            vcd.write_text("$end\n")
            sink = {}
            cg._keep_vcd(f"Waveform: {vcd}\n", sink)
            self.assertTrue(pathlib.Path(sink["vcd"]).is_file())
            self.assertLessEqual(len(list(keep.glob("run_*"))), 20)


class TestGenerateTopRefusals(unittest.TestCase):
    """`top` must never degrade silently: an old jar SKIPS an option it does not know and would
    emit every entity. No jar needed -- the probe is mocked."""

    def test_old_jar_refused_before_running(self):
        with mock.patch.object(cg, "_jar_knows_top", return_value=False), \
                mock.patch.object(cg, "_run", side_effect=AssertionError("must not run")):
            r = cg.generate(_TWO_TASKS, top="Inc")
        self.assertFalse(r["ok"], r)
        self.assertIn("does not support `top`", r["error"])

    def test_bad_name_refused(self):
        with mock.patch.object(cg, "_run", side_effect=AssertionError("must not run")):
            r = cg.generate(_TWO_TASKS, top="Inc; rm -rf")
        self.assertFalse(r["ok"], r)
        self.assertIn("entity name", r["error"])

    def test_probe_reads_help_once_per_jar(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="  --top <entity>      Emit only", stderr="")
        with mock.patch.object(cg, "_jar_now", return_value={"sha256": "aa"}), \
                mock.patch.object(cg, "_JAR_TOP", {}), \
                mock.patch.object(cg, "_run_cmd", side_effect=fake_run):
            self.assertTrue(cg._jar_knows_top())
            self.assertTrue(cg._jar_knows_top())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "help")

    def test_probe_false_without_the_option(self):
        done = subprocess.CompletedProcess([], 0, stdout="  --output <dir>   Output directory", stderr="")
        with mock.patch.object(cg, "_jar_now", return_value={"sha256": "bb"}), \
                mock.patch.object(cg, "_JAR_TOP", {}), \
                mock.patch.object(cg, "_run_cmd", return_value=done):
            self.assertFalse(cg._jar_knows_top())


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestGenerateTop(unittest.TestCase):
    def setUp(self):
        if not cg._jar_knows_top():
            self.skipTest("this jar predates generate --top")

    def test_top_keeps_only_that_entity(self):
        r = cg.generate(_TWO_TASKS, top="Inc")
        self.assertTrue(r["ok"], r)
        names = sorted(pathlib.Path(p).name for p in r["files"])
        self.assertEqual(names, ["Inc.v"])

    def test_without_top_every_entity(self):
        names = sorted(pathlib.Path(p).name for p in cg.generate(_TWO_TASKS)["files"])
        self.assertEqual(names, ["Dec.v", "Inc.v"])

    def test_unknown_top_names_the_entities(self):
        r = cg.generate(_TWO_TASKS, top="Nope")
        self.assertFalse(r["ok"], r)
        self.assertIn("Nope", r["error"])
        self.assertIn("Dec, Inc", r["error"])

    def test_top_module_in_persisted_result(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PROJECT_ROOT": d}):
            r = cg.generate(_TWO_TASKS, top="tp.Dec", output_dir="out")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["top_module"], "Dec")
        self.assertEqual([pathlib.Path(p).name for p in r["written"]], ["Dec.v"])


@unittest.skipUnless(JAR_OK and IVERILOG_OK, "jar or iverilog/vvp missing")
class TestSimulateIverilog(unittest.TestCase):
    def test_capital_test_network_runs(self):
        # The HDL backend emits a .tb.v only for a network whose name contains
        # "Test"; the generated clock-driven TB runs under vvp. We don't assume a
        # fixed verdict — read the actual result and assert it's a coherent
        # iverilog outcome (ran/passed, or a clear compile/generate stage error).
        r = cg.simulate(TEST_NETWORK_SRC, simulator="iverilog", timeout=15)
        self.assertEqual(r["simulator"], "iverilog")
        if r["ok"]:
            # A clean run carries a top + verdict.
            self.assertIn("verdict", r)
            self.assertEqual(r.get("top"), "TestDut")
        else:
            # A non-ok result must still be a coherent shape: it either reached a
            # verdict (e.g. ran without explicit markers / timed out), or stopped
            # at a named stage, or returned a clear error. Never a blank result.
            self.assertTrue(
                ("verdict" in r) or ("stage" in r) or ("error" in r),
                f"iverilog result is incoherent: {r}")
            if "verdict" in r:
                # When it got far enough to simulate, it identified the top TB.
                self.assertEqual(r.get("top"), "TestDut")

    def test_lowercase_test_network_testbench_depends_on_the_compiler(self):
        # A lowercase `_test` network (Counter_test). Compilers up to 3.2.0 and
        # the open-source build emit NO .tb.v for it -- the capital-"Test" naming
        # requirement. That was fixed in neosyn-studio 58d847e, after which the
        # same design DOES get a testbench and simulates.
        #
        # So this asserts the fork rather than one side of it: pinning either
        # alone makes the suite fail on half the compilers the kit supports, and
        # this test previously encoded the pre-fix side as if it were permanent.
        r = cg.simulate(_counter_src(), simulator="iverilog", timeout=15)
        self.assertEqual(r["simulator"], "iverilog")
        if r["ok"]:
            return  # post-fix compiler: the documented `_test` convention works
        self.assertIn("no generated testbench", r["error"],
                      "pre-fix compilers must fail for the NAMING reason, not another")


class TestDocs(unittest.TestCase):
    def test_index_lists_topics(self):
        r = cg.docs()
        self.assertTrue(r["ok"])
        topics = {t["topic"] for t in r["topics"]}
        self.assertIn("context", topics)
        self.assertIn("riscv", topics)
        for t in r["topics"]:
            self.assertTrue(t["description"])

    def test_riscv_doc_has_content(self):
        r = cg.docs("riscv")
        self.assertTrue(r["ok"])
        self.assertIn("RV32I", r["content"])
        self.assertIn("barrel", r["content"].lower())

    def test_context_doc_loads(self):
        self.assertTrue(cg.docs("context")["ok"])

    def test_unknown_topic(self):
        r = cg.docs("nope")
        self.assertFalse(r["ok"])
        self.assertIn("error", r)
        self.assertIn("riscv", r["topics"])



class TestLint(unittest.TestCase):
    """cg_lint: every rule needs BOTH halves -- it fires on the bad program, and
    it stays silent on the good one. A rule with only the first half is a rule
    that will one day fire on everything."""

    def _rules(self, src):
        return {f["rule"] for f in cg.lint(src)["findings"]}

    GOOD = ("package t;\n"
            "task T {\n"
            "    properties { test: { a: [1,2], y: [1,2] } }\n"
            "    push { in u8 a; out u8 y; }\n"
            "    void loop() { y.write(a.read()); }\n"
            "}\n")

    def test_good_program_is_silent(self):
        self.assertEqual(self._rules(self.GOOD), set())
        self.assertTrue(cg.lint(self.GOOD)["ok"])

    def test_fixture_checking_no_output(self):
        # Drives the input, compares nothing: passes with a DEAD dut.
        src = self.GOOD.replace("a: [1,2], y: [1,2]", "a: [1,2]")
        self.assertIn("test-checks-no-output", self._rules(src))
        self.assertFalse(cg.lint(src)["ok"])

    def test_ragged_vectors(self):
        src = self.GOOD.replace("y: [1,2]", "y: [1]")
        self.assertIn("test-vectors-ragged", self._rules(src))

    def test_ragged_is_not_flagged_for_push(self):
        # THE control for the rule above: a 4:1 reduction legitimately emits
        # fewer results than it consumes. Flagging this would be wrong.
        src = ("package t;\n"
               "network N {\n"
               "    properties { test: { a: [1,2,3,4], y: [10] } }\n"
               "    in push uint<32> a;\n"
               "    out push uint<64> y;\n"
               "}\n")
        self.assertNotIn("test-vectors-ragged", self._rules(src))

    def test_unknown_port_in_fixture(self):
        src = self.GOOD.replace("y: [1,2]", "yy: [1,2]")
        self.assertIn("test-unknown-port", self._rules(src))

    def test_multi_name_port_declaration(self):
        # `in u32 val, amt;` declares TWO ports -- the corpus caught this.
        src = ("package t;\n"
               "task T {\n"
               "    properties { test: { val: [1], amt: [1], r1: [1], r2: [1] } }\n"
               "    in u32 val, amt;\n"
               "    out u32 r1, r2;\n"
               "}\n")
        self.assertEqual(self._rules(src), set())

    def test_bool_compared_to_int(self):
        src = ("package t;\n"
               "task T {\n"
               "    properties { test: { e: [1], y: [1] } }\n"
               "    push { in bool e; out u8 y; }\n"
               "    void loop() { bool v = e.read(); if (v == 1) { y.write(1); } }\n"
               "}\n")
        self.assertIn("bool-compared-to-int", self._rules(src))

    def test_int_compared_to_int_is_fine(self):
        # Control for the rule above: only BOOLs are flagged.
        src = ("package t;\n"
               "task T {\n"
               "    properties { test: { e: [1], y: [1] } }\n"
               "    push { in u8 e; out u8 y; }\n"
               "    void loop() { u8 v = e.read(); if (v == 1) { y.write(1); } }\n"
               "}\n")
        self.assertNotIn("bool-compared-to-int", self._rules(src))

    def test_comments_do_not_trigger_rules(self):
        # Every rule runs on DECOMMENTED source; prose must never fire one.
        src = self.GOOD.replace("void loop()",
                                "// if (flag == 1) and a: [1,2,3] ragged\n    void loop()")
        self.assertEqual(self._rules(src), set())

    def test_corpus_is_clean(self):
        """The false-positive control: 38 validated, simulated examples. Any
        finding here is a lint bug until proven otherwise."""
        # The examples ship INSIDE the package, so locate them through the
        # module rather than relative to this file -- the flat-module layout this
        # test was written against put them beside it.
        files = sorted(cg._EXAMPLES_DIR.glob("*.cg"))
        self.assertGreater(len(files), 20, "corpus missing")
        dirty = {}
        for f in files:
            with open(f, encoding="utf-8") as fh:
                found = cg.lint(fh.read())["findings"]
            if found:
                dirty[os.path.basename(f)] = [x["rule"] for x in found]
        self.assertEqual(dirty, {}, f"lint fired on validated examples: {dirty}")



class TestSimFindings(unittest.TestCase):
    """`_sim_findings` reverse-engineers a verdict out of simulator PROSE, and the
    prose is hostile to that: the trace line has the SAME shape whether the vector
    passed or failed, and each type prints its value differently. Every case below
    was a real false positive in the first version of this code, and every one was
    caught by a control rather than by reading it. Pin them."""

    def test_passing_trace_is_not_a_failure(self):
        # THE trap: `expected 1 -> 0x1` is a MATCH. Same format as a failure;
        # only the values differ. A bare regex match calls every passing vector
        # a failure -- which is what the first version did.
        out = ("Simulation started\n"
               "port y [vector 0] expected 1 -> 0x1\n"
               "port y [vector 1] expected 2 -> 0x2\n"
               "End of simulation")
        diags, unchecked = cg._sim_findings(out)
        self.assertEqual(diags, [], "passing trace lines reported as failures")
        self.assertEqual(unchecked, [])

    def test_real_mismatch_is_reported(self):
        out = "port y [vector 0] expected 9 -> 0x1\n"
        diags, _ = cg._sim_findings(out)
        self.assertEqual(len(diags), 1)
        self.assertIn("expected 9", diags[0]["message"])

    def test_bool_notation(self):
        # bool ports print `expected 0 -> false` / `expected 1 -> true`: the two
        # sides use DIFFERENT notations for the same value.
        out = ("port found [vector 0] expected 0 -> false\n"
               "port found [vector 3] expected 1 -> true\n")
        diags, _ = cg._sim_findings(out)
        self.assertEqual(diags, [], "bool notation reported as a mismatch")

    def test_bool_mismatch_still_caught(self):
        out = "port found [vector 3] expected 1 -> false\n"
        diags, _ = cg._sim_findings(out)
        self.assertEqual(len(diags), 1)

    def test_twos_complement(self):
        # Negative expectations print as raw two's complement, so they never
        # equal their own encoding numerically. Width comes from the literal.
        out = ("port p [vector 1] expected -20 -> 0xffffffffffffffec\n"
               "port p [vector 2] expected -7 -> 0xfffffffffffffff9\n"
               "port q [vector 0] expected -1 -> 0xff\n")
        diags, _ = cg._sim_findings(out)
        self.assertEqual(diags, [], "two's complement reported as a mismatch")

    def test_signed_mismatch_still_caught(self):
        # The control for the rule above: an off-by-one negative must NOT be
        # swallowed by the sign handling.
        out = "port p [vector 1] expected -21 -> 0xffffffffffffffec\n"
        diags, _ = cg._sim_findings(out)
        self.assertEqual(len(diags), 1)
        self.assertIn("expected -21", diags[0]["message"])

    # Real compiler output (2026-09-24), not hand-written: a monitor's failed
    # assert used to reach the model as a Java stack trace with diagnostics: [].
    MONITOR_FAIL = (
        "Simulation started\n"
        "intake_sum(frame 640x512 @ 65535) = 0x4fffb0000\n"
        "Assertion failed: monitor_assert_no_diagnostic.cg:42 in TestIntakeSumFull_monitor: "
        "v == signed(resize(0x3fffb0000, 64)) -- v = 21474508800 (0x4fffb0000), "
        "signed(resize(0x3fffb0000, 64)) = 17179541504 (0x3fffb0000) [cycle 327679]\n")
    VECTOR_FAIL = (
        "Simulation started\n"
        "port sum [vector 0] expected 204880 -> 0x32140\n"
        "Assertion failed: vector_test_good_diagnostic.cg in TestIntakeSum_expected: "
        "sum == signed(resize(204880, 64)) -- sum = 205120 (0x32140), "
        "signed(resize(204880, 64)) = 204880 (0x32050) [cycle 640]\n")

    def test_monitor_assert_is_a_diagnostic(self):
        diags, _ = cg._sim_findings(self.MONITOR_FAIL)
        self.assertEqual(len(diags), 1, diags)
        d = diags[0]
        self.assertEqual((d["file"], d["line"]), ("monitor_assert_no_diagnostic.cg", 42))
        self.assertIn("TestIntakeSumFull_monitor", d["message"])
        self.assertIn("v = 21474508800 (0x4fffb0000)", d["message"])
        self.assertIn("17179541504 (0x3fffb0000)", d["message"])

    def test_vector_failure_is_reported_once_in_both_radixes(self):
        # The vector checker's own assert fires too; the `port ... [vector i]` line
        # says more, so exactly ONE diagnostic, and it names both values in both
        # radixes rather than decimal against hex.
        diags, _ = cg._sim_findings(self.VECTOR_FAIL)
        self.assertEqual(len(diags), 1, diags)
        self.assertEqual(diags[0]["message"], "test failure: port sum vector 0 "
                         "expected 204880 (0x32050) but got 205120 (0x32140)")

    def test_older_compiler_assert_is_still_a_diagnostic(self):
        out = ("Simulation started\n"
               "Exception in thread \"main\" java.lang.AssertionError: v == resize(5, 8)\n"
               "\tat t.P_test_m.FSM_P_test_m_a(Unknown Source)\n")
        diags, _ = cg._sim_findings(out)
        self.assertEqual(len(diags), 1, diags)
        self.assertIn("v == resize(5, 8)", diags[0]["message"])

    def test_a_too_long_vector_is_a_diagnostic(self):
        # Real compiler output (neosyn-studio, AccelOne F89): a long literal `test:` vector used
        # to be a raw MethodTooLargeException stack trace with no diagnostic at all.
        out = ("[neosyn] Cannot simulate: a `test:` vector is too long to compile (the generated "
               "t.Pass_expected.execute exceeds the JVM's 64 KB method limit). A literal vector is "
               "for short tests: ... For a long stream, drive the design from a stimulus TASK ...\n"
               "Simulation failed: Cannot simulate: a `test:` vector is too long to compile ...\n")
        diags, _ = cg._sim_findings(out)
        self.assertEqual(len(diags), 1, diags)
        self.assertIn("vector is too long", diags[0]["message"])
        self.assertIn("stimulus TASK", diags[0]["message"])

    def test_a_passing_run_has_no_assert_diagnostic(self):
        # The control: nothing in a clean run looks like a failure.
        out = ("Simulation started\nport y [vector 0] expected 1 -> 0x1\n"
               "End of simulation\nChecks executed: 1\n")
        self.assertEqual(cg._sim_findings(out)[0], [])

    def test_unchecked_ports_are_extracted(self):
        out = 'Simulation completed successfully.\n[neosyn] warning: missing test values for port "y"'
        diags, unchecked = cg._sim_findings(out)
        self.assertEqual(unchecked, ["y"])

    def test_empty_output_is_safe(self):
        self.assertEqual(cg._sim_findings(""), ([], []))
        self.assertEqual(cg._sim_findings(None), ([], []))


@unittest.skipUnless(BYTECODE_OK, "`verified`/`ran` come from a bytecode run")
class TestVerifiedSemantics(unittest.TestCase):
    """`ok` must mean VERIFIED, not merely ran. The simulator reports
    "completed successfully" for a design that checks nothing, and the kit used
    to pass that straight through as ok:True."""

    BASE = ("package t;\ntask T {\n"
            "    properties { test: { a: [1,2], y: [1,2] } }\n"
            "    push { in u8 a; out u8 y; }\n"
            "    void loop() { y.write(a.read()); }\n}\n")

    def test_correct_design_is_verified(self):
        r = cg.simulate(self.BASE)
        self.assertTrue(r["ok"]); self.assertTrue(r["verified"])
        self.assertEqual(r.get("diagnostics") or [], [])

    def test_a_failed_check_ran(self):
        # TRAPS T187: a wrong expected value is a design finding: the simulation RAN.
        # It came back ran:false, which a model read as a tool/setup problem.
        r = cg.simulate(self.BASE.replace("y: [1,2]", "y: [1,3]"))
        self.assertTrue(r["ran"], r)
        self.assertFalse(r["ok"], r)
        self.assertTrue(any("expected" in d["message"] for d in r["diagnostics"]), r)

    def test_a_failed_assert_ran(self):
        src = ("package t;\nnetwork TestT {\n"
               "    properties { test: { terminate: \"c.finished\" } }\n"
               "    c = new task { u8 n; bool finished;\n"
               "        void loop() { n++; if (n == 3) { assert(n == 4); finished = true; } } };\n}\n")
        r = cg.simulate(src)
        self.assertTrue(r["ran"], r)
        self.assertFalse(r["ok"], r)
        self.assertTrue(any("assertion failed" in d["message"] for d in r["diagnostics"]), r)

    def test_a_compile_error_did_not_run(self):
        r = cg.simulate(self.BASE.replace("y.write(a.read());", "y.write(nope);"))
        self.assertFalse(r["ran"], r)
        self.assertFalse(r["ok"], r)

    def test_no_test_block_is_not_a_pass(self):
        src = self.BASE.replace("    properties { test: { a: [1,2], y: [1,2] } }\n", "")
        r = cg.simulate(src)
        self.assertTrue(r["ran"], "it does still run")
        self.assertFalse(r["verified"]); self.assertFalse(r["ok"])
        self.assertIn("NOT VERIFIED", r["warning"])

    def test_hollow_fixture_is_not_a_pass(self):
        r = cg.simulate(self.BASE.replace(", y: [1,2]", ""))
        self.assertFalse(r["ok"])
        self.assertIn("y", r["warning"])
        self.assertIn("test-checks-no-output", [f["rule"] for f in r.get("lint", [])])

    def test_lint_is_pushed_not_offered(self):
        # The probe (2026-08-20) found cg_lint called ZERO times across four
        # model families. Findings must arrive attached to a result the model
        # already reads.
        bad = self.BASE.replace("void loop() { y.write(a.read()); }",
                                "void loop() { bool v = a.read(); if (v == 1) { y.write(1); } }")
        self.assertIn("bool-compared-to-int", [f["rule"] for f in cg.check(bad).get("lint", [])])

    def test_nothing_attached_when_clean(self):
        # Deliberate: an advisory that appears at random teaches the reader to
        # ignore it. No findings -> no key.
        self.assertNotIn("lint", cg.check(self.BASE))

    def test_one_warning_channel(self):
        # T359: lint findings and compiler warnings share the `warnings` key; `lint` is a deprecated alias.
        bad = self.BASE.replace("void loop() { y.write(a.read()); }",
                                "void loop() { bool v = a.read(); if (v == 1) { y.write(1); } }")
        r = cg.check(bad)
        self.assertIn("bool-compared-to-int", [w.get("rule") for w in r["warnings"]])
        self.assertEqual([f["rule"] for f in r["lint"]],
                         [w["rule"] for w in r["warnings"] if w.get("source") == "lint"])
        self.assertIn("coverage", r)



class TestProbeDerivedHints(unittest.TestCase):
    """Hints added from the 2026-08-20 model probe. Each pins the compiler's
    ACTUAL message to the hint, so a reworded diagnostic fails loudly instead of
    quietly ceasing to match and leaving the model with nothing."""

    PROPS_AFTER_PORTS = ("package t;\ntask T {\n"
                         "    push { in u8 a; out u8 y; }\n"
                         "    properties { test: { a: [1], y: [1] } }\n"
                         "    void loop() { y.write(a.read()); } }\n")

    def test_properties_position_hint_exists(self):
        """The MAPPING, independent of which compiler is installed.

        This was the probe's #1 signature (6 occurrences, never recovered from) on
        releases up to 2.9.7, where `properties` had to come first. The grammar has
        since been fixed, so the error cannot be produced on a newer compiler — but
        the kit still runs against shipped ones, so the rule stays and must say
        WHICH releases it applies to rather than asserting a rule that was removed."""
        sg = cg.suggest_for_error("mismatched input 'properties' expecting '}'")
        self.assertTrue(sg["ok"])
        self.assertIn("POSITION", sg["hint"])
        self.assertIn("2.9.7", sg["hint"], "must scope the rule to the releases it holds for")
        self.assertIn("properties", sg["source"], "a shape example should be pushed")

    def test_properties_position_against_this_compiler(self):
        """Whichever way THIS compiler behaves, it must be coherent: either it
        rejects the late block and a hint is attached, or it accepts it (grammar
        fixed) and there is nothing to hint about."""
        r = cg.check(self.PROPS_AFTER_PORTS)
        if r["ok"]:
            self.skipTest("this compiler accepts `properties` anywhere (grammar fixed)")
        self.assertIn("mismatched input 'properties'", r["diagnostics"][0]["message"])
        self.assertIn("POSITION", r["suggestion"]["hint"])

    def test_properties_first_compiles(self):
        # The control: same file, block moved up, must compile.
        src = ("package t;\ntask T {\n"
               "    properties { test: { a: [1], y: [1] } }\n"
               "    push { in u8 a; out u8 y; }\n"
               "    void loop() { y.write(a.read()); } }\n")
        self.assertTrue(cg.check(src)["ok"])

    def test_assignment_at_entity_scope(self):
        src = ("package t;\ntask T {\n    push { in u8 a; out u8 y; }\n"
               "    u8 s;\n    s = 5;\n"
               "    void loop() { y.write(a.read()); } }\n")
        r = cg.check(src)
        self.assertFalse(r["ok"])
        self.assertIn("setup()", r["suggestion"]["hint"])

    def test_inline_initialiser_compiles(self):
        # The control: the fix the hint recommends must actually work.
        src = ("package t;\ntask T {\n    push { in u8 a; out u8 y; }\n"
               "    u8 s = 5;\n"
               "    void loop() { y.write(a.read() + s); } }\n")
        self.assertTrue(cg.check(src)["ok"])

    def test_u9_is_legal(self):
        """The probe listed `no viable alternative at input 'u9'` as an INVENTED
        width. It is not -- u9 and uint<9> both compile. Pinned so nobody writes
        a hint teaching a non-problem."""
        for t in ("u9", "uint<9>"):
            src = (f"package t;\ntask T {{ push {{ in {t} a; out {t} y; }}\n"
                   f"  void loop(){{ y.write(a.read()); }} }}\n")
            self.assertTrue(cg.check(src)["ok"], f"{t} should compile")



@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestEveryShippedExampleCompiles(unittest.TestCase):
    """`cg_example`'s whole claim is that the shipped entries compile, and the
    website states the count in its own words. So compile ALL of them, on
    whatever jar is present -- COMPILING needs no simulator, so this must never
    be skipped for want of one.

    It exists because it was not there: `Lfsr.cg` used two file-scope `const`s,
    which compile only on the commercial build. The open-source compiler -- the
    one our docs say needs no licence, and the one CI runs -- answered
    `missing EOF at 'const'`. 37 of 38, while we claimed 38, on the free path a
    model is most likely to take. Fixed by moving them into a `bundle`, which
    both compilers accept."""

    def test_all_of_them(self):
        files = sorted(cg._EXAMPLES_DIR.glob("*.cg"))
        self.assertGreater(len(files), 20, "example corpus missing")
        broken = []
        for f in files:
            r = cg.check(f.read_text())
            if not r["ok"]:
                broken.append((f.name, r["diagnostics"][:1]))
        self.assertEqual(broken, [], f"{len(broken)} of {len(files)} shipped "
                                     f"examples do not compile on this jar")


class TestPushedExamplesAreValid(unittest.TestCase):
    """Anything we PUSH at a failing model is code it will copy. If a shape
    example does not compile, we are teaching the exact error we are trying to
    correct -- so every one is compiled and simulated here."""

    def _shape_examples(self):
        out = []
        for entry in cg._FAIL_HINTS:
            if len(entry) > 4 and entry[4]:
                out.append((entry[0].pattern, entry[4]))
        return out

    def test_there_is_at_least_one(self):
        self.assertTrue(self._shape_examples(), "no shape examples wired")

    def test_every_shape_example_compiles(self):
        """COMPILING needs no simulator, so this runs on every jar. Split out of
        the verify test below: skipping that one for want of the bytecode
        simulator was also skipping this, and a pushed example that does not
        PARSE is the worst case -- we would be teaching the error we are
        correcting."""
        for pattern, src in self._shape_examples():
            with self.subTest(rule=pattern[:40]):
                r = cg.check(src)
                self.assertTrue(r["ok"], f"pushed example does not compile: {r}")

    @unittest.skipUnless(BYTECODE_OK, "VERIFIES by simulating; needs the bytecode simulator")
    def test_every_shape_example_verifies(self):
        for pattern, src in self._shape_examples():
            with self.subTest(rule=pattern[:40]):
                sim = cg.simulate(src)
                self.assertTrue(sim["verified"],
                                f"pushed example verifies nothing: {sim.get('warning')}")

    def test_seed_is_pushed_on_a_matched_error(self):
        # Straight through suggest_for_error, so this does not depend on whether
        # the installed compiler still rejects a late `properties` block.
        sg = cg.suggest_for_error("mismatched input 'properties' expecting '}'")
        self.assertTrue(sg["ok"])
        self.assertTrue(sg.get("source"), "the seed was resolved and then dropped")
        self.assertIn("properties", sg["source"])



@unittest.skipUnless(BYTECODE_OK, "these validator warnings are emitted by the commercial compiler")
class TestUnsignedSubtractionWarningReachesTheModel(unittest.TestCase):
    """TRAPS T218 (founder 2026-11-06): `(int<9>) (10 * r - 20)` with `u3 r` is 236, not -20, in
    every back end, and the compiler now WARNS. The founder's condition: "both human and models"
    see it -- so cg_check AND a passing cg_simulate must hand the warning to the model, with its
    location. A jar older than the warning skips (the warning is not there to surface)."""

    SRC = ("package t;\nnetwork W {\n"
           "  properties { test: { terminate: \"mon.finished\" } }\n"
           "  mon = new task {\n    u3 r = 0;\n    bool finished = false;\n"
           "    void loop() {\n      if (!finished) {\n"
           "        int<9> late = (int<9>) (10 * r - 20);\n"
           "        assert(late >= -20);\n"
           "        if (r == 7) { finished = true; } else { r++; }\n      }\n    }\n  };\n}\n")

    def setUp(self):
        self.r = cg.check(self.SRC)
        if not any("subtraction is unsigned" in w["message"] for w in self.r.get("warnings", [])):
            self.skipTest("this jar predates the T218 warning")

    def test_check_returns_it_with_a_location(self):
        w = [w for w in self.r["warnings"] if "subtraction is unsigned" in w["message"]][0]
        self.assertTrue(self.r["ok"], "a warning, not an error: the design still compiles")
        self.assertEqual(w["line"], 9)
        self.assertIn("Make an operand signed first", w["message"], "the model needs the fix, not only the fault")
        self.assertIn("warning", self.r["summary"].lower())

    def test_a_passing_simulation_returns_it_too(self):
        # 236 >= -20 holds, so the run passes: the warning is the ONLY sign of the wrap a model gets
        s = cg.simulate(self.SRC)
        self.assertTrue(s["ran"], s)
        self.assertTrue(any("subtraction is unsigned" in w["message"] for w in s.get("warnings", [])), s)


@unittest.skipUnless(BYTECODE_OK, "these validator warnings are emitted by the commercial compiler")
@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestStreamReadyLoopReachesTheModel(unittest.TestCase):
    """TRAPS T224 (founder 2026-11-07): two tasks that ask and answer over `stream` ports in both
    directions make the generated `ready` signals a combinational loop -- the simulator passes,
    an HDL simulator never advances time. The compiler refuses the ring at generate; the model must
    get the links AND the fix in the error, not a bare count. A jar older than the check generates
    the ring, so the test skips."""

    CORE = ("package t;\ntask Core {\n  out stream u4 addr;\n  in stream u8 data;\n  out push u8 sum;\n"
            "  u4 pc = 0;\n  u8 acc = 0;\n  void loop() {\n    addr.write(pc);\n    fence;\n"
            "    u8 d = data.read();\n    acc = (u8) (acc + d);\n    sum.write(acc);\n    pc++;\n  }\n}\n")
    ROM = ("package t;\ntask Rom {\n  in stream u4 addr;\n  out stream u8 data;\n"
           "  u8 mem[16] = {3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 8, 9, 7, 9, 3};\n"
           "  void loop() {\n    u4 a = addr.read();\n    data.write(mem[a]);\n  }\n}\n")
    NET = ("package t;\nnetwork Sys {\n  import t.Rom;\n  import t.Core;\n"
           "  rom = new Rom();\n  core = new Core();\n  rom.reads(core.addr);\n  core.reads(rom.data);\n}\n")

    def test_generate_refuses_it_with_the_links_and_the_fix(self):
        r = cg.generate(self.NET, extra_files={"Core.cg": self.CORE, "Rom.cg": self.ROM})
        if r.get("ok"):
            self.skipTest("this jar predates the T224 check")
        err = r.get("error") or ""
        self.assertIn("Combinational loop between stream links", err, r)
        self.assertIn("core.addr -> rom.addr", err, "the model needs to know WHICH links")
        self.assertIn("std.fifo.SynchronousFIFO", err, "the model needs the fix, not only the fault")
        self.assertEqual(r.get("file_count"), 0, "nothing may be generated for a refused design")


class TestValidatorWarningsReachTheModel(unittest.TestCase):
    """A program the IDE flags used to come back from cg_check as flatly "ok".

    Two separate holes caused that and both are closed: generate-ir ran only
    syntax/link checks (so the declarative @Check pass never happened on the CLI),
    and validator findings were emitted without a `file:line` prefix (so the kit
    could not turn them into anything structured). Between them, the call meant to
    tell a model its code is wrong was the one telling it the code was fine."""

    # A finding that is a WARNING on every jar the kit supports. It was `bool == 1` until compiler
    # 3.5.3 made that an error (T197); the deprecated `sync { }` spelling warns on 3.5.2 and 3.5.3.
    WARNS = ("package t;\ntask T {\n"
             "  properties { test: { a: [1], y: [1] } }\n"
             "  sync { in u8 a; out u8 y; }\n"
             "  void loop() { y.write(a.read()); } }\n")
    CLEAN = ("package t;\ntask T {\n"
             "  properties { test: { a: [1,2], y: [1,2] } }\n"
             "  push { in u8 a; out u8 y; }\n  void loop() { y.write(a.read()); } }\n")

    def test_validator_warning_is_surfaced(self):
        r = cg.check(self.WARNS)
        self.assertTrue(r["ok"], "it does still compile -- this is a warning, not an error")
        self.assertTrue(r.get("warnings"), "the validator finding must reach the caller")
        self.assertIn("deprecated", r["warnings"][0]["message"])

    def test_warning_carries_a_location(self):
        w = cg.check(self.WARNS)["warnings"][0]
        self.assertTrue(w["file"], "a finding with no file is not actionable")
        self.assertIsInstance(w["line"], int)

    def test_summary_says_so(self):
        # `ok` is the field a model acts on, so a bare ok:True with the objection
        # hidden in a side field would keep the old behaviour in practice.
        self.assertIn("warning", cg.check(self.WARNS)["summary"].lower())

    def test_clean_design_has_no_warnings(self):
        r = cg.check(self.CLEAN)
        self.assertTrue(r["ok"])
        self.assertNotIn("warnings", r)
        self.assertIn("OK", r["summary"])

    def test_generate_surfaces_the_same_warning(self):
        # TRAPS T289: cg_generate_verilog dropped the compiler warnings, so a design
        # cg_check flagged came back from generate looking clean.
        r = cg.generate(self.WARNS)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r.get("warnings"), "generate must pass the warning on, as check does")
        self.assertIn("deprecated", r["warnings"][0]["message"])

    def test_generate_clean_design_has_no_warnings(self):
        r = cg.generate(self.CLEAN)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("warnings", r)

    def test_parser_handles_unlocated_and_malformed(self):
        self.assertEqual(cg._warnings(""), [])
        self.assertEqual(cg._warnings(None), [])
        one = cg._warnings("[neosyn] warning: something vague")
        self.assertEqual(len(one), 1)
        self.assertIsNone(one[0]["file"])
        self.assertIsNone(one[0]["line"])

    def test_duplicate_warnings_collapse(self):
        out = ("[neosyn] warning: A.cg:3: same thing\n"
               "[neosyn] warning: A.cg:3: same thing\n"
               "[neosyn] warning: A.cg:9: other thing\n")
        self.assertEqual(len(cg._warnings(out)), 2)


# ==================================================== PUSHED TOOL DISCOVERY
# A drifted model invents tool names (`cg_compile`, `cg_run`) and then loops on
# them. The real names are in the system prompt, which is exactly the thing a
# drifted model stops re-reading -- and the 2026-08-20 probe showed you cannot
# DEPEND on it calling a discovery tool either. So the roster is pushed. These
# tests pin both halves: it arrives where drift is visible, and it does NOT
# arrive on the calls that are going fine.
class TestToolRoster(unittest.TestCase):
    """The roster itself: generated from the registry, and matching on names a
    model actually invents."""

    def test_roster_is_generated_from_the_registry(self):
        names = [t["name"] for t in cg.tool_roster()]
        self.assertEqual(names, [f.__name__ for f in cg._MCP_TOOLS])
        for expected in ("cg_check", "cg_simulate", "cg_generate_verilog",
                         "cg_synth", "cg_scaffold", "cg_capabilities", "cg_example",
                         "cg_lint", "cg_report", "cg_suggest_for_error",
                         "cg_fsm", "cg_graph", "cg_docs"):
            self.assertIn(expected, names)

    def test_roster_follows_the_registry(self):
        """The anti-drift property, asserted instead of asserted-in-a-comment:
        registering a tool adds it to the roster, because there is no second
        list to forget. A hardcoded roster would pass every other test here and
        still go stale the first time a tool is renamed."""
        def cg_fake_tool():
            """Only exists inside this test."""
        registered = cg._tool("a tool that only exists inside this test")(cg_fake_tool)
        try:
            self.assertIn("cg_fake_tool — a tool that only exists inside this test",
                          cg._roster_lines())
            self.assertIn("cg_fake_tool",
                          " ".join(cg.unknown_tool("cg_nope")["available_tools"]))
        finally:
            cg._MCP_TOOLS.remove(registered)
        self.assertNotIn("cg_fake_tool", " ".join(cg._roster_lines()))

    def test_every_tool_has_a_roster_line(self):
        for t in cg.tool_roster():
            self.assertTrue(t["summary"], f"{t['name']} has no roster summary")
            self.assertLess(len(t["summary"]), 100, t["name"])

    def test_every_alias_points_at_a_real_tool(self):
        """The alias table is the one hand-written part, so it is the part that
        could name a tool that does not exist. It cannot: every VALUE is checked
        against the registry here."""
        names = {t["name"] for t in cg.tool_roster()}
        for wrong, real in cg._TOOL_ALIASES.items():
            self.assertIn(real, names, f"alias {wrong} -> {real} names no tool")
            self.assertNotIn(wrong, names, f"alias {wrong} IS a real tool")

    def test_did_you_mean_catches_the_other_toolchain_name(self):
        # The founder's own example, and the reason edit distance alone is not
        # enough: cg_compile -> cg_check is a 5-character edit on 10 characters.
        self.assertEqual(cg.did_you_mean("cg_compile"), "cg_check")
        self.assertEqual(cg.did_you_mean("cg_run"), "cg_simulate")
        self.assertEqual(cg.did_you_mean("cg_synthesize"), "cg_synth")
        self.assertEqual(cg.did_you_mean("diagnose_error"), "cg_suggest_for_error")
        self.assertEqual(cg.did_you_mean("cg_template"), "cg_scaffold")

    def test_did_you_mean_catches_a_typo(self):
        self.assertEqual(cg.did_you_mean("cg_smulate"), "cg_simulate")
        self.assertEqual(cg.did_you_mean("cg_chekc"), "cg_check")
        self.assertEqual(cg.did_you_mean("cg_scafold"), "cg_scaffold")

    def test_did_you_mean_ignores_case_separators_and_host_prefix(self):
        # A host namespaces the tools it exposes; a model echoing the namespaced
        # form back is not confused about WHICH tool it wants.
        for spelling in ("cg_check", "CG_Check", "check", "cg.check", "cgCheck",
                         "mcp__cg__cg_check", "cg-check", "cg_check_source"):
            self.assertEqual(cg.did_you_mean(spelling), "cg_check", spelling)

    def test_did_you_mean_gives_up_rather_than_guessing(self):
        # A wrong "did you mean" is worse than none: it sends the model at a
        # tool that cannot do the job.
        self.assertIsNone(cg.did_you_mean("write_me_a_haiku"))
        self.assertIsNone(cg.did_you_mean(""))
        self.assertIsNone(cg.did_you_mean("cg_check", known=[]))

    def test_unknown_tool_names_every_real_tool(self):
        r = cg.unknown_tool("cg_compile")
        self.assertFalse(r["ok"])
        self.assertEqual(r["did_you_mean"], "cg_check")
        self.assertIn("cg_compile", r["error"])
        listed = {line.split(" — ")[0] for line in r["available_tools"]}
        self.assertEqual(listed, {t["name"] for t in cg.tool_roster()})

    def test_unknown_tool_message_is_self_contained_text(self):
        # The MCP layer can only carry a STRING here (it returns str(exception)
        # as the tool result), so the text has to stand on its own.
        msg = cg.unknown_tool_message("cg_compile")
        self.assertIn("no `cg_compile` tool", msg)
        self.assertIn("Did you mean `cg_check`?", msg)
        for t in cg.tool_roster():
            self.assertIn(t["name"], msg)

    def test_unknown_tool_message_stays_cheap(self):
        # Cost discipline, pinned: the roster is names + one line each, never
        # the argument schemas the host already has.
        self.assertLess(len(cg.unknown_tool_message("cg_compile")), 2500)

    def test_a_discovery_call_is_answered_with_the_list(self):
        """`cg_list_tools` is not a tool -- and calling it works anyway. That is
        the pull affordance for free: no tool slot, no system-prompt tokens, and
        it answers whatever name the model guessed for it."""
        for guess in ("cg_list_tools", "list_tools", "cg_tools", "tools"):
            r = cg.unknown_tool(guess)
            self.assertIn("if you were asking what exists", r["error"], guess)
            self.assertTrue(r["available_tools"])

    def test_a_caller_with_its_own_tool_list_gets_that_list(self):
        """cg_local_client exposes a deliberate 4-tool subset; pushing the MCP
        server's 13 there would name tools its loop cannot dispatch."""
        subset = [{"name": "cg_check", "summary": "type-check"},
                  {"name": "cg_simulate", "summary": "run it"}]
        r = cg.unknown_tool("cg_synth", known=subset)
        self.assertEqual(r["available_tools"], ["cg_check — type-check", "cg_simulate — run it"])
        self.assertIsNone(r["did_you_mean"])
        self.assertEqual(cg.unknown_tool("cg_compile", known=subset)["did_you_mean"],
                         "cg_check")


class TestUnknownToolGuard(unittest.TestCase):
    """The guard that puts the roster in front of an unknown-tool call.

    The stub mirrors what both SDK versions expose on `_tool_manager` (an async
    `call_tool` + `get_tool`), so the wiring is testable with no mcp installed;
    TestRosterThroughTheRealServer runs the same path through the real one."""

    class _Manager:
        def __init__(self, tools=("cg_check",), raises=None):
            self.tools, self.raises, self.calls = set(tools), raises, []

        def get_tool(self, name):
            return object() if name in self.tools else None

        async def call_tool(self, name, arguments, *a, **kw):
            self.calls.append(name)
            if self.raises:
                raise self.raises
            return {"called": name, "arguments": arguments}

    def _guarded(self, **kw):
        mgr = self._Manager(**kw)
        srv = type("_Srv", (), {})()
        srv._tool_manager = mgr
        self.assertTrue(cg.install_unknown_tool_guard(srv))
        return mgr

    def test_unknown_tool_call_answers_with_the_roster(self):
        mgr = self._guarded()
        with self.assertRaises(cg.UnknownToolError) as cm:
            asyncio.run(mgr.call_tool("cg_compile", {}))
        msg = str(cm.exception)
        self.assertIn("Did you mean `cg_check`?", msg)
        for t in cg.tool_roster():
            self.assertIn(t["name"], msg)
        self.assertEqual(mgr.calls, [], "an unknown tool must not reach the SDK")

    def test_a_real_call_passes_straight_through(self):
        mgr = self._guarded()
        self.assertEqual(asyncio.run(mgr.call_tool("cg_check", {"source": "x"})),
                         {"called": "cg_check", "arguments": {"source": "x"}})

    def test_an_sdk_unknown_tool_error_is_upgraded(self):
        # Belt and braces: if a future SDK decides a tool is unknown after we
        # let the call through, the model still gets the roster.
        mgr = self._guarded(raises=ValueError("Unknown tool: cg_check"))
        with self.assertRaises(cg.UnknownToolError) as cm:
            asyncio.run(mgr.call_tool("cg_check", {}))
        self.assertIn("cg_check", str(cm.exception))

    def test_a_genuine_failure_is_not_swallowed(self):
        mgr = self._guarded(raises=ValueError("boom"))
        with self.assertRaisesRegex(ValueError, "boom"):
            asyncio.run(mgr.call_tool("cg_check", {}))

    def test_a_synchronous_tool_manager_is_also_guarded(self):
        # No shipping SDK has a sync call_tool; the branch exists so a future one
        # cannot silently drop the roster, and it is cheap to pin.
        class _Sync:
            def get_tool(self, name):
                return None

            def call_tool(self, name, arguments, *a, **kw):
                return {"called": name}

        srv = type("_Srv", (), {})()
        srv._tool_manager = _Sync()
        self.assertTrue(cg.install_unknown_tool_guard(srv))
        with self.assertRaises(cg.UnknownToolError):
            srv._tool_manager.call_tool("cg_compile", {})

    def test_guard_is_idempotent(self):
        mgr = self._Manager()
        srv = type("_Srv", (), {})()
        srv._tool_manager = mgr
        self.assertTrue(cg.install_unknown_tool_guard(srv))
        self.assertFalse(cg.install_unknown_tool_guard(srv))

    def test_a_server_without_a_tool_manager_still_starts(self):
        # Advice must never break the tool: an SDK that moves its internals
        # costs us the roster, not the server.
        self.assertFalse(cg.install_unknown_tool_guard(object()))


class TestOffTrackPushesTheRoster(unittest.TestCase):
    """Second push point: a real tool told to use a thing that does not exist.
    Same drift as an invented tool name, one level down."""

    def test_unknown_simulator(self):
        r = cg.simulate("task X {}\n", simulator="ghdl")
        self.assertIn("available_tools", r)
        self.assertIn("cg_capabilities", r["tools_note"])

    def test_unknown_scaffold_kind(self):
        self.assertIn("available_tools", cg.scaffold(kind="counter"))

    def test_unknown_generate_target(self):
        self.assertIn("available_tools", cg.generate("task X {}\n", target="systemverilog"))

    def test_unknown_docs_topic(self):
        r = cg.docs("verilog")
        self.assertIn("available_tools", r)
        self.assertIn("riscv", r["topics"], "the topic list must survive the push")

    @unittest.skipUnless(YOSYS_OK, "yosys not installed")
    def test_unknown_synth_flow(self):
        # The yosys-presence check runs first, so this needs yosys to reach the
        # flow guard at all (same gate as TestFlowAndSimulatorGuards).
        self.assertIn("available_tools",
                      cg.synth(_counter_src() if JAR_OK else "task X {}\n", flow="bogus"))


class TestTheCommonCaseIsNotTaxed(unittest.TestCase):
    """The negative half, and the one that keeps this honest: a call that is
    going fine gets NOTHING appended. Pushing the roster onto every result would
    tax the loop that already works, and an advisory that turns up everywhere is
    one the reader learns to skip."""

    GOOD = ("package t;\ntask T {\n"
            "  properties { test: { a: [1,2], y: [1,2] } }\n"
            "  push { in u8 a; out u8 y; }\n  void loop() { y.write(a.read()); } }\n")

    def setUp(self):
        # The session-start push fires once per PROCESS; consume it so these
        # assertions are about the ordinary path, not about call ordering.
        self._saved = cg._ROSTER_PUSHED
        cg._ROSTER_PUSHED = True

    def tearDown(self):
        cg._ROSTER_PUSHED = self._saved

    def test_a_successful_tool_call_has_no_roster(self):
        for result in (cg.cg_lint(self.GOOD), cg.cg_docs(), cg.cg_example("counter"),
                       cg.cg_suggest_for_error("mismatched input 'properties'")):
            self.assertNotIn("available_tools", result)
            self.assertNotIn("tools_note", result)

    def test_a_lint_finding_has_no_roster(self):
        # The model is holding the right tool and the finding is the answer.
        bad = self.GOOD.replace("y: [1,2] ", "")
        r = cg.cg_lint(bad)
        self.assertTrue(r["findings"], "expected the hollow-fixture finding")
        self.assertNotIn("available_tools", r)

    @unittest.skipUnless(JAR_OK, "compiler jar not built")
    def test_an_ordinary_compile_error_has_no_roster(self):
        r = cg.cg_check(self.GOOD.replace("void loop()", "void loop() @@@", 1))
        self.assertFalse(r["ok"])
        self.assertTrue(r["diagnostics"])
        self.assertNotIn("available_tools", r,
                         "a compile error is not drift -- the diagnostics are the answer")

    @unittest.skipUnless(JAR_OK, "compiler jar not built")
    def test_a_failing_simulation_has_no_roster(self):
        wrong = self.GOOD.replace("y: [1,2]", "y: [9,9]")
        r = cg.cg_simulate(wrong, report_dir="")
        self.assertFalse(r["ok"])
        self.assertNotIn("available_tools", r)


class TestSessionStartPush(unittest.TestCase):
    """Third push point: once, on the first tool call, so the exact names land
    before drift starts rather than after it."""

    def setUp(self):
        self._saved = (cg._ROSTER_PUSHED, cg._SERVING)
        cg._ROSTER_PUSHED, cg._SERVING = False, True     # as under build_server()

    def tearDown(self):
        cg._ROSTER_PUSHED, cg._SERVING = self._saved
        os.environ.pop("CG_TOOL_ROSTER", None)

    def test_a_library_caller_never_gets_the_roster(self):
        # devtoolkit-40 #6: a driver that imports the kit and runs one process per call got
        # the roster -- "it will not be repeated" -- on every call. Only a server pushes it.
        cg._SERVING = False
        self.assertNotIn("available_tools", cg.cg_lint("task X {}\n"))
        self.assertNotIn("tools_note", cg.cg_suggest_for_error("no such error"))

    def test_building_the_server_turns_the_push_on(self):
        if not MCP_OK:
            self.skipTest("mcp package not installed")
        cg._SERVING = False
        cg.build_server()
        self.assertTrue(cg._SERVING)

    def test_first_call_carries_the_roster_and_the_second_does_not(self):
        first = cg.cg_lint("task X {}\n")
        self.assertIn("available_tools", first)
        self.assertIn("once", first["tools_note"])
        self.assertNotIn("available_tools", cg.cg_lint("task X {}\n"))

    def test_it_rides_on_whatever_the_first_call_happens_to_be(self):
        self.assertIn("available_tools", cg.cg_suggest_for_error("no such error"))

    def test_the_push_can_be_switched_off(self):
        # A knob to price the push: it is the only roster push that is optional.
        os.environ["CG_TOOL_ROSTER"] = "off"
        self.assertNotIn("available_tools", cg.cg_lint("task X {}\n"))

    def test_capabilities_is_not_pushed_twice(self):
        # cg_capabilities carries the roster by construction, so the session
        # push must not stack a second copy (or a contradictory note) on it.
        r = cg.cg_capabilities()
        self.assertEqual(len([k for k in r if k == "available_tools"]), 1)
        self.assertNotIn("tools_note", r)

    def test_capabilities_separates_binaries_from_tools(self):
        r = cg.capabilities()
        self.assertIn("iverilog", r["tools"], "`tools` stays the BINARIES probed here")
        self.assertEqual({line.split(" — ")[0] for line in r["available_tools"]},
                         {t["name"] for t in cg.tool_roster()})


class TestNoStaleToolNames(unittest.TestCase):
    """A different root cause for the same symptom, closed off: text the kit
    PUSHES at a model naming a tool that does not exist. Nothing does today --
    this test is what keeps it that way through the next rename."""

    def test_model_facing_text_names_only_real_tools(self):
        real = {t["name"] for t in cg.tool_roster()}
        # Files in the kit share the `cg_` prefix (cg_context.md, cg_riscv.md,
        # cg_local_client.py); they are legitimate mentions, and reading them off
        # disk keeps this allowlist from becoming its own stale list.
        # `_TOOL_ALIASES` keys are the registry of names that are deliberately NOT
        # tools (test_every_alias_points_at_a_real_tool asserts exactly that), so
        # quoting one as a counter-example is fine.
        allowed = real | set(cg._TOOL_ALIASES) | {p.stem for p in cg._HERE.iterdir()}
        texts = [f.__doc__ or "" for f in cg._MCP_TOOLS]
        texts += [entry[2] for entry in cg._FAIL_HINTS]          # pushed on failure
        texts += [p.read_text(errors="replace") for p in sorted(cg._HERE.rglob("*.md"))]
        bad = {tok for t in texts for tok in re.findall(r"\bcg_[a-z_]+", t)
               if tok not in allowed and not tok.startswith("cg_mcp")}
        self.assertEqual(bad, set(),
                         f"model-facing text names tools that do not exist: {sorted(bad)}")


class TestLocalClientUnknownTool(unittest.TestCase):
    """The kit's OTHER model-facing surface. cg_local_client dispatches tool
    calls from a small local model and its unknown-tool branch used to answer
    `{"error": "unknown tool X"}` -- nothing to recover with. It now answers with
    ITS OWN roster: the 4-tool subset it can actually dispatch, read off the
    schemas it sends. Pushing the server's 13 there would name tools this loop
    cannot run, which is a worse failure than the one being fixed."""

    def test_unknown_tool_gets_this_clients_roster(self):
        import cg_local_client as client
        r = client.dispatch("cg_compile", {})
        self.assertFalse(r["ok"])
        self.assertEqual(r["did_you_mean"], "cg_check")
        listed = {line.split(" — ")[0] for line in r["available_tools"]}
        self.assertEqual(listed, set(client.DISPATCH))

    def test_it_never_names_a_tool_it_cannot_run(self):
        import cg_local_client as client
        r = client.dispatch("cg_synth", {})      # a real MCP tool, not wired here
        self.assertNotIn("cg_synth", " ".join(r["available_tools"]))

    def test_a_real_tool_still_dispatches(self):
        # What this proves is that DISPATCH works, so it needs input the tool will
        # accept. It used `task X {}` -- no `package` line, so not C\u23da, which
        # cg_check has always refused; lint certified it only because lint used to
        # certify anything (F102). Now it needs a real, if minimal, design.
        import cg_local_client as client
        src = "package t;\ntask X { out push u8 y; void loop() { y.write(1); } }\n"
        self.assertTrue(client.dispatch("cg_lint", {"source": src})["ok"])


class TestSystemPromptCoversEveryTool(unittest.TestCase):
    """cg_context.md is the SYSTEM PROMPT this kit ships, and it enumerates the
    tools in prose -- a hand-maintained roster in the one place a model reads
    first. It had drifted: it named 11 of 13, missing `cg_lint` (the tool S168
    shipped to be called FIRST) and `cg_report`. A model cannot call what its own
    system prompt never mentions, so this list is now checked against the
    registry like every other roster in the kit."""

    def test_the_prompt_enumerates_every_registered_tool(self):
        txt = (cg._HERE / "cg_context.md").read_text()
        m = re.search(r"You have compiler tools \(([^)]*)\)", txt, re.S)
        self.assertIsNotNone(m, "the tool enumeration must stay machine-checkable")
        listed = set(re.findall(r"`(cg_\w+)`", m.group(1)))
        self.assertEqual(listed, {t["name"] for t in cg.tool_roster()})


class TestStaticRostersMatchTheRegistry(unittest.TestCase):
    """Every roster written by hand rather than generated: the README table and
    the module docstring. Both HAD drifted -- the README said "Eight tools" for
    thirteen and omitted cg_report, the module docstring listed 11 of 13. That is
    the failure mode the pushed roster is built to be immune to, so the static
    copies are checked against the registry too."""

    def test_the_table_lists_every_registered_tool(self):
        # README.md lives at the REPO root, not inside the package -- they
        # coincided only in the flat-module layout this test came from.
        readme = (pathlib.Path(__file__).parent / "README.md").read_text()
        listed = set(re.findall(r"^\| `(cg_\w+)` \|", readme, re.M))
        self.assertEqual(listed, {t["name"] for t in cg.tool_roster()})

    def test_the_module_docstring_lists_every_tool(self):
        # The developer-facing roster at the top of cg_mcp_server.py. It had
        # drifted too (11 of 13: no cg_report, no cg_docs).
        block = re.search(r"Tools exposed:\n(.*?)\n\n", cg.__doc__, re.S)
        self.assertIsNotNone(block)
        listed = set(re.findall(r"^\s{2}(cg_\w+)", block.group(1), re.M))
        self.assertEqual(listed, {t["name"] for t in cg.tool_roster()})

    def test_the_stated_count_is_the_real_count(self):
        # README.md lives at the REPO root, not inside the package -- they
        # coincided only in the flat-module layout this test came from.
        readme = (pathlib.Path(__file__).parent / "README.md").read_text()
        m = re.search(r"^(\d+) tools\.", readme, re.M)
        self.assertIsNotNone(m, "the tool-count sentence must stay machine-checkable")
        self.assertEqual(int(m.group(1)), len(cg.tool_roster()))


@unittest.skipUnless(MCP_OK, "mcp package not installed")
class TestRosterThroughTheRealServer(unittest.TestCase):
    """The same paths through the actual SDK. Verified against mcp 2.0.0:
    `_tool_manager.call_tool` is where "Unknown tool" is decided, and
    `_handle_call_tool` returns any non-protocol exception to the model as an
    is_error tool result whose text is str(exception) -- so what is raised here
    is exactly what the model reads."""

    def test_registered_tools_are_exactly_the_roster(self):
        srv = cg.build_server()
        self.assertEqual(sorted(t.name for t in asyncio.run(srv.list_tools())),
                         sorted(t["name"] for t in cg.tool_roster()))

    def test_the_wrapper_does_not_disturb_the_tool_schema(self):
        # @_tool wraps every tool, and the MCP layer builds its schema from the
        # signature -- a wrapper that hid it behind (*args, **kwargs) would ship
        # 13 argument-less tools.
        srv = cg.build_server()
        tools = {t.name: t for t in asyncio.run(srv.list_tools())}
        schema = _input_schema(tools["cg_scaffold"])
        self.assertEqual(sorted(schema["properties"]),
                         ["inputs", "kind", "name", "outputs", "overwrite", "package", "path", "verify"])
        self.assertIn("Parse, scope, and type-check", tools["cg_check"].description)

    def test_an_unknown_tool_call_returns_the_roster(self):
        srv = cg.build_server()
        with self.assertRaises(cg.UnknownToolError) as cm:
            asyncio.run(srv.call_tool("cg_compile", {"source": "x"}))
        self.assertIn("Did you mean `cg_check`?", str(cm.exception))
        for t in cg.tool_roster():
            self.assertIn(t["name"], str(cm.exception))


# A design whose test PASSES, and the same file with its expected value broken.
_F92_GOOD = """package f92;
task Plus1 {
    properties { test: { a: [ 3 ], y: [ 4 ] } }
    in push u8 a;
    out push u8 y;
    void loop() { y.write((u8) (a.read() + 1)); }
}
"""
_F92_BAD = _F92_GOOD.replace("y: [ 4 ]", "y: [ 5 ]")


class TestVerifyTheFileNotTheArgument(unittest.TestCase):
    """F92 (devtoolkit-93): a model fixed a number in the ARGUMENT, the second call
    passed, and the FILE still failed. `path` makes the tool read the file; `path` +
    `source` must agree; every result says what was verified, by path and sha256."""

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="f92-"))
        self.file = self.dir / "Plus1.cg"
        self.file.write_text(_F92_GOOD)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _sha(self, text):
        return cg.hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_path_alone_is_read_and_echoed(self):
        r = cg.cg_lint(path=str(self.file))
        self.assertNotIn("refused", r)
        self.assertEqual(r["verified"]["path"], str(self.file.resolve()))
        self.assertEqual(r["verified"]["sha256"], self._sha(_F92_GOOD))
        self.assertEqual(r["verified"]["lines"], _F92_GOOD.count("\n"))

    def test_source_alone_is_echoed_with_no_path(self):
        r = cg.cg_lint(source=_F92_GOOD)
        self.assertIsNone(r["verified"]["path"])
        self.assertEqual(r["verified"]["sha256"], self._sha(_F92_GOOD))

    def test_matching_source_and_path_agree_despite_line_endings(self):
        crlf = _F92_GOOD.replace("\n", "\r\n").rstrip("\r\n")
        r = cg.cg_lint(source=crlf, path=str(self.file))
        self.assertNotIn("refused", r)
        # what was verified is the FILE, not the argument
        self.assertEqual(r["verified"]["sha256"], self._sha(_F92_GOOD))

    def test_differing_source_and_path_are_refused_at_the_first_differing_line(self):
        r = cg.cg_lint(source=_F92_GOOD, path=str(self.file.parent / "Bad.cg"))
        self.assertTrue(r.get("refused"))                          # Bad.cg does not exist yet
        (self.dir / "Bad.cg").write_text(_F92_BAD)
        r = cg.cg_lint(source=_F92_GOOD, path=str(self.dir / "Bad.cg"))
        self.assertTrue(r["refused"])
        self.assertFalse(r["ok"])
        self.assertIsNone(r["verified"])
        d = r["diagnostics"][0]
        self.assertEqual((d["file"], d["line"]), ("Bad.cg", 3))
        self.assertIn("y: [ 4 ]", d["message"])
        self.assertIn("y: [ 5 ]", d["message"])

    def test_a_shorter_argument_is_a_difference_too(self):
        cut = "\n".join(_F92_GOOD.split("\n")[:4])
        r = cg.cg_lint(source=cut, path=str(self.file))
        self.assertTrue(r["refused"])
        self.assertEqual(r["diagnostics"][0]["line"], 5)
        self.assertIn("<end of text>", r["diagnostics"][0]["message"])

    def test_neither_source_nor_path_is_refused(self):
        r = cg.cg_lint()
        self.assertTrue(r["refused"])
        self.assertIn("`path`", r["summary"])

    def test_a_path_that_is_not_a_cg_file_is_refused(self):
        other = self.dir / "notes.txt"
        other.write_text(_F92_GOOD)
        for p in (str(other), str(self.dir / "Missing.cg"), str(self.dir)):
            r = cg.cg_lint(path=p)
            self.assertTrue(r.get("refused"), p)

    def test_a_relative_path_resolves_under_project_root(self):
        old = os.environ.get("PROJECT_ROOT")
        os.environ["PROJECT_ROOT"] = str(self.dir)
        try:
            r = cg.cg_lint(path="Plus1.cg")
        finally:
            if old is None:
                del os.environ["PROJECT_ROOT"]
            else:
                os.environ["PROJECT_ROOT"] = old
        self.assertEqual(r["verified"]["path"], str(self.file.resolve()))

    def test_every_source_tool_takes_path(self):
        import inspect as _inspect
        for fn in (cg.cg_check, cg.cg_simulate, cg.cg_generate_verilog, cg.cg_lint, cg.cg_synth):
            params = _inspect.signature(fn).parameters
            self.assertIn("path", params, fn.__name__)
            self.assertEqual(params["source"].default, "", fn.__name__)

    @unittest.skipUnless(JAR_OK, "needs the compiler jar")
    def test_check_reads_the_file_and_echoes_it(self):
        r = cg.cg_check(path=str(self.file))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["verified"]["sha256"], self._sha(_F92_GOOD))

    @unittest.skipUnless(BYTECODE_OK, "needs the bytecode simulator")
    def test_the_devtoolkit_93_case_a_fixed_argument_cannot_pass_a_broken_file(self):
        (self.dir / "Plus1.cg").write_text(_F92_BAD)             # the file still fails
        broken = cg.cg_simulate(path=str(self.file), report_dir="")
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["verified"]["sha256"], self._sha(_F92_BAD))
        # the model "fixes" the number in the argument only: refused, NOT passed
        r = cg.cg_simulate(source=_F92_GOOD, path=str(self.file), report_dir="")
        self.assertTrue(r["refused"])
        self.assertFalse(r["ok"])
        # text alone still passes -- and says it verified no file
        r = cg.cg_simulate(source=_F92_GOOD, report_dir="")
        self.assertTrue(r["ok"], r)
        self.assertIsNone(r["verified"]["path"])



class TestJarIdentityEveryCall(unittest.TestCase):
    """F93 (devtoolkit-93): the jar's identity was LAZY -- the first cg_capabilities call -- and
    cached for the process, while every call runs `java -jar` on whatever is on disk then. It is
    now taken at import, re-checked on every call, and a result from a replaced jar says so."""

    def setUp(self):
        from unittest import mock
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="f93-"))
        self.jar = self.dir / "cg-language-server.jar"
        self.jar.write_bytes(b"jar one")
        self.patches = [mock.patch.object(cg, "JAR", self.jar)]
        for p in self.patches:
            p.start()
        start = cg._jar_fingerprint()
        self.patches += [mock.patch.object(cg, "_JAR_AT_START", start),
                         mock.patch.object(cg, "_JAR_SEEN", dict(start)),
                         mock.patch.object(cg, "_JAR_VERSION", {})]
        for p in self.patches[1:]:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _sha(self, b):
        return cg.hashlib.sha256(b).hexdigest()

    def test_an_unchanged_jar_is_stamped_and_not_flagged(self):
        r = cg._stamp_jar({"ok": True, "verified": {"path": None}})
        self.assertEqual(r["verified"]["jar_sha256"], self._sha(b"jar one"))
        self.assertNotIn("jar_changed", r)

    def test_a_replaced_jar_is_flagged_with_both_hashes(self):
        self.jar.write_bytes(b"jar number two")                  # rebuilt mid-session
        r = cg._stamp_jar({"ok": True, "verified": {"path": None}})
        self.assertEqual(r["verified"]["jar_sha256"], self._sha(b"jar number two"))
        ch = r["jar_changed"]
        self.assertEqual(ch["at_start"]["sha256"], self._sha(b"jar one"))
        self.assertEqual(ch["now"]["sha256"], self._sha(b"jar number two"))
        self.assertIn("Re-run", ch["message"])

    def test_capabilities_reports_the_jar_on_disk_now_not_the_first_one(self):
        from unittest import mock
        fake = subprocess.CompletedProcess([], 0, stdout="Language Server v1.0.0\n", stderr="")
        with mock.patch.object(cg, "_run_cmd", return_value=fake):
            first = cg.jar_identity()
            self.jar.write_bytes(b"jar number two")
            fake2 = subprocess.CompletedProcess([], 0, stdout="Language Server v2.0.0\n", stderr="")
            with mock.patch.object(cg, "_run_cmd", return_value=fake2):
                second = cg.jar_identity()
        self.assertEqual((first["version"], first["same_as_at_start"]), ("1.0.0", True))
        self.assertEqual(second["sha256"], self._sha(b"jar number two"))
        self.assertEqual((second["version"], second["same_as_at_start"]), ("2.0.0", False))

    def test_a_jar_that_disappears_is_flagged(self):
        self.jar.unlink()
        r = cg._stamp_jar({"ok": False})
        self.assertIsNone(r["jar_changed"]["now"]["sha256"])

    def test_an_unchanged_stat_does_not_rehash(self):
        from unittest import mock
        with mock.patch.object(cg, "_sha256", side_effect=AssertionError("rehashed")):
            cg._stamp_jar({})                                     # stat unchanged -> no hash


class TestJarIdentityIsTakenAtImport(unittest.TestCase):
    @unittest.skipUnless(JAR_OK, "needs the compiler jar")
    def test_the_real_jar_is_fingerprinted_at_import_and_stamped_on_a_check(self):
        self.assertEqual(cg._JAR_AT_START["path"], str(cg.JAR))
        self.assertEqual(cg._JAR_AT_START["sha256"], cg._sha256(cg.JAR))
        r = cg.cg_check(source=_F92_GOOD)
        self.assertEqual(r["verified"]["jar_sha256"], cg._sha256(cg.JAR))
        self.assertNotIn("jar_changed", r)


_VSIM_NET = """package vs;
task Plus1 { in push u8 a; out push u8 y; void loop() { y.write((u8) (a.read() + 1)); } }
network Test_Plus1 {
    properties { test: { terminate: "monitor.finished" } }
    driver = new task { out push u8 a; void setup() { a.write(3); a.write(9); } };
    dut = new Plus1();
    dut.reads(driver.a);
    monitor = new task {
        in push u8 y;
        bool finished;
        void setup() { ASSERTS finished = true; }
    };
    monitor.reads(dut.y);
}
"""


class TestIverilogVerdict(unittest.TestCase):
    """devtoolkit-40 round 2 #8. A failed assert calls $stop, and vvp -- run without -n and with
    stdin open -- waited at its interactive prompt until the tool timeout (>10 min). And the
    verdict looked only for free-text markers, so a correct generated test read "ran (no explicit
    pass/fail markers)". The generated testbench says `[terminate]` at its end and, from 3.4.0,
    `[check]` for each assert: the verdict now reads those."""

    V = staticmethod(lambda out, to=False, rc=True: cg._vsim_verdict(out, to, 60, rc))

    def test_terminate_and_checks_pass_with_the_count(self):
        self.assertEqual(self.V("[check] (y == 8'h4) first passed at 125\n"
                                "[check] (y == 8'ha) first passed at 135\n"
                                "[terminate] monitor.finished asserted at 145\n"),
                         (True, "PASS (2 assert(s) checked)"))

    def test_a_failed_assert_fails(self):
        ok, v = self.V("[check] (y == 8'h4) first passed at 125\nAssertion failed: (y == 8'hb)\n")
        self.assertEqual((ok, v), (False, "FAIL"))

    def test_reaching_the_end_with_no_assert_is_not_a_pass_where_asserts_are_reported(self):
        ok, v = self.V("[terminate] monitor.finished asserted at 145\n")
        self.assertFalse(ok)
        self.assertIn("no assert ever ran", v)

    def test_an_older_compiler_that_reports_no_asserts_is_not_failed_for_it(self):
        ok, v = self.V("[terminate] monitor.finished asserted at 145\n", rc=False)
        self.assertTrue(ok)
        self.assertIn("does not report individual asserts", v)

    def test_a_timeout_is_not_a_pass_and_says_what_had_passed(self):
        ok, v = self.V("[check] (y == 8'h4) first passed at 125\n", to=True)
        self.assertFalse(ok)
        self.assertIn("TIMEOUT after 60s", v)
        self.assertIn("1 assert(s) had passed", v)

    def test_a_check_line_mentioning_mismatch_is_not_a_failure(self):
        ok, v = self.V("[check] (mismatch == 1'h0) first passed at 5\n"
                       "[terminate] monitor.finished asserted at 9\n")
        self.assertEqual((ok, v), (True, "PASS (1 assert(s) checked)"))

    def test_which_compilers_report_checks(self):
        for ver, want in (("3.4.0", True), ("3.10.1", True), ("4.0.0-rc1", True),
                          ("3.3.0", False), ("2.6.9", False), (None, False), ("", False)):
            self.assertEqual(cg._reports_checks(ver), want, ver)


@unittest.skipUnless(JAR_OK and IVERILOG_OK, "jar or iverilog/vvp missing")
class TestIverilogVerdictEndToEnd(unittest.TestCase):
    def setUp(self):
        if not cg._reports_checks(cg.jar_identity()["version"]):
            self.skipTest("this compiler does not print [check] (before 3.4.0, or open-source)")

    def test_a_failing_assert_returns_at_once_not_at_the_timeout(self):
        # Under an MCP client the server's stdin is the protocol pipe, held OPEN -- that is
        # what vvp inherited and waited on. A test runner's stdin is not, and the hang does
        # not show there, so the call runs in a child whose stdin stays open.
        import time
        here = str(pathlib.Path(__file__).resolve().parent)
        code = ("import sys, json; sys.path.insert(0, %r); import test_cg_mcp_server as t; "
                "from neosyn_fpga_mcp import cg_mcp_server as cg; "
                "r = cg.simulate(t._VSIM_NET.replace('ASSERTS', "
                "'assert(y.read() == 4); assert(y.read() == 11);'), simulator='iverilog', timeout=40); "
                "print(json.dumps({'ok': r['ok'], 'verdict': r.get('verdict'), "
                "'timed_out': r.get('timed_out')}))" % here)
        t0 = time.monotonic()
        child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=here)
        try:
            line = child.stdout.read().decode().strip().splitlines()[-1]
            child.wait(timeout=90)
        finally:
            child.stdin.close()
        took = time.monotonic() - t0
        r = json.loads(line)
        self.assertEqual((r["ok"], r["verdict"], r["timed_out"]), (False, "FAIL", False), r)
        self.assertLess(took, 30, "vvp waited at its $stop prompt on the open stdin")

    def test_a_passing_network_says_how_many_asserts_ran(self):
        src = _VSIM_NET.replace("ASSERTS", "assert(y.read() == 4); assert(y.read() == 10);")
        r = cg.simulate(src, simulator="iverilog", timeout=60)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["verdict"], "PASS (2 assert(s) checked)")

    def test_a_task_level_vector_timeout_keeps_its_checks_and_says_why(self):
        # devtoolkit-40 #6: the task-level testbench never ends; the timeout came back EMPTY
        # because vvp's block-buffered output died with it.
        src = ("package vs;\ntask Plus1 { properties { test: { a: [ 3, 9 ], y: [ 4, 10 ] } }\n"
               "  in push u8 a; out push u8 y; void loop() { y.write((u8) (a.read() + 1)); } }\n")
        r = cg.simulate(src, simulator="iverilog", timeout=8)
        if not r["timed_out"]:
            # A compiler with TRAPS T127 (neosyn-studio 6b78989+): the testbench ends after its
            # last vector, so the same design now PASSes instead of timing out.
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["verdict"], "PASS (2 assert(s) checked)")
            return
        self.assertFalse(r["ok"])
        self.assertIn("2 assert(s) had passed", r["verdict"])
        self.assertIn("[check]", r["output"])
        self.assertIn("is a task", r["hint"])

    def test_a_network_that_asserts_nothing_is_not_a_pass(self):
        src = _VSIM_NET.replace("ASSERTS", "u8 v = y.read(); u8 w = y.read();")
        r = cg.simulate(src, simulator="iverilog", timeout=60)
        self.assertFalse(r["ok"], r)
        self.assertIn("no assert ever ran", r["verdict"])


class TestLintOutputOnlyConstant(unittest.TestCase):
    """AccelOne F214: a Disparity read both inputs and wrote `dL.write(0); dR.write(0);`. It
    compiled and cg_check said "compiles cleanly". Narrow on purpose: 0 hits over the 286
    real .cg files in cg-ip-cores and the example dictionaries."""

    def rules(self, body, head="in push u8 a, b; out push u8 x, y;"):
        src = f"package p;\ntask T {{ {head}\n  void loop() {{ {body} }} }}\n"
        return [(f["rule"], f["severity"]) for f in cg.lint(src)["findings"]
                if f["rule"] != "input-never-read"]      # its own class below

    def test_the_disparity_shape_is_an_error(self):
        r = cg.lint("package p;\ntask D { in stream u8 L, R; out stream u8 dL, dR;\n"
                    "  void loop() { u8 l = L.read(); u8 r = R.read();\n"
                    "    dL.write(0);\n    dR.write(0); } }\n")
        self.assertFalse(r["ok"])
        f = r["findings"]
        self.assertEqual([(x["rule"], x["line"]) for x in f],
                         [("output-only-constant", 4), ("output-only-constant", 5)])
        self.assertIn("computes nothing", f[0]["message"])

    def test_casts_and_named_consts_are_constants_too(self):
        src = ("package p;\nconst u8 ZERO = 0;\ntask T { in push u8 a; out push u8 x, y;\n"
               "  void loop() { u8 v = a.read(); x.write((u8) 0x0F); y.write(ZERO); } }\n")
        self.assertEqual({f["rule"] for f in cg.lint(src)["findings"]}, {"output-only-constant"})

    def test_a_computed_output_clears_it(self):
        self.assertEqual(self.rules("u8 v = a.read(); x.write(v); y.write(0);"), [])

    def test_a_router_is_not_flagged(self):
        # WHICH port is written under which `if` is the computation (the Bus R1 repro)
        self.assertEqual(self.rules("u8 v = a.read(); if (v == 0) { x.write(0xAA); } else { y.write(0xBB); }"), [])

    def test_bool_events_are_not_constants(self):
        self.assertEqual(self.rules("u8 v = a.read(); x.write(true); y.write(false);",
                                    head="in push u8 a; out push bool x, y;"), [])

    def test_a_driver_with_no_inputs_is_not_flagged(self):
        self.assertEqual(self.rules("x.write(3); y.write(9);", head="out push u8 x, y;"), [])


class TestBabySteps(unittest.TestCase):
    """Founder 2026-09-30, from AccelOne's before/after: 12 of 18 turns were cut off because the model
    wrote the whole design in one reply. The kit tells the model to work in baby steps -- in the
    context pack, in the MCP server's connect-time instructions, and on the tools it calls most."""

    def test_the_context_pack_opens_with_it(self):
        ctx = (cg._HERE / "cg_context.md").read_text()
        self.assertIn("## Work in baby steps", ctx)
        self.assertLess(ctx.index("## Work in baby steps"), ctx.index("## The mental model"),
                        "it must come before the language reference, not after it")
        self.assertIn("fix ONLY the reported line", ctx)

    def test_a_model_without_tools_is_told_to_send_every_file_complete(self):
        # S216 11-11 base-model re-measure (a plain chat, no tools): baby steps without tools gave partial
        # repair answers -- one file re-sent, the rest gone -- and `...` placeholders in 23 of 37 failures.
        ctx = (cg._HERE / "cg_context.md").read_text()
        self.assertIn("**No tools?**", ctx)
        self.assertLess(ctx.index("**No tools?**"), ctx.index("## Work in baby steps"),
                        "it must come before the baby-steps rule it qualifies")
        self.assertIn("never `...`", ctx)

    def test_the_server_sends_it_at_connect_time(self):
        self.assertIn("BABY STEPS", cg.BABY_STEPS)
        self.assertIn("Never write a whole design in one reply", cg.BABY_STEPS)

    def test_the_most_used_tools_say_it(self):
        # the MCP description is built from the DOCSTRING; the summary is the roster line
        for fn in (cg.cg_check, cg.cg_simulate, cg.cg_scaffold):
            self.assertTrue(fn.__doc__.lstrip().startswith(("BABY STEPS", "START HERE")), fn.__name__)
            self.assertIn("BABY STEPS", fn.__doc__, fn.__name__)
            self.assertRegex(fn._cg_summary, r"EVERY small step|each piece|ONE hole", fn.__name__)


class TestLintInputNeverRead(unittest.TestCase):
    """TRAPS T134 (AccelOne 2026-09-30): a skeleton task declaring `in stream u8 pin;` with an
    empty loop compiled, and `simulate` crashed on it. Measured over the 236 real .cg files in
    cg-ip-cores and the examples: 3 hits, all genuinely unread (Sobel's zero-weight centre
    pixel, I2C's documented-unused scl_in, one bus slave)."""

    def found(self, src):
        return [(f["rule"], f["severity"], f["line"]) for f in cg.lint(src)["findings"]
                if f["rule"] == "input-never-read"]

    def test_the_skeleton_is_flagged_as_a_warning(self):
        src = "package p;\ntask U {\n  in stream u8 pin;\n  out stream u8 pout;\n  void loop() { } }\n"
        self.assertEqual(self.found(src), [("input-never-read", "warning", 3)])
        self.assertTrue(cg.lint(src)["ok"], "a warning must not fail the lint")

    def test_a_bare_port_read_by_name_is_a_use(self):
        src = ("package p;\ntask K { in u8 p00, p01; out u8 g;\n"
               "  void loop() { g.write((u8) (-(i15) p00 + (i15) p01)); } }\n")
        self.assertEqual(self.found(src), [])

    def test_a_method_call_is_a_use(self):
        src = "package p;\ntask R { in stream u8 a; out stream u8 y;\n  void loop() { if (a.available()) { y.write(a.read()); } } }\n"
        self.assertEqual(self.found(src), [])

    def test_a_comment_is_not_a_use(self):
        src = ("package p;\ntask M { in bool scl_in; out bool scl_out;\n"
               "  // never waits for scl_in to rise\n  void loop() { scl_out.write(true); } }\n")
        self.assertEqual([r for r, _s, _l in self.found(src)], ["input-never-read"])


@unittest.skipUnless(JAR_OK, "needs the compiler jar")
class TestStaleCheckWarning(unittest.TestCase):
    """cg_simulate/cg_synth warn (never refuse) when the file changed since the last PASSING cg_check."""
    SRC = "package p;\ntask A {\n  in push u8 a; out push u8 y;\n  void loop() { y.write(a.read()); }\n}\n"

    def setUp(self):
        cg._CHECKED.clear()
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.f = self.d / "A.cg"
        self.sib = self.d / "B.cg"
        self.f.write_text(self.SRC)
        self.sib.write_text("package p;\ntask B { }\n")
        for name, ret in (("check", {"ok": True, "diagnostics": []}),
                          ("simulate", {"ok": True, "diagnostics": []}),
                          ("synth", {"ok": True})):
            pt = mock.patch.object(cg, name, return_value=ret)
            pt.start()
            self.addCleanup(pt.stop)

    def _stale(self, r):
        return [w for w in r.get("warnings", []) if w.get("rule") == "stale-check"]

    def test_same_text_no_warning(self):
        cg.cg_check(path=str(self.f), package_dir=str(self.d))
        self.assertEqual(self._stale(cg.cg_simulate(path=str(self.f), package_dir=str(self.d), report_dir="")), [])

    def test_edit_after_check_warns(self):
        cg.cg_check(path=str(self.f), package_dir=str(self.d))
        self.f.write_text(self.SRC.replace("y.write", "y.write(0); y.write"))
        r = cg.cg_simulate(path=str(self.f), package_dir=str(self.d), report_dir="")
        w = self._stale(r)
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0]["source"], "kit")
        self.assertEqual(w[0]["message"], "A.cg changed since the last passing cg_check; run cg_check first")
        self.assertTrue(r["ok"])                       # advice only, the run still happens
        self.assertEqual(len(self._stale(cg.cg_synth(path=str(self.f), package_dir=str(self.d), report_dir=""))), 1)

    def test_package_sibling_edit_warns(self):
        cg.cg_check(path=str(self.f), package_dir=str(self.d))
        self.sib.write_text("package p;\ntask B { int x; }\n")
        w = self._stale(cg.cg_simulate(path=str(self.f), package_dir=str(self.d), report_dir=""))
        self.assertEqual([x["message"] for x in w],
                         ["B.cg changed since the last passing cg_check; run cg_check first"])

    def test_never_checked_is_silent(self):
        self.assertEqual(self._stale(cg.cg_simulate(path=str(self.f), report_dir="")), [])

    def test_failed_check_records_nothing(self):
        with mock.patch.object(cg, "check", return_value={"ok": False, "diagnostics": [{}]}):
            cg.cg_check(path=str(self.f))
        self.f.write_text(self.SRC + "\n// x\n")
        self.assertEqual(self._stale(cg.cg_simulate(path=str(self.f), report_dir="")), [])

    def test_text_only_keyed_by_entity(self):
        cg.cg_check(source=self.SRC)
        r = cg.cg_simulate(source=self.SRC.replace("a.read()", "a.read() + 1"), report_dir="")
        self.assertEqual(len(self._stale(r)), 1)


class TestStdLibraryNotice(unittest.TestCase):
    """devtoolkit-40 #11: generated output carries (c) Neosyn standard-library files; a user who
    commits them publicly breaches their licence without knowing. generate says so."""

    def test_generate_names_the_std_files_and_their_terms(self):
        r = cg.generate("package p;\ntask A { in push u8 a; out push u8 y; void loop() { y.write(a.read()); } }\n")
        if not any("std/" in p for p in r.get("files", {})):
            self.skipTest("this compiler emits no std/ files")
        self.assertIn("(c) Neosyn", r["notice"])
        self.assertIn("not redistribute them publicly", r["notice"])


class TestPatternEncyclopedia(unittest.TestCase):
    """Founder GO 2026-09-29: examples were not enough for a 27B model; the 29 Sep stereo runs failed
    on missing PATTERNS and never called cg_example. An entry is an example plus sizing, pitfalls
    (mistake -> symptom -> fix), related entries and what it needs -- REACHED from the context
    pack's index and from diagnostics, not only by lookup."""

    ENTRIES = ("LineBuffer", "RasterCounters", "Window3x3", "IntegralImage")

    def meta(self):
        return cg._load_meta()

    def test_every_entry_has_the_encyclopedia_fields(self):
        meta = self.meta()
        for name, e in meta.items():
            if not e.get("intents"):
                continue
            with self.subTest(entry=name):
                for field in ("use_when", "sizing", "pitfalls", "related", "needs"):
                    self.assertTrue(e.get(field), f"{name}: no {field}")
                for pit in e["pitfalls"]:
                    self.assertEqual(set(pit), {"mistake", "symptom", "fix"}, name)
                for other in e["related"]:
                    self.assertIn(other, meta, f"{name}: related entry {other} does not exist")
                self.assertTrue((cg._EXAMPLES_DIR / f"{name}.cg").is_file())

    def test_the_first_slice_is_present(self):
        meta = self.meta()
        for name in self.ENTRIES:
            self.assertTrue(meta[name].get("intents"), name)

    def test_intents_reach_the_entry(self):
        for query, want in (("3x3 window on a pixel stream", "Window3x3"),
                            ("neighbourhood of each pixel", "Window3x3"),
                            ("x and y of each pixel", "RasterCounters"),
                            ("delay a pixel stream by one row", "LineBuffer"),
                            ("line buffer", "LineBuffer"), ("ram", "LineBuffer"),
                            # Plane #285: AccelOne's model asked "prefix sum" and got Window3x3
                            ("prefix sum", "IntegralImage"),
                            ("integral image", "IntegralImage"),
                            ("summed-area table", "IntegralImage"),
                            ("2-D prefix sum", "IntegralImage")):
            self.assertEqual(cg.example(query)["name"], want, query)

    def test_the_context_pack_ends_with_the_index(self):
        r = cg.docs("context")
        self.assertEqual(r["sections"][-1], "Pattern encyclopedia")
        index = cg.docs("context", "Pattern encyclopedia")["content"]
        for name in self.ENTRIES:
            self.assertIn(f"**{name}**", index)

    def test_a_runtime_modulo_points_to_raster_counters(self):
        r = cg.suggest_for_error("the right operand of '%' must be a compile-time constant "
                                 "(use the std.math.Divide built-in for a variable divisor)")
        self.assertEqual(r["recipe"], "RasterCounters")
        self.assertIn("COUNT instead", r["hint"])
        # division keeps its own recipe
        self.assertEqual(cg.suggest_for_error("the right operand of '/' must be a compile-time "
                                              "constant")["recipe"], "Recip")

    @unittest.skipUnless(BYTECODE_OK, "needs the bytecode simulator")
    def test_each_entry_passes_and_its_negative_control_fails(self):
        broken = {
            "LineBuffer": ("    prev.write(lb[ptr]);                              // last row's pixel, this column\n"
                           "    lb[ptr] = p;",
                           "    lb[ptr] = p;\n    prev.write(lb[ptr]);"),                    # write before read
            "RasterCounters": ("    if (cx == W - 1) {", "    cy = (u2) (cy + 1);\n    if (cx == W - 1) {"),
            "Window3x3": ("    if (x >= 2 && y >= 2) {", "    if (true) {"),                  # emit on arrival
            "IntegralImage": ("    if (x != 0) {", "    if (true) {"),                         # no row restart
            "IntegralImage/frame": ("    if (y == 0) {", "    if (false) {"),                  # no frame restart
        }
        for name, (old, new) in broken.items():
            with self.subTest(entry=name):
                src = (cg._EXAMPLES_DIR / f"{name.split('/')[0]}.cg").read_text()
                self.assertTrue(cg.simulate(src)["ok"], f"{name} itself must pass")
                self.assertEqual(src.count(old), 1, f"{name}: the mutation site moved")
                self.assertFalse(cg.simulate(src.replace(old, new))["ok"],
                                 f"{name}: the broken variant must FAIL its own test")

class TestATimeoutKillsTheWholeProcessGroup(unittest.TestCase):
    """`java -jar <jar> simulate` starts a second JVM: a timeout must kill it too,
    not only the direct child, or each timeout leaves a simulator JVM running."""

    # Forks a long-lived child, prints that child's PID, and waits on another:
    # the shape of the jar launching the simulator JVM. The test watches the
    # forked child itself, which is what survived, whatever group it ended up in.
    FORKS = "sleep 300 & echo $!; sleep 300"

    @staticmethod
    def _alive(pid: int) -> bool:
        """True while `pid` exists and is not a zombie."""
        # No match on the command line: the child can still be the forked `sh`, not yet
        # `sleep`, when its PID is printed, and a check on `sleep` then calls it dead.
        try:
            stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return False
        return stat.rsplit(")", 1)[1].split()[0] != "Z"

    def _assert_gone(self, pid: int) -> None:
        """The forked child must be dead; kill it ourselves if not, so a failure leaves nothing behind."""
        alive = self._alive(pid)
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive, "the forked child outlived the command (the orphaned simulator JVM)")

    def _child_from(self, out) -> int:
        """The forked child's PID, which the fake command printed first."""
        text = out if isinstance(out, str) else (out or b"").decode()
        m = re.match(r"\s*(\d+)", text)
        self.assertIsNotNone(m, f"the command's output was lost on timeout: {text!r}")
        return int(m.group(1))

    def test_helper_kills_the_forked_child_and_keeps_the_output(self):
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            cg._run_cmd(["sh", "-c", self.FORKS], timeout=1)
        self._assert_gone(self._child_from(ctx.exception.stdout))

    def test_helper_returns_like_subprocess_run(self):
        r = cg._run_cmd(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout=10)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (3, "out\n", "err\n"))

    def test_an_interrupted_call_kills_the_group(self):
        # Any exception while waiting (here a KeyboardInterrupt from communicate) must not
        # leave the group behind either.
        seen = {}

        def interrupted(proc, *a, **kw):
            seen["child"] = int(proc.stdout.readline())  # the shell has forked its child
            raise KeyboardInterrupt

        with mock.patch.object(subprocess.Popen, "communicate", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                cg._run_cmd(["sh", "-c", self.FORKS], timeout=30)
        self._assert_gone(seen["child"])

    def test_server_stop_kills_running_groups(self):
        proc = subprocess.Popen(["sh", "-c", self.FORKS], stdout=subprocess.PIPE,
                                start_new_session=True)
        try:
            child = int(proc.stdout.readline())
            with cg._LIVE_LOCK:
                cg._LIVE_GROUPS.add(proc.pid)
            cg._kill_live_groups()
            proc.wait(timeout=5)
            time.sleep(0.2)  # the orphaned child is reaped by init, not by us
            self._assert_gone(child)
        finally:
            with cg._LIVE_LOCK:
                cg._LIVE_GROUPS.discard(proc.pid)
            proc.stdout.close()
            if proc.poll() is None:  # pragma: no cover
                os.killpg(proc.pid, 9)

    def test_the_jar_call_kills_the_simulator_jvm_on_timeout(self):
        # The wiring, not the helper: `_run` with a fake `java` that forks like the jar does.
        with tempfile.TemporaryDirectory() as d:
            java = pathlib.Path(d) / "java"
            java.write_text("#!/bin/sh\n" + self.FORKS + "\n")
            java.chmod(0o755)
            jar = pathlib.Path(d) / "fake.jar"
            jar.write_text("")
            env = {**cg.ENV, "PATH": d + os.pathsep + cg.ENV.get("PATH", "")}
            with mock.patch.object(cg, "JAR", jar), mock.patch.object(cg, "ENV", env):
                rc, out, timed_out, _ = cg._run("simulate", "package t;\ntask T { void loop() {} }\n",
                                                timeout=1)
        self.assertEqual((rc, timed_out), (124, True))
        self._assert_gone(self._child_from(out))

    def test_no_external_command_bypasses_the_helper(self):
        # A new subprocess.run call would bring the orphaned child back.
        import ast
        tree = ast.parse(pathlib.Path(cg.__file__).read_text())
        calls = [n.lineno for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in ("run", "call", "check_output", "check_call")
                 and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"]
        self.assertEqual(calls, [], "subprocess calls outside _run_cmd, at these lines")


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class TestSimulateTrace(unittest.TestCase):
    """T354/T357: trace rows and the kept waveform come back as structured fields; the two
    write-order examples pass (needs a jar with the T351 fix and --dump-trace)."""

    def test_dottile_trace_and_vcd(self):
        src = (cg._EXAMPLES_DIR / "DotTile.cg").read_text()
        r = cg.simulate(src, trace=7)
        self.assertTrue(r["ok"], r)
        self.assertIn([5, "y", 110], r["trace"])
        self.assertTrue(os.path.isfile(r["vcd_path"]))

    def test_delay2_passes(self):
        r = cg.simulate((cg._EXAMPLES_DIR / "Delay2.cg").read_text())
        self.assertTrue(r["ok"], r)


if __name__ == "__main__":
    unittest.main()


class TestSynthBundleSibling(unittest.TestCase):
    """T361: a data-only bundle next to the design must not fail cg_synth, and a yosys error
    must name its file and say when it is a sibling's."""

    def test_error_names_sibling_file(self):
        d = pathlib.Path(tempfile.mkdtemp())
        try:
            (d / "Top.v").write_text("/**\n * Source     : Top.cg\n */\nmodule Top; endmodule\n")
            (d / "Data.v").write_text("/**\n * Source     : Data.cg\n */\nreg x;\n")
            msg = cg._yosys_failure_in_file(
                f"{d}/Data.v:18: ERROR: syntax error, unexpected TOK_REG",
                [d / "Top.v", d / "Data.v"], "Top")
            self.assertIn("Data.cg", msg)
            self.assertIn("Data.v:18", msg)
            self.assertIn("sibling file Data.cg", msg)
            own = cg._yosys_failure_in_file(
                f"{d}/Top.v:2: ERROR: boom", [d / "Top.v", d / "Data.v"], "Top")
            self.assertIn("Fix that line in Top.cg", own)
            self.assertNotIn("sibling", own)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    @unittest.skipUnless(JAR_OK and YOSYS_OK, "needs the jar and yosys")
    def test_bundle_sibling_is_not_read_by_yosys(self):
        d = pathlib.Path(tempfile.mkdtemp())
        try:
            (d / "Vec.cg").write_text(
                "package com.example;\nbundle Vec {\n    int<32> x[4] = {1, 2, 3, 4};\n}\n")
            r = cg.synth(_counter_src(), package_dir=str(d))
            self.assertTrue(r["ok"], r)
            self.assertNotIn("TOK_REG", r.get("output", ""))
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(JAR_OK, "compiler jar not built")
class FileDataThroughTheKitTests(unittest.TestCase):
    """T371 (AccelOne 12-21): `u8 data[4] = file("w.hex")` names a file beside the .cg, and the kit
    compiles in a temp folder: every cg_check / cg_simulate of such a design said
    "file 'w.hex' not found (looked in /tmp/cg_mcp_...)". The kit now copies the named data files
    from the folder of `path` and from `package_dir`."""

    SRC = ("package p;\n\nbundle W {\n\tu8 data[4] = file(\"w.hex\");\n}\n\n"
           "task Lut {\n\tproperties { test: { i: [0, 1, 2, 3], y: [1, 2, 3, 4] } }\n"
           "\tin push u2 i;\n\tout push u8 y;\n\tvoid loop() { y.write(W.data[i.read()]); }\n}\n")

    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        (self.d / "w.hex").write_text("1\n2\n3\n4\n")
        self.f = self.d / "Lut.cg"
        self.f.write_text(self.SRC)

    def test_check_and_simulate_with_path_and_package_dir(self):
        self.assertTrue(cg.cg_check(path=str(self.f), package_dir=str(self.d))["ok"])
        r = cg.cg_simulate(path=str(self.f), package_dir=str(self.d), report_dir="")
        self.assertTrue(r["ok"], r)

    def test_simulate_with_path_only(self):
        self.assertTrue(cg.cg_simulate(path=str(self.f), report_dir="")["ok"])

    @unittest.skipUnless(shutil.which("iverilog"), "iverilog not installed")
    def test_iverilog_finds_the_readmemh_file(self):
        r = cg.cg_simulate(path=str(self.f), package_dir=str(self.d), report_dir="", simulator="iverilog")
        self.assertTrue(r["ok"], r.get("output"))

    def test_text_only_says_what_to_pass(self):
        r = cg.cg_simulate(source=self.SRC, report_dir="")
        self.assertFalse(r["ok"])
        msgs = " ".join(x.get("message", "") for x in r.get("diagnostics", []))
        self.assertIn("pass `path`", msgs)
