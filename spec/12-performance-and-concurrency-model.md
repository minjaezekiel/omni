# 12 — Performance and Concurrency Model

**Status: design, not yet implemented.** Nothing in this file exists in
`../interpreter/` today. It is written *before* the implementing
milestones (see [../docs/roadmap.md](../docs/roadmap.md)) rather than
after, because the decisions here are load-bearing for the whole
language and cannot be retrofitted — in particular, a memory model has
to exist before threads do, not after.

Files [04-memory-model-arc.md](./04-memory-model-arc.md) and
[06-concurrency.md](./06-concurrency.md) describe what is *built*: ARC
retain/release rules, and structured `async`/`await`/`spawn` running
cooperatively on one thread. This file describes what has to be added
for Omni's stated goal — as simple as Python, as safe and efficient as
or more than Rust and C++ — to actually hold when native threads and a
real optimizer arrive.

---

## 1. The organizing principle

Rust's bargain is *prove it, or be rejected*. Python's is *never prove
anything*. Omni has been implicitly promising the outcomes of both
without stating the mechanism that reconciles them. It is this:

> **The compiler does the proving. Where the proof succeeds, Omni
> optimizes to Rust-class code. Where it fails, Omni falls back to a
> safe dynamic mechanism and keeps compiling — it never hands the
> obligation to the programmer.**

*Optimization, not obligation.* Every design in this file is an instance
of it:

- Ownership and lifetimes are **inferred**, never written, and the
  fallback for "cannot prove" is a reference count — not a compile
  error.
- Regions and capabilities (§4) are **inferred**, and the fallback for
  "cannot prove isolation" is a checked dynamic failure with an
  explainable message — not a rejected program.
- Reference-count operations are **elided** where provably unnecessary,
  and kept where not.
- Bounds checks are **eliminated** where the index is provably in range,
  and kept where not. Safety is never traded away for speed; it is made
  free where it can be proved free.

Annotations exist only as an opt-in way to convert a dynamic check into
a static guarantee — exactly how type annotations already work in Omni,
where inference is the default and writing a type is a choice.

The corollary is a rule for reading the rest of this document: **any
design that makes a program's correctness depend on the programmer
having written an annotation is wrong for Omni.** That is why `weak` and
`unowned` must become optimizations rather than obligations (§3.3), and
why the capability lattice in §4 is inferred rather than declared.

---

## 2. The compilation pipeline this requires

The front end used to compute types and discard them
(`TypeChecker.check_program()` returned `None`), and
`../interpreter/omnilang/llvm_codegen.py` walked the raw AST straight to
LLVM, re-deriving what it needed from LLVM value types.

Every technique in §3 and §4 — reference-count elision, escape analysis,
bounds-check elimination, region and capability inference — is a
dataflow analysis over SSA form. None of them can be expressed as a tree
walk. So the pipeline becomes:

```
source -> lexer -> parser -> type checker -> OmniIR -> analyses -> LLVM IR -> object
                                  |             |
                          types are kept   ownership is explicit
```

**OmniIR** is a typed, ownership-annotated SSA intermediate
representation, in `../interpreter/omnilang/ir/`. It mirrors Swift's
SIL/OSSA, which exists for precisely this reason — ARC optimization is
not possible unless ownership is a first-class property of the IR.

Its shape, and the reasoning, are recorded in `../docs/decisions.md`
ADR #31; the four points that matter to everything downstream:

- **Block arguments, not phi nodes.** Both the control edge and the
  values crossing it live in the branch. A phi has no natural place to
  say whether an incoming value was owned or borrowed; a block argument
  is an ordinary value with an ownership kind.
- **`dup` and `drop` are instructions**, and `dup` *produces* a value
  (as OSSA's `copy_value` does) rather than merely bumping a counter —
  otherwise turning a borrowed value into an owned one is inexpressible.
  `dup` has no side effects, so an unused one is dead code; `drop` does,
  because it can run a destructor.
- **Types are language types**, not machine types. `Array<Int>` and
  `Array<Any>` are the same pointer once lowered, and an escape analysis
  needs the difference.
- **SSA is constructed directly** (Braun et al., CC 2013) with no stack
  slots and no `mem2reg`, because Omni has no address-of operator, no
  reference parameters and no by-reference capture — so every local is
  promotable and the memory round trip would only have to be undone.

A verifier enforces the invariants, including the one that costs a
use-after-free when it is wrong: every owned value is consumed exactly
once on every path. Two drops in different arms of an `if` are correct;
two in sequence are a double free. The difference is whether one
consuming use dominates the other, so the check runs against the
dominator tree rather than a count.

Introducing OmniIR must change nothing observable: same output, same
diagnostics, same tests.

---

## 3. Memory: what "efficient" requires

### 3.1 Reference counting is the fallback, not the plan

Omni's ARC today emits a retain or release at *every* binding,
reassignment, field store, container insert and scope exit. That is
correct (see ADR #29) and is the right starting point, but naive
reference counting is the slow path, and shipping only the slow path
would make the slogan false.

Three published results define the target:

- **Perceus** (Reinking, Xie, de Moura, Leijen — PLDI 2021) derives
  *precise* reference counting from an ownership-passing discipline,
  then adds **reuse analysis**: when a constructor's operand is provably
  unique, its memory is reused in place instead of being freed and
  reallocated. Koka reaches throughput competitive with tracing
  collectors this way, and the technique enables writing genuinely
  in-place algorithms in a purely functional style.
- **Lobster** removes roughly **95% of reference-count operations at
  compile time** through lifetime analysis. Nim adopted the same
  algorithm for `--mm:arc`.
- **Swift's ARC optimizer** shows the industrial form: *RC identity*
  (which SSA values denote the same counted object) plus OSSA borrow
  scopes, so a borrowed value needs no retain at all.

**Omni's plan:** ownership-passing on OmniIR with explicit `dup`/`drop`,
then elision by lifetime analysis, then reuse analysis. The success
metric is *reference-count operations per allocation*, tracked as a
benchmark number rather than asserted.

**Where that stands (D3a, ADR #57).** The first elision pass is in
`interpreter/omnilang/ir/opt.py` and implements Perceus's central claim:
a last use that is a `drop` is a *move*, not a copy. Where a value's
only uses are `dup`s and one `drop`, both are deleted and the consuming
instruction takes over the original's +1. `rc_churn` went from 3.000
reference-count operations per allocation to **1.667**, with every
retain in the program gone.

Two constraints fell out of doing it, and both are normative for the
steps that follow:

- **Taking ownership and letting go of it are different operations.** A
  consumer that stores a +1 somewhere outliving it (`class_new`, `ret`,
  an owned block argument) can be forwarded into; one that releases it
  (`drop`, `weak_store`) cannot, because forwarding moves the object's
  death earlier. `OpcodeInfo.releases` records which is which.
- **A `weak` reference observes an object's liveness without naming it.**
  So no elision may move a release earlier than the program wrote it
  unless it can show that release never freed anything. Counting uses
  proves a count stays off zero; it says nothing about *when* it reaches
  zero, and the two are separate obligations.

### 3.2 The cheapest object is the one never heap-allocated

Every class instance, array and map is currently a `malloc`. Most of
them do not escape the function that built them.

- **Escape analysis** (connection-graph analysis; and *partial* escape
  analysis, which handles objects that escape on only some paths) lets a
  non-escaping object be **stack-allocated**, or removed entirely by
  **scalar replacement** — the object never exists, only its fields, in
  registers.
- **Region inference** (Tofte–Talpin) generalizes this to bulk
  lifetimes: allocate into a region, free the whole region at once. That
  is also the allocation strategy the concurrency model in §4 wants
  anyway, which is why the two are designed together rather than
  separately.

A non-escaping object should cost *zero*.

**Where that stands (D4a, ADR #58).** A `class_new` whose result
provably never leaves its frame is an `alloca` rather than a `malloc`,
and where nothing inside it is managed it carries no reference count
either. `escape_locals` — half a million objects built, read and
discarded in a loop — went from 500,000 allocations and 500,000
reference-count operations to **zero of each**, and ran 69% faster. The
sentence above is met literally for that shape, not approached.

Two rules this establishes, both normative for the rest of the phase:

- **A promoted object is still a reference-counted object.** Its header
  is born `{ strong = 1, weak = 1 }`, so the destructor runs on time and
  the storage is never handed to the allocator — M30's zombie-allocation
  path, reused rather than a second discipline. An object whose fields
  own anything must therefore keep its count; only one with nothing
  managed inside it may lose it.
- **Escape is decided conservatively by the instruction set, never by
  the absence of evidence.** An operand position is non-escaping only
  where the opcode table says the instruction reads through it. An
  unclassified instruction captures. A `dup` captures, because it hands
  out a reference whose lifetime no local analysis can see.

### 3.3 Cycles must never be the programmer's problem

Reference counting cannot reclaim cycles. Omni's answer today is
`weak`/`unowned` — which means a leak is the programmer's fault for not
having annotated. Under §1 that is the wrong shape.

**Omni adds a backup cycle collector**, so a cycle is a performance
consideration rather than a correctness one:

- **Bacon–Rajan concurrent cycle collection** (ECOOP 2001) is the
  reference algorithm: it is *localized* — it never scans the whole heap
  — and concurrent, achieving millisecond-scale maximum pause in the
  original implementation. Candidate roots are exactly the objects whose
  count was decremented without reaching zero, which reference counting
  already knows.
- For **frozen immutable graphs**, strongly-connected components can be
  computed once in near-linear time and refcounted as a unit via
  union-find (Parkinson, Clebsch, Wrigstad — ISMM 2024), giving cyclic
  immutable data the same promptness as acyclic data.

`weak` and `unowned` remain, and remain useful — as *optimizations* that
avoid the collector, not as obligations without which a program leaks.

### 3.4 Allocator, layout, and check elimination

- **Allocator.** libc `malloc`/`free` per object is not the right shape
  for a region/actor language. **snmalloc** is a message-passing
  allocator built for exactly the case where one thread allocates and
  another frees; **mimalloc**'s free-list sharding is the alternative
  where locality dominates. Per-region bump allocation with **O(1) bulk
  free** is what makes region drop cheap.
- **Layout.** Fields are currently laid out in declaration order, which
  wastes space to padding. Reordering by alignment (as Rust does) is
  free. **Niche filling** matters more: `Node?` should be a nullable
  pointer, not a tagged pair — a two-word representation for something
  that fits in one word is a permanent tax on every optional field.
- **Bounds checks.** Omni's bounds checks are non-negotiable (ADR #27),
  which is exactly why eliminating the provable ones matters. **ABCD**
  (Bodík, Gupta, Sarkar — PLDI 2000) builds an inequality graph over SSA
  and removes checks on demand, reported at ~45% of dynamic checks. A
  check that cannot fail should not exist in the emitted code.
- **`compute(pure)`.** Purity is already statically enforced
  ([08-compute-modifiers.md](./08-compute-modifiers.md)) and then used
  for nothing. A pure function is parallelizable, memoizable,
  reorderable, and cannot participate in a data race. It is the natural
  seed of a real effect system, and the cheapest available source of
  optimization and safety information.

---

## 4. Concurrency: inferred region capabilities

### 4.1 The gap

[06-concurrency.md](./06-concurrency.md) specifies *structured*
concurrency: task lifetimes, `Task<T>`, and the rule that children
cannot outlive their parent. It specifies nothing about *safety of
shared state*, because Phase A runs `asyncio` cooperatively on a single
thread and there is no shared state to protect.

That is a temporary accident of the implementation, not a property of
the language. With real threads, shared mutable objects plus
non-atomic reference counts are a data race in both the program's data
*and* the runtime's own metadata.

Omni therefore needs a data-race-freedom design **before** it has
threads.

### 4.2 The model

Omni combines two systems, because they solve different halves.

**Regions supply granularity.** A region is a group of objects reachable
from a single isolated sentinel, with every live object in the region
dominated by that sentinel. Regions give bulk ownership, O(1) bulk free,
a per-region allocator — and, critically, **region-local objects need no
atomic reference counting at all**, because no other thread can reach
them.

**Capabilities supply the proof.** Pony defines reference capabilities
by what they **deny** rather than what they permit, which yields a
single crisp criterion for what may cross a concurrency boundary: *a
reference is safely sendable exactly when its local and global deny
properties coincide.* That one sentence is the hinge of the
data-race-freedom argument, and it is simple enough to put in a compiler
error message.

**Omni's lattice — four capabilities:**

| Capability | Meaning | Sendable |
|---|---|---|
| `iso` | unique entry point to a region; affine (used at most once) | yes — the region moves with it |
| `imm` | deeply immutable, with no interior-mutability backdoor | yes — freely aliasable across regions |
| `mut` | mutable, valid only *within* one region | no |
| `cown` | opaque handle to a region owner; schedules behaviours, grants no data access | yes |

Four rather than Pony's six, because regions absorb the distinctions
Pony needs `ref`, `box` and `trn` for: `ref`/`box` collapse into `mut`
plus region membership, and `trn` is subsumed by "build it inside a
region, then freeze the region to `imm`".

**Behaviours** are the unit of concurrent work: `when (a, b) { ... }`
acquires several `cown`s together, atomically, with no locks written by
the programmer and deadlock-freedom by construction. This is
behaviour-oriented concurrency (OOPSLA 2024), and it composes with
Omni's existing structured-concurrency guarantees rather than replacing
them.

**Collection across regions** follows the ORCA protocol's shape: fully
concurrent, no stop-the-world step, and zero-copy sends — an actor never
copies a message to make it safe, because the type system already proved
it was safe to move.

### 4.3 What makes this Omni's rather than a port

Pony and Verona both require the programmer to *write* capabilities. For
Omni that would be the Rust-shaped tax the language exists to avoid. Per
§1:

1. **Capabilities are inferred.** They are computed on OmniIR the same
   way types are computed today. A capability is *writable* — as an
   opt-in, machine-checked guarantee — but never required.
2. **A failed proof is not a rejection.** Where inference cannot show
   isolation, Omni emits a **dynamic region check** that fails
   deterministically, at a well-defined point, with a plain-English
   explanation of which object belonged to which region. This is the
   approach validated at PLDI 2025 by retrofitting dynamic region
   ownership onto Python itself. A beginner never meets a capability; an
   expert can turn any dynamic check into a static guarantee by writing
   one down.
3. **The surface syntax does not change.** `async`, `await` and `spawn`
   keep their current meaning and spelling. What changes underneath is
   that the compiler now proves what a task is allowed to touch.

### 4.4 Reference counting under threads

ADR #16 requires atomic reference counts once real threads exist, and
`../docs/roadmap.md` records that as a blocking prerequisite. Making
*every* count atomic would be correct and slow.

Two mechanisms make it affordable:

- **Region-local objects need no atomics.** If the region is owned by
  one thread, its interior counts are non-atomic by construction. This
  is the largest win and it falls directly out of §4.2.
- **Biased reference counting** (Choi et al., PACT 2018) covers the
  rest: split the count into a non-atomic half owned by the object's
  owning thread and an atomic half shared by everyone else. Both are
  checked against zero on release. Reported at ~7.3% average throughput
  improvement over full-atomic counting while preserving immediate
  reclamation.

### 4.5 The memory model itself

**Written: see [13-memory-model.md](./13-memory-model.md)** (D6, ADR #62).
It is normative for what exists — every reference count is atomic now,
with the orderings stated — and it names the one race that is still
open, which must be closed before Omni spawns an OS thread.


Before threads land, this file must additionally specify, in normative
terms:

- What operations are atomic, and with what ordering.
- The happens-before edges Omni guarantees — at minimum: behaviour
  scheduling, `spawn`, `await`, and region transfer.
- Publication safety: what a thread is guaranteed to observe of an
  object handed to it, and why no partially-constructed object can be
  seen.
- What `compute(unsafe)` suspends, precisely.

The precedent for taking this seriously is **RustBelt**, whose
mechanized semantic soundness proof in Iris/Coq found a real data race
in a library everyone believed correct. Omni's near-term commitment is a
written operational semantics and memory model; a mechanized proof of
the core calculus is a later goal, and explicitly not "never".

---

## 5. Measurement

Correctness in this project is verified rigorously — byte-identical
output against `omni run`, AddressSanitizer, `leaks`. Performance is
currently not measured at all, which makes "as fast as Rust"
unfalsifiable.

Every claim in this file is therefore tied to a tracked number:

| Property | Metric |
|---|---|
| Reference-count overhead | RC operations per allocation |
| Allocation cost | allocations/sec; fraction stack-allocated or scalar-replaced |
| Memory behaviour | peak RSS under sustained churn |
| Safety-check cost | bounds checks executed vs. emitted |
| Throughput | ns/op on a fixed benchmark set |

No optimization milestone lands without before-and-after numbers
recorded in its ADR.

---

## References

- Reinking, Xie, de Moura, Leijen. *Perceus: Garbage Free Reference
  Counting with Reuse.* PLDI 2021.
- van Oortmerssen. *Memory Management in Lobster* — compile-time
  reference counting and lifetime analysis.
- Choi et al. *Biased Reference Counting: Minimizing Atomic Operations
  in Garbage Collection.* PACT 2018.
- Bacon, Rajan. *Concurrent Cycle Collection in Reference Counted
  Systems.* ECOOP 2001.
- Parkinson, Clebsch, Wrigstad. *Reference Counting Deeply Immutable
  Data Structures with Cycles.* ISMM 2024.
- Clebsch et al. *Deny Capabilities for Safe, Fast Actors.* AGERE 2015;
  and *Orca: GC and type system co-design for actor languages.*
- *Reference Capabilities for Flexible Memory Management.* OOPSLA 2024
  (Project Verona).
- *When Concurrency Matters: Behaviour-Oriented Concurrency.* OOPSLA
  2024.
- Stoldt, Bucher, Clebsch, Johnson, Parkinson, van Rossum, Snow,
  Wrigstad. *Dynamic Region Ownership for Concurrency Safety.* PLDI
  2025.
- Liétar et al. *snmalloc: a message passing allocator.* ISMM 2019.
- Leijen, Zorn, de Moura. *Mimalloc: Free List Sharding in Action.* 2019.
- Bodík, Gupta, Sarkar. *ABCD: Eliminating Array Bounds Checks on
  Demand.* PLDI 2000.
- Tofte, Talpin. *A Region Inference Algorithm.* TOPLAS 1998.
- *ARC Optimization for Swift* — RC identity and OSSA borrow scopes.
- Jung et al. *RustBelt: Securing the Foundations of the Rust
  Programming Language.* POPL 2018.
