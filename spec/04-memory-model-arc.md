# 04 — Memory Model (ARC)

Implemented in `../interpreter/omnilang/arc.py` (M8), hooked into
`../interpreter/omnilang/interpreter.py`. This is a **simulation**, not real
memory management — CPython's own garbage collector still owns every Python
object underneath. The point of `ArcSimulator` is to validate the
retain/release rules on paper (and via `--trace-arc`) before Phase C has to
implement them for real at the LLVM IR level.

## Scope

Only `ClassInstance` values are tracked (`ArcSimulator.is_heap`). Arrays,
maps, and closures are real heap values too and will need the same
treatment eventually, but classes are the only construct that can form a
reference cycle today (a class field can hold another class instance; an
array/map can't yet hold a reference back to its own container in a way
that matters here), so they're the only ones this milestone tracks. This
keeps the simulation focused on the thing it exists to validate: does the
retain/release accounting actually balance, and can it detect a cycle.

Tracking is **opt-in** (`Interpreter(track_arc=True)`, or `omni run
--trace-arc file.om` from the CLI) — a normal run pays zero cost for it.

## Retain/release rules

Every rule below fires only when the value involved is a class instance
(`ArcSimulator.retain`/`release` no-op otherwise):

| Event | Rule |
|---|---|
| `let`/`var` binding | retain the bound value |
| function/method parameter binding | retain each argument |
| method call | retain the receiver bound to `self` |
| `for x in ...` | retain the loop variable each iteration |
| identifier reassignment (`x = ...`) | release the old value, retain the new one |
| class field overwrite (`obj.field = ...`) | release the old field value, retain the new one |
| class literal construction | retain every class-typed field value being stored into it |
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

## Cycle detection

`ArcSimulator.find_cycles()` does a DFS over every currently-tracked
(refcount > 0) class instance, following class-typed fields as edges. A
back-edge to a node already on the DFS stack is a cycle: those instances
only keep each other alive, which is exactly the case pure reference
counting can never reclaim.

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
filled in later. Phase C's plan already flags `weak`/`unowned`
annotations as the answer for breaking them (this milestone only detects
cycles, it doesn't collect them — nothing here frees anything for real).

`find_cycles()` is additionally tested directly against a hand-built
object graph (`tests/test_arc.py`), independent of the Omni-source path
above — a class can also reference *itself* after construction via field
mutation (`node.fields["next"] = node`, done from Python in the test),
which the detector correctly reports as a one-element cycle.

## `--trace-arc`

```
omni run --trace-arc examples/05_classes_and_traits.om
```

Prints one `[arc] retain ...` / `[arc] release ...` line per simulated
event, in the order they happen, alongside the program's normal output —
useful for visually walking through whether the retain/release rules above
actually produce the lifetime you'd expect for a given program.
