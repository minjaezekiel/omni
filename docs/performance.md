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

| # | Problem | Size | Nature | When |
|---|---|---|---|---|
| 1 | Every object is a separate heap allocation | **12x** | Language design | **Now, before 1.0** |
| 2 | LLVM's optimiser miscompiles, so it is switched off | 3x | Correctness bug | Now |
| 3 | Escape analysis gives up too early | ~1.5x | Compiler analysis | After 1 and 2 |

Problem 1 is the only one that cannot be fixed later. The other two are
compiler work that can land at any time; **a value/reference split
changes what programs mean**, so it has to happen while breaking changes
are still allowed (ADR #14: pre-1.0 permits them between minor
versions).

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

## Problem 2 — the miscompile

### What is wrong

Raising LLVM's optimisation level above 0 breaks working programs.
Reproduced in 30 lines as `interpreter/stress/map_check_then_insert.om`,
pinned by `tests/test_optimiser_miscompile.py`.

What bisection established:

- It needs a map `has` followed by an insert of the same key, **and** an
  array grown in the same loop. Remove any one and it passes.
- Size-dependent: correct at 4 nodes, broken from 20 — the signature of
  a reallocation.
- `frontier[head]` reads garbage, the same garbage value every run, so
  it is deterministic rather than a race.
- Not the `for ... in` lowering: an indexed `while` fails identically.
- **AddressSanitizer makes it pass.** ASan's allocator does not reuse
  freed blocks the way the system one does, so the bug is a stale
  pointer or a premature free and the sanitizer hides it. This also
  means the ASan oracle cannot be the one that catches it.
- `array_push` reserves before loading `data`, and `map_set` reserves
  before probing for a slot — both runtime primitives already handle the
  reallocation hazard correctly, with comments saying so. The fault is
  above them, in what the lowering claims.

### What the literature says to check

Swift's ARC design notes make the general point sharply: marking runtime
calls as not touching memory "is misleading, since they write memory",
and doing it forces every later optimisation to be wrong in the same
direction. The checks, in the order they are cheapest to make:

1. **Attributes that claim too much.** Omni currently adds only
   `alwaysinline` and `noreturn`, so it is *not* making a false
   `readnone`/`readonly` claim — that is already ruled out, and is worth
   keeping ruled out.
2. **`inbounds` on a GEP that is not.** LLVM treats an out-of-bounds
   `inbounds` GEP as undefined behaviour and may delete the code around
   it. The runtime uses `inbounds=True` throughout; the ARC header sits
   *behind* the payload, so any header access is a negative offset from
   the object pointer, which is exactly where an `inbounds` claim is
   easy to get wrong.
3. **Lifetime intrinsics versus real lifetimes.** D4b stack-promotes
   non-escaping objects into entry-block allocas. If a promoted object's
   lifetime markers do not cover every use, LLVM is entitled to reuse
   the slot.
4. **TBAA, if any is ever added.** LLVM's reference is explicit: "if
   memory accesses alias even though they are noalias according to
   `!tbaa` metadata, the behavior is undefined." Adding TBAA to a
   refcounted runtime is a known source of exactly this failure mode
   (LLVM issues 122537, 123462, 54878 are all TBAA-driven miscompiles in
   clang itself).

### The process fix, which matters more than the bug

The bug survived because **nothing ever compiled the corpus with the
optimiser on.** `verify.py`'s oracle 2 compares optimised against
unoptimised output — but that is Omni's *own* IR passes, not LLVM's
level, and both settings were equally broken here.

So the durable fix is to put `OMNI_PIPELINE_SPEED_LEVEL` into the
verification matrix as a reported, non-gating column, so that progress on
this is visible and a regression is impossible once it is fixed. That is
the same lesson as ADR #59, #63 and #64: a documented belief that nobody
runs is not a verified property.

---

## Problem 3 — partial escape analysis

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

1. **Value types** — the 12x, the only one with a deadline, and it
   shrinks problems 2 and 3 as a side effect (fewer allocations, fewer
   refcount operations, fewer objects for the optimiser to mis-analyse).
2. **The miscompile** — a correctness bug worth fixing on its own terms,
   releasing a measured 3x on arithmetic code, plus the process change so
   it cannot come back.
3. **Partial escape analysis** — biggest win per unit of risk, but worth
   least once 1 is done, and best measured against the final
   representation.

Then the smaller items already on the roadmap: bounds-check elimination
(D9/ABCD) and reference-count elision (D3), both of which get easier when
there are fewer heap objects to reason about.

## What this does not claim

Omni is **not** faster than Rust or C++ today, and none of this work is
finished. The measurements in `interpreter/benchmarks/crosslang` are the
record of where it actually stands; this document is the plan, not the
result. Re-run that suite after each item and the claim either moves or
it does not.

## Sources

- [ARC Optimization for Swift](https://apple-swift.readthedocs.io/en/latest/ARCOptimization.html) — why lying to LLVM about memory effects breaks later passes
- [LLVM Language Reference](https://llvm.org/docs/LangRef.html) — `noalias`, `!tbaa` and `inbounds` contracts
- LLVM TBAA miscompiles in clang itself: [122537](https://github.com/llvm/llvm-project/issues/122537), [123462](https://github.com/llvm/llvm-project/issues/123462), [54878](https://github.com/llvm/llvm-project/issues/54878)
- [Swift: structs vs classes](https://mad2.pages.mi.hdm-stuttgart.de/28-Swift-Struct-vs-Class.html) and [why prefer a struct](https://instagit.com/apple/swift/swift-struct-vs-class-why.md) — heap-allocation cost, unintended sharing, copy-on-write
- [Nim: objects, refs and destructors](https://nim-lang.org/araq/destructors.html) and [Nim destructors spec](https://docs.w3cub.com/nim/destructors) — the value/reference split under ARC/ORC
- [Stadler et al., *Partial Escape Analysis and Scalar Replacement for Java*, CGO 2014](https://oberon.ssw.jku.at/Research/Papers/Stadler14/Stadler2014-CGO-PEA.pdf) — the named upgrade for D4
- [Current state of JVM escape analysis](https://www.jfokus.se/jfokus20-preso/Current-state-of-JVM-Escape-Analysis-and-downstream-optimizations.pdf) — flow-insensitive C2 versus Graal's PEA
