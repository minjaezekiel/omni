# Closing the performance gap

`interpreter/benchmarks/crosslang` measured Omni against Rust, Go and
C++ and found three separate problems. This document is the research
behind how to fix each one, and the order to do it in.

The constraints are the project's own: the result has to stay **memory
safe**, stay **as easy as Python for a non-specialist**, scale to large
programs, and be supportable for a long time without breaking everyone's
code. Those rule out several of the obvious answers, which is most of
why this needs writing down rather than just doing.

---

## Summary

| # | Problem | Size | Nature | Status |
|---|---|---|---|---|
| 1 | Every object is a separate heap allocation | **12x** on `rc_escape` | Language design | **Done** — ADR #66 |
| 2 | LLVM's optimiser was switched off | **3.0x** on `sieve` | Correctness bug | **Done** — ADR #65 |
| 3 | Per-element checks block vectorisation | **~5x** on `matrix` | Compiler analysis | After 1 |
| 4 | Escape analysis gives up too early | ~1.5x | Compiler analysis | After 1 |

**Problem 3 replaces what an earlier version of this document said about
`matrix`.** It claimed value types would fix it, on the grounds that
`Array<Array<Int>>` is an array of pointers to refcounted rows. Measuring
it showed otherwise — see below. The claim was wrong, and the correction
matters because it changes what to build.

Problem 1 was the only one that could not be fixed later — **a
value/reference split changes what programs mean**, so it had to land
while breaking changes were still allowed (ADR #14: pre-1.0 permits them
between minor versions). It has since landed: `class` is a value type,
`ref class` is the reference type, and ADR #66 is the decision. The
other two are compiler work that can land at any time.

---

## Problem 1 — value types

### What is wrong

Every `class` in Omni is a reference type with an ARC header, so
`Array<Node>` is 500,000 pointers to 500,000 separately allocated,
individually refcounted objects. Rust's `Vec<Node>` is one buffer with
the objects inline. Measured: **12.4x slower and 5.2x more memory**, with
500,001 allocations against about 19.

Omni cannot express the fast version at all. That is the gap.

### What everyone else does

Every language that is both safe and fast has **two kinds of type, and
makes the cheap one the default**:

- **Swift** — `struct` is a value type, `class` is a reference type with
  ARC. Apple's guidance is to *prefer* structs, and the standard library
  is built that way. Their stated rationale is exactly this: a class
  "requires a heap allocation" where a struct does not, and reference
  semantics additionally cause "unintended sharing of state".
- **Nim** — `object` is a value type "allocated on the stack or inline
  within other data structures"; `ref object` is heap-allocated and
  managed by ARC/ORC. Same split, same default.
- **C#** — `struct` versus `class`, plus `Span<T>` for borrowed inline
  views.
- **Rust** — everything is a value by default; sharing is opt-in
  (`Rc`, `Arc`, `Box`).

The agreement is unusually strong, across languages with very different
memory-management strategies. It is the design.

### What makes it affordable to use

Value semantics alone would make `Array<T>` copy on every assignment,
which is a different performance problem. Both Swift and Nim solve it
the same way: **copy-on-write**. Swift's `String` and `Array` "use
copy-on-write optimizations to maintain efficiency while preserving
value semantics" — the buffer is shared until someone writes, and the
write triggers a copy only when the refcount says the buffer is shared.

Omni already has everything CoW needs: a refcount per allocation and a
`is_unique`-style check is one comparison on it.

### Why this is also a memory-safety win

Counter-intuitively, the fast design is the safer one:

- **A value type cannot form a reference cycle.** Cycles are the one
  thing pure reference counting cannot reclaim, and the reason D5 (a
  backup cycle collector) is on the roadmap at all. Every type that
  becomes a value type is a type that provably needs no collector.
- **No aliasing means no spooky action.** Swift names this directly:
  reference semantics cause "unintended sharing of state". A value type
  passed to a function cannot be mutated behind the caller's back.
- **Fewer allocations is less to get wrong**, and fewer refcount
  operations is less for the optimiser to reason about — which bears
  directly on Problem 2.

### Why it does not cost ease of use

This is the real risk, because "as easy as Python" is the north star and
Python has no visible value/reference distinction.

The resolution the other languages found: **make the default the one
that behaves predictably**, and that is the value type. A beginner who
writes `class Point { x: Int  y: Int }` and passes it around gets
copy semantics, which is what people naively expect — the surprise in
teaching Python is always *"why did my list change?"*, which is
reference semantics leaking. Sharing becomes the thing you ask for.

So the proposal is not "add a hard concept". It is:

```
class Point { x: Int  y: Int }       // a value. Copied. No allocation.
ref class Node { next: Node? }       // a reference. Shared. ARC.
```

with the rule that a type needing identity or a cycle is a `ref class`,
and everything else is not. A beginner never has to type `ref`.

### Honest cost

This is the largest single change left in the language:

- `Array<T>` and `Map<K, V>` must store `T` inline when `T` is a value
  type, which changes their layout, their element access, and their
  ARC behaviour.
- The type checker must know which types are value types and propagate
  it through generics.
- CoW needs a uniqueness check on every mutating container operation.
- Existing programs change meaning. `examples/05_classes_and_traits.om`
  deliberately demonstrates reference semantics (`wounded = hero` then
  mutating through one name) and would need `ref class`.
- Needs a spec chapter, an ADR, and the differential oracle run over the
  whole corpus — a mutation that silently copies where it used to share
  is exactly the bug class the interpreter-as-oracle exists to catch.

It is several milestones, not one. But it is the 12x, and it is the only
item here with a deadline.

---

## Problem 2 — the optimiser (solved)

### What was wrong

`omni build` ran LLVM's pipeline at `speed_level=0`. ADR #36 justified
that on the grounds the pipeline existed only so `async` coroutines got
split — true, and it hid the fact that **raising the level miscompiled
working programs**, so the level could not have been raised anyway.

### The cause, which was not where this document predicted

This document's first version listed four candidates: false `readnone`
attributes, a bad `inbounds` GEP, mismatched lifetime markers, and TBAA.
**None of them was it.** The module simply never declared a target data
layout — `target datalayout = ""` — so LLVM fell back to defaults that
were not this target's, and every size, offset and alignment it computed
was a guess.

`_sizeof` gets a type's size with the GEP-one-past-null trick, which at
level 0 survives as real pointer arithmetic the CPU evaluates correctly
at run time. The moment any optimisation ran, `instcombine` folded it to
a constant **using the module's data layout**, `malloc` got the wrong
number of bytes, and the heap was corrupted.

### What found it

Not reading the IR. Three things pointed away from the cause and one
pointed at it:

- It presented as `stress/map_check_then_insert.om` aborting partway
  through, size-dependent in a way that looked exactly like a
  reallocation bug.
- **AddressSanitizer made it pass**, because ASan's allocator does not
  reuse freed blocks the way the system one does. The sanitizer oracle
  could never have caught it.
- Both `array_push` and `map_set` already reserve before taking a
  pointer, with comments explaining the hazard — so the obvious suspects
  were demonstrably innocent.
- **`clang` compiling the same textual IR at -O1, -O2 and -O3 was always
  correct**, because clang sets the layout from its target. That
  comparison located it in one step: identical IR, right under clang,
  wrong under ours, so the fault was in how we drove LLVM rather than in
  what we handed it.

The general lesson is narrower and more useful than "be careful with
LLVM metadata": **when a compiler and a reference compiler disagree
about the same IR, the difference is in the driver, not the IR.**

### The fix, and what it bought

One line: set the parsed module's data layout from the target machine
before running the pipeline. Set on the *parsed* module rather than the
`ir.Module`, so the textual IR that ~300 codegen tests assert against is
unchanged.

The level is now **2, not 3** — measured, because level 3's extra loop
transforms cost more than they return on this corpus.

| | level 0 | level 2 | gain |
|---|---|---|---|
| `sieve` | 128.4 ms | **42.6 ms** | **3.0x** |
| `word_frequency` | 98.7 ms | 91.7 ms | 1.08x |
| `fib`, `matrix`, `rc_churn`, `rc_escape` | — | — | none |

`sieve` is now **level with Go** and within 1.6x of `cpp-O2`, from 3.8x
behind. And the four that gained nothing are the finding: their gaps are
not optimiser gaps, which is what Problems 1 and 3 are about.

### The process fix, which outlasts the bug

`OMNI_PIPELINE_SPEED_LEVEL` stays as an override, and `verify.py` can be
swept across levels with it. The bug survived because nothing ever
compiled the corpus with LLVM's optimiser on: `verify.py`'s
opt-vs-no-opt oracle compares Omni's *own* IR passes, and both settings
were equally broken. Same shape as ADR #59, #63 and #64 — a documented
belief nobody runs is not a verified property.

## Problem 3 — per-element checks, which is what `matrix` actually needs

### The measurement that corrected this document

`matrix` was attributed to object representation. Building the same
program four ways shows otherwise:

| version | time | isolates |
|---|---|---|
| `cpp-O2`, flat array, unchecked | 10.2 ms | the floor |
| `cpp-O2`, flat array, **Omni's exact semantics** | **20.1 ms** | Omni's safety costs **2.0x** even with a perfect compiler |
| **Omni**, flat `Array<Int>` | **56.9 ms** | Omni's codegen is **2.8x** worse than clang on identical semantics |
| **Omni**, nested `Array<Array<Int>>` | **103.7 ms** | nested representation costs **1.8x** |

The first clue: `cpp-O0` with the *identical* nested representation runs
at 107.5 ms against Omni's 103.7 — the same. C++ gains 8x from `-O2` on
that shape and Omni gains nothing. So representation was never the
problem, and it is the *smallest* of the three contributions.

### LLVM says exactly why

`-Rpass-analysis=loop-vectorize` on Omni's own IR:

```
loop not vectorized: could not determine number of loop iterations
loop not vectorized: value that could not be identified as reduction is used outside the loop
loop not vectorized: control flow cannot be substituted for a select
```

**Omni lowers its own loop counter through overflow-checked arithmetic**,
so LLVM cannot compute the trip count — which kills vectorisation,
unrolling, and hoisting of loop-invariant bound loads. The accumulator
goes through it too, so `acc = acc + …` is not a recognised reduction.
Compiling C++ *with Omni's semantics* reproduces the same three
complaints, which confirms the cause is the semantics as emitted.

Omni's own counters agree: `matrix` performs 372 reference-count
operations in total and **10,368,012 bounds checks**.

### The fix, in order of measured value

**3a — the compiler's own induction variables.** `for k in 0..n` lowers
`k + 1` through checked arithmetic. The compiler generated that counter
and knows its bound, so it can emit plain `add nsw`. Cheapest item with
the largest expected effect: it restores trip counts, and with them
unrolling, LICM and vectorisation eligibility.

**3b — ABCD.** Bodík, Gupta & Sarkar, *"ABCD: Eliminating Array Bounds
Checks on Demand"* (PLDI 2000): a few edges on the SSA value graph plus a
demand-driven traversal over a sparse representation. Reported ~45% of
dynamic bounds checks removed, under 10 analysis steps per check. Omni's
IR is already SSA with block arguments, which is the representation the
algorithm wants.

**3c — overflow checks by the same range analysis.** If `0 ≤ i < n` and
`n ≤ len(a)`, then `i * n + k` provably cannot overflow `i64`.

**3d — reductions.** The residual; hardest, and worth measuring before
building.

### Why no `-Ounchecked` flag, ever

A check is removed **only where it provably cannot fail** — which is
already this project's stated principle: *"the compiler does the proving
… it never hands the obligation to the programmer."*

The research supports that independently. Swift's own forums argue
`-Ounchecked` should **not** remove overflow checks, because treating
overflow as a precondition makes it unsafe even in correct code, and
code built with it *produces different results* from other optimisation
levels. One reported case removed the checks, got vectorisation, and ran
**slower**.

### Why this is the right shape for long-term support

- **Memory safety is strictly preserved** — a removed check is a
  proven-redundant check, and the proof is a graph a test can inspect.
- **No language change, so no migration and no breakage.** Unlike value
  types it has no deadline and no golden-output churn.
- **It helps everything**: `matrix` 10.4M checks, `sieve` 5.9M,
  `array_locals` 900K, `word_frequency` 62K. Value types help only
  programs with classes.
- **It composes with value types** rather than competing.

## Problem 4 — partial escape analysis

### What is wrong

Omni's D4 escape analysis is all-or-nothing: if an object escapes
anywhere, it is heap-allocated everywhere. Go's is stronger. In
`rc_churn`, Go proved all six million objects never escape and
stack-allocated every one; Omni elided 2,000,000 of the 6,000,000.

### The named technique

Stadler, Würthinger and Mössenböck, **"Partial Escape Analysis and
Scalar Replacement for Java"** (CGO 2014), is the paper. Its abstract
diagnoses Omni's exact situation: the "all-or-nothing approach taken by
most Escape Analysis algorithms prevents all these optimizations as soon
as there is one branch where the object escapes."

Their answer is control-flow sensitivity — optimise the branches where
the object does not escape, and materialise it lazily at the point where
it does. Reported results on DaCapo, ScalaDaCapo and SpecJBB2005: up to
**58.5% less allocated memory** and up to **33% faster**.

Graal uses it; HotSpot's C2 still uses a flow-insensitive analysis,
which is the difference between them on allocation-heavy code.

### Why it comes third

Partial escape analysis is a well-understood, self-contained compiler
pass with a reference implementation to compare against, and it does not
change what any program means. That makes it the safest of the three —
and also the one whose benefit shrinks most once Problem 1 lands, because
a value type never needed an allocation to elide in the first place.

Do it after value types, so it is measured against the representation
Omni will actually have.

---

## Order, and why

**Done: the optimiser (Problem 2).** It was first because it was a
correctness bug, it was cheap, and nothing else LLVM-side could matter
until it was fixed. It bought a measured 3.0x on `sieve`.

**Next: value types (Problem 1).** The 12x on `rc_escape`, and the only
item with a deadline — it changes what programs mean, so it has to land
while ADR #14 still permits breaking changes. It also shrinks Problems 3
and 4 as a side effect: fewer heap objects is less for any analysis to
reason about.

**Then: check elimination (Problem 3).** What `matrix` actually needs.
Best of the remaining items on every axis except deadline — no language
change, no annotation, no flag, no migration, so it cannot break anyone
and can land at any time.

**Last: partial escape analysis (Problem 4).** Worth least once value
types land, because an object that was never allocated needs no analysis
to elide it, and best measured against the representation Omni will
actually have.

## What this does not claim

Omni is **not** faster than Rust or C++ today. One of the four problems
is solved and three are not. The measurements in
`interpreter/benchmarks/crosslang` are the record of where it actually
stands; this document is the plan plus one result. Re-run that suite
after each item and the claim either moves or it does not.

This document has now been wrong twice in ways measurement caught: it
predicted the optimiser bug was a metadata problem (it was a missing data
layout), and it attributed `matrix` to object representation (that is the
smallest of three contributions). Both corrections came from building the
thing and measuring it rather than from reasoning about the code, which
is the argument for `crosslang` existing at all.

## Sources

- [ARC Optimization for Swift](https://apple-swift.readthedocs.io/en/latest/ARCOptimization.html) — why lying to LLVM about memory effects breaks later passes
- [LLVM Language Reference](https://llvm.org/docs/LangRef.html) — `noalias`, `!tbaa` and `inbounds` contracts
- LLVM TBAA miscompiles in clang itself: [122537](https://github.com/llvm/llvm-project/issues/122537), [123462](https://github.com/llvm/llvm-project/issues/123462), [54878](https://github.com/llvm/llvm-project/issues/54878)
- [Swift: structs vs classes](https://mad2.pages.mi.hdm-stuttgart.de/28-Swift-Struct-vs-Class.html) and [why prefer a struct](https://instagit.com/apple/swift/swift-struct-vs-class-why.md) — heap-allocation cost, unintended sharing, copy-on-write
- [Nim: objects, refs and destructors](https://nim-lang.org/araq/destructors.html) and [Nim destructors spec](https://docs.w3cub.com/nim/destructors) — the value/reference split under ARC/ORC
- [Stadler et al., *Partial Escape Analysis and Scalar Replacement for Java*, CGO 2014](https://oberon.ssw.jku.at/Research/Papers/Stadler14/Stadler2014-CGO-PEA.pdf) — the named upgrade for D4
- [Bodík, Gupta & Sarkar, *ABCD: Eliminating Array Bounds Checks on Demand*, PLDI 2000](https://www.semanticscholar.org/paper/ABCD:-eliminating-array-bounds-checks-on-demand-Bod%C3%ADk-Gupta/183518231e3f4beb1dbe2f52a87a1a8cbcf1dd92) — the named technique for Problem 3
- [Swift: `-Ounchecked` should not remove overflow checks](https://forums.swift.org/t/retain-overflow-checks-when-compiled-with-ounchecked/54450) and [it changes results](https://forums.swift.org/t/associative-arithmetic-operation-order-matters-in-swift/66571) — why Omni will not have such a flag
- [Auto-vectorization in LLVM](https://llvm.org/docs/Vectorizers.html) — `-Rpass-analysis=loop-vectorize`, which is how the `matrix` cause was identified
- [Current state of JVM escape analysis](https://www.jfokus.se/jfokus20-preso/Current-state-of-JVM-Escape-Analysis-and-downstream-optimizations.pdf) — flow-insensitive C2 versus Graal's PEA

## Corrected: D4's escape analysis does promote, and the measurement that said otherwise was broken

An earlier version of this section reported that `ir/opt.py`'s escape
analysis promoted **nothing** across the corpus — zero `stack` and zero
`inert` markings, including in `escape_locals.om`, which exists to
exercise it. That claim was wrong, and the way it was wrong is worth
keeping.

`optimize_module` is called from `compile_typed_program`, **not** from
`lower_program`. The measurement lowered each program and then counted
the attributes, so the pass it was measuring had never run. Every number
in it was zero because nothing had been asked to do anything.

Measured again with the pass actually run, over 55 programs:

| | count |
|---|---|
| objects stack-promoted (`stack`) | **40** |
| objects marked `inert` | **18** |

`dsa_graphs.om` alone promotes 11 and marks 9. So D4 works, and the
question that section raised — whether the pass still earns its
complexity now that LLVM's own pipeline is on — does not arise.

**The correction also strengthens a guard added for value types.** ADR
#66 declined to mark a *value* class `inert`, and described that guard as
correct but unreachable on the strength of this bad measurement. It is
reachable: the guard declines **8 real value classes** across the corpus,
including `rc_churn.om`'s `Pair` and `escape_locals.om`'s `Point`. Without
it those eight would have had their `drop`s erased and their results
marked TRIVIAL, which makes `_as_owned` skip the `dup` — an alias in the
compiled program where the interpreter copies.

The lesson, which is the same one ADR #65 recorded about the optimiser
and #63 about Linux: **a measurement that reports zero deserves the same
scrutiny as one that reports a win.** A pass that does nothing and a
harness that never ran the pass produce identical numbers, and only one
of them is a finding.

## 3a, measured: the loop counter was not the blocker

The plan for check elimination opened with the induction variable, on the
hypothesis that a counted loop's own `+ 1` going through
overflow-checked arithmetic was what made LLVM report *"could not
determine number of loop iterations"* — and that fixing it would restore
trip counts, and with them unrolling, LICM of the bound load, and
vectorisation eligibility. It was called the "cheapest item with the
largest expected effect".

**It is cheap. The effect is zero.** The change is in and is sound: a
counted loop's increment now carries `no_overflow` and lowers to
`add nsw` rather than a call to `omni.int.add`. The proof is total — the
increment runs only when `index < limit` held, so `index + 1 <= limit`,
which is a representable `Int`, and the counter is a compiler-generated
SSA variable written at exactly two places, so no program can invalidate
the premise.

What it bought, measured rather than predicted:

| measurement | before 3a | after 3a |
|---|---|---|
| `matrix`, `-Rpass-analysis=loop-vectorize` complaints | 4 trip-count, 3 instruction, 2 reduction, 2 control-flow, 2 call | **byte-identical** |
| loops newly vectorised anywhere | — | **none** |
| `bounds_checks` on any benchmark | — | **unchanged** |

### Why the hypothesis was wrong

Isolating it with single-loop kernels:

| loop body | trip count computable? |
|---|---|
| `t = t + 1` | **yes** |
| `t = t + i` | no |
| `t = a[i]` | yes |
| `a[i] = i` | no |

So a *pure* counted loop does become fully countable — that part of the
change works, and is visible. But any loop whose body contains a check
that can fail is still not countable, and that is nearly every loop worth
vectorising. Reading the optimised IR shows why: the overflow path
expands inline to **two `malloc`s and a `snprintf`** building the panic
message, inside the loop body. The blocker is the checks in the *body*,
not the counter in the step.

### What this means for the rest of Part 3

3a is a prerequisite rather than a win, and it is worth keeping on those
terms: it gives LLVM strictly more information, it costs a call per
iteration less, and the loops it does unblock are exactly the ones later
steps will leave check-free. But the `matrix` number does not move until
the per-element checks go, which is **3b (ABCD)** — the constraint graph
and the demand-driven analysis. That was always the plan's largest item;
what changed is that it is now also the *first* one that can pay.

Recorded here rather than quietly dropped, because ADR #30 requires
before-and-after numbers for an optimisation milestone, and a measurement
that contradicts the plan is the one most worth writing down.

## The answer was not check elimination: it was letting LLVM see the check

`matrix` was the worst result in the cross-language suite and Part 3 of
the plan existed to fix it, by eliminating bounds checks with ABCD. The
measured cause turned out to be somewhere else entirely, and the fix
removes **no checks at all**.

### What the innermost loop was actually doing

Reading the `-O2` IR of `multiply`'s innermost loop:

```
for.body2:
  %.25 = tail call fastcc ptr @omni.array.get.p.Array_i64(%.1, i)
  %.26 = tail call fastcc i64 @omni.array.get.i64(%.25, k)
  %.27 = tail call fastcc ptr @omni.array.get.p.Array_i64(%.2, k)
  %.28 = tail call fastcc i64 @omni.array.get.i64(%.27, j)
  ...
```

**Four un-inlined calls per iteration.** LLVM declined to inline
`omni.array.get` because the bounds check's *message* was built inside
it: four concatenations, two integer formatters, a `malloc` each and a
`strcpy`/`strcat` pair — about 123 instructions around a 3-instruction
hot path, far past any inlining cost model.

That single fact cost four separate things:

1. the bounds check was invisible to LLVM, so it could not be hoisted or
   eliminated — the thing ABCD was going to be written to do;
2. `x[i]` could not be recognised as loop-invariant, so LICM could not
   lift it out of the `k` loop;
3. the loop could not be vectorised, because a call may do anything;
4. every element access paid call overhead.

### The fix

Move the message into `omni.array.oob(index, length)`, a `cold noreturn`
helper. The check becomes a compare and a branch to it; the accessor
drops from ~140 lines to 19; LLVM inlines it unprompted, and all four of
the above recover. `x[i]`'s lookup now appears in a loop preheader, which
is LICM doing exactly what it could not do through an opaque call.

Measured **interleaved** A/B on prebuilt binaries — sequential runs had
already produced two false readings in this work, and they inflated
`sieve`'s regression below to 12–21% when it is 6.3%:

| benchmark | before | after | change |
|---|---|---|---|
| `matrix` (crosslang, SCALE 60) | 147.0 ms | **27.1 ms** | **−81.6%** |
| `matrix` (suite, SCALE 12) | 36.3 ms | **10.7 ms** | −70.5% |
| `array_locals` | 11.0 ms | 8.6 ms | −22% |
| `containers` | 31.5 ms | 29.6 ms | −6% |
| `word_frequency` | 19.8 ms | 19.6 ms | flat |
| `sieve` | 16.5 ms | 17.6 ms | **+6.3%** |

**No bounds check is removed.** Every one still executes and the
`bounds_checks` counter is byte-identical — `sieve` 5,861,540,
`word_frequency` 62,000 — as is every other counter. The safety property
is untouched; what changed is that the optimiser can now see what it was
previously hiding behind a call.

### Where that leaves the cross-language standing

| benchmark | omni | go | rust-O3 | cpp-O2 |
|---|---|---|---|---|
| `rc_escape` | **8.8** | 62.4 | 95.4 | 97.4 |
| `rc_churn` | 12.2 | **8.5** | 539.8 | 623.8 |
| `matrix` | 24.0 | 23.5 | 18.6 | **12.5** |
| `sieve` | 50.0 | 49.6 | 41.6 | **32.4** |
| `fib` | 50.5 | 35.1 | 24.9 | **22.7** |
| `word_frequency` | 100.3 | **31.6** | 49.7 | 43.9 |

`matrix` went from roughly 9x of `cpp-O2` to **1.9x**, and Omni now
matches Go on it (24.0 against 23.5) and on `sieve` (50.0 against 49.6).
With value types, `rc_escape` and `rc_churn` are **11x and 51x faster
than Rust and C++**, which hold those graphs in `Rc`/`shared_ptr`.

The two remaining gaps are honest ones and neither is about checks:
`fib` is call-overhead bound, as predicted, and untouched by any of this;
`word_frequency` is now the worst and has not been investigated.

> **These are the figures as of that work.** `word_frequency` was then
> taken apart — see the section below — and the current table is at the
> end of this document.

### Two smaller results from the same work

**The obvious micro-optimisation was wrong.** Replacing
`index < 0 || index >= length` with the single unsigned compare
`index >=u length` made **every** benchmark slower — `matrix` 27.8 → 35.5
ms. The two signed comparisons hand LLVM `index >= 0` as a separate fact
it uses for range analysis; fusing them hides it. Reverted, and pinned by
a test, because it is exactly the change someone will make again.

**`sieve`'s +6.3% is unexplained.** Both versions have the accessor
inlined and the new code is *smaller* (600 lines against 742), so it is
not bloat. Shipped as a measured regression rather than with a cause
invented for it.

### What this says about ABCD

ABCD would have removed about half of `matrix`'s checks for a constraint
graph and a demand-driven analysis. This removes none of them and is 5.4x
faster, because the cost was never the checks — it was their opacity. And
it substantially *subsumes* the plan's 3b: now that LLVM can see the
checks, it does its own hoisting and elimination, which is what the LICM
of `x[i]` demonstrates. Whether a dedicated range analysis is still worth
building is now an open question with a much smaller prize, and should be
re-measured before anyone starts.

## `word_frequency` was two allocations per character, and every `+` carried a panic message

This is the item the section above left open: *"`word_frequency` is now
the worst at 2.3x and has not been investigated."* Full write-up in ADR
#68; the measurements are here.

### Bisection first

Deleting the program's phases one at a time put **98.6 ms of 108.1 ms
inside `split`**. The map counting and the hand-written selection sort —
the parts that look expensive — were noise. Inside `split`, the
instrumented counters said the rest: **756,000 allocations for 292,000
character iterations.** About 2.6 per character.

Both causes were in `s[i]`:

1. **`string_char_at` allocated.** Every index returned a freshly
   `malloc`ed length-1 String, and the idiom reads it twice —
   `if s[i] == sep { … } else { acc = acc + s[i] }`.
2. **Concatenation was quadratic twice over.** `string_alloc` leaves the
   length as a sentinel by design, so every concatenation left its result
   unmeasured and the *next* one `strlen`ed it — the shape M42 removed
   from `len(s)`, one level up. Then `strcat` scanned the destination to
   find its end, a second O(n) pass over bytes the same code had just
   sized.

### What the literature says to do about (1)

The languages divide by what their index *returns*, and the division is
clean:

| | `s[i]` yields | allocates? |
|---|---|---|
| Rust `as_bytes()[i]`, Go `s[i]`, Java `charAt` | a scalar | no — nothing to allocate |
| CPython, V8 | a string | no — **interned** (latin-1 singletons; a single-character string cache) |
| Omni, before this | a string | **yes, every time** |

Omni's `s[i]` is a `String` and changing that would break every program
using it, so Omni belongs in the middle row, and the middle row interns.

It also needed no new runtime mechanism, which is the strongest argument
for it: a string *literal* here is already a static
`{ i64 len, header, bytes }` born with an immortal refcount. The table is
256 entries of that exact layout, so every existing retain, release,
`len`, compare and print path works on an interned byte unchanged.

### The third cause, which was not being looked for

Re-measuring showed **`matrix` 14% slower**, which string work cannot
cause. Its hot-loop IR was identical, so the disassembly was next: the
innermost loop had grown two bytes (register allocation picked `%r12`,
whose `0x10(%r12)` addressing needs a SIB byte) and had moved from a
64-byte-aligned start to offset 16, straddling a fetch boundary.

The register pressure came from `_multiply` carrying **four inline copies
of an arithmetic overflow message builder**. `omni.int.multiply`,
`omni.int.add` and their sized and division siblings are `alwaysinline`,
and `alwaysinline` ignores the cost model — so unlike the array accessor
in the section above, nothing pushed back. The message was not
*discouraging* inlining; it was being forced into every `+`, `-` and `*`
in every program, around 130 instructions apiece.

Moved behind one shared `cold noreturn` helper. **This is the same
finding as the section above, at its sibling site and the more common
one.**

### Results

Interleaved A/B on prebuilt binaries with **the order of each pair
shuffled**. Fixed alternation removes machine drift but leaves an order
effect, and that alone produced a spurious +7.6% on `containers` and
+2.1% on `sieve` in the first pass. Median and min are both given:
disagreement in sign means noise.

| benchmark | before | after | median | min |
|---|---|---|---|---|
| `string_scan` | 75.3 ms | **36.0 ms** | **−52.2%** | −52.7% |
| `word_frequency` | 14.8 ms | **9.5 ms** | **−35.4%** | −37.4% |
| `escape_locals` | 6.4 ms | **5.2 ms** | −19.2% | −18.8% |
| `array_locals` | 6.3 ms | **5.7 ms** | −9.5% | −11.3% |
| `sieve` | 14.0 ms | 13.3 ms | −5.4% | +4.1% |
| `rc_churn` | 17.5 ms | 16.7 ms | −4.6% | −3.3% |
| `containers` | 23.1 ms | 22.7 ms | −1.5% | −2.1% |
| `matrix` | 8.19 ms | 8.20 ms | +0.1% | +0.1% |

Thirty-one shuffled pairs each. `matrix` is neutral to within 0.1%.
`array_locals` and `escape_locals` gain from the overflow fix alone —
neither touches a string. `sieve`'s median and min disagree in sign, so
it is reported as roughly flat.

Allocation counters, which are the actual regression oracle:

| benchmark | before | after |
|---|---|---|
| `string_scan` | 604,998 | **5,000** |
| `word_frequency` | 76,400 | **24,400** |
| `matrix` | 122 | 122 |
| `sieve` | 20 | 20 |

**No check was removed.** `matrix`'s `bounds_checks` is still exactly
10,368,012 and `sieve`'s 5,861,540; `alloc == free` on both sides
everywhere. The eight overflow panic paths match the previous compiler
message-for-message and exit-code-for-exit-code.

### Immortal is not the same as balanced

The first version of the table handed its entry out **without a
retain**, reasoning that an immortal count needs none. `release`
decrements unconditionally — there is no immortality check, because ADR
#32 measured a branch in `retain`/`release` at +10.9% and rejected it —
so an immortal count is a head start, not an exemption, and survives
only while retains and releases pair up.

A literal's do; nothing hands one out per operation. An interned byte is
handed out once per `s[i]` and released by the caller, so every index was
a net **−1**. The counters said it: `string_scan` went from 604,998
allocations and 1 retain to 5,000 allocations and **still 1 retain**,
against 605,000 releases. At 2**30 that is about a billion indexes of one
byte before `release` reaches zero and calls `free` on a `__DATA`
address — roughly ten minutes of scanning.

Verified by shrinking the constant until the drift arrived in a short
run: a 50,000-index loop aborts inside `free`, and with the retain
restored the same build prints the right answer. CPython's `Py_INCREF`
on the cached singleton is the same fix.

The retain costs an atomic increment per index: `string_scan` −52.7% →
−52.2%, `word_frequency` −37.4% → −35.4%. The tables above include it.

**A counter that does not move is evidence too** — `retain` staying at 1
while `alloc` fell by 600,000 was the entire bug, sitting in output
already being collected.

### `sieve`'s unexplained +6.3% has partly resolved itself

The section above shipped `sieve` as a measured regression with no cause.
It now reads **−2.4%** against the same baseline. The overflow-message
fix is the plausible reason — `sieve` is an arithmetic inner loop and its
`+` operations each carried a copy of the builder — but that is an
inference from a benchmark moving in the right direction, not a measured
attribution, and it is recorded as such.

### The cross-language standing after this work

| benchmark | omni before | **omni after** | go | rust-O3 | cpp-O2 |
|---|---|---|---|---|---|
| `rc_escape` | 8.8 | **8.7** | 50.3 | 86.3 | 87.2 |
| `rc_churn` | 12.2 | **6.2** | 7.6 | 528.0 | 615.5 |
| `matrix` | 24.0 | **22.1** | 20.1 | 17.0 | **11.8** |
| `sieve` | 50.0 | **39.8** | 44.7 | 36.3 | **27.6** |
| `fib` | 50.5 | **27.2** | 31.8 | 21.1 | **20.2** |
| `word_frequency` | 100.3 | **47.6** | **27.6** | 47.9 | 41.7 |

`word_frequency` was the worst result in the suite. It is now **1.7x Go,
0.90x rust-O3 and 0.85x cpp-O2** — faster than both systems compilers on
the same program, with the remaining gap to Go alone.

Omni is fastest or tied on `rc_escape` and `rc_churn`, ahead of Go on
`sieve` and `fib`, and level on `matrix`. The honest remaining gaps are
`matrix` and `sieve` against C++ — 1.9x and 1.4x, which is the 2.0x
safety floor measured earlier in this document — and `word_frequency`
against Go, which has not been decomposed. **Decomposed in the next
section**, which took it to 1.39x Go.

Nine runs, medians, the `omni` column at the default pipeline level.

### A number that was reported at the wrong scale

The first write-up of this work said `word_frequency` 115.5 → 56.3 ms,
**−51.2%**. Those timings were taken with the benchmark's `SCALE`
temporarily raised about tenfold to get a clean signal; the committed
scale is 400. The honest figure at the real scale is **−37.0%**.
`string_scan` was unaffected — it has no `SCALE` line.

Recorded rather than quietly fixed, because it is the same failure mode
as the escape-analysis zero further up this document: a number produced
by a harness configured differently from the thing being reported on.
**The scale a measurement was taken at is part of the measurement.**

## `acc = acc + piece` was quadratic — the exponent, not the constant

The section above closed with *"`word_frequency` against Go, which has
not been decomposed."* This is that. Full write-up in ADR #73.

### Decomposed by deletion, before anything was changed

Each phase removed in turn and the program rebuilt. Startup (4.37 ms)
subtracted from every row:

| phase | net ms | share |
|---|---|---|
| the loop and `len(source)` | 0.3 | 1% |
| `source[i]` and `== sep` | 4.1 | 10% |
| **`current = current + source[i]`** | **18.2** | **46%** |
| `push(parts, current)` | 3.3 | 8% |
| map counting, 15 words | 7.6 | 19% |
| the selection sort's 110 map lookups per round | 5.5 | 14% |

Concatenation is nearly half the program: 288,000 of them at 63 ns
each, which is an allocator cost. The suspicion had been on the map —
`Map<String, Int>` hashes a key on every lookup — and the map is a third
of the program across two phases, but FNV-1a over a three-letter key is
not what was wrong.

### What was wrong

`acc = acc + piece` allocated a new buffer and copied the **whole
accumulator** into it, every time round the loop. Building `n` bytes
copies `n²/2`. M42 made `len(s)` O(1); ADR #68 stopped each
concatenation rescanning its own result. Both removed *rescanning* and
left the copying, which is the larger half — three rounds of work on
this benchmark had reduced the constant without touching the exponent.

### The fix, and the two checks that make it safe

`s = s + piece` on a local now hands the accumulator's `+1` to the
runtime, which appends into that buffer when the strong count is exactly
1 (`Arc::get_mut`'s check, with `acquire` ordering because the count is
atomic) and the allocation is already big enough — as the allocator
itself reports, via `malloc_size`/`malloc_usable_size`, so **no String
grew a capacity field**. A literal is excluded by the same check with no
second test: it is born immortal, which is not 1.

A reallocation doubles the headroom, which is what changes the exponent:

| appends | allocations before | after |
|---|---|---|
| 200 | 200 | **5** |
| 400 | 400 | **6** |
| 800 | 800 | **7** |

### Results

| | before | after |
|---|---|---|
| `word_frequency` wall | 53.94 ms | **36.24 ms** (−32.8%) |
| vs Go (26.16 ms) | 1.70x | **1.39x** |
| vs rust-O3 (41.05 ms) | 1.10x | **0.88x** |
| vs cpp-O2 (35.68 ms) | 1.29x | **1.02x** |
| allocations | 24,400 | **7,200** (−70.5%) |
| RC operations | 203,203 | **186,003** (−8.5%) |
| peak RSS | 564 KB | 584 KB (+3.5%) |

The accumulation phase alone goes 25.6 ms → 10.6 ms net, **−59%**.
`word_frequency` is now level with C++ at `-O2`, ahead of Rust at `-O3`,
and 1.39x Go on a program dominated by its map and its allocator.

**The +3.5% RSS is the over-allocation and it is the trade** — 20 KB for
the exponent. `fib`, `sieve`, `matrix`, `rc_churn` and `rc_escape` are
unmoved, and the evidence is their *counters*, which are byte-identical;
three of their second-level figures moved 5–7% in the noisy direction in
the same pass, on a machine that was also running a full build. The
counters are exact and `--compare` gates on those for that reason.

A top-level `var` accumulator is deliberately **not** optimised: a
global can be read by any function, including one on another thread, and
the refcount check catches a held reference but not a borrowed read in
flight. The loops that matter are locals.
