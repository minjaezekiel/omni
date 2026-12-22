# Engineering references — strings, memory, and verification

What the literature and shipping implementations actually do about the
problems Omni has hit or is about to hit, with the source for each claim
and a recommendation for Omni.

This is not a survey. Every section exists because a real bug, a real
measurement, or a named open item in `roadmap.md` pointed at it. Read it
before building the milestone it covers; update it when a measurement
contradicts it.

**Ground rule inherited from ADR #30, Decision 4:** nothing here becomes
an Omni design decision on the strength of a citation alone. Where a
number was measurable on this machine, it was measured, and the
measurement wins over the paper. Section 1.3 is the first case where it
did.

---

## 1. Strings

### 1.1 Representation: where the metadata goes

| Approach | Who | Cost |
|---|---|---|
| NUL-terminated, no metadata | C | `strlen` is O(n); no embedded NULs |
| Length + capacity + pointer (24 bytes) | Rust `String` | O(1) length; 3 words per value |
| Pointer + length fat pointer (16 bytes) | Rust `&str` | O(1) length; 2 words |
| Tagged 16-byte struct, 4 representations | Swift `String` | O(1) length, no allocation under 16 bytes |
| **NUL-terminated payload behind an ARC header** | **Omni (M26b-2)** | **1 word per value; `strlen` is O(n)** |

Omni's choice keeps a String one word wide and every libc call working
untouched, which is what made M26b-2 a contained change. The cost is
real and named: `len(s)` and every concatenation pay an O(n) scan.

**Swift's lesson is the one worth copying next.** Swift 5 collapsed two
string encodings into one (UTF-8), and the article is explicit that the
win was not the encoding itself but the *unification*: two
representations meant every method existed twice, which blocked inlining
and follow-on optimization. Swift also keeps its native storage
NUL-terminated so `withCString` can hand out an interior pointer with no
allocation and no transcoding — exactly Omni's arrangement.

**Recommendation.** Keep the one-word `i8*` until there is a measured
reason not to. When a length becomes worth caching, take Swift's shape
rather than Rust's: a single tagged word with a small-string form, not
a 3-word struct. Swift stores up to **15 UTF-8 code units inline on
64-bit** with no heap allocation at all, which for Omni would eliminate
the allocation behind `"item-${i}"` — the single most common string in
the stress programs. Do it as its own milestone; folding a
representation change into a leak fix would have made M26b-2
unreviewable.

### 1.2 Immortal literals — the technique, and who uses it

Every reference-counted runtime that has looked at this arrives at the
same place: mark data that lives for the whole process so the counter is
never touched.

- **CPython 3.12 / PEP 683** marks an object immortal by setting the
  **top two available bits** of the refcount and detects it by
  **bitwise-AND against just the top bit**. The asymmetry is
  deliberate — immortality survives extension code that increments or
  decrements the count without knowing about it.
- **Swift** carries an `immortal` case in `_StringObject.Variant`
  specifically for string literals, and a dedicated bit in the refcount
  word for immortal objects generally.
- **Lobster** allocates string constants once and keeps them alive
  globally, so they can be *borrowed* everywhere "without reference
  count churn".

PEP 683's stated motivation is worth reading in full, because it is not
about literals at all: it is about **cache-line invalidation and
copy-on-write**. Two threads touching the same shared object invalidate
each other's caches through the refcount alone, and `fork`-based
pre-warming loses most of its benefit because refcount writes dirty
otherwise-shared pages. That is the same argument that will apply to
Omni the moment threads exist.

### 1.3 Saturation vs. an explicit check — measured, not assumed

M26b-2 chose **saturation** (start literals at 2^62, never check) over
PEP 683's **explicit bit check**, on the reasoning that the check is
paid by every class, array and map operation to benefit literals alone.
PEP 683 reports a naive check costing "approximately 2% (3% with MSVC)",
brought to roughly neutral only with additional specialization work.

That reasoning was then tested directly on this machine, by implementing
the PEP 683 form (`IMMORTAL_BIT = 1 << 62`, marker `(1<<62)|(1<<61)`,
`count & IMMORTAL_BIT` early-out in both `omni.retain` and
`omni.release`) and A/B timing the same binaries, interleaved, minimum
of 35 runs each:

| Benchmark | Saturation | Immortal check | Delta |
|---|---|---|---|
| `rc_churn` (22% of releases hit literals) | 109.21 ms | 110.25 ms | **+0.95%** |
| `word_frequency` (string-heavy, mostly heap strings) | 13.35 ms | 14.81 ms | **+10.91%** |

**Saturation wins, and the reason generalizes.** The check does not save
the expensive part. The counter's cache line is loaded either way; what
the early-out skips is a subtract and a store into a line already in L1.
What it adds is a branch on the common path, taken only for literals.
On `rc_churn`, where a fifth of all releases are on literals, that trade
is a wash. On ordinary string code, where most strings are heap
strings, it is a 10% loss.

**Revisit exactly once: when refcounts become atomic.** Then the skipped
work is a contended atomic read-modify-write on a line shared by every
thread, not a private subtract, and the branch pays for itself many
times over. PEP 683's whole motivation is that case. `IMMORTAL_REFCOUNT`
in `llvm_runtime.py` carries this note; the experiment above is the
evidence for the current answer, not an opinion about it.

**One robustness improvement to adopt whenever the check does land:**
PEP 683's mark-two-bits / test-one-bit asymmetry. Omni's saturation
drifts *downward* — `rc_churn` performs 800,000 unmatched releases on
literals, one per destroyed instance whose `String` field holds one — so
the count is not a fixed value and cannot be compared for equality.
Marking with two bits and testing one tolerates 2^61 unmatched
operations in either direction.

### 1.4 Interning — the trap to avoid

Interning gives O(1) equality (pointer compare) and deduplicates memory,
which is tempting for a language with `Map<String, V>` in its standard
library. The reported costs are specific:

- Allocating a string requires searching every existing string for a
  match, and "at runtime this cost could be a very large fraction of the
  time spent allocating strings."
- "There are serious lifetime problems with interned strings, and the
  safest thing to do is to make interned strings immortal, **which looks
  like a memory leak**."

That last point matters concretely for Omni: `leaks --atExit` is the
project's leak oracle, and immortal interned strings would make it
report noise forever. Omni's *literals* are already immortal and are
invisible to `leaks` only because they live in `__DATA` rather than the
malloc heap.

**Recommendation.** Do not intern. Omni's `str_cmp` already gets
three-way ordering out of one `strcmp`, and the small-string
optimization in 1.1 addresses the same allocation pressure without the
lifetime problem or the leak-detector noise.

---

## 2. Reference counting

### 2.1 The convention: owned vs. borrowed

Every fast RC implementation surveyed distinguishes these two, and Omni
already does (`Ownership.OWNED` / `BORROWED` / `TRIVIAL` in
`ir/core.py`). Perceus calls it borrow inference; Lobster calls it
ownership matching; Swift calls it OSSA. The shared observation:

> "The initial ownership and all borrows do not require any runtime
> reference counting." — Lobster

### 2.2 Elision — three algorithms, in increasing order of what Omni can adopt today

**Lobster's lifetime analysis** removes ~95% of RC operations and is the
most directly applicable, because it operates on AST/IR nodes rather
than requiring a whole-program dataflow framework:

- Each node *expects* an ownership kind from its children and *passes*
  one to its parent. Three outcomes: agreement (the common case, no
  code), parent-owns-child-borrows (insert an increment), and
  parent-borrows-child-owns (insert an anonymous variable for deferred
  deletion).
- `if` unifies ownership across branches, defaulting to owned when they
  differ, and detects escaping returns to refine that.
- **Functions are specialized per caller ownership requirement**, so one
  caller needing an owned result does not force every caller to pay.
- String constants are the named special case: allocated once, kept
  alive globally, borrowed freely.

This maps almost line for line onto OmniIR's `_own_temporary` /
`_as_owned` / `_claim`, which is encouraging: D3 is a refinement of
machinery that exists, not a new subsystem.

**Nim's ARC** contributes two ideas Omni does not have:

- **Move analysis** — statically converting copies into moves. "Thanks
  to move semantics, the construction of a data structure does not
  involve RC operations."
- **Cursor inference** — a form of copy elision that turns a copy into a
  borrow (an alias) whenever neither source nor destination is mutated
  afterwards. "Thanks to cursor inference, common data structure
  traversals do not involve RC operations either." This is precisely the
  `for x in someArray` case.

**Perceus** (Koka) is the most complete and the most work: precise RC in
a linear resource calculus with proofs of soundness and garbage-freedom,
plus reuse analysis (in-place update of unique objects), drop
specialization, and relaxed/non-atomic operations for unshared blocks.
Its *reuse* half — recycling a dying object's allocation for a new one
of the same shape — is a separate optimization from elision and should
be its own milestone after D3.

**The dynamic form of reuse is older than Perceus and much cheaper to
adopt.** Where Perceus *proves* uniqueness, a refcounted runtime can
simply *test* it, at the point of use:

- **Rust** — `String + &str` consumes the left operand by value and
  appends into its existing buffer; `Arc::get_mut` and
  `Arc::make_mut` test `strong == 1` with an `Acquire` load and hand
  out `&mut` or clone accordingly. The ordering is the interesting
  part: a count of 1 has to mean every write another thread made is
  visible before this thread mutates.
- **Swift** — `isKnownUniquelyReferenced`, the public form of the same
  test, is what every copy-on-write collection in the standard library
  is built on.
- **CPython** — `unicode_concatenate`/`PyUnicode_Append` resize in place
  when the refcount is 1, which is why `s += x` in a loop is not
  quadratic in CPython despite `str` being immutable.

**Measured here rather than taken on the citation** (§ ground rule), on
this machine, in CPython 3.13 — `s += "x"` in a loop, once with the
accumulator uniquely referenced and once with a second name bound to it
each iteration so the refcount is never 1:

| appends | `strong == 1` | aliased |
|---|---|---|
| 20,000 | 2.0 ms | 6.8 ms |
| 40,000 | 4.5 ms | 29.1 ms |
| 80,000 | 8.9 ms | 132.1 ms |

Doubling the work doubles the first column and **quadruples** the
second. That is the mechanism and its absence in one table: the
refcount test is not an optimisation on top of a linear algorithm, it is
what makes the algorithm linear. It is also why the aliasing case has to
stay correct rather than merely fast — the fallback *is* the old
quadratic behaviour, and Omni's is the same.

All three pair the test with **geometric growth**, which is what makes
the loop amortised O(1) rather than merely cheaper. Omni does this for
`acc = acc + piece` on a String (ADR #73): the test is `strong == 1`
with `acquire`, the capacity comes from the allocator
(`malloc_size`/`malloc_usable_size`) so no object grows a field, and a
reallocation doubles. Measured: 200 appends cost 5 allocations instead
of 200.

It does *not* make reuse analysis redundant — the static version removes
the branch and generalises past one pattern on one type — but it is the
cheapest way to find out what the prize is worth, and it is what the
three implementations above all ship.

**Recommendation for D3, in order:** (a) delete `dup` whose result is
unused and `drop` of a `TRIVIAL` value, which is pure bookkeeping;
(b) Lobster-style ownership matching across branches, so a value owned
on one path and borrowed on another does not force a `dup`;
(c) Nim-style cursor inference for loop traversals; (d) function
specialization by caller ownership. Reuse analysis after all of it.

### 2.3 Biased reference counting — the thread story

**Biased Reference Counting** (Choi, Shull, Torrellas, PACT 2018) is the
measured answer to the atomic-refcount prerequisite already recorded in
`roadmap.md`. Each object is biased toward its creating thread and keeps
**two counters**: the owner thread updates its half non-atomically, all
other threads update the shared half atomically. Reported: **7.3%
average throughput gain**, with each RC operation "more than twice
faster in the common case" — measured in the *Swift runtime*, which is
the closest published analogue to Omni's model. CPython's free-threading
work (PEP 703) took the same approach.

### 2.4 Cycles

Pure refcounting cannot reclaim cycles; `spec/04` already says so, and
ADR #29 defers the answer to `weak`/`unowned` (M26c). Two techniques are
worth committing to now:

**Nim's ORC** uses Bacon–Rajan trial deletion: temporarily delete all
edges reachable from candidate cycle roots, then restore the ones that
still have incoming edges. Its reported production properties are
directly relevant to Omni's slogan — "always wins on latency and memory
consumption; plays nice with destructors, and hence with custom memory
management; is independent of the heap size; tracks stack roots
precisely and works cleanly with all sanitizers."

**The optimization that makes it affordable is a type analysis, not a
runtime trick.** Nim's compiler emits cycle-collector calls *only for
types that can possibly be cyclic*, with an `acyclic` annotation to help
it. "This annotation can be crucial in order to get ORC's performance
close to ARC's."

**And the warning that comes with it:** Nim shipped a long-standing bug
in exactly that analysis, where compound types (`ref seq[int]`,
`ref (int, int)`) were all conservatively treated as cyclic. The
analysis being conservative is safe but silently costs everything the
optimization was for. **If Omni builds this, the acyclicity of each type
must be a *tested, printable* property, not an internal predicate** —
the same argument that put `Ownership` in the IR printer.

Lobster's fallback is worth noting as a cheap first step: report cycles
at program exit so the programmer can see them, without collecting them.
Omni's reference interpreter already detects cycles (M8), so the wording
exists.

---

## 3. Scope and cleanup discipline

**This is the section that matters most, because it is the bug class
Omni has now hit four separate times**: a `for` loop's iterable leaking
on early `return`; the same bug again in the other backend; the
`map_keys` snapshot released on no path at all; and a temporary released
at a statement end that a `break` never reached. Each was found by
`leaks`, each was fixed locally, and each fix was a rediscovery of the
same principle.

Both mature implementations solve it structurally rather than
case-by-case.

### 3.1 Swift SILGen: one cleanup stack, one branch primitive

`lib/SILGen/Cleanup.h` maintains a `DiverseStack<Cleanup>` with:

- **`CleanupHandle`** — a stable pointer to one cleanup.
- **`CleanupsDepth`** — the *set* of cleanups between a point and the
  stack top. This is the abstraction Omni is missing: a scope is
  identified by a depth, and "everything above depth N" is a first-class
  thing you can emit.
- **`emitBranchAndCleanups()`** — emits the cleanups and *then* branches,
  **without popping the stack**. This one primitive is how `break`,
  `continue`, `return`, and `throw` all unwind correctly through nested
  scopes. There is no per-construct release logic anywhere.
- **Cleanup states** — `Active`, `Dormant` (inactive, may reactivate),
  `Dead` (inactive, will not), `PersistentlyActive` (becomes dormant
  rather than dead when forwarded). Ownership transfers are expressed as
  a *state change on a cleanup*, not as removal from a list.
- **`CleanupStateRestorationScope`** — an RAII wrapper that temporarily
  changes cleanup states and restores them, for conditional
  deactivation during complex evaluation.

The stack is only reaped up to `innermostScope`, the shallowest depth
handed out to a live `Scope`, so a dead cleanup does not invalidate an
outstanding depth.

### 3.2 Rust MIR: drop elaboration and drop flags

Rust inserts a `Drop` terminator at *every* place a drop might occur
during MIR building, then runs **drop elaboration** to refine each one
into "drop only if actually initialized", using **drop flags** where the
answer is not static. Two documented correctness constraints are worth
copying verbatim:

- Flags must be cleared after an elaborated drop, **to avoid
  double-drops**.
- But when dropping an aggregate, you must **not clear a flag before it
  is read**, or you leak.

Rust also builds a **drop ladder** so the fields of an aggregate are
dropped correctly on both the success path and the unwind path.

### 3.3 What Omni did — D2e, and what it cost to not have done it sooner

All four recommendations below were implemented as D2e (ADR #33):

1. **A single cleanup stack** with depths, replacing `_scope_drops`,
   `_temporaries`, and the loop stack's hand-rolled scope arithmetic.
2. **One `_emit_cleanups(depth)` primitive**, used by `return`, `break`,
   `continue`, scope exit and statement end alike. No construct emits a
   `drop` directly.
3. **Ownership transfer as a state change** (`active = False`) rather
   than list removal, retiring `_claim`'s search-and-delete.
4. **A verifier check** — but not the one guessed at above. "Every
   cleanup active at a terminator is emitted on that edge" is a
   statement about the *lowering*, which the verifier cannot see. The
   checkable form is a statement about the *IR*: walk forward from each
   owned definition and reject any path that reaches a `ret` still
   holding it, or that arrives back at the definition with the previous
   value unconsumed.

**The check found three more bugs on its first run**, which is the
strongest available argument for §3's whole thesis:

- A `return` inside a statement leaked that statement's temporaries —
  4,000 arrays, 1.15 MB, from a program whose output was byte-identical
  to the interpreter's. The *fifth* instance of the original bug, still
  live after four separate fixes.
- A `while` condition leaked one allocation per iteration, because the
  header re-executes while the statement containing it ends once.
- `a && (2 in evens(n))` did not compile at all: a short-circuit's
  conditionally-evaluated right operand put its `drop` in a block the
  definition does not dominate.

The generalizable lesson, which is why this section stays: **when the
same bug is fixed more than twice, the fix is in the wrong place.** Four
local fixes cost more than the refactor did, and left three instances
standing.

And on the verifier specifically: **prefer a rule stated about the
artifact over one stated about the process that produced it.** The
process rule was unimplementable; the artifact rule was fifty lines and
catches lowering mistakes nobody has made yet.

---

## 4. SSA construction

Omni builds SSA directly with Braun et al. (CC 2013), which is the right
choice — no stack slots, no `mem2reg`, and no liveness analysis needed.

**Known-hard parts, confirmed by practitioners:** "the phase transitions
in the blocks (filled/sealed/…) are a little tricky to keep straight",
and the incomplete-phi machinery per unsealed block is where the
subtlety lives.

Omni hit a specific instance the paper does not call out: `readVariable`
memoizes, and `tryRemoveTrivialPhi` recursively removes *other* phis, so
a cached definition can name a block argument that a deeper removal has
already deleted. The fix — a forwarding map from removed arguments to
their replacements, consulted on every read — is worth stating as a
general rule:

> **Any memoized definition must be resolved through the replacement map
> at read time, not at write time.** Recursive trivial-phi removal makes
> every cached value potentially stale.

And the second-order lesson, from the bug the first fix introduced:
**never key a compiler-internal table on `id()` in Python.** A removed
block argument is unreferenced the moment it leaves its block, its id is
recycled, and the table silently answers for an unrelated object. Key on
the object; that is exact *and* keeps it alive.

**Reference implementation to compare against:** Cranelift's, which is
consistently recommended as the most readable version of this algorithm.

---

## 5. Bounds checks and allocation

**ABCD** (Bodík, Gupta, Sarkar, PLDI 2000) remains the right target for
D9: it adds a few edges to the SSA value graph and traverses it,
removing **45% of dynamic bounds checks on average**, at "fewer than 10
simple analysis steps per bounds check". It is demand-driven, so it can
be pointed at hot checks only. Omni's counters already report bounds
checks executed (`sieve`: 5.8M, `matrix`: 10.4M), so the number to move
exists.

**Partial escape analysis** (Stadler et al., CGO 2014, in Graal) is the
correct form of D4, and the reason is a specific failure of the
classical algorithm: all-or-nothing escape analysis gives up entirely as
soon as *one* branch lets the object escape, however unlikely. Partial
escape analysis is control-flow sensitive and can stack-allocate and
scalar-replace on the branches where the object does not escape. Graal
reports double-digit improvements, largest on Scala — i.e. on code with
many short-lived objects, which is what Omni's `escape_locals`
benchmark (500,000 allocations, `rc_per_alloc` 1.0) is.

---

## 6. How to verify any of this

Omni's existing discipline — compile both ways, link, run, diff against
`omni run`, then `leaks --atExit` and ASan — has found every real bug so
far, and the record is worth stating plainly: **three D2 bugs and two
M26b-2 leaks were found by tooling after passing a green suite.** The
literature offers three additions.

### 6.1 The rule Omni already learned the hard way

Output equality proves nothing about memory. A program that leaks
everything prints exactly what a correct one prints. Every memory claim
needs a memory oracle. This is why `_leaked_bytes` exists and why nine
of the M26b-2 tests assert on it rather than on stdout.

### 6.2 EMI — differential testing without a second implementation

**Equivalence Modulo Inputs** (Le, Afshari, Su, PLDI 2014) is the
highest-leverage addition. Profile a program's execution, then mutate
only the code that *did not execute*: the result must produce identical
output on that input. Three published mutation strategies:

- **Orion** — delete unexecuted statements.
- **Athena** — insert code into unexecuted regions.
- **Hermes** — mutate live regions too.

This fits Omni exactly, because Omni already has the two halves it
needs: a reference interpreter to get the profile, and a differential
harness to compare. It is also the only technique here that finds
*miscompilations* rather than crashes, and it is explicitly noted as
cheaper in compute than generative fuzzing.

### 6.3 Generative fuzzing and metamorphic testing

**Csmith**-style random program generation has found hundreds of bugs in
production C compilers, and the DSA stress pass is the manual version of
the same idea — a whole program reaching combinations no feature test
does. **Metamorphic testing** generates a program with a known oracle
and then amplifies coverage by transformations that preserve it; the C4
work reports reaching LLVM lines that neither LLVM's own test suite nor
a sequential fuzzer reached.

**Recommendation.** A small generator emitting type-correct Omni
programs from the existing grammar, checked with the existing
differential harness plus `leaks`, is worth more than more hand-written
tests at this point — precisely because the bugs found recently were all
combination bugs.

### 6.4 Sanitizers, a platform gap, and why Omni stopped depending on them

Upstream LLVM documents LeakSanitizer as supported on x86_64 macOS.
**That is not what this machine does.** On x86_64 Darwin 24.6 with Apple
clang 17.0.0, `ASAN_OPTIONS=detect_leaks=1` aborts with
`AddressSanitizer: detect_leaks is not supported on this platform`.

Combined with every leak test in the suite being `pytest.skip`ped without
macOS `leaks`, the consequence was stark: **a Linux or Windows CI run
proved nothing whatsoever about memory.**

M27 (ADR #34) resolved this by not depending on a tool at all. Two
oracles, both portable:

- **The native binary counts itself.** `omni.alloc` is the only place a
  managed object is born and the dealloc arm of `omni.release` the only
  place one dies, so `alloc - free` from the instrumented build is
  exactly the number alive at exit. No sanitizer, no platform
  restriction, and *more* precise than `leaks` — it counts Omni's own
  objects and is blind to libc's, so there is no noise to interpret. It
  also sees leaks **below the IR**, which the OmniIR verifier
  structurally cannot.
- **The interpreter reports its own live set.** `omni run --check-leaks`
  works wherever Python does, and covers the nine examples the native
  backend cannot compile at all — whose memory behaviour nothing else in
  the project checks.

The general lesson, which is why this section keeps growing: **an oracle
you can only run on one platform is an oracle you will eventually stop
running.** Where the property can be measured by the program itself,
measure it there.

Remaining uses for the external tools, which are complementary rather
than redundant:

- **macOS**: `leaks --atExit -- <binary>` sees *every* allocation,
  including the raw `malloc`s Omni's runtime still makes for secondary
  buffers, which the ARC counter does not.
- **ASan** (without leak detection) covers use-after-free and
  double-free, which no counter can.
- Three oracles disagreeing is information: that is how the AST
  backend's 23,200-object leak surfaced, with `leaks` reporting zero
  because the objects were reachable from roots.
- `MallocStackLogging=1` with `leaks` gives allocation stacks, which is
  how the AST backend's six leaked arrays were traced to
  `omni.array.reserve` inside a `for`. Worth keeping in the toolkit; it
  turned a count into a location in one run.
- Guard-page allocators (`libgmalloc` on macOS, Electric Fence / DUMA on
  Linux, Page Heap on Windows) are the fallback family for
  out-of-bounds bugs sanitizers miss.

---

## 7. Closures and function values (M35)

### 7.1 The representation everyone starts from

Closure conversion is the standard transformation: a language where
functions may capture free variables becomes one where only *closed*
functions are first-class, and a function value is a pair of a code
pointer and an environment holding the captured values. The environment
is needed because "captured variables are determined at runtime, not
statically determined like the code."

This is what M35's roadmap entry already specifies, and nothing found
here argues against it. The reason to be deliberate is the one the
roadmap gives: a bare function pointer works only for top-level
functions, and widening it later changes the calling convention of every
higher-order function in the language.

### 7.2 Defunctionalization, and Roc's lambda sets

The interesting finding is what can be done *on top of* that
representation.

**Defunctionalization** replaces the indirect call with a switch on an
integer tag: instead of dereferencing a code pointer, the compiler
enumerates the functions that can reach a call site and branches. It is
"most easily implemented in the context of a whole-program compiler,
where all call sites and functions are known" — which is exactly what
Omni is, and will remain through Phase E.

**Roc** takes this furthest, via *lambda sets*: the set of functions a
closure might be is carried **in the function type**, so a closure value
is a tagged union rather than an opaque pointer. Roc reports the
payoff as direct calls with no indirection, captured environments that
"stay on the stack in most cases, avoiding heap overhead", inlining that
works because call targets are explicit, and integer switching that can
beat indirect-branch prediction.

**The recommendation is not to copy Roc.** Lambda sets are a type-system
commitment: `FunctionType` in `types.py` would have to carry the set and
the checker would have to unify sets, which is a far larger M35 than the
one scoped. And Omni does not need it to get the benefit, because of a
distinction worth stating plainly:

> Defunctionalization is an optimisation of the **calling convention**,
> not a different **representation**. A `{ code, env }` closure can be
> lowered to a tag switch wherever the set of targets at a call site is
> known, and the language surface and the type system never learn about
> it.

So: ship `{ code, env }` in M35, because it is the form that is always
correct and never needs revisiting; add the specialization in Phase D,
where OmniIR already has the whole program in front of it. That ordering
also keeps the escape hatch — a closure whose target set is genuinely
unknown still works, where a lambda-set design must prove the set is
finite up front.

### 7.3 Where the environment lives

Roc's claim that environments "stay on the stack in most cases" is the
same result D4 is chasing by a different route: partial escape analysis
turns a heap allocation into stack slots or registers when the object
does not escape. A closure environment is an unusually easy case for it —
its lifetime is syntactically visible — so M35 should allocate
environments through the ordinary ARC path and let D4 remove them,
rather than inventing a second stack-allocation mechanism for closures
alone.

A closure capturing nothing gets a null environment and no allocation at
all, which the roadmap already specifies and which costs one branch.

---

## 8. Generics: monomorphization and its alternatives (M36)

### 8.1 The three models

| Model | Used by | Runtime cost | Code size | Separate compilation |
|---|---|---|---|---|
| Monomorphization | Rust, C++ | none — direct calls | **large** | difficult |
| Boxing / erasure | Java, Go `interface{}` | dynamic dispatch, indirection, cache misses | small | easy |
| Dictionary passing (witness tables) | Swift | dynamic lookup, no boxing allocation | small | easy |

Monomorphization "produces the fastest possible code, but comes at the
cost of bloat in code size and compile times as the same code with minor
tweaks is compiled many times."

### 8.2 Why Omni monomorphizes, stated so it is not reopened

The roadmap says to monomorphize and gives the right reason (erasure
would make every generic call pay a boxing cost, which the slogan
forbids). What it does not record is why the *good* alternative is
rejected, and that is the one that will be raised again.

Swift's witness tables put a type's size and its move/copy/free
operations into a table passed alongside the value, so one compiled body
works "with any type in a uniform way without boxing or
monomorphization." The reason Swift wanted that is **ABI stability and
dynamic linking** — a Swift library must work with types its compiler
never saw. Omni has no dynamic-linking requirement and no stable ABI to
maintain; it is a whole-program compiler. It would be paying Swift's
cost for Swift's benefit without having Swift's problem.

The historical note matters too: **Rust originally tried a polymorphic
design and backed off from it once the difficulties became clear.**
Swift succeeded at it with substantially more resources and a concrete
business reason.

### 8.3 The mitigation, which is not just "measure it"

The roadmap's answer to monomorphization's real risk is to measure
binary size before and after. That is necessary and not sufficient — a
number with no remedy attached is a number that gets recorded and then
ignored.

Rust's **polymorphization** working group is the principled remedy:
where a body is not actually dependent on the type parameter, the
copies can be shared rather than emitted per instantiation. Omni is
better placed than Rust to do this, because OmniIR is typed and the
instantiation worklist M36 has to build already knows which
substitutions a body used.

Recorded as the follow-up so that the measurement has somewhere to go.

Note also that Swift keeps *both* — it can specialize within a module
and across modules for functions marked `@inlinable`. Monomorphizing by
default and sharing where provably identical is the same hybrid from the
other end, and it is where Omni should expect to land.

---

## 9. Weak references (M30)

Four shipped designs, and they differ more than the roadmap's single
sentence implies.

| Design | Layout | On dealloc | Weak read | Cost |
|---|---|---|---|---|
| **Objective-C** | global hash map, address → weak-ref slots, under a mutex | object nils out every registered slot | check for nil — "extremely fast" | slow create/destroy, a global lock |
| **Swift ≤ 3** | strong + weak counts in the object | object deinitialized but not freed — a **zombie** | check the strong count; cache-friendly, counts adjacent to fields | second counter on every object; zombies persist |
| **Swift ≥ 4** | *side table*, allocated on first weak reference | side-table entry freed when weak count hits zero | one indirection, then check | objects that never have a weak ref pay nothing |
| **Rust `Rc`/`Weak`** | both counts adjacent to the object, always | value dropped at `strong == 0`; **allocation freed at `weak == 0`** | dereference, check strong count, `upgrade()` returns `Option` | zombie *allocation*; counts on every `Rc` |
| **Vale** | 8-byte generation per object | generation incremented; memory reused via virtual-memory tricks | compare remembered generation against current — reported **2.3× faster than reference counting** | 8 bytes per allocation; heap only |

### 9.1 What this changes for M30

**The roadmap's choice — Rust's `RcBox` — stands.** Its `upgrade()` is
precisely the roadmap's `strong == 0 ? none : Some(retain(p))`, and
returning `Option` is already Omni's shape.

Two amendments:

**Pack the counts as two `i32` from the start, not "if it shows up".**
The roadmap says grow the header 16 → 24 bytes and pack later if a
measurement complains. Packing immediately keeps the header at **16
bytes**, so there is no growth, no benchmark to re-run, and no second
decision. 2^31 references is the bound Swift ships against, and Omni's
own bounds-check discipline makes exceeding it a check, not a wrap.

**Write down the zombie allocation.** Under `RcBox` the destructor runs
at `strong == 0` but the storage is not returned until `weak == 0`. That
is a real, permanent property of the design — it is exactly why Swift
moved to a side table — and Omni has an oracle that will notice it:
`alloc - free` (M27) counts allocations, not objects, so an outstanding
weak reference reads as a live allocation. The M30 tests have to expect
that and say so, or the leak gate will look broken.

### 9.2 Vale's generational references — considered, deferred

They are faster on the read, they cost 8 bytes rather than a second
count, they have **no zombies**, weak-reference creation is free, and
they are reported to enable safe FFI with C. On the merits they beat
`RcBox` at the thing M30 is for.

They are deferred because they are not an extension of Omni's memory
model — they are a different one. Reuse depends on virtual-memory
techniques (the Mesh algorithm) rather than on the allocator Omni has,
and the generation check would sit alongside reference counting rather
than replacing it, so the object would carry both. The place to revisit
is **D9**, where the allocator and object layout are already open, not
M30, where it would mean rewriting ARC to land a feature.

---

## 10. Regex engines (M37)

### 10.1 Backtracking is refused, and that part is settled

Perl/PCRE-style backtracking has exponential blowup on patterns a user
can write by accident (`(a+)+b`), and ReDoS is a security bug rather
than a performance quirk. Go's `regexp` and Rust's `regex` both refuse
it. The roadmap already says this and it is right.

### 10.2 "Thompson NFA" is not by itself an implementation plan

The roadmap stops at "Thompson construction, not backtracking". The
finding is that a Thompson NFA simulation *alone* is the slow path, not
the fast one. Rust's own documentation calls the PikeVM "generally the
most powerful regex engine in the crate" and "simultaneously often the
slowest regex engine in practice" — it computes all active states in
lock-step and carries up to `len(regex)` copies of the capture groups.

What RE2 and Rust's `regex` actually ship is a **meta engine over
several**:

| Engine | Handles | Speed | Limit |
|---|---|---|---|
| PikeVM (Thompson NFA) | everything, including captures | slowest | — |
| Bounded backtracker | captures, small inputs | ~2× PikeVM | needs `len(regex) × len(haystack)` within a memory bound |
| One-pass DFA | captures, when ≤1 active state per byte | fastest for captures | anchored only; may fail to build |
| **Lazy DFA (hybrid)** | overall match span | "as fast as a fully compiled DFA" in most cases | no captures, no Unicode word boundaries |
| Fully compiled DFA | match span | fastest | **O(2^m)** construction — unusable for untrusted patterns |

The composition that matters for Omni: **run the lazy DFA to find the
overall match, then run the PikeVM only on that span when capture groups
are needed.** The lazy DFA builds its states during the search under a
configured memory cap, which is what avoids the fully-compiled DFA's
exponential construction while keeping the linear-time guarantee — it
builds at most one state per byte examined.

There is also a literal-prefix prefilter in front of everything, which
is often the largest single win and is cheap to add once `find` exists
(M33, done).

### 10.3 Recommendation

M37 should target the hybrid, and should say so before the engine is
written, because "add a lazy DFA later" means writing the engine twice.
Concretely, in order:

1. Thompson NFA + PikeVM — the semantic reference, and the fallback that
   must always work. This alone is a shippable M37.
2. Literal-prefix prefilter, reusing M33's `find`.
3. Lazy DFA over the same NFA for the match span, with a memory cap and
   automatic fallback to the PikeVM on any feature it cannot handle.

Steps 2 and 3 are performance work over an unchanged surface, so they
can be their own milestone without the API moving. What must be decided
now is only that the NFA is built to be shared by both.

The roadmap's other M37 decisions — no backreferences or lookaround
(neither is expressible in a finite automaton), `Regex` as a compiled
value produced by a `Result`-returning constructor, patterns as ordinary
Strings with no `/.../` literal, and the engine written in Omni itself —
all stand.

---

## 11. Dynamic values, for `Any` (M38)

Three representations are in wide use:

- **Tagged box** — a tag word beside a payload word. Simple; "a good
  middle ground and a popular choice for interpreters". Costs the size
  of the largest member regardless of what is stored.
- **NaN boxing** — everything packed into 64 bits by hiding payloads in
  the unused bit patterns of an IEEE-754 quiet NaN. More values per
  cache line, no heap allocation for ordinary floats, and room for 30+
  type tags.
- **Low-bit tagging** — spare bits of an aligned pointer. "The simplest
  and usually fastest choice for mostly symbolic workloads", but few
  tags — typically about 8.

**Recommendation: the two-word tagged box the roadmap already
proposes.** The reasoning is that the usual argument for NaN boxing does
not apply to Omni.

NaN boxing pays off when the dynamic representation is the *universal*
one — every value in the program is a `Value`, so halving its size halves
the program's memory traffic. In Omni, `Any` is an escape hatch reached
by `Map<String, Any>` and little else; every other value is statically
typed and unboxed. The cache argument is being made about a
representation that most programs never instantiate.

Against that, NaN boxing makes `Float` the special case in the one type
where Omni has just finished specifying `nan` behaviour precisely (ADR
#44, ADR #45) — a representation that consumes NaN payload bits to store
non-float data has to be very careful about which NaNs are real, and
Omni deliberately maps every produced `nan` to one key. The interaction
is avoidable and there is no reason to buy it.

The roadmap's sequencing also stands: settle `Any` **after** M36,
because generics may remove most of the demand for it.

---

## 12. Open items, with the recommended answer

| Item | Recommendation | Basis |
|---|---|---|
| String `len()` is O(n) | Swift-style tagged word with a 15-byte inline small-string form; keep NUL-termination for C interop | Swift UTF-8 String; unify representations rather than adding one |
| Immortal literals cost unmatched releases | **Keep saturation.** Revisit only when refcounts become atomic; then adopt PEP 683's mark-two-bits/test-one-bit form | §1.3, measured on this machine |
| ~~Cleanup bugs keep recurring~~ | **Done — D2e / ADR #33.** Cleanup stack + one `_emit_cleanups(depth)` + a coverage rule in the verifier. Found three more bugs on its first run | Swift SILGen `Cleanup.h`; Rust drop elaboration |
| D3 (RC elision) | Lobster ownership matching → Nim cursor inference → function specialization by caller ownership; reuse analysis later | Lobster (~95% removed), Nim ARC, Perceus |
| D4 (escape analysis) | Partial (control-flow-sensitive) escape analysis, not classical | Stadler et al., CGO 2014 |
| D5 (cycles) | Bacon–Rajan trial deletion, gated by a **tested** per-type acyclicity analysis | Nim ORC, and the bug Nim shipped in exactly that analysis |
| Atomic refcounts before threads | Biased reference counting (owner-thread half non-atomic, shared half atomic) | Choi et al., PACT 2018 — measured in the Swift runtime |
| D9 (bounds checks) | ABCD, demand-driven on hot checks | Bodík et al., PLDI 2000 — 45% of dynamic checks |
| Test coverage of combinations | EMI (Orion-style dead-code pruning) on top of the existing differential harness | Le et al., PLDI 2014 |
| ~~Leak checking off macOS~~ | **Done — M27 / ADR #34.** The program measures itself: `alloc - free` natively, `--check-leaks` in the interpreter. No sanitizer, every platform | §6.4; the LSan-in-CI recommendation is superseded |
| String interning | **Do not.** Lifetime problems, and immortal interned strings read as leaks | §1.4 |
| M35 (closures) | `{ code, env }` pair now; defunctionalize to a tag switch in Phase D, where the whole program is visible. Do **not** adopt lambda sets — that is a type-system commitment for a calling-convention win | §7; Roc, closure-conversion literature |
| M35 (environments) | Allocate through the ordinary ARC path and let D4's partial escape analysis stack-promote them. No second mechanism for closures | §7.3 |
| M36 (generics) | Monomorphize. Reject witness tables explicitly: they buy ABI stability and dynamic linking, neither of which Omni needs. Polymorphization is the remedy for the code-size number | §8; Swift ABI, Rust polymorphization WG |
| M30 (weak refs) | Rust `RcBox` — but pack `strong`/`weak` as two `i32` **from the start**, keeping the header at 16 bytes, and document the zombie *allocation* so the `alloc - free` gate expects it | §9 |
| M30 (alternative) | Vale generational references are faster and zombie-free, but replace the memory model rather than extending it. Revisit at **D9**, not M30 | §9.2 |
| M37 (regex) | Hybrid, decided up front: Thompson NFA + PikeVM as the semantic core, literal prefilter, then a lazy DFA for the match span with PikeVM fallback for captures. A PikeVM alone is the slow path | §10; RE2, rust-lang/regex |
| M38 (`Any`) | Two-word tagged box, not NaN boxing: `Any` is an escape hatch, not the universal representation, so the cache argument does not apply — and NaN boxing collides with ADR #45's `nan` rules | §11 |
| Sized-int overflow + printing | One milestone, not two. Both need the interpreter to see static types; `TypedProgram` already exists and the backend already consumes it | ADR #45; roadmap M40 |
| Float exponent literals | Add `e`/`E` with an optional sign to spec/01's Float rule. Omni currently has no way to write `1e300` at all | Every systems language; row added because nothing else tracked it |
| Generic-class refusal names no milestone | `_coerce` should name the feature and M36, the way `sort`'s refusal already names M35. "A gap is a refusal to compile" is only half-kept if the refusal does not say what would fix it | Omni's own rule; row added because nothing else tracked it |
| M38 (`extern` FFI) | The work is the **type mapping** and refusing what cannot be passed safely (spec/11), not codegen — a declaration with no body and a C calling convention | roadmap M38 |
| M38 (`read_file`/`write_file`, `args`) | Needed by Phase E's own driver, which is why they exist (spec/10). No design content; sequence them before Phase E | roadmap M38, spec/10 |
| M28d (structured concurrency + panics) | Every `async def` activation joins its children before returning; a panic in a task surfaces at the parent boundary. Swift's `TaskGroup` is the shipped precedent — a child throwing cancels the remaining children and propagates. Until then, a dropped unfinished task must **stop the program and say so** | roadmap M28d; ADR #7, #37 |

---

## Sources

Reference counting and immortality
- [PEP 683 – Immortal Objects, Using a Fixed Refcount](https://peps.python.org/pep-0683/)
- [Introducing Immortal Objects for Python — Engineering at Meta](https://engineering.fb.com/2023/08/15/developer-tools/immortal-objects-for-python-instagram-meta/)
- [Perceus: Garbage Free Reference Counting with Reuse (PLDI 2021)](https://www.microsoft.com/en-us/research/publication/perceus-garbage-free-reference-counting-with-reuse-2/) · [PDF](https://xnning.github.io/papers/perceus.pdf)
- [Memory Management in Lobster](https://aardappel.github.io/lobster/memory_management.html)
- [Introduction to ARC/ORC in Nim](https://nim-lang.org/blog/2020/10/15/introduction-to-arc-orc-in-nim.html)
- [Nim Destructors and Move Semantics](https://nim-lang.org/docs/destructors.html)
- [ORC — Vorsprung durch Algorithmen (Nim)](https://nim-lang.org/blog/2020/12/08/introducing-orc.html)
- [Nim's Memory Management](https://nim-lang.org/docs/mm.html)
- [Biased Reference Counting: Minimizing Atomic Operations in Garbage Collection (PACT 2018)](https://iacoma.cs.uiuc.edu/iacoma-papers/pact18.pdf)
- [Concurrent Cycle Collection in Reference Counted Systems (Bacon & Rajan, ECOOP 2001)](https://link.springer.com/chapter/10.1007/3-540-45337-7_12)

Strings
- [UTF-8 String — Swift.org](https://www.swift.org/blog/utf8-string/)
- [swift/stdlib/public/core/StringGuts.swift](https://github.com/apple/swift/blob/master/stdlib/public/core/StringGuts.swift)
- [What is string interning? — C++ for Arduino](https://cpp4arduino.com/2018/10/23/what-is-string-interning.html)
- [String interning and String.Empty — Eric Lippert](https://ericlippert.com/2009/09/28/string-interning-and-string-empty/)
- [Accepting Strings — Rust Design Patterns](https://rust-unofficial.github.io/patterns/idioms/ffi/accepting-strings.html)

Cleanup, ownership, and IR
- [swift/lib/SILGen/Cleanup.h](https://github.com/apple/swift/blob/main/lib/SILGen/Cleanup.h)
- [Swift Intermediate Language (SIL)](https://apple-swift.readthedocs.io/en/latest/SIL.html)
- [rustc elaborate_drops](https://github.com/rust-lang/rust/blob/main/compiler/rustc_mir_transform/src/elaborate_drops.rs) · [drop elaboration — rustc dev guide](https://rustc-dev-guide.rust-lang.org/mir/drop-elaboration.html)
- [Simple and Efficient Construction of Static Single Assignment Form (Braun et al., CC 2013)](https://c9x.me/compile/bib/braun13cc.pdf)
- [A catalog of ways to generate SSA — Max Bernstein](https://bernsteinbear.com/blog/ssa/)

Optimization
- [ABCD: Eliminating Array Bounds Checks on Demand (PLDI 2000)](https://www.classes.cs.uchicago.edu/archive/2006/spring/32630-1/papers/p321-bodik.pdf)
- [Partial Escape Analysis and Scalar Replacement for Java (CGO 2014)](https://ssw.jku.at/Research/Papers/Stadler14/Stadler2014-CGO-PEA.pdf)

Closures and defunctionalization (§7)
- [How Roc Compiles Closures — RWX](https://www.rwx.com/blog/how-roc-compiles-closures)
- [Closure conversion: How to compile lambda — Matt Might](https://matt.might.net/articles/closure-conversion/)
- [A Survey of Topics in Closure Conversion (Rosenwasser)](https://www.cs.rit.edu/~mtf/student-resources/20123_rosenwasser_istudy.pdf)
- [Polymorphic Typed Defunctionalization and Concretization (Pottier & Gauthier)](http://gallium.inria.fr/~fpottier/publis/fpottier-gauthier-hosc.pdf)
- [Functional programming languages III: program transformations — Xavier Leroy](https://xavierleroy.org/mpri/2-4/transformations.pdf)

Generics (§8)
- [A Tour of Metaprogramming Models for Generics — Tristan Hume](https://thume.ca/2019/07/14/a-tour-of-metaprogramming-models-for-generics/)
- [How Swift Achieved Dynamic Linking Where Rust Couldn't — Faultlore](https://faultlore.com/blah/swift-abi/)
- [Polymorphization Working Group — Rust Lang](https://rust-lang.github.io/compiler-team/working-groups/polymorphization/)
- [Monomorphization — Guide to Rustc Development](https://rustc-dev-guide.rust-lang.org/backend/monomorph.html)

Weak references (§9)
- [Surprising Weak-Ref Implementations: Swift, Obj-C, C++, Rust, and Vale — Verdagon](https://verdagon.dev/blog/surprising-weak-refs)
- [swift/docs/WeakReferences.md](https://github.com/swiftlang/swift/blob/main/docs/WeakReferences.md)
- [std::rc::Weak — Rust](https://doc.rust-lang.org/std/rc/struct.Weak.html)
- [Swift 4 Weak References — mikeash.com](https://mikeash.com/pyblog/friday-qa-2017-09-22-swift-4-weak-references.html)

Regex (§10)
- [Regex engine internals as a library — Andrew Gallant](https://burntsushi.net/regex-internals/)
- [regex_automata::hybrid (lazy DFA)](https://docs.rs/regex-automata/latest/regex_automata/hybrid/index.html)
- [regex_automata::nfa::thompson::pikevm::PikeVM](https://docs.rs/regex-automata/latest/regex_automata/nfa/thompson/pikevm/struct.PikeVM.html)

Dynamic values (§11)
- [Dynamic Typing and NaN Boxing](https://leonard.swiss/blog/nan-boxing/)
- [How dynamic languages efficiently handle data types — DeepSource](https://deepsource.com/blog/dynamic-values)
- [Look Before You Leap: Checking In on Type Tag Checking](https://arxiv.org/abs/2606.05466)

Verification
- [Compiler Validation via Equivalence Modulo Inputs (PLDI 2014)](https://people.inf.ethz.ch/suz/emi/index.html)
- [High-coverage metamorphic testing of concurrency support in C compilers](https://johnwickerson.github.io/papers/c4_stvr.pdf)
- [AddressSanitizer / LeakSanitizer wiki](https://github.com/google/sanitizers/wiki//AddressSanitizerLeakSanitizer)
- [Comparison of memory tools (Google sanitizers wiki)](https://github.com/google/sanitizers/wiki/AddressSanitizerComparisonOfMemoryTools)
- [Memory error checking in C and C++: Sanitizers vs Valgrind — Red Hat](https://developers.redhat.com/blog/2021/05/05/memory-error-checking-in-c-and-c-comparing-sanitizers-and-valgrind)
