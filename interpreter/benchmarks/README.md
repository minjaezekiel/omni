# Omni benchmarks (Phase D — D1)

Correctness in this project is verified rigorously: byte-identical
output against `omni run`, AddressSanitizer, `leaks`. **Performance was
not measured at all**, which made "as fast as Rust" an unfalsifiable
claim rather than an engineering target.

This directory exists so every optimisation milestone in Phase D (see
[../../docs/roadmap.md](../../docs/roadmap.md)) has a number to move.
Per ADR #30: *no optimisation milestone lands without before-and-after
numbers in its ADR.*

## Running

```
cd interpreter
python3 benchmarks/run.py             # measure and print
python3 benchmarks/run.py --compare   # diff against baseline.json
python3 benchmarks/run.py --save      # rewrite baseline.json
python3 benchmarks/run.py --check     # also diff each program vs `omni run` (slow)
```

`--check` is opt-in because it is slow *by design*: the reference
interpreter needs minutes for workloads the native binary finishes in
milliseconds. Run it whenever a benchmark program is added or edited —
a benchmark that is not a correct program measures nothing.

`string_scan.om` is large enough that `--check` will not finish in
reasonable time; it was verified by scaling its input down by ~130x and
diffing that against `omni run` byte for byte. A benchmark whose *size*
is the point needs its correctness checked at a size it can be checked
at. It therefore has no `let SCALE = N` line, and `--check` **skips it
with a printed note** — it used to raise there, which aborted the whole
run, so the one command this file tells you to run when adding a
benchmark had never completed. See ADR #59.

## What is measured, and why each metric exists

| Metric | Why it is here |
|---|---|
| `seconds` | median wall time of the native binary |
| `peak_rss_kb` | high-water resident set, from `/usr/bin/time` |
| `allocations` | dynamic `omni.alloc` calls — the target of **D4** (escape analysis). A non-escaping object should cost zero, and for `escape_locals` and `array_locals` it now does. Note this counts only the ARC handle: a promoted array also removes a separate `malloc` for its data buffer, which `leaks` sees and this column does not |
| `retains` / `releases` / `rc_ops` | dynamic reference-count traffic |
| **`rc_per_alloc`** | the headline number for **D3** (reference-count elision). Lobster reports ~95% of RC operations removed at compile time; Perceus drives it further with reuse analysis. **Read it together with `allocations`:** D4 changes its denominator, so `rc_churn` went from 1.667 to 2.5 while getting a third faster. The runner is right to fail only on raw counter regressions |
| `bounds_checks` | checks actually executed — the target of **D9** (ABCD). Bounds checks are never removed for safety's sake; they are removed where they provably cannot fail |
| `static_*_sites` | how many retain/release/alloc sites the compiler *emitted*, as opposed to how many ran. Eliding a retain removes a site; hoisting one out of a loop only reduces how often it runs. Tracking both says which kind of win a change actually was |

## How the dynamic counters work

`compile_to_object(..., instrument=True)` makes the runtime bump a
counter inside `omni.alloc`, `omni.retain`, `omni.release`, and at every
bounds check, and makes `main` report them just before returning.

Two properties this deliberately preserves:

- **Off by default.** An ordinary `omni build` emits none of it, so
  instrumentation can never cost a real program anything.
- **Reported on stderr.** An instrumented binary's *stdout* is still
  byte-identical to an uninstrumented one's, and to `omni run`'s. The
  runner asserts exactly that on every run, so the measurement can never
  quietly change the thing being measured.

## The programs

| Program | What it stresses |
|---|---|
| `rc_churn.om` | short-lived instances in a tight loop — almost every operation is a retain or release. The workload **D3** has to move |
| `escape_locals.om` | instances that are provably local and never escape. Under **D4** these should stop being heap allocations at all |
| `containers.om` | array growth, indexing, hash-map insert/lookup — the M25 runtime and the allocator (**D9**) |
| `sieve.om` | near-pure arithmetic plus array indexing, isolating bounds-check cost from allocation cost |
| `matrix.om` | nested containers and repeated indexing, where per-element checks and pointer chasing cost most |
| `string_scan.om` | `while i < len(s)` with `s[i]`, over 200,000 characters — the shape **M42** made linear. Deliberately larger than everything else here: the others run in 20-140 ms, which is inside this suite's noise floor, and a *complexity* change has to be measured where the complexity shows. 7.08s before M42, 0.07s after |
| `word_frequency.om` | realistic mixed workload: string scanning, array growth, map counting, hand-written sort |

## Against other languages

These benchmarks measure Omni against *itself* over time, which is what
an optimisation milestone needs. They say nothing about whether "as fast
as Rust" is true.

[`crosslang/`](./crosslang/README.md) is that measurement: the same
programs in Omni, Rust, Go and C++, with output verified byte-identical
before anything is timed, and both optimisation levels reported for every
language that has them. The summary is that Omni's code generation is
already competitive, its optimiser is switched off *and currently cannot
be switched on* (any level above 0 miscompiles `stress/dsa_graphs.om`),
and the real gap is that every Omni object is a separate heap allocation
— Rust storing the same data as owned values is 12x faster, and Omni
cannot express that.

## Against other languages

These measure Omni against *itself* over time, which is what an
optimisation milestone needs. They say nothing about "as fast as Rust".

[`crosslang/`](./crosslang/README.md) is that measurement: the same
programs in Omni, Rust, Go and C++, output verified byte-identical before
anything is timed, both optimisation levels reported. Omni's code
generation is already competitive; its optimiser is off *and cannot be
switched on* (any level above 0 miscompiles `stress/dsa_graphs.om`); and
the real gap is that every Omni object is a separate heap allocation —
Rust storing the same data as owned values is 12x faster, and Omni cannot
express that.

## Reading the baseline

`baseline.json` is committed data, not a generated artifact — it is the
record a future change is judged against. `--compare` flags a **counter**
increase (allocations, RC operations, bounds checks) as a regression,
because those are exact. Wall time and RSS are printed but not failed
on: they are noisy, and treating jitter as a regression trains people to
ignore the tool.
