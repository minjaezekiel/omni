# 04 — Memory Model (ARC)

Implemented in `../interpreter/omnilang/arc.py` (M8, extended M15), hooked
into `../interpreter/omnilang/interpreter.py`. This is a **simulation**,
not real memory management — CPython's own garbage collector still owns
every Python object underneath. It exists to validate the retain/release
rules on paper (and via `--trace-arc`); the LLVM backend implements the
same rules for real, as explicit `dup`/`drop` instructions in OmniIR
that a verifier checks. The two are held to the same answers, which is
what makes the simulation worth keeping now that the real thing exists.

## Scope

Class instances, arrays and maps are tracked (`ArcSimulator.is_heap`).

**Strings are deliberately excluded**, and the reason is about the host
rather than the language: Omni strings are Python `str`, which CPython
interns, so two equal literals share an `id()` and identity-based
accounting would be *unsound* rather than merely incomplete. Native
`leaks` and the backend's own `alloc - free` counter cover string leaks,
and the bug class this simulation exists to catch is type-independent —
the lowering does not special-case types — so a leak reachable with a
String is reachable with an Array.

> **This scope was too narrow for nineteen milestones, and it cost eight
> real leaks.** Until M27 only class instances were tracked, and only
> those *bound to a name*. That made the simulation structurally unable
> to observe the one failure mode that has actually shipped: a
> **temporary** — a value produced by an expression, bound to nothing,
> and released on some paths out of its statement but not others.
> Differential testing against `omni run` is the method that has caught
> nearly every other bug in this project, and for this class it could
> never fire. See ADR #34.

**Tracking is always on, as of M15** — refcount bookkeeping is no longer
opt-in, because `weak`/`unowned` references (below) need it to actually
*do* something (auto-nil, dangling-access detection), not just power a
debug flag. `Interpreter(track_arc=...)` no longer gates the accounting
either; it now asks for the human-readable `events` log, which is
otherwise off because building it costs a formatted string on every
retain and release — and since temporaries joined the model, that is
every expression in the program. `trace_arc`/`omni run --trace-arc`
controls whether those events are *printed*. None of this has an
observable effect on a program that doesn't use `weak`/`unowned`: the
bookkeeping never raises and never changes a returned value.

## Containers are reference types, in both runtimes

A class instance, an `Array` and a `Map` are heap objects reached
through a handle. Binding one, passing it to a function, returning it,
or storing it in a field **aliases** it — it is never copied:

```
def grow(xs: Array<Int>) -> Int {
    push(xs, 99)
    return len(xs)
}
var a: Array<Int> = [1, 2]
println(grow(a))   // 3
println(len(a))    // 3 — `a` is the array `grow` appended to
```

That is what a compiled binary has always done: an `Array<Int>` is one
pointer, and there is no copy anywhere on that path.

> **The reference interpreter disagreed about this until M37**, and no
> test had ever noticed. `_coerce_int_to_declared_float` — the one
> funnel every *declared-type* site passes through, which exists so
> `let x: Float = 5` really holds `5.0` — rebuilt the container at every
> one of those sites in order to widen its elements. So a `let`/`var`
> with an annotation, a parameter, a return, or a class field silently
> gave `omni run` **value** semantics: `grow` above printed `3` then
> `2`. It now returns the original object whenever the widening walk
> converted nothing, which is every case that is not an actual `Int` ->
> `Float` widening.
>
> Found by writing the M37 regex engine in Omni, whose compiler passes
> its instruction array to the functions that fill it — the first
> program in the project to depend on the aliasing. See ADR #53.

## A String carries one extra word (M42)

```
ordinary object:  [ header(16) ][ payload ]
                                 ^ the pointer Omni holds

String:           [ i64 len ][ header(16) ][ bytes... NUL ]
                                             ^ the pointer Omni holds
```

The header still sits immediately behind the payload in both cases, so
`retain`, `release`'s counting, and every `weak`/`unowned` operation are
identical for a String and for anything else — and a String is still one
pointer wide, still accepted by `strlen`, `strcmp`, `puts` and
`printf("%s")`, and still a valid `const char*` at the FFI boundary.

Only the **base of the allocation** differs, which matters in exactly
one place: `free`. `release` recognises a String by its destructor
pointer — a distinct `omni.destroy.string` whose body is empty and which
exists only as that tag — and hands back `p - 24` rather than `p - 16`.
The pointer is already in a register there, three instructions after
`release` loads it to call the destructor, so recognising one costs a
compare and a `select` on the path that runs once per object.

The alternative was widening the shared header for everyone, which would
have cost +8 bytes on every class, enum, array and closure to give one
type an O(1) length. See ADR #56 for the measurement and for the one
invariant this layout could corrupt a heap by violating.

## The ownership convention

Four rules, and everything below is a consequence of them.

1. **A producer hands back +1.** A class/array/map literal, a constructor,
   a function or method result, `pop`, `keys`, `values`, a string
   concatenation — each yields a reference its receiver owns.
2. **A load hands back +0 (borrowed).** An identifier, a field read, an
   index read, a map get: each names something somebody else owns.
   Borrowing costs nothing and obliges nothing.
3. **A store into a slot retains**, taking the new value *before*
   releasing the one it displaces, so `x = x` cannot free the value
   between the two.
4. **A `return` hands back +1 and does not release.** Ownership transfers
   to the caller; the returned value is exempt from its function's
   scope-exit releases.

Rule 4 replaces an earlier simplification in which the simulation
released a returned value and let the caller retain it again. That always
reached the right final number, but it dipped the count through zero on
the way — logging a "deallocated" line for a value that was alive one
statement later — and, more importantly, it described a model the native
backend could not be compared against. Both now implement the same
convention.

## The coverage invariant

> **Every +1 reference is released exactly once on every path from its
> creation to the point where its function exits.**

"Exactly once" is the half that prevents a double free. **"Every path" is
the half that prevents a leak, and it is the half that was missing from
this document until M27.** Three corollaries, each of which corresponds
to a real bug that shipped:

- **An early `return`, `break` or `continue` releases every pending +1 it
  unwinds past** — including the temporaries of statements it is jumping
  out of the middle of, not merely the innermost one.
- **A region that executes a different number of times than the statement
  containing it owns its own temporaries.** A `while` condition is
  re-evaluated every iteration while its statement ends once; a
  short-circuit's right operand is evaluated conditionally. Both must
  release what they allocate, where they allocate it.
- **A value moved into a longer lifetime is released by exactly one
  owner** — the one it moved to.

### How each layer enforces it

| Layer | Mechanism |
|---|---|
| Reference interpreter | **By construction.** `Interpreter._exec` pushes a temporary frame and pops it in a `finally`; `return`/`break`/`continue` are exceptions, so every exit path unwinds through it. |
| OmniIR | **By verification.** `verify.py`'s `_check_cleanup_coverage` walks forward from each owned definition and rejects any path reaching a `ret` still holding it. |
| Native binary | **By counting.** `alloc - free` from the instrumented build is the number of managed objects alive at exit; nonzero is a leak. Works on every platform, with no sanitizer. |

The interpreter gets the invariant free from its host language. A
compiler has to construct it, which is why the native backend needed a
single cleanup stack (ADR #33) after getting it wrong once per construct.

## Retain/release rules

Every rule below fires only when the value involved is heap-allocated
(`ArcSimulator.retain`/`release` no-op otherwise) — **except a `weak`- or
`unowned`-declared field, which never retains at all** (see "weak /
unowned references" below):

| Event | Rule |
|---|---|
| **expression producing a value bound to nothing** | **the enclosing statement owns it; release it when that statement ends, by whatever path it ends** |
| `let`/`var` binding | retain the bound value |
| function/method parameter binding | retain each argument |
| method call | retain the receiver bound to `self` |
| `for x in ...` | retain the loop variable each iteration |
| identifier reassignment (`x = ...`) | release the old value, retain the new one |
| class field overwrite (`obj.field = ...`) | release the old field value, retain the new one (unless `weak`/`unowned` — see below) |
| class literal construction | retain every class-typed field value being stored into it (unless `weak`/`unowned`) |
| **object deallocation** | **release everything it owns — its fields — before its own storage goes back** |
| block / function / method scope exit | release every value bound directly in that scope |
| `return` | transfer +1 to the caller; the returned value is exempt from this function's scope-exit releases |
| `break` / `continue` | release the current loop iteration's loop variable, and every pending temporary being jumped past, before leaving |
| program exit | release the program's own top-level bindings, so that anything still alive afterwards is a genuine leak |

The first row is the one this table lacked until M27, and it is where
every leak in this project's history lived. The
**object deallocation** row is its mirror: class fields were retained at
construction from M8 onward and never released, so in the simulation
every instance with a managed field leaked one object — invisible for
nineteen milestones because nothing ever asked what was still alive at
the end.

## Returning a value doesn't leak or double-free it

`return` takes a reference *before* anything unwinds, and the returned
value is then exempt from its function's scope-exit releases. Concretely:

```
def make() -> Box {
    let b = Box { value: 1 }
    return b
}
let kept = make()
```

`let b` retains (→1); `return b` retains for the transfer (→2); the
statement's own temporaries and then the function's scope go, releasing
`b`'s binding (→1); the caller receives the value already owned and
`let kept` claims it. The count never reaches zero, so nothing is
reported deallocated, and the final answer — exactly one live reference,
owned by `kept` — is the same as before.

**This replaces an earlier simplification** (M8–M26) in which the
returned value was released with everything else and re-retained by the
caller. That also landed on the right final number, but it dipped through
zero on the way, printing a "deallocated" line in a `--trace-arc` log for
a value that was alive one line later. The document called the real
convention "worth adopting in Phase C" — and adopting it turned out to
matter for more than log cleanliness: while the interpreter modelled
ownership differently from the backend, the two could not be compared,
and a leak in one could not be detected by diffing against the other.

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

**Native implementation (M30) — the guarantee, not the mechanism.** The
compiled backend implements the *same observable behaviour* with a
different mechanism: the object header carries a second count
(`{ i32 strong, i32 weak, destroy* }`, Rust's `RcBox`), a `weak`/`unowned`
field bumps the target's weak count, the destructor runs at `strong == 0`,
and the storage is freed only at `strong == 0 && weak == 0`. A weak read
is then simply `strong == 0 ? none : Some(retain(p))` and an unowned read
panics where that is `none` — evaluated **lazily, at read time**, with no
proactive walk of a `(holder, field)` set. That is not a weaker guarantee:
a program can observe a weak slot only by reading it, so proactive nil-out
and a checked lazy read are indistinguishable. The proactive description
above is what the *interpreter* does; both runtimes satisfy the same
promise — *a weak read after the target dies is `none`* — and
`examples/13` compiles and runs identically under each. See
docs/decisions.md ADR #50.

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
