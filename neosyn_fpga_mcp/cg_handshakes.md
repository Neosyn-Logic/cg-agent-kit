# C⏚ handshakes — port protocols, back-pressure, and pacing

How a producer and a consumer synchronize is chosen per **port**, by a qualifier
in front of the type. Getting this right is the single most common cause of a
design that *compiles and elaborates but deadlocks or drops data in simulation*.

## The three protocols

| Qualifier | Old syntax (still accepted, deprecated) | Wires added | Back-pressure? | Use when |
|---|---|---|---|---|
| *(bare)*  | — | data only | none | a value that is valid **every** cycle (a plain wire) |
| `push`    | `sync` | `valid` | **no** | fire-and-forget, producer-driven; the consumer must keep up |
| `stream`  | `sync ready` | `valid` + `ready` | **yes** | the consumer may stall the producer (elastic) |

Key facts:
- `push` ≡ old `sync` — **valid only, NO ready line**. The producer asserts `valid`;
  nothing can tell it to wait. If the consumer isn't ready that cycle, the value is lost.
- `stream` ≡ old `sync ready` — **valid + ready**. The consumer lowers `ready` to
  back-pressure the producer. This is the protocol every `std.math.*` / `std.mem.*` /
  `std.fifo.*` built-in uses on its handshake ports (you'll see `sync ready` in their
  source — same thing as `stream`).
- Write the **new** keywords (`push`/`stream`) in new code; the `sync …` forms are
  deprecated but identical in meaning.
- `confirm` (old `sync ack`) is **refused** by the compiler: its `ack` input was never read,
  so a value the consumer was not ready for was lost. When the consumer must be able to make
  the producer wait, use `stream`.

## Writing a producer correctly

- A **bare** output KEEPS its last value in a cycle where it is not written (measured,
  sim and Verilog alike). So a flag written only when it becomes true stays true for
  ever: write a bare flag every cycle (`busy.write(cond);`). A `push` output that is not
  written simply carries no value that cycle; there is nothing to keep alive.
- A `stream` output blocks the writing actor until the consumer is `ready`. That
  back-pressure is your friend — it paces the whole chain automatically (see below).
- A `stream` value is delivered once: each `read()` takes the next written value, never
  a repeat (measured: 3 writes, 3 reads, `10 11 12`). A fast producer feeding a slow
  consumer is paced by it; to let both run at their own rates, put a FIFO between them
  (see below).

## Connecting instances

Inside a `network`, wire an instance's inputs from another's outputs with `.reads()`:

```cg
mul = new std.math.Multiply();
mul.reads(feeder.a, feeder.b);   // feeder's two stream outputs drive mul's stream inputs
sink.reads(mul.p);               // sink's stream input reads mul's product
```

The protocol is taken from the ports themselves — connect `stream` to `stream`.

## THE pacing gotcha (read this before using a built-in)

`std.math.Multiply` and `std.math.Divide` are **registered with no input FIFO**
(latency ≥ 1, `stream` handshake). If you feed such a built-in from a **single task**
that writes both operands and reads the product in the same `loop()`, the read waits in
the same cycle for an answer the built-in gives only later: it **deadlocks**. Measured on
3.6.0: `generate` says Success, and the simulation times out with no product at all, even
with the source paced by `idle(8)`. In 3.6.0 the compiler's "add `fence;`" error (see below)
does not catch a built-in peer; releases after 3.6.0 refuse it with that error, naming the
second operand write. A `fence;` after the two writes ends the hang, but a `push`
source that keeps sending while the bridge waits then loses vectors (measured `-6, -4, 6`
instead of `-6, -6, -4, 0, 6, 14`).

**Wrong** — one task bridging a two-input built-in:
```cg
bridge = new task {
    void loop() {
        mul.a.write(a.read());
        mul.b.write(b.read());
        p.write(mul.p.read());   // waits in the same cycle for the product → deadlock
    }
};
```

**Right** — split into feeder → built-in → sink with native `stream` links, so the
built-in's `ready` back-pressure flows all the way to the source and paces the stream
with no manual timing:
```cg
feeder = new task {                 // adapts external inputs onto the built-in's stream ports
    out stream int<32> ma;
    out stream int<32> mb;
    void loop() { ma.write(a.read()); mb.write(b.read()); }
};
mul = new std.math.Multiply();
mul.reads(feeder.ma, feeder.mb);
sink = new task {                   // drains the built-in's stream product
    in stream int<64> mp;
    void loop() { p.write(mp.read()); }
};
sink.reads(mul.p);
```

Alternative when you drive a built-in from a stimulus source: **space the writes** with
`idle(n)` where `n` exceeds the handshake round-trip (this is why the Multiply/Divide
KATs use `idle(8)` between vectors).

## Bridging external `push` ports to a built-in

A `network` often exposes plain `push` ports for its testbench, but a built-in wants
`stream`. Adapt with small bridge tasks (the pattern above): the feeder converts
`push` → `stream`, the sink converts `stream` → `push`. Referencing the network's own
external ports from an inline task is allowed.

## FIFO — elastic decoupling

To let a fast producer and a slow consumer run at their own rates, drop a FIFO between
them. Both ends are `stream`, so the handshake is automatic:

```cg
fifo = new std.fifo.SynchronousFIFO({size: 16, width: 8});
fifo.reads(producer.q);      // producer: out stream u8 q;
consumer.reads(fifo.dout);   // the FIFO's output is `dout`
```

`std.fifo.AsynchronousFIFO` is the two-clock (CDC) variant with the same `stream` ends.

## Request/answer between two tasks — break the ring with a FIFO

A client that sends a request to a server task and reads the answer back (a CPU and its ROM)
must NOT use `stream` in both directions directly:

```cg
rom.reads(core.addr);    // core: out stream addr;  rom: in stream addr
core.reads(rom.data);    // rom: out stream data;   core: in stream data   <- ring
```

Each task's input `ready` follows the `ready` of its own `stream` output, so the two `ready`
signals depend on each other with no register between them: a combinational loop. `cg_simulate`
passes, but the Verilog does not run (an HDL simulator never advances time) and synthesis rejects
it. From 3.5.3 `cg_generate_verilog` refuses it: "Combinational loop between stream links in Sys:
core.addr -> rom.addr, rom.data -> core.data". The compiler never adds a buffer for you. Fix it
on ONE link, either way:

```cg
fifo = new std.fifo.SynchronousFIFO({size: 4, width: 8});   // any size from 3.5.3; on 3.5.2 and earlier sizes 1-3 hang cg_simulate
fifo.reads(rom.data);
core.reads(fifo.dout);
```

or make the answer `push` (`out push u8 data;` in the server, `in push u8 data;` in the client)
and send the next request only after reading the answer.

Either way, never read the answer in the cycle that sends the request (`addr.write(a); u8 d =
data.read();`): the server sees the request only after that cycle, so it deadlocks. Put
`fence;` right after the write. The compiler refuses the same-cycle shape: "`data.read()` waits
in the same cycle for the answer to `addr.write(...)` ... this never completes (deadlock). Fix:
add `fence;` on a new line right after `addr.write(...)`". From 3.6.0 this also covers a FIFO, a
sub-network or another file's task on the path, and no longer refuses bare ports (a bare read
never waits). A `std.math` built-in as the server is not caught in 3.6.0; later releases refuse it too (see the pacing gotcha).

## Streaming reductions (emit once per group) — read streams UNCONDITIONALLY

A reduction consumes N inputs and emits one result (a dot product, a running sum, a
MAC). Drive it with a counter and **read every input stream on every cycle** — gate only
the *emit*, never the *reads*:

```cg
dut = new task {
    in stream uint<32> ia, ib;
    out stream uint<64> oy;
    uint<32> cnt = 0;
    uint<64> acc = 0;
    void loop() {
        acc = acc + ia.read() * ib.read();   // BOTH streams read every cycle
        if (cnt == M - 1) { oy.write(acc); cnt = 0; acc = 0; }  // gate the EMIT
        else { cnt = cnt + 1; }
    }
};
```

This is the `StreamDot` recipe (bytecode-sim verified; synthesizes REAL). `cnt` and `acc`
are state; the accumulator is flushed and cleared on the last element of each group.

**On the last element of a group, fold AND emit in the same cycle:** add the element to
`acc` first, then write `acc`. Writing the total and folding the last element afterwards
(`if (last) { oy.write(acc); acc = 0; } acc = acc + x;`) emits every group short by its last
element — and the lost element leaks into the next group, so a one-group test can pass while
a long one fails.

> **Signed inline `a*b` of stream inputs** works on the current toolchain — the Verilog
> backend distributes the sign-extension over the handshake mux, so a signed MAC reduction
> elaborates and synthesizes. (On releases ≤ 2.9.0 it emitted invalid Verilog; there, keep
> operands unsigned or route the product through the `std.math.Multiply` built-in — see the
> `MulStream` recipe.)

> **A conditional read of a `stream` works; a conditional read of a `push` does not.**
> A `stream` (sync-ready) input read only on *some* iterations —
> `if (cnt == 0) { acc = bias.read(); }` while reading the other streams every cycle —
> is paced by its ready/valid handshake and reads the fresh value each group (correct on
> both hardware and Fast-sim). A `push` input read the same way silently drops the
> skipped values — `push` has no back-pressure to hold them. Even for streams, the
> simplest always-correct shape is to read every cycle and use the value conditionally:

```cg
// per-group scalar (a bias) done safely: read every cycle, use only at the start
void loop() {
    int<32> gv = ig.read();            // unconditional read
    if (cnt == 0) { acc = gv; }        // conditional USE is fine
    acc = acc + is.read();
    if (cnt == M - 1) { oy.write(acc); cnt = 0; acc = 0; }
    else { cnt = cnt + 1; }
}
```

The producer must then present the scalar on every cycle of the group (replicate it), or
carry it as a `const`/parameter rather than a stream.

## Quick diagnosis

- **Sim deadlocks / "timed out after N cycles":** a `stream`/built-in consumer is
  waiting on `valid` that never comes, or a producer is blocked on `ready` that never
  rises — check that every instance is actually connected and driven, and that no task
  reads an answer in the same cycle it writes the request (add `fence;` after the write).
- **Sim runs but values are missing:** a `push` source sending while its consumer is
  busy (a bridge task with a `fence;`, see the pacing gotcha). Use feeder/sink or `idle()`.
- **A reduction is correct on the first group but wrong on later ones:** a `push` input is
  being read conditionally (once per group) — `push` has no back-pressure, so the skipped
  values are lost. Make it a `stream` (its handshake paces the conditional read), or read
  every cycle and use the value conditionally. See the reduction section above.
- **A group total is short by exactly its last element:** the emit runs before the fold.
  Fold first, then write (see "fold AND emit in the same cycle" above).
- **A check fails but the design looks right:** recompute the EXPECTED value before changing
  the design (`sum(1..N) = N*(N+1)/2`; a frame of `W*H` pixels of value `v` sums to `W*H*v`).
  A failed assert prints both sides in decimal and hex — compare the design's value with the
  arithmetic, not with the constant in the test. Hand-computed expectations are wrong often.
- **A `push` output is intermittently lost:** the consumer wasn't ready; it needs a
  `stream` port or a FIFO, not `push`.
