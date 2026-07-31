# 04 — Memory Model (ARC)

Implemented in `../interpreter/omnilang/arc.py` (M8, extended M15), hooked
into `../interpreter/omnilang/interpreter.py`. This is a **simulation**,
not real memory management — CPython's own garbage collector still owns
every Python object underneath. The point of `ArcSimulator` is to validate
the retain/release rules on paper (and via `--trace-arc`) before Phase C
has to implement them for real at the LLVM IR level.

## Scope

Only `ClassInstance` values are tracked (`ArcSimulator.is_heap`). Arrays,
maps, and closures are real heap values too and will need the same
treatment eventually, but classes are the only construct that can form a
reference cycle today (a class field can hold another class instance; an
array/map can't yet hold a reference back to its own container in a way
that matters here), so they're the only ones this milestone tracks. This
keeps the simulation focused on the thing it exists to validate: does the
retain/release accounting actually balance, and can it detect a cycle.

**Tracking is always on, as of M15** — refcount bookkeeping is no longer
opt-in, because `weak`/`unowned` references (below) need it to actually
*do* something (auto-nil, dangling-access detection), not just power a
debug flag. `Interpreter(track_arc=...)` is still accepted for backward
compatibility but no longer gates anything; `trace_arc`/`omni run
--trace-arc file.om` still controls only whether `[arc] ...` events are
*printed*. This has no observable effect on programs that don't use
`weak`/`unowned` and don't inspect `interp.arc` directly — the bookkeeping
itself never raises or changes a returned value, only what an explicit
`--trace-arc` run prints.

## Retain/release rules

Every rule below fires only when the value involved is a class instance
(`ArcSimulator.retain`/`release` no-op otherwise) — **except a `weak`- or
`unowned`-declared field, which never retains at all** (see "weak /
unowned references" below):

| Event | Rule |
|---|---|
| `let`/`var` binding | retain the bound value |
| function/method parameter binding | retain each argument |
| method call | retain the receiver bound to `self` |
| `for x in ...` | retain the loop variable each iteration |
| identifier reassignment (`x = ...`) | release the old value, retain the new one |
| class field overwrite (`obj.field = ...`) | release the old field value, retain the new one (unless `weak`/`unowned` — see below) |
| class literal construction | retain every class-typed field value being stored into it (unless `weak`/`unowned`) |
| block / function / method scope exit | release every value bound directly in that scope |
| `break` / `continue` | release the current loop iteration's loop variable before leaving |

## Returning a value doesn't leak or double-free it

A function's scope-exit release (the last rule above) applies uniformly,
**including** to a value being `return`ed out of that scope — there's no
special-cased "skip the value that's escaping" logic. Concretely, for:

```
def make() -> Box {
    let b = Box { value: 1 }
    return b
}
let kept = make()
```

the simulated sequence is: `let b` retains (→1), the block's scope-exit
release on `return` drops it to 0 (simulated dealloc), and `let kept`
retains it fresh (→1). The **final** count is correct (exactly one live
reference, owned by `kept`) — the same value was never actually freed by
CPython, only *our bookkeeping* dipped to zero and back. This was a
deliberate simplification decided during implementation: the alternative
(skip releasing a value identified as "the one being returned") turns out
to *under-count* it, because the value already carries the retain from its
original `let` — skipping the release and then having the caller retain
again double-counts it. Always-release-then-re-retain is simpler and always
lands on the right final number; the cost is a momentary "deallocated" line
in a `--trace-arc` log for a value that's actually still very much alive
one line later. Real ARC implementations avoid that blip with a "+1
returned, no release" calling convention — worth adopting in Phase C, not
necessary for a bookkeeping simulation whose only job is to get the final
answer right.

## `weak` / `unowned` references (M15)

`weak parent: Node?` and `unowned owner: Owner` — class field modifiers
(mutually exclusive), the Swift-model already named (unimplemented) in
Phase C's original outline. Neither keeps its target alive: retaining a
`weak`/`unowned` field is a no-op (see the retain/release table above),
so it never contributes to the target's refcount. Both are restricted to
class types (`weak` must additionally be Optional) — meaningless on
anything ARC doesn't track. See spec/03-types-and-inference.md's
Modules-adjacent sibling section for the exact type-checker rules; this
section covers the runtime behavior.

**The difference between them is what happens after the target's
refcount hits zero:**

- **`weak`** proactively resets itself to `none` at the *exact moment*
  the target deallocates (`ArcSimulator._nil_out_weak_refs`, called from
  `release()`), not lazily on next read. This requires `ArcSimulator` to
  track, per target, every `(holder, field_name)` pair currently weakly
  pointing at it (`weak_holders`) — populated by `retain_weak()` at
  construction/assignment, cleaned up by `release_weak()` on overwrite.
- **`unowned`** has no such safety net — it's checked lazily, at the
  point something actually reads the field
  (`interpreter.py`'s `_lookup_member`, via `arc.is_alive(value)`), and
  raises a runtime error ("accessed 'unowned' field '...' after its
  target was already deallocated") if the target's refcount has already
  hit zero. Nothing proactively happens at dealloc time — `unowned`
  trusts the programmer that the reference won't outlive its target, the
  same trade Swift makes for the same reason (skipping the Optional
  wrapper and the write-time bookkeeping `weak` needs).

```
class Node { name: String, weak parent: Node? }

def build() -> Node {
    let root = Node { name: "root", parent: none }
    let leaf = Node { name: "leaf", parent: Some(root) }
    return leaf
}
let leaf = build()          // root's only strong reference (the local
                             // `let root`) is gone the moment build()
                             // returns — leaf.parent is `none` here,
                             // automatically, not stale
```

See `examples/13_weak_and_unowned_references.om` for a complete worked
example of both, and `examples/errors/` for the four type-checker
diagnostics (`weak` on a non-Optional or non-class type, `unowned` on an
Optional or non-class type).

## Cycle detection

`ArcSimulator.find_cycles()` does a DFS over every currently-tracked
(refcount > 0) class instance, following class-typed fields as edges —
**except `weak`/`unowned` fields (M15), which are excluded from the graph
entirely** (`ArcSimulator.is_non_owning`, populated once per
`(class_name, field_name)` when a class is declared): they never
incremented a refcount in the first place, so a "cycle" that only closes
through one isn't a real uncollectable cycle — deliberately breaking
exactly that is the whole reason `weak`/`unowned` exist. A back-edge to a
node already on the DFS stack, through an *owning* field, is a cycle:
those instances only keep each other alive, which is exactly the case
pure reference counting can never reclaim.

**Genuine two-class cycles are now constructible in pure Omni source, as
of `Option<T>` landing in M11** — this is exactly the mechanism this
section originally predicted would unlock them: a class field can be left
empty (`none`) at construction and filled in afterward via field
assignment, so two classes can be handed a reference to each other after
both already exist:

```
class Node { next: Option<Node> }
let a = Node { next: none }
let b = Node { next: Some(a) }
a.next = Some(b)                 // a -> b -> a, a genuine cycle
```

`retain`/`release`/`find_cycles` all unwrap a `Some(...)` payload
(`ArcSimulator._unwrap`) before checking whether it's heap-tracked, so
this cycle is both correctly refcounted (`--trace-arc` shows both nodes
retained twice — once from their `let` binding, once from being stored in
the other's field) and correctly reported by `find_cycles()`. This is the
same reason real ARC languages need `weak`/`unowned` references at all —
cycles only become *buildable* once a reference can be left empty and
filled in later. Respelling the cyclic field above as `weak next:
Option<Node>` (M15, see above) is exactly how you'd break this specific
cycle in real Omni source today — `find_cycles()` no longer reports it,
and `a`/`b`'s refcounts drop to 0 at ordinary scope exit instead of
requiring a collector. Note that `find_cycles()` itself still doesn't
*collect* anything even for a genuinely uncollectable cycle — it only
detects and reports; nothing here frees anything for real, since this
whole simulator sits on top of CPython's own GC regardless.

`find_cycles()` is additionally tested directly against a hand-built
object graph (`tests/test_arc.py`), independent of the Omni-source path
above — a class can also reference *itself* after construction via field
mutation (`node.fields["next"] = node`, done from Python in the test),
which the detector correctly reports as a one-element cycle.

## Atomic refcounts (locked decision, not yet actionable)

`docs/decisions.md` ADR #16 locks in that ARC refcount operations must be
atomic — a real requirement once Phase C's native backend has genuine OS
threads. No code change accompanies that decision here: Phase A/B run
single-threaded Python, and `asyncio`'s structured concurrency
(`spawn`/`await`, see spec/06) is cooperative scheduling on one thread,
not preemptive parallelism — there is no real race for `self.refcounts[key]
+= 1` to protect against yet, and adding synchronization primitives with
nothing to synchronize against would be pure ceremony.

**Phase C update (M26b):** the native backend's refcounts are likewise
non-atomic, and for the same reason — it is single-threaded, since
`async def` and `spawn` are both rejected outright by the codegen. This
is no longer a "revisit someday" item: making `omni.retain`/
`omni.release` (in `../interpreter/omnilang/llvm_runtime.py`) use
`atomicrmw` with release/acquire ordering is now recorded in
`../docs/roadmap.md` as a **blocking prerequisite** of native threads or
a real async backend. Nothing else in the codebase touches a refcount,
so the edit itself is small; the risk is forgetting it.

## `--trace-arc`

```
omni run --trace-arc examples/05_classes_and_traits.om
```

Prints one `[arc] retain ...` / `[arc] release ...` line per simulated
event, in the order they happen, alongside the program's normal output —
useful for visually walking through whether the retain/release rules above
actually produce the lifetime you'd expect for a given program.
