# Stress programs

Whole programs, written the way someone would actually write them,
compiled natively and diffed byte-for-byte against `omni run`. Distinct
from `../benchmarks/`, which measures speed and allocation counts on
narrow workloads: these exist to find **correctness** bugs, and they
work because a real program reaches combinations that a focused test
never does.

```
cd interpreter
python3 -m omnilang.cli build stress/dsa.om -o /tmp/dsa
diff <(/tmp/dsa) <(python3 -m omnilang.cli run stress/dsa.om)
leaks --atExit -- /tmp/dsa
```

Two things in here are not programs:

`arithmetic_sweep.py` drives the same two-runtime comparison over every
`(operand, operator, operand)` triple at `Int`'s boundaries — 1445
cases, too slow for `pytest`, and the harness M39 was verified with.

`regex_sweep.py` compares M37's engine against **Python's `re`** over
4836 (pattern, subject) cases, through both runtimes. That reference is
deliberately not the other Omni runtime: `std/regex.om` is Omni source,
so both runtimes execute the same engine and agreeing with each other
would prove nothing about whether the engine is *right*.

```
cd interpreter
python3 stress/arithmetic_sweep.py
python3 stress/regex_sweep.py            # omni run
python3 stress/regex_sweep.py --native   # a compiled binary
```

| Program | Covers |
|---|---|
| `dsa.om` | stack, queue, arena-backed linked list, bubble / merge / radix sort, binary and linear search, string building, 2000-element cross-check |
| `dsa_graphs.om` | `Map`-backed string set, adjacency-list graph with BFS/DFS, binary min-heap, quicksort, and the degenerate inputs that break sorts — empty, single, presorted, reversed, all-equal, negative |
| `async_pipeline.om` | M28 — tasks that build and return heap objects, held across suspensions, pushed into containers, indexed by a `Map`, and rendered through class methods and string interpolation |
| `async_control.om` | M28 — the ready queue's growth path (ten tasks live at once), awaiting the same task twice, early return past a pending task, spawn nesting three deep, and spawning from inside nested loops |
| `async_arc.om` | M28 — the case ADR #37 flagged: managed values live *across* a suspension. Strings built before an `await` and used after it, a task returning a class instance through the promise, and allocation churn while a task is in flight |
| `numerics.om` | M34 — statistics over parsed input (`min`/`max`/`abs`/`sqrt`/`pow` composed), the rounding cases where Python disagrees with every compiled language, IEEE `nan`/`inf` behaviour, and `sort`/`reverse` over the five array shapes that break a naive quicksort at sizes spanning the insertion-sort threshold. Found the `nan` sign-bit bug: the *same* backend sorted the same array two ways depending on whether LLVM folded the expression that produced the `nan` |
| `text_processing.om` | M33 — a CSV filter and a tokenizer, which is the shape Phase E's own lexer takes: `split`/`trim`/`to_int` composed into a pipeline, byte-at-a-time scanning through `substring`/`starts_with`/`find`, text built up with `+=` in a nested loop, the strict number grammars including the ones that must fail, and a non-ASCII string indexed and sliced to hold both runtimes to byte semantics |
| `failure_model.om` | M31/M32 — `assert` guarding every loop body (including three levels deep, with an interpolated message that must never be built), `is_some`/`is_ok` deciding control flow, and `unwrap`/`unwrap_err` pulling managed payloads — Strings, Arrays and class instances — out of both wrappers, then pushing them into containers. Deliberately does not panic: the failing paths cannot satisfy this directory's two gates, so they are covered by dedicated tests instead |
| `boundaries.om` | M39 — arithmetic that lives just inside `Int`'s range without leaving it, so every `+`/`-`/`*` goes through the checked path: a checksum kept under the boundary by hand, `3037000499 * 3037000498` (the last product that fits), a three-deep accumulation, and the Float cases where `<` decides nothing — `min`/`max` over `nan` and `-0.0`. Cannot overflow on purpose; the failing paths are tests, and the exhaustive sweep is `arithmetic_sweep.py` |
| `dynamic_and_ffi.om` | M38 — `extern` calls in a loop (so the call is not a one-off) and at both `Int` widths, boxed `Any` churned through arrays and maps including the rehash that `remove` forces, a box through a closure and through a generic, 50 file-I/O round trips, and `args`. 5242 allocations, zero live |
| `regex_engine.om` | M37 — one pattern over a long subject, 200 patterns compiled and matched, the results flowing through `map`, `Option`, classes and `for`, and 60 ReDoS bombs of 1000 characters each, which a backtracking engine could not finish even one of. 593,968 allocations, zero live |
| `bitwise.om` | M41 — an xorshift64 PRNG run 50,000 times, every shift distance at 8, 16 and 64 bits *including the ones at and past the width*, a Sieve of Eratosthenes over a `UInt64` bitset (1229 primes below 10000, then every bit cleared again), flags travelling through a `Map`, a closure and string interpolation, and six bitwise identities checked over 20,000 random 64-bit values. Width is the whole risk: a Python `int` has none, so every result has to be reinterpreted at the operand's *static* width or the two runtimes part company |
| `nested_scan.om` | three levels of nesting, everywhere — every loop in it is the innermost of three, and every layer owns a heap value. `break` out of the middle loop, `continue` in the innermost, an early `return` past three live iterables, `?` propagating from the innermost body, `spawn`/`await` at the third level, `??`/`.?`, and the degenerate zero-trip nests |
| `ref_class.om` | the `ref class` spelling (docs/value-types.md), on every path where identity is observable: a second binding, a function parameter, an array element, a map value, a trait method and a managed `String` field. Every assertion is that a mutation through one handle is visible through another, which is what `ref` is *for*. Identical to `class` today on purpose; at the flip it becomes the regression test that `ref` still means sharing. Also uses `ref` as an ordinary variable name in the same file, because it is a contextual keyword |
| `value_class.om` | value types (docs/value-types.md) on every path that can tell a copy from an alias: a second binding, a `mutating` method, a borrowed parameter, a return through the caller's storage, an array element, a map value, `push`, a nested value class copied recursively, a managed `String` field, a reference type holding a value-class field, an enum payload, a loop, and a closure capture. 30 assertions, each one that a mutation through one holder is *not* visible through another. Found the enum-payload divergence on its first run: `At(a)` aliased in the interpreter and copied natively, which nothing in the type system could see |

## What they found

Twelve real bugs, in code that had already shipped and passed every
test. Each now has a regression test in `../tests/test_llvm_codegen.py`
or `../tests/test_ir.py`.

The three async programs found three more, and only one of them was in
the async machinery — which is the argument for writing stress programs
that use a new feature *alongside* everything else rather than on its
own.

**7. An ordinary loop with a `break` did not compile.** `var out = ""`
accumulated in a `while` with an `if ... { break }` was rejected as a
double free — and so was the same shape with an `Array`, a `Map` or a
class instance. Two independent faults in one check, each masking the
next. The verifier treated a `cond_br`'s edge argument as consumed on
*every* path when it is consumed only on the edge that carries it; and
it used dominance to order two consumes of a value that a loop redefines
every iteration. Fixed by asking the question that was actually meant:
can control get from one consume to the other **without creating the
value again**? Nothing to do with async — the async program just
happened to be the first thing written that used the shape.

**8. `spawn f(i)` in a loop captured `i` late, in the interpreter.**
Every task saw the loop's final value, so four spawns of `tag(i)`
printed `t4t4t4t4` where `t0t1t2t3` was meant. `create_task(_eval(call))`
handed over an unstarted coroutine, so the *arguments* were evaluated
inside the child rather than at the spawn. The native backend was right
— `spawn` lowers to a call, and a call evaluates its arguments — which
is how the divergence surfaced. Now evaluated in the spawning task, as
Go specifies for `go f(x)` and as Python's own `create_task(f(x))`
already does.

**9. `Array<Task<T>>` could not be lowered.** The natural way to write
"spawn N tasks, then await them all". `Task<T>` is one machine type
whatever `T` is — the value lives in the coroutine's promise, not in the
task — so it needed one line, not monomorphization.

1. **`for x in [literal]` freed the array after one iteration.** The
   iterable was a `+1` temporary owned by the enclosing *statement*, and
   the first statement in the loop body drained that list. A
   use-after-free with no crash — the loop just stopped early, and a set
   built from six words ended up with one entry. Unreachable from the
   existing examples because every `for` in them iterates a variable or
   a range.

2. **An early `return` out of a `for` loop leaked its iterable.**
   Statement temporaries are released at the end of the statement that
   made them, which a `return` never reaches. The iterable is now
   scope-owned, so every exit path unwinds it.

3. **String ordering (`<`, `>`, `<=`, `>=`) was rejected by the type
   checker**, though both runtimes could already do it — the interpreter
   compares with Python's `<`, and the native backend's `strcmp` is
   three-way, so equality was already paying for ordering. Sorting an
   `Array<String>` is too ordinary a thing to want for that to stay a
   gap.

4. **Passing an owned value across a control edge was not treated as a
   move.** A `while` loop that reassigns an array from a call — radix
   sort's digit passes — looked to OmniIR's verifier like an unconsumed
   value. Crossing into an *owned* block argument transfers ownership,
   exactly as passing to a function that takes ownership does.

5. **SSA construction cached a stale value.** A recursive variable read
   could return a block argument that a *deeper* removal in the same
   recursion had already deleted as trivial. Found by an insertion sort:
   an inner `while` that reads the outer loop's counter without touching
   it.

6. **An `id()`-keyed forwarding table aliased freed objects.** The first
   fix for (5) keyed on `id(arg)`, and a removed block argument is
   unreferenced the moment it leaves its block — so its id was handed
   straight back to the next allocation and the table forwarded an
   unrelated value. Symptoms were nonsense type errors (`'push' doesn't
   support a Int`). Keyed by the object now, which is exact and keeps it
   alive.

## What they found next: M26b-2

When these programs were written, both still leaked, and every leaked
byte was a **String** — strings were the last unmanaged heap type, so
`_concat_strings` produced a buffer nothing freed. `render()` in
`dsa.om` alone accounted for 325 of them.

That was the argument for doing M26b-2 next, and it is now done (ADR
#32): both programs report **zero leaked bytes** on both lowering paths.
Verifying it turned up two more leaks these programs had been hiding —
iterating a `Map` leaked the key snapshot, and the AST tree walk still
had the early-`return`-out-of-a-`for` leak from finding (2) above.

The pattern is worth naming. Each of these programs found bugs, the fix
for those bugs found more, and none of it was reachable from a test
written against a feature. That is what a whole program buys.

## What `nested_scan.om` found

Three more, in the shape that had never been written down: an ordinary
loop nested inside another one. Full analysis in `../../docs/decisions.md`
ADR #40.

**10. A `break` in a nested loop did not compile** whenever the inner
loop read a managed value from an enclosing scope — a class parameter in
the inner bound, a `String` local in the inner body. Four lines of
ordinary code, and the message was an internal verifier error about a
reference that was never taken. `break` leaves the inner loop's step
block unreachable, that block still branches to the header passing
`undef` for every variable it has no definition of, and SSA construction
compared `undef` against the one real value and concluded they
disagreed. The surviving block argument is of managed type, therefore
*owned*, therefore something the verifier demands a release for. `undef`
is the absence of information, not a second value, and is now skipped in
the triviality test exactly as the argument itself is.

**11. `let s = f()?` leaked its String.** `?` handed the `Ok` payload
back at +1 without registering it as a statement temporary, so the `let`
could not claim it and took a second reference of its own. Nothing had
caught it because every `?` in the suite and in `examples/06` returns
`Result<Int, _>`, and an `Int` has no release to skip.

**12. `??` and `.?` had never been lowered natively** — documented since
M6b, working in `omni run`, rejected by `omni build`. Not a bug; a gap
that only a program actually using them would surface. Both are two-arm
matches on `Option`, so after ADR #39 they reuse the `switch` that
already exists.

Worth recording that the leak counter found none of these. The verifier
did, by refusing to compile — and it could only refuse finding 11 once a
`Result` with a *managed* payload existed to refuse. Two oracles, two
disjoint classes of bug.
