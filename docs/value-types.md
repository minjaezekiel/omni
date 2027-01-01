# Value types

**Status**: implemented and shipped. `class` is a value type and `ref
class` is the reference type; ADR #66 is the decision, and ADR #67
records where the cross-language standing landed afterwards. This was
the working document for the change, written before the code so that it
was the thing to argue with rather than a record of what happened — it
is kept for the design rationale. The normative text is
[spec/05](../spec/05-traits-and-classes.md) and
[spec/13](../spec/13-memory-model.md).

Read `interpreter/benchmarks/crosslang/README.md` first for the
measurements this exists to move, and `docs/performance.md` for how it
sits against the other three problems.

---

## Why

Every Omni `class` is a reference type with an ARC header, so
`Array<Node>` is 500,000 pointers to 500,000 separately allocated,
individually refcounted objects. Rust's `Vec<Node>` is one buffer with
the objects inline. Measured:

| 500,000 nodes in a growable list | time | peak RSS | allocations |
|---|---|---|---|
| Omni, `Array<Node>` | 104.1 ms | 23.5 MB | **500,001** |
| Rust, `Vec<Rc<Node>>` | 93.2 ms | 23.6 MB | ~500,000 |
| **Rust, `Vec<Node>`** | **8.4 ms** | **4.5 MB** | **~19** |

Omni is level with Rust when Rust is *forced* into reference semantics,
and 12.4x behind when it is not — and **Omni cannot express the fast
version at all.**

It is also the only item on the performance list with a deadline. A
value/reference split changes what existing programs mean, so it has to
land while ADR #14 still permits breaking changes between minor
versions.

## What every comparable language concluded

Two kinds of type, with the cheap one as the default:

- **Swift** — `struct` is a value type, `class` is a reference type with
  ARC. Apple's guidance is to prefer the struct: a class "requires a
  heap allocation", and reference semantics cause "unintended sharing of
  state".
- **Nim** — `object` is a value "allocated on the stack or inline within
  other data structures"; `ref object` is heap-allocated under ARC/ORC.
- **C#** — `struct` versus `class`, plus `Span<T>` for borrowed views.
- **Rust** — values by default, sharing opt-in via `Rc`/`Box`.

The agreement across languages with very different memory management is
what makes this the design rather than one option.

## The decision

```
class Point { x: Int  y: Int }      // a value. Copied. No allocation.
ref class Node { next: Node? }      // a reference. Shared. ARC.
```

- **`class` is a value type; `ref class` is the reference type.**
- **Swift-strict mutation**: a method writing `self` must say
  `mutating`; calling one on a `let` binding is an error.
- **`Array` and `Map` stay reference types. No copy-on-write anywhere.**
  The win comes from inline *elements*, not from value containers, and
  this keeps ADR #53 closed.
- **No `inout` in v1.** Mutation through a parameter uses `ref class`.

### Why the default flips rather than adding `struct`

An opt-in `struct` keyword would cost nothing to migrate and leave the
12.4x unrealised for every program nobody deliberately tuned. A beginner
writing `class` should not silently get code that allocates half a
million times. Copy semantics is also what people naively expect — "why
did my list change?" is reference semantics leaking — so the fast default
is the easier one to teach, not the harder one.

Honest ratio: of 56 class declarations in the corpus, **~17–20 need
`ref`** and the rest become value types for free. The migration is
"annotate the minority", but it is not "annotate the exception".

### Why this is also a memory-safety win

Counter-intuitive but real:

- **A value type cannot form a reference cycle.** Cycles are the one
  thing pure reference counting cannot reclaim, and the entire reason D5
  (a backup cycle collector) is on the roadmap. Every type that becomes
  a value type provably needs no collector.
- **No aliasing means no action at a distance.** A value passed to a
  function cannot be mutated behind the caller's back.
- Fewer allocations and fewer refcount operations is less for any later
  analysis to get wrong.

---

## The model: a value class is an address, not an SSA struct

Inside a function body, a value-class value is a **pointer to an
entry-block `alloca`**. The bare struct appears only in *storage*
positions: array elements, map entry slots, enum payloads, closure
captures, fields of other classes, globals, and the ABI.

This is SILGen's `alloc_stack` model, and it is what lets `class_new`,
`field_load`, `field_store`, method dispatch and `__init__` keep working
**verbatim**. The alternative — a first-class LLVM struct in SSA — needs
an address for three things it cannot have one for: `field_store` writes
through a pointer; a `mutating` method is `inout self`; and `__init__`
already mutates `self` through a pointer and returns it. OmniIR has no
memory opcodes for locals at all (they are SSA variables), so that design
would force an lvalue-path abstraction into `ir/lower.py` that does not
exist.

Backend delta, in full:

| change | where |
|---|---|
| `class_new` → `alloca`, no header | `llvm_from_ir.py:1516` |
| `dup` → alloca + field-wise copy | `llvm_from_ir.py:1503` |
| `drop` → field-wise destroy, no free | `llvm_from_ir.py:1511` |
| storage positions take the bare struct (new `_storage_type`) | 12 one-word sites |
| stores into storage copy instead of retain | `llvm_runtime.py` ×9, `llvm_codegen.py:869` |
| returns use `sret` | `llvm_from_ir.py:841, 889`, `_emit_ret`, `_emit_call` |
| `is_managed` consults a new `_is_ref_class` hook | `llvm_codegen.py:763` |

### The bit lives on the declaration

`ClassDecl.is_ref`, `Checker.class_is_ref`, `ClassLayout.is_ref`
(defaulting `True`, so every hand-built layout in the tests stays
correct).

**Not on `ClassTypeRef`**, for four reasons each fatal alone: its
`__str__` is the monomorphization discriminant (`lower.py:562`);
`assignable` uses the frozen dataclass `__eq__`, so one stale bit makes
`assignable(Point, Point)` false; 6 of its 13 construction sites have
only a name in hand and would need a registry anyway; and a stale bit
fails silently as a use-after-free rather than as a type error.

### Two things need no changes at all

- **`ir/verify.py`.** Read `Ownership.OWNED` as "owes a *destroy
  obligation*" rather than "is reference counted" and the verifier that
  found M26b's eight leaks works on day one with no new rules. A missed
  `dup` is still reported as a missed `dup`.
- **`ir/core.py:102 is_managed`.** Keeps `ClassTypeRef`
  unconditionally, for the same reason.

Docstrings change in both; code does not.

### The copy

`_class_copy` is the symmetric twin of the existing field-driven
`_class_destroy`: one struct copy, then retain every managed field,
weak-retain every `weak`/`unowned` one, and recurse into nested
value-class fields. Called from `_emit_dup`. `dup` stays **one opcode** —
its contract is already "make this mine", and the backend knows the
mechanism from the type.

Two sites must **move** rather than copy, and the IR already says so via
`consumes`: `array_pop` and `class_new`'s field operands.

> **The correction that matters.** An earlier draft of this design said a
> value class would fail `is_managed` and the per-element refcount
> traffic would simply stop, with zero edits. **That is true only for an
> all-scalar class.** For `class Player { name: String, … }` it would
> store the struct *without retaining the String* and drop it without
> releasing — a use-after-free and a leak in one change. The nine
> per-element and per-field sites in `llvm_runtime.py` must become
> **recursive** (`emit_copy_init`/`emit_destroy`, with `is_managed` as
> their fast path), not disappear.

**As built (step 2)** there are three, not two, because overwriting live
storage is a third operation and the one with an ordering constraint:

| | what it does | today |
|---|---|---|
| `emit_copy_init(builder, slot, value)` | an **empty** slot takes a copy | retain, then store |
| `emit_copy_assign(builder, slot, value)` | a **live** slot takes a copy | retain, load the old, store, release the old |
| `emit_destroy(builder, slot)` | a slot's contents are settled; the slot itself is untouched | release what it holds |

All three key on `slot.type.pointee`, never on the value's type: the
*storage* type is the only thing that decides what a write owes, and for
a value class the value is an address while the slot is a struct, so only
the slot distinguishes the two kinds of class. `emit_copy_init` asserts
the two types agree on the non-value-class path, which is the invariant
that makes keying on one of them safe.

`owes_destroy` is the fourth piece and the one `is_managed` could not
be. An inline struct is not itself managed — there is no header to
decrement — but it owes a release for every managed field it holds, at
every depth, and a class of nothing but scalars owes nothing at all and
must keep sharing the no-op destructor rather than getting an empty one
of its own. It is written recursively and correctly now, because the
recursion is obvious and terminates on M5; it replaced `is_managed` at
the six destructor sites (`array_destroy`, `map_destroy`, `map_remove`,
`_class_destroy`, `_enum_destroy`, `_closure_destroy`).

**The three value-class halves are deliberately unwritten.** They raise
`LLVMCodegenError` naming step 6. The shape of a field-wise copy is still
open — one struct copy plus a retain sweep, or a generated per-class copy
helper that recurses through its own nested value fields — and this
repository has four ADRs (#59, #63, #64, #65) about a documented belief
nobody ran. They land in the step that converts the first declaration,
where the seven oracles run against them the same day.

### ABI: borrowed address in, `sret` out, parameters immutable

A value-class parameter is passed as a bare address with **no copy**, and
the binding becomes **immutable** — Swift's `func f(p: Point)`. That
removes the copy entirely, removes an sret-versus-argument aliasing
hazard, and makes every mutate-through-parameter site in the corpus error
*at the mutation* rather than compiling and silently doing nothing. Zero
parameter reassignments exist in the corpus, and `var q = p` is the
one-token workaround.

`sret` on returns, because an SSA value-class value points into the
callee's frame. **Omit `noalias` on the sret pointer in v1**: it is a
real claim, it buys nothing meaningful, and this project has just spent a
day on a bug caused by the IR asserting something untrue.

---

## The rules

All seven live in `infer.py`, so `omni check` catches them and both
runtimes agree by construction.

| | rule |
|---|---|
| **M1** | A method writing `self` must be declared `mutating`. **Required, not inferred** — but infer it anyway and use the inference to write the error, naming both fixes. |
| **M2** | Calling a `mutating` method requires a mutable receiver. |
| **M3** | Assigning a field of a value class requires a mutable receiver. A genuine hole today: `_synth_AssignExpr`'s MemberExpr branch performs **no** mutability check, which is why `let p` then `p.takeDamage(150)` currently mutates a `let`. |
| **M4** | **The most important rule.** The receiver must be an *addressable path*: a `var` local or global, `self` in a `mutating` method, or a field or element of one. `f().x = 3` is rejected. |
| **M5** | A value class may not transitively contain itself by value. |
| **M6** | `weak`/`unowned` require a `ref class` target and may not appear on a value class. |
| **M7** | The `for`-loop variable binds immutably, **unconditionally**. |

**Why M1 is required rather than inferred.** Inference makes the
migration silent: `compiler/omnic/parser.om` has 21 `self.pos = …` sites,
and with inference every one of its methods becomes implicitly
`mutating`, the class keeps compiling, and the breakage surfaces later
and further away — at the call sites where `Parser` is passed as a
parameter. Required puts the error on the assignment itself. The
diagnostic should name both fixes:

```
error: 'advance' assigns to 'self.pos', so it must be declared 'mutating'
  --> compiler/omnic/parser.om:112:9
      self.pos = self.pos + 1
      ^^^^^^^^
  help: write `mutating def advance() -> Token { ... }`
  note: or declare `Parser` as `ref class Parser` if instances of it are
        meant to be shared rather than copied
```

That `note:` is what turns a 59-site migration from archaeology into
mechanical work.

**Why M4 is the most important.** Without it, `f().x = 3` writes into an
sret temporary natively and into a live object under `omni run`, and the
output differs only if the program reads it back. M4 makes it a compile
error on both paths.

**Why M7 is unconditional.** The for-loop variable is bound mutable
today, so `for p in ps { p.x = 1 }` would copy natively and alias under
`omni run` — a divergence M1–M4 do not catch, because the loop variable
is neither `let` nor `var`. Nothing in the corpus assigns to one, and
Swift and Rust both bind immutably.

`__init__` is implicitly `mutating` and writing the keyword on it is
rejected — definite assignment already proves it writes every field.
Traits: `mutating` is a signature bit; an override may be *less* mutating
but never more; and M1 must newly run on trait **default bodies**,
because those get monomorphized into each conforming class.

---

## The divergence register

A copy in one runtime and an alias in the other is precisely the ADR #53
bug class, where arrays had value semantics under `omni run` and
reference semantics natively and no test noticed. Each of these needs a
dedicated differential test, not just corpus coverage.

| # | shape | caught by |
|---|---|---|
| D1 | `a[i].x = v` | M4 permits it; needs `array_elem_ptr` so native writes through the element's address. **Test must read back.** |
| D2 | `f().x = v` | M4 rejects |
| D3 | `for p in ps { p.x = 1 }` | M7 rejects |
| D4 | `def f(p: Point) { p.x = 1 }` | the parameter rule rejects |
| D5 | value class with an `Array` field, copied, then pushed through | *both* share — by design. Test they agree |
| D6 | value class with an `Option<Point>` field, copied | both share the box |
| D7 | nested value class, copy the outer, mutate the inner | `copy_instance` recursion vs `_class_copy` recursion |
| D8 | `let x = Point(…)` in a loop, pushed to an array | native entry-alloca reuse |
| D9 | `push(arr, p)` then `p.x = 1` | **write this one first** |

### Three sites a naive implementation misses

1. **`ir/opt.py:352 _make_inert_class`** marks an all-scalar value class
   `inert`, so `result_ownership` reports `TRIVIAL`, so `_as_owned` skips
   the `dup` — **`var b = a` aliases instead of copying.** It fires on
   exactly `Point` and `Node { value: Int }`, the shapes this whole
   change is about, and both runtimes would be consistently wrong so no
   oracle fires. One-line guard.
2. **`builtins._array_push`** is a plain function with no interpreter
   context, so `push(arr, p)` has no copy hook. It needs one at the
   `NativeFunction` dispatch. This is the site every benchmark
   exercises, and it is not in any list of "places things alias".
3. **`a[i].x = v`** is correct only if `array_get` of a value class
   returns the element's *address*. Designing it as read-modify-write
   costs a copy per access; deferring it leaves `Array<Point>`
   write-only.

### The interpreter side

One `_bind` helper in `interpreter.py` at eight sites, and one
`copy_instance` in `values.py` written to match `_class_copy` field for
field. Shallow by the same rule the native side is shallow: a `String` is
immutable, an `Array`/`Map` is a shared handle, a nested value class
recurses, an `Option`-boxed value class does not. Both lists should be
reviewed as one table, so a divergence is a diff in that table.

---

## `map_hash` for struct keys: do not build it

`ClassInstance` is a non-frozen dataclass, so it is unhashable
(verified). **A class instance cannot be a `Map` key under `omni run` at
all**, so building the native half would create a native-only capability
with no interpreter output to compare against — silently retiring the
differential oracle for that feature. Leave `map_hash` raising, and
promote the refusal to a *checker* error so both runtimes agree the
program is illegal.

---

## Staging

Steps 1–6 are gated on something stronger than the test suite:
**`interpreter/tools/ir_snapshot.py`, which compiles every `.om` in
`examples/`, `std/`, `interpreter/stress/`, the two benchmark
directories and `compiler/omnic/`, and digests both the OmniIR and the
LLVM IR.** 109 programs, of which 55 reach the backend. Byte-identical.
This is the technique the module-system work used (ADR #64) to put most
of a risky diff under a provable no-op.

**Step 2 could not meet it, and the reason is worth recording.** Nine
sites wrote a value into storage, and they did not agree about
instruction order: `array_set` and `map_set` loaded the old value before
retaining the new one, `_store_into_slot` retained first. Unifying nine
sites into three functions has to pick one of the two, so 21 of the 109
programs came out with the same instructions in a different order. The
order chosen is retain-first, because it is the one that still makes
sense once a value class arrives: there, the copy *is* the store, and
there is nothing to sequence a retain after.

So step 2's gate is weaker, and `interpreter/tools/ir_reorder_check.py`
is what makes it a machine-checked claim rather than a paragraph: for
every program whose IR text moved, it compares — **per function** — the
multiset of instructions with SSA numbers erased. All 21 passed, so
nothing was added, removed or changed in kind anywhere in the corpus.
Per function rather than per diff hunk because an instruction that
merely moved reads to `difflib` as a deletion in one hunk and an
insertion in another, which would report a pure reordering as a change.

That the reordering is *sound* is a separate argument and does not
follow from the tool: a `getelementptr` is a pure computation, and
`omni.retain` writes only an object header, which no Omni storage slot
ever points into. Both orderings already existed in the tree, so neither
is new behaviour.

| # | step | gate |
|---|---|---|
| 1 | the `is_ref` bit in its three places; `_is_ref_class` returning `True`; propagation; a consistency assertion between checker and AST | byte-identical IR corpus-wide |
| 2 | `_storage_type` at 14 sites; `_value_class_of`; `_class_field_ref`; `owes_destroy`; `emit_copy_init`/`emit_copy_assign`/`emit_destroy` replacing the 9 inline retain/release pairs. Pure refactor; every new branch dead | 88 of 109 byte-identical, the other 21 **instruction-identical up to order** (`ir_reorder_check.py`); 7 oracles; 1627 tests; bootstrap fixed point — the step that pays for the plan |
| 3 | `ref` as a **contextual** keyword; `ref class` means what `class` means today | corpus IR unchanged; `ref class` and `class` lower to identical OmniIR *and* byte-identical LLVM; `stress/ref_class.om` through all 7 oracles; 1637 tests |
| 4 | `mutating` as a **contextual** keyword; M1/M2 gated on `is_ref == False`, dormant; the trait-signature rule **live** | 21 type-error tests against a hand-built value `ClassDecl`; corpus IR unchanged; 7 oracles; bootstrap fixed point |
| 5 | M3, M4, M5, M6 — dormant; **M7 live unconditionally**; M1 extended to inherited trait default bodies | M7 is a corpus-wide no-op (0 of 105 programs assign a loop variable; all 109 byte-identical); 23 new rule tests; 7 oracles; regex sweep; bootstrap fixed point |
| 6a | **`value class` as temporary opt-in**, and value types that actually work: `alloca` storage, the three copy/destroy emitters, sret returns, container element storage, the interpreter's copy-on-store | `stress/value_class.om` (30 differential assertions) through all 7 oracles; corpus IR unchanged; 0 allocations for an all-scalar value class against 100,000 for the same program as a `ref class` |
| 6b | convert declarations one at a time | all 7 oracles after **each** conversion |
| 7 | **the flip**: `class` sets `is_ref=False`; `value class` deleted; omnic taught value semantics | all 39 programs × 7 oracles; bootstrap fixed point; regex_sweep's 4,836 cases; `rc_churn` 800,000 allocations → 0 and −67% — and **six runtime bugs the audit could not see** |
| 8 | the nine divergence tests; `examples/23_value_types.om`; twelve error fixtures for M1–M7; the `omni lint` **audit** below | 9 differential cases both runtimes; the allocation-counter assertion; 55 error fixtures; the new example through all 7 oracles |

### Step 7, as built: the flip

**The audit proved the flip compiles. It said nothing about what the
programs then do**, and six of 39 failed on the first real run. That gap
is the single most useful thing this step taught, and each bug was caught
by a different oracle and none by the test suite:

| what | found by |
|---|---|
| a coroutine has nowhere to put an `alloca` — its entry block ends in the initial suspend's switch, not a branch | compile failure |
| allocas landing in `omni.int.multiply`: `_building` saves every piece of per-function builder state and I added a fourth without registering it | LLVM's verifier |
| three more storage reads loading where they needed an address | compile failure, rendering `Array<Box<Int>>` and `Option<Box<Int>>` |
| `sret` taking a new reference where a dying local's should transfer | `alloc == free` (1 object over) |
| **`std/regex.om` segfaulting** | `vs omni run`, localised by passing with Omni's own IR passes off |
| `Regex` leaking 89 objects and `Node` 34 | `alloc == free` |

**The lesson that generalises: where OmniIR already tracks a property,
read it.** Four of those six came from the backend deciding something the
IR had recorded. The leak fix was literally replacing my reasoning about
ownership with a call to `consumes_operand`, which had known the answer
all along: `class_new`, `enum_new` and `array_init` consume their
operands, so those writes are *moves*; `array_push`, `array_set`,
`map_set`, `global_store` and `field_store` do not, so those are copies.

**The segfault was in `ir/opt.py`, not in the value-class codegen.** Its
D3 pass fuses a `dup`/`drop` pair by erasing both and rewiring the
consumer to the original. For a reference type the two are a retain and a
release of the same pointer and cancel. For a value class `dup` *is* the
copy and `drop` *is* the destroy, so fusing them makes the consumer share
the original's storage. Every one of `std/regex.om`'s five classes
triggered it independently, which is what ruled out any single class's
semantics.

> **The measured cost of declining, and the fix that is owed.**
> `rc_churn`'s refcount operations rose 20% — one retain and one release
> per iteration that the fusion used to remove — against two heap
> allocations per iteration removed outright, and 67% off the clock. The
> optimisation that recovers both is to prove the source dead after the
> copy and turn the `dup` into a **move**, erasing the source's `drop`:
> `_forward`'s existing conditions nearly establish that already. It
> would take `rc_churn` *below* its old baseline. Not done — it is a new
> optimisation with its own proof obligation, and inventing one while
> fixing a flip is how the segfault got there in the first place.

**The self-hosted compiler is a third runtime, and the flip broke it.**
`compiler/omnic` emits Python, where objects are references, so
omnic-compiled programs aliased where Omni copies:
`05_classes_and_traits.om` printed `75/75/false/true` against the
interpreter's `75/100/true/false`, and the interpreter was right. omnic
now emits an `_OmniValue` marker on a value class's dataclass, an
`_omni_copy` prelude helper, and a copy at every binding and assignment —
the same shape as the interpreter's `_copied`, in a third language — and
its parser accepts `ref class`. Worth remembering for any future language
change: there are **three** runtimes to keep in step, not two.

**`examples/05`'s lesson was inverted by the flip.** Its comment read
"Classes are reference values: `wounded` names the same instance as
`hero`". It now demonstrates value semantics *and* carries a `ref class`
section for the other behaviour, so it teaches the distinction rather
than one side of it.

**56 tests failed, and the triage is the interesting part.** Every one
asserted pre-flip behaviour, but for three different reasons:
`test_ir_opt` and `test_arc` test *reference-count elision*, which has
nothing to elide on a value type, so their fixtures became `ref class`;
the weak/unowned fixtures across four files became `ref class` because M6
now rejects the combination (and M5/M6 got three `examples/errors/`
fixtures of their own, which they had none of); and `test_value_types`
was rewritten to assert the final semantics rather than the dormant ones.

### Step 8, as built: the lint rule had to change shape

The plan said "ship an `omni lint` rule for the shared-mutable-field
wart". Building it found that the obvious rule cannot be the shipped one.

**First attempt: warn at the declaration.** Any value class with an
`Array` or `Map` field. Result: **22 warnings across 7 files of correct
code**, six of them in `std/regex.om`, which CI requires to be
warning-free. Every one was structurally true and practically inert —
`Threads`, `Cursor` and `Regex` are built once and borrowed, never
copied, so there were never two copies to disagree.

**Silencing them was the wrong fix, and that is the interesting part.**
Adding `ref class` to those declarations would have put the heap
allocations back into the most allocation-heavy program in the corpus —
undoing this milestone on the file that benefits from it most. So the
rule had to become precise rather than the code become slower.

**Second attempt: warn at the copy.** A binding or assignment taking its
value from an existing *path* — a variable, a field, an element — which
is where a copy of a live value actually happens. A fresh literal or call
result is not a copy of anything. This needs the expression's **type**,
which the linter deliberately does not have: `cmd_lint` is documented as
not type-checking first, because a linter is most useful mid-edit. The
resolution is that it now *attempts* a check and the one type-dependent
rule runs only if it succeeded; every structural rule still reports
either way, which is what that promise was about.

Result: **47 warnings** — *more* than the declaration rule. That is the
finding. These programs really do copy value classes holding containers,
often, and the copies are real; they are simply harmless, because the
shared container is never written through afterwards. Telling a hazard
from a benign copy needs aliasing analysis a linter does not have.

**So it ships opt-in**, behind `omni lint --audit-shared-containers`.
That is not a retreat from the rule but an honest classification of it:
it is an *audit* to run when this hazard is what you are looking for, not
a "probably a mistake" warning, and `cmd_lint`'s contract is that
findings gate CI. A rule that fires 47 times on working code cannot gate
anything, and would be switched off.

The other three pieces of the step went as planned:
`examples/23_value_types.om` (through all 7 oracles, 7 allocations, none
of them from the 200,000 values its loop builds); **twelve**
`examples/errors/` fixtures covering M1–M7, the trait-signature rule and
both `mutating` placement errors, each with its message checked in; and
nine differential tests plus an allocation-counter assertion, which run
in seconds so a divergence introduced mid-edit is caught before the
oracle sweep. Six of those nine shapes were found *by* the work rather
than predicted: push, enum payloads, a reference type holding a value
field, sret, consumed operands, and the dup/drop fusion.

### Known and not done

**The ARC simulator models a value class as a heap object.** `arc.py`'s
`is_heap` is true for every `ClassInstance`, so `omni run --trace-arc`
reports retains and releases for values the compiled program never
allocates. That is why only **one** of `test_arc.py`'s ~50 assertions
noticed the flip — and the staging plan above had warned that a number
which *doesn't* change for a newly-value class is evidence of a missing
copy, not reassurance. In this case it is evidence of a missing model.

Fixing it means `_owned_contents` no longer owning a value class's fields
and whatever holds the struct owning them instead: a redesign of the
simulator's ownership model rather than a patch. The native allocation
counter is the authority and is correct, so this is a model/reality gap
in a debugging tool, not a correctness bug. It is the next piece of
value-types work.

### Step 6a, as built

**The headline number, measured.** The same program, 100,000 iterations
of "construct, copy, read a field", differing only in one keyword:

| | allocs | frees | retains | releases |
|---|---|---|---|---|
| `ref class` | 100,000 | 100,000 | 100,000 | 200,000 |
| `value class` | **0** | **0** | **0** | **0** |

**Two functions carry the whole backend change**, and they are a pair:

- `_read_storage(slot)` — what reading a storage slot produces. A load
  for every reference type; for a value class the slot *address*,
  unloaded, because the storage is the value. Five sites read storage (a
  class field, a global, an array element, an enum payload, a closure
  capture) and five copies of that rule would be five chances for one to
  be a load that should not be.
- `_init_storage(slot, value)` — what writing a *fresh* storage slot
  takes. A plain store for every reference type, because OmniIR marks
  these operands `consumes` and the +1 was already taken by the `dup`
  that produced them; for a value class, `emit_copy_init`, because there
  is no +1 to inherit — the operand is an address and the slot is bytes.

Four sites write fresh storage, and the fourth was found by hitting the
same `cannot store %Class.Point* to %Class.Point*` three times in a row.
That repetition was the signal to stop patching sites and write the
function.

**`sret` is not optional, and the bug it fixes passes a casual test.** A
value class is an address, and a local's address dies with the frame, so
`return Point { ... }` hands back bytes the next call overwrites. `var r
= make()` reads them in time and prints the right answer; `println(make().x)`
does not, because `print`'s own frame clobbers them first. So the caller
allocates the storage and passes its address as a hidden first parameter
and the callee returns void. **No `noalias` on that pointer** — it is a
real claim, it buys nothing this backend can use, and with LLVM's
pipeline now on at -O2 a false one would be acted upon rather than
ignored (ADR #65).

**Container elements are passed by address, with one exception that is
the interesting one.** `array_get` and `map_get` return the element's
*interior* address, which is what makes `a[i].x = v` write the element
rather than a copy of it. `array_pop` deliberately does **not**: it has
just decremented the length, so an interior pointer is past the end and
the next `push` overwrites it. It copies out into caller-provided storage
instead. The transfer is still a transfer and still takes no reference —
the caller's slot inherits the one the array gave up — which is why that
one is a raw struct copy and not `emit_copy_init`.

**The interpreter needed the copy and the retain to be separate
functions**, and discovering that cost a test. `arc.py`'s
`_owned_contents` deliberately does not own container elements: nothing
retains an element on the way in, so releasing one on the way out would
count down what was never counted up. Routing array literals, `push`,
`values`, `map` and `filter` through one copy-and-retain helper therefore
made every array literal leak in the model. `21_regex.om` was the only
test that noticed. So `_copied` copies, `_stored` copies and retains, and
which one a site uses is decided by whether that site retained before
value types existed.

**The differential oracle earned its keep immediately.** `At(a)` — a
value class in an enum payload — aliased in the interpreter and copied
natively, so `a.x = 888` afterwards printed 888 under `omni run` and 777
compiled. Nothing in the type system could see it. It was found by
`stress/value_class.om` on its first run, which is the argument for that
file being a differential program rather than a unit test.

**`_make_inert_class` now refuses a value class**, for three independent
reasons: there is no reference count to remove, the erased `drop` *is*
the field-wise destroy, and `inert` makes `result_ownership` report
TRIVIAL, which makes `_as_owned` skip the `dup` — turning `var b = a`
into an alias compiled and a copy interpreted. The divergence register
predicted this one.

> **A correction, kept because the mistake is instructive.** This aside
> originally reported that D4's escape analysis promoted *nothing* in the
> corpus — zero `stack` and zero `inert` markings — and concluded the
> guard above was correct but unreachable.
>
> **The measurement was broken.** `optimize_module` is called from
> `compile_typed_program`, not from `lower_program`, and the harness
> lowered each program and counted attributes without ever running the
> pass. Measured correctly over 55 programs: **40** objects promoted,
> **18** marked inert, 11 and 9 of them in `dsa_graphs.om` alone.
>
> So the guard is reachable and load-bearing: it declines **8 real value
> classes**, `rc_churn.om`'s `Pair` and `escape_locals.om`'s `Point`
> among them. Without it those eight would alias in the compiled program
> where the interpreter copies — which is the divergence this register
> exists to catch, and it was nearly dismissed as theoretical on the
> strength of a zero that meant nothing.
>
> **A measurement that reports zero deserves the same scrutiny as one
> that reports a win.** A pass that does nothing and a harness that never
> ran the pass produce identical output.

**M3 stands down for `self` so that M1 reports it** (step 5, as built).
Both rules catch a write to `self` from a non-mutating method — the
condition is identical — and M1's message is the better one: it names the
method and offers both fixes. Without an explicit hand-off, which error a
user sees depends on the order the checker happens to run them in, which
is not a design.

**M1 also covers the trait default bodies a value class inherits.** Those
bodies are not otherwise type-checked (an existing scope cut), but they
are monomorphized into every conforming class, so a default body writing
`self` writes *this* value class's storage and owes the same
declaration. The error points at the trait, because that is the line to
change.

**M5 counts an `Optional` field.** `class Node { next: Node? }` — the
classic linked list — is an M5 error as a value class, because `Node?` is
a tag plus an inline payload, not a pointer. Swift's Optional is an enum
with an inline payload and rejects the same program. The fix is one
keyword, and it is the right keyword: a linked list is about identity. An
`Array<Node>` field is fine, because containers stay reference types.

**An element of a container is mutable however the container was bound.**
`let ps = [...]` then `ps[0].x = 2` is legal, because the `let` makes the
*handle* immutable and leaves the buffer shared. Recursing into the
container in `_immutable_receiver_reason` would have wrongly rejected it.
A temporary container is allowed too and is not a divergence: an Array
temporary is a refcounted heap object in both runtimes, so the write
lands somewhere real in both — merely useless, which is not the rule's
business. This is the same wart the lint rule in step 8 is for.

**M7 is the only rule here that is live, and it is the only breaking
change in the plan so far.** It is not gated on anything because the
divergence it closes is not about value types: `for p in ps
{ p.x = 1 }` with a mutable binding would copy natively and alias under
`omni run` the moment `p` is a value class, and M1–M4 all miss it — no
method, no explicit receiver. Measured before landing: 0 of 105 corpus
programs assign to a loop variable, and the generated IR for all 109 is
byte-identical. The error does **not** suggest `var`, because there is no
`var` form of a `for` binding; the custom message is keyed by
`(id(defining env), name)` so that shadowing cannot make one binding
borrow another's explanation.

**M1's walk is generic, not a visitor** (step 4, as built). Finding "does
this method write `self`?" is a walk over the frozen dataclasses, not a
visitor per node type, and the reason is asymmetric risk: a visitor that
forgot a node type added later would *silently miss* a mutation, and a
missed M1 is a method that writes the caller's copy without saying so. A
generic walk cannot be wrong about a node it has never heard of. It finds
writes nested arbitrarily deep and inside closures, both tested.

The predicate it uses is `self`-storage, not `self`-anything.
`self.n = 1` writes these bytes; `self.items[0] = 1` does not, because
`Array` stays a reference type; `self.inner.x = 1` does when `inner` is a
value-class field and does not when it is a `ref class` field. The second
of those is the wart named below, and the reason Swift's rule catches a
case Omni's cannot.

**The trait-signature rule is live today**, unlike M1 and M2: it compares
two declarations and needs no value type to be meaningful. An override
may be *less* mutating, never more — a caller that reached the method
through the trait was checked against the trait's bit, so an override
that newly mutates would write a receiver the caller was told it could
hold immutably. A class that takes the trait's default body inherits the
bit, which means M2 applies at its call sites even though the class
declares nothing.

**`_immutable_receiver_reason` is M2's predicate and M3/M4's too.**
Written once in step 4 for M2, wired to the assignment rules in step 5:
"can this expression be mutated through" is the same question whether
what follows is a `mutating` call or a field store, and two
implementations of it would be two chances to disagree.

**`ref` is contextual, not reserved** (step 3, as built). It is special
only immediately before `class`, which `_at_ref_class` settles with two
tokens of lookahead — `class` cannot follow an identifier in any other
construct. Reserving the word would take a short, obvious name away from
every program ever written, for nothing: Rust reserved `ref` and then had
to add raw identifiers (`r#ref`) to hand it back. The repository already
had the precedent in `as` (ADR #64's `_match_alias`). Two consequences
worth knowing: `export` validates what follows it against a tuple of
*token types*, so the contextual case had to be added there by hand; and
`ref Point { ... }` is not a parse error but an expression statement
followed by a class literal, which the checker then rejects as an
undefined variable. That is the correct behaviour for a contextual
keyword and is pinned by a test, because the tempting implementation
consumes `ref` on sight and reports a confusing error about `Point`.

**Step 7 is the riskiest and step 6 exists to dissolve it**: one
17-declaration flip becomes 17 independently bisectable ones.
`examples/17`'s `Player` goes first — it has a `String` field, an
`__init__`, a `mutating` method, trait conformance and private fields, so
it exercises nearly every path alone. `compiler/omnic/lexer.om`'s `Token`
is second.

**The allocation counter, not the clock, is the regression oracle.**
Assert as a *test* that `rc_escape` drops from 500,001 allocations to
under 32. A silent reversion to pointer storage — one `_llvm_type` that
should have been `_storage_type` — produces identical output and
identical timing-within-noise, and only the counter sees it.

## Migration budget

56 class declarations across 33 files, but **only 7 files contain field
assignments at all** — 59 sites:

| file | sites | action |
|---|---|---|
| `compiler/omnic/parser.om` | 21 | `ref class` on `Parser`, `Node` |
| `compiler/omnic/types.om` | 14 | `ref class` on `Checker`, `TypeEnv` |
| `std/regex.om` | 10 | `ref class` on `Inst`, `Cursor`, `CharClass`, `Threads` |
| `interpreter/stress/dsa.om` | 6 | `ref class`, or `var` + `mutating` |
| `compiler/omnic/lexer.om` | 4 | `ref class` on `Lexer`; **`Token` stays a value** |
| `examples/17_encapsulation.om` | 3 | **stays a value**: `let p` → `var p`, add `mutating` |
| `examples/05_classes_and_traits.om` | 1 | rewrite — it *teaches* aliasing |

Plus `examples/13` and four `examples/errors/weak_*` fixtures for M6.

Nothing needs restructuring: every hard site is one keyword at the
declaration. `compiler/build/omnic.om` regenerates via `omni flatten`.
`bootstrap.sh`'s generated `Widget_i`/`Named_i` pairs are single-`Int`
value classes with non-mutating trait methods and compile unchanged,
making bootstrap free coverage for traits on value types.

## The wart that needs a lint

`class Node { fields: Map<String, Any> }` — verbatim
`compiler/omnic/parser.om:79` — is a value type whose copies **share
mutable state**, because `Map` stays a reference type. Swift has the same
wart and is rescued from it by `Array`/`Dictionary` being
copy-on-write; Omni, by decision, is not.

This is not a reason to reopen ADR #53: copy-on-write reintroduces a
refcount check on every element write, and `Array<Point>` storing
`Point`s inline is the 12.4x with or without it. But the wart is real, it
is silent, it affects **both runtimes identically** so no oracle fires,
and the type system cannot see it. It needs an `omni lint` rule shipped
in the same release, a named section in `spec/04-memory-model-arc.md`,
and a sentence in the manual.

## Expected outcome

| benchmark | today | predicted |
|---|---|---|
| `rc_escape` | 104.1 ms, 23.5 MB, 500,001 allocs | **12–20 ms, ~5 MB, ~19 allocs** |
| `owned` | *inexpressible* | **~12–17 ms** — the headline deliverable |
| `rc_churn` | 364.8 ms, 6M allocs | **25–60 ms, 0 allocs** |
| `matrix` | 107.1 ms | **unchanged** — that is Problem 3, not this |

So the 12.4x on `rc_escape` should become roughly 1.5–2.5x and the 5.2x
memory gap close to near zero. It will not reach Rust's 8.4 ms, because
that needs inlining and vectorisation beyond what Omni emits — which is
the optimiser and check elimination, not this.

**Regression risk**: copying is not free. A wide value class returned
from a function inside a loop pays N stores where it paid one
retain/release pair; the crossover is roughly 4–8 fields. Every wide type
in the corpus becomes a `ref class`, so none is expected — but
`benchmarks/run.py --compare` runs before and after step 7 as the guard.

## Out of scope for v1

| omitted | cost |
|---|---|
| `inout` parameters | omnic's `Checker`/`TypeEnv`/`Parser` stay refcounted. Nearly free later: `mutating self` already *is* "pass the address, skip the copy", so `inout` is the same mechanism with a different spelling — v1.1, not v2 |
| Copy-on-write | the shared-mutable-field wart above; ADR #53 stays closed |
| Nested inline storage (`Array<Array<T>>`) | worth a measured 1.8x on `matrix`, the smallest of its three contributions; needs fixed-size array types or a flat-view type, neither designed |
| Struct `Map` keys | inexpressible today, and building it would retire the differential oracle |
| `weak`/`unowned` on a value class | near zero — meaningless without identity |
| `__init__` returning void for a value class | one redundant 16-byte struct copy per construction; no effect on the benchmarks, which construct by literal |
| Value-class codegen in `omnic` | omnic cannot compile a target program using one; consistent with its six other documented scope cuts, and `bootstrap.sh` keeps working because omnic's own source uses `ref class` |
| D4 class promotion | becomes dead code for value classes — but ADR #58/#59's "a non-escaping object costs zero" must be restated as being about `ref class` |

## Sources

- [Swift: structs vs classes](https://mad2.pages.mi.hdm-stuttgart.de/28-Swift-Struct-vs-Class.html), [why prefer a struct](https://instagit.com/apple/swift/swift-struct-vs-class-why.md)
- [Nim: objects, refs and destructors](https://nim-lang.org/araq/destructors.html), [destructors spec](https://docs.w3cub.com/nim/destructors)
- [ARC Optimization for Swift](https://apple-swift.readthedocs.io/en/latest/ARCOptimization.html)
- ADR #14 (breaking changes pre-1.0), #53 (the runtimes disagreeing about container semantics), #58/#59 (D4 stack promotion), #64 (the byte-identical-IR staging technique), #65 (the optimiser)
