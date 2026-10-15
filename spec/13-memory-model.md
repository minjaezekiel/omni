# 13 — The Memory Model

**Status: normative for what exists; a design for what does not.** Omni
has no threads today — `spawn` and `await` run on one thread, on a
single-threaded FIFO scheduler matching `asyncio`'s ready-queue order
(M28c). This document says what is atomic and with what ordering, which
happens-before edges the language guarantees, and — the part that
matters most — **exactly which race is still open and what closes it**.

It exists because `docs/roadmap.md` lists D6 as *blocking threads*, and
because a memory model written after the fact is a description of
whatever was built rather than a specification anything was held to.

## 1. What is atomic, and with what ordering

Every reference-count operation is atomic as of this document. The
orderings are not interchangeable and each is chosen for a reason, not
for cost.

| Operation | LLVM ordering | Why |
|---|---|---|
| `omni.retain` (strong +1) | `atomicrmw add … monotonic` | A retain **publishes nothing**. The caller already holds a reference, so the object is already reachable from it and already visible to it. All that is required is that no two increments lose each other. `Arc::clone` uses `Relaxed` for the same reason. |
| `omni.release` (strong −1) | `atomicrmw sub … release` | Everything this thread wrote to the object must be visible to whichever thread runs the destructor, which may be a different one. |
| destructor entry | `fence acquire` | Pairs with the release above, so the thread that reclaims sees every write made by every thread that previously held a reference. **Without this, a destructor can read fields it cannot see.** |
| `omni.weak_retain` / `weak_release` | `add … monotonic` / `sub … release` | Same argument as the strong pair. |
| cross-count reads | `load atomic … monotonic` | The ordering is already established by the release/acquire on the decrements; these reads only need to not tear. |

**Why the acquire fence is the load-bearing line in the runtime.**
Everything else here would still be *memory-safe* under a stronger
ordering, merely slower. The fence is the only place where getting it
wrong produces a read of memory this thread has no edge to. RustBelt
found a real data race in `Arc` that everyone believed correct; this is
the shape of thing it found.

**The cost, measured rather than asserted** (ADR #62): `rc_churn`,
2,000,000 reference-count operations and almost nothing else, is
**11–21% slower** than the non-atomic version across repeated runs.
Programs whose reference-count traffic D4 already removed —
`escape_locals` and `array_locals`, both at zero RC operations — pay
**nothing**. That contrast is the whole argument for §5: the cheapest
atomic is the one not executed.

## 2. The open race, and what closes it

> **Omni must not spawn an OS thread until this is closed.** It is
> recorded here rather than in a comment because it is the one thing
> standing between the current runtime and a sound concurrent one.

Making the counters atomic was **necessary and is not sufficient**. The
storage is freed when *both* counts reach zero, and each path reads the
other count independently:

```
Object: strong = 1, weak = 1  (one weak/unowned field points at it)

Thread A — omni.release            Thread B — omni.weak_release
---------------------------        ----------------------------
atomicrmw sub strong -> 0
                                   atomicrmw sub weak -> 0
destroy(payload)
load atomic weak   ==> 0
  -> free                          load atomic strong ==> 0
                                     -> free            <-- DOUBLE FREE
```

Both observe the other count at zero and both reclaim. No ordering fixes
this, because it is not a visibility problem: it is two decisions made
from two reads where exactly one decision must be made.

**The fix is `Arc`'s structure: the strong references collectively hold
one weak reference.** An object is born `strong = 1, weak = 1`, where
that weak count belongs to the *strong group* rather than to any field.
`release` at `strong == 0` runs the destructor and then performs a
`weak_release`, dropping the group's own weak reference. Only
`weak_release` ever frees, and only one decrement can take the weak
count to zero — so exactly one caller reclaims, by construction rather
than by timing.

It is not applied yet because it moves a value two shipped milestones
depend on: M30 (ADR #50) gives a new object `weak = 0` and frees at
"both zero", and D4a (ADR #58) uses `weak = 1` as the sentinel meaning
"this storage belongs to the frame, never free it". Under the new scheme
`weak = 1` is the ordinary state, so a stack-promoted object needs a
different marker. That is a deliberate change with its own
verification, not a line edit.

## 3. Happens-before

Omni guarantees these edges today. Each is a consequence of the
single-threaded scheduler, and each must still hold when threads land.

- **Program order.** Within one task, every statement happens-before the
  next. Omni has no reordering of its own and runs LLVM at `-O0`
  (ADR #36), so this is currently trivial; it remains normative.
- **`spawn f()` happens-before the first instruction of `f`.** A task
  sees everything its spawner had written. `spawn` schedules rather than
  starts (M28c's initial suspend), so the edge is the scheduling, not
  the call.
- **The end of a task happens-before the `await` that observes it.**
  Whoever awaits a task sees everything that task wrote.
- **An `await` suspension point is a path split**, not a sequence point:
  a value live across one is owned by the coroutine frame rather than by
  the cleanup stack (ADR #33), and D2e's verifier rule treats it as a
  branch.

Not yet specified, because the mechanisms do not exist: behaviour
scheduling and region transfer (D7). When they land they must define
their edges here before they are implemented, not after.

## 4. Publication safety

An object becomes visible to another task only by being passed to
`spawn`, or — once regions exist — by region transfer. There is no
shared mutable global reachable from two tasks, because there are no
threads; a module-level `var` is reachable from every task but only one
runs at a time.

**This is the guarantee that regions must preserve** rather than a
property to be rediscovered: a program must not be able to observe a
partially constructed object. Today that holds because construction and
publication cannot interleave. Under D7 it must hold because the
capability system says so.

## 5. Where atomics are *not* required, and why that is the plan

Correct by default, fast by analysis — the rule from ADR #30. Atomic is
the fallback, and three mechanisms keep the common path off it:

1. **A frame-local object needs no atomics at all.** D4a (ADR #58) already
   proves objects do not escape their frame, and its escape analysis
   treats *any* capture as escaping — so a promoted object cannot be
   reached by another thread. Its count can be non-atomic soundly, on
   evidence the compiler already has. This is the cheapest available
   win and it is not yet taken.
2. **A region-local object needs no atomics**, because a region is owned
   by one thread (spec/12 §4). This is the largest win and it falls out
   of the ownership model rather than costing anything.
3. **Biased reference counting** (Choi et al., PACT 2018) covers what
   remains: a non-atomic half owned by the object's owning thread and an
   atomic half shared by every other, both checked against zero on
   release. Reported at ~7.3% over full-atomic while preserving
   immediate reclamation.

**An immortal count stays non-atomic and always will**: a string literal
is born `IMMORTAL_REFCOUNT`-strong and can never be freed, so no thread
can observe a transition that matters. ADR #32 measured the alternative
— an explicit immortal *check* — at +10.9% on `word_frequency` and
rejected it; that trade is worth revisiting once counts are atomic,
because the skipped work becomes a contended read-modify-write on a line
shared by every thread, which is exactly what PEP 683 exists to avoid.
If that day comes, copy PEP 683's form precisely: mark with the top two
bits and test only the top one, because this count drifts downward.

## 6. What `compute(unsafe)` suspends

Nothing yet, and that is deliberate. `compute(unsafe)` is parsed and
recorded only (spec/08), and until this document says precisely which
guarantee it lifts, it lifts none. A modifier that is believed to permit
something it does not is worse than one that does nothing.

When it becomes real it must name each guarantee it suspends
individually. "Unsafe" as a single switch over every rule above is how a
memory model stops being checkable.

## 7. A mechanized proof is a goal, not a promise

The core calculus should eventually have a machine-checked soundness
proof. RustBelt found a real data race in `Arc` — code reviewed by
thousands and believed correct for years — which is the argument for
doing it and the reason the open race in §2 is written down in full
rather than summarised: a proof attempt that cannot see the hole proves
the wrong theorem.

---

## References

- Choi et al. *Biased Reference Counting: Minimizing Atomic Operations
  in Garbage Collection.* PACT 2018.
- Jung et al. *RustBelt: Securing the Foundations of the Rust
  Programming Language.* POPL 2018.
- Clebsch et al. *Deny Capabilities for Safe, Fast Actors.* AGERE 2015.
- *ARC Optimization for Swift* — RC identity and OSSA borrow scopes.
- PEP 683 — Immortal Objects.
- The LLVM Language Reference, *Atomic Memory Ordering Constraints*.
