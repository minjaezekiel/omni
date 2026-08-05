from __future__ import annotations

from typing import Any

from .values import ClassInstance, NoneValue, SomeValue

#: The exact types that participate in reference counting. A tuple for
#: `isinstance`, a set for the hot-path `type(...) in` test.
_OWNED_TYPES = frozenset({ClassInstance, list, dict})


class ArcSimulator:
    """A parallel accounting system that models Omni's ARC memory model
    without actually managing memory — CPython's own GC still does that.
    The point is to validate the retain/release rules (spec/04) and surface
    reference cycles before Phase C has to implement this for real at the
    LLVM IR level.

    **What this tracks, and why it grew.** Through M8–M26 it tracked only
    class instances bound into an `Environment`. That made it structurally
    blind to the one bug class that has actually cost this project real
    leaks — eight of them across three milestones — because every one was
    a *temporary*: a value produced by an expression, bound to nothing,
    and released (or not) on some path out of the statement that made it.
    A simulator that only sees bindings cannot see a temporary, so
    differential testing against `omni run` — the method that has caught
    nearly everything else here — could never fire for it.

    It now models the full convention spec/04 states: producers hand back
    +1, loads hand back +0, a statement owns the temporaries it makes, and
    a `return` transfers its +1 to the caller. That makes `live_objects()`
    at program exit a real leak report, on any platform, with no
    sanitizer and no macOS `leaks`.

    Tracked: `ClassInstance`, arrays (`list`) and maps (`dict`).
    **Strings are deliberately excluded**: Omni strings are Python `str`,
    which CPython interns, so two equal literals share an `id()` and
    identity-based accounting would be unsound rather than merely
    incomplete. Native `leaks` and the backend's own `alloc - free`
    counter still cover string leaks, and the bug class itself is
    type-independent — the lowering does not special-case types — so a
    leak reachable with a String is reachable with an Array.

    `Some(...)`-wrapped values are unwrapped transparently (`_unwrap`)
    before every retain/release/cycle-scan check — Option<T> (M11) is
    exactly the mechanism spec/04 predicted would eventually make real
    class-to-class cycles constructible (a field can now be left `none`
    and filled in later), so tracking has to see through the wrapper for
    that prediction to actually hold once it happens.
    """

    def __init__(self, trace: bool = False, record: bool = False):
        self.trace = trace
        #: Whether to keep the human-readable `events` log. Off unless
        #: asked, because building it is pure overhead on the
        #: interpreter's hot path — see `_record`.
        self.recording = trace or record
        self.refcounts: dict[int, int] = {}
        # Holds a *strong* reference to everything tracked, which is not
        # incidental: this table is keyed by `id()`, and CPython recycles
        # an id the moment its object is freed. Pinning is what stops a
        # fresh allocation from being mistaken for one already counted.
        # The same trap, unpinned, produced a real bug in OmniIR's
        # block-argument forwarding map (ADR #31).
        self.tracked_objects: dict[int, Any] = {}
        self.events: list[str] = []
        # The +1 values each executing statement produced and nothing has
        # claimed. Pushed and popped by `Interpreter._exec` inside a
        # `try/finally`, which is what makes the interpreter correct on
        # *every* exit path for free — `return`/`break`/`continue` are
        # exceptions here, so they unwind through it. The native backend
        # has to construct that same guarantee by hand, and getting it
        # wrong eight times is what D2e was.
        #
        # One flat list plus a stack of marks, rather than a list per
        # statement: `_exec` runs for every statement in the program
        # including every iteration of every loop body, so a frame that
        # allocates nothing is worth the slight awkwardness. This is the
        # interpreter's hot path.
        self.temporaries: list[Any] = []
        self.marks: list[int] = []
        # `refcounts`/`tracked_objects` as they stood at the program's
        # last statement, captured before its globals are torn down. Two
        # different questions are worth asking and both deserve an
        # answer: "did the retain/release rules keep the right things
        # alive *while* the program ran" (these) and "did anything
        # survive that should not have" (`leak_report`, after teardown).
        self.counts_at_exit: dict[int, int] = {}
        self.objects_at_exit: dict[int, Any] = {}
        # M15 — (class_name, field_name) pairs declared `weak`/`unowned`:
        # non-owning, so retain/release are no-ops for them (they don't
        # keep a target alive), and find_cycles() skips them as graph
        # edges (a cycle closed only through a non-owning field isn't a
        # real uncollectable cycle — breaking exactly that is the whole
        # point of weak/unowned). Populated once per (class, field) by the
        # interpreter when a class is declared — static, per-declaration
        # info, not per-instance.
        self.non_owning_fields: set[tuple[str, str]] = set()
        # target id -> [(holder, field_name), ...] currently *weakly*
        # (not unowned) pointing at it — used to auto-nil those fields
        # back to `none` when the target's refcount hits zero.
        self.weak_holders: dict[int, list[tuple[ClassInstance, str]]] = {}

    def snapshot(self) -> None:
        """Freeze the live tables, for the questions that are only
        meaningful *before* the program's globals are released."""
        self.counts_at_exit = dict(self.refcounts)
        self.objects_at_exit = dict(self.tracked_objects)

    @staticmethod
    def _unwrap(value: Any) -> Any:
        return value.value if isinstance(value, SomeValue) else value

    #: The exact types worth a second look on the interpreter's hot path.
    #: `_eval` runs for every sub-expression in the program, and the
    #: overwhelming majority of results are `int`/`str`/`bool`/`float`,
    #: for which one `type(...) in <set>` test is far cheaper than the
    #: `isinstance` chain `is_heap` performs. The set is a pre-filter,
    #: never the decision — `is_heap` remains the predicate.
    MAYBE_HEAP = frozenset({ClassInstance, list, dict, SomeValue})

    @staticmethod
    def is_heap(value: Any) -> bool:
        """Whether this value is reference-counted. See the class
        docstring for why `str` is excluded despite being managed in the
        native backend."""
        return isinstance(ArcSimulator._unwrap(value), (ClassInstance, list, dict))

    # -- statement temporaries (the coverage half of spec/04) -------------

    def push_frame(self) -> None:
        self.marks.append(len(self.temporaries))

    def pop_frame(self) -> None:
        """Release everything the finished statement still owns.

        Called from a `finally`, so it runs on the normal path, on a
        `return`, on a `break`/`continue`, and on a propagating error
        alike. That is the coverage invariant, obtained here for free
        from the host language — the guarantee the native backend has to
        build by hand and got wrong eight times."""
        mark = self.marks.pop()
        temporaries = self.temporaries
        while len(temporaries) > mark:
            self.release(temporaries.pop(), "statement temporary")

    def own_temporary(self, value: Any) -> Any:
        """Record a +1 value as owned by the statement being executed."""
        if self.marks and self.is_heap(value):
            self.temporaries.append(value)
        return value

    def is_tracked(self, value: Any) -> bool:
        return id(self._unwrap(value)) in self.refcounts

    def account_fresh(self, value: Any) -> None:
        """Apply spec/04's producer/load rule to one evaluated
        expression.

        **A producer hands back +1**, and a value nobody has counted yet
        is exactly that: a fresh allocation — a class, array or map
        literal, or a builtin such as `keys` that builds a new container.
        It starts at 1, owned by the statement being executed.

        **Everything else hands back +0.** An identifier, a field read,
        an index read all name something somebody else owns, so borrowing
        one costs nothing and obliges nothing. That asymmetry is the
        whole convention, and getting it backwards in either direction is
        a leak or a use-after-free.

        A *call* is deliberately not treated as a producer here even
        though it usually is one, because whether ownership transfers is
        the **callee's** business and not the call site's. `Some(x)` is a
        call that merely wraps a value it does not own; claiming its
        result would release `x` when the statement ended and free
        something still very much alive — which is exactly what it did,
        on the first attempt. A user-defined function marks its own
        transfer in `_exec_ReturnStmt`, and `_invoke_function_body` hands
        the already-owned result to the caller's frame.

        One method rather than `is_tracked` + `retain` + `own_temporary`
        because this runs for every expression the interpreter evaluates,
        and those three each re-derived the unwrapped value, its type and
        its id.
        """
        target = value.value if type(value) is SomeValue else value
        if type(target) not in _OWNED_TYPES:
            return
        key = id(target)
        if key in self.refcounts:
            return  # a load — somebody else owns it, borrowing is free
        self.refcounts[key] = 1
        self.tracked_objects[key] = target
        self._record(lambda: f"retain {self._label(target)}@{key:x} -> 1 (create)")
        if self.marks:
            self.temporaries.append(target)

    def mark_non_owning(self, class_name: str, field_name: str) -> None:
        self.non_owning_fields.add((class_name, field_name))

    def is_non_owning(self, class_name: str, field_name: str) -> bool:
        return (class_name, field_name) in self.non_owning_fields

    def is_alive(self, value: Any) -> bool:
        return id(self._unwrap(value)) in self.refcounts

    def retain_weak(self, holder: ClassInstance, field_name: str, value: Any, reason: str) -> None:
        """A `weak` field's value is stored *without* incrementing the
        target's refcount — it doesn't keep the target alive. Instead,
        `(holder, field_name)` is registered so that if the target is
        later deallocated (its real refcount hits zero), this field gets
        set back to `none` automatically — see `release()`. `value` is
        always an Option (`Some(...)` or `none`; checked statically)."""
        target = self._unwrap(value)
        if not self.is_heap(target):
            return  # `none` — nothing to weakly bind yet
        key = id(target)
        self.weak_holders.setdefault(key, []).append((holder, field_name))
        self._record(lambda: f"weak-bind {self._label(target)}@{key:x} <- {holder.class_name}.{field_name} ({reason})")

    def release_weak(self, holder: ClassInstance, field_name: str, value: Any, reason: str) -> None:
        """Unregisters a previously weak-bound `(holder, field_name)` pair
        — called when the field is overwritten, so a stale linkage can't
        outlive what it used to point at."""
        target = self._unwrap(value)
        if not self.is_heap(target):
            return
        pairs = self.weak_holders.get(id(target))
        if pairs is None:
            return
        try:
            pairs.remove((holder, field_name))
        except ValueError:  # pragma: no cover - defensive, shouldn't happen
            pass
        if not pairs:
            self.weak_holders.pop(id(target), None)
        self._record(lambda: f"weak-unbind {self._label(target)}@{id(target):x} <- {holder.class_name}.{field_name} ({reason})")

    def retain(self, value: Any, reason: str) -> None:
        value = self._unwrap(value)
        if not self.is_heap(value):
            return
        key = id(value)
        self.tracked_objects[key] = value
        self.refcounts[key] = self.refcounts.get(key, 0) + 1
        self._record(lambda: f"retain {self._label(value)}@{key:x} -> {self.refcounts[key]} ({reason})")

    def release(self, value: Any, reason: str) -> None:
        value = self._unwrap(value)
        if not self.is_heap(value):
            return
        key = id(value)
        count = self.refcounts.get(key, 0) - 1
        if count > 0:
            self.refcounts[key] = count
            self._record(lambda: f"release {self._label(value)}@{key:x} -> {count} ({reason})")
            return
        self._deallocate(key, value, reason)

    def _deallocate(self, key: int, value: Any, reason: str) -> None:
        """The uncommon half of `release`, kept out of it so the common
        one allocates nothing.

        Iterative, not recursive: deallocating the head of a long owning
        chain releases the next one, and a chain a loop can build is
        deeper than Python's stack. The same lesson `find_cycles` had to
        learn from a 5,000-node stress test.
        """
        pending = [(key, value, reason)]
        while pending:
            key, value, reason = pending.pop()
            self.refcounts.pop(key, None)
            self.tracked_objects.pop(key, None)
            self._record(lambda: f"release {self._label(value)}@{key:x} -> 0, deallocated ({reason})")
            self._nil_out_weak_refs(key)
            # Run the destructor: whatever this object retained, it now
            # gives back. Missing since M8 — class fields were retained at
            # construction and never released, so every instance with a
            # managed field leaked one object in the model. It stayed
            # invisible for eighteen milestones because nothing ever asked
            # what was still alive at the end.
            for owned in self._owned_contents(value):
                owned_key = id(owned)
                remaining = self.refcounts.get(owned_key, 0) - 1
                if remaining > 0:
                    self.refcounts[owned_key] = remaining
                    continue
                pending.append((owned_key, owned, f"destructor of {self._label(value)}"))

    def _owned_contents(self, value: Any) -> list[Any]:
        """What `value` gives back when it is deallocated — the mirror of
        what it retained when it was built.

        Only class fields, because only class construction retains (see
        `Interpreter._eval_ClassLiteral`). **Array elements and map
        entries are deliberately not owned by their container here**, and
        the asymmetry is the honest one: nothing retains them on the way
        in either, so releasing them on the way out would count down what
        was never counted up. The consequence is that the simulation
        cannot see a container extending an element's lifetime — a real
        gap, recorded rather than papered over, and one the native
        backend's `alloc - free` counter does not share because there the
        container runtime really does retain."""
        if not isinstance(value, ClassInstance):
            return []
        return [
            field
            for name, field in value.fields.items()
            if self.is_heap(field) and not self.is_non_owning(value.class_name, name)
        ]

    def release_many(self, values, reason: str = "scope exit") -> None:
        """Release every heap value bound in a scope that's exiting.

        A value returned out of that scope is released here too, then
        re-retained fresh at the call site that binds it — see
        spec/04-memory-model-arc.md for why that's the correct simulated
        behavior (not a leak, not a premature free) rather than trying to
        detect and skip the escaping value here.
        """
        for value in values:
            self.release(value, reason)

    def live_objects(self) -> list[tuple[str, int]]:
        """Everything still holding a reference, as `(label, count)`.

        Run after the program's globals have been released, this is a
        leak report: nothing should survive. It is the interpreter's
        answer to the same question the native backend answers with
        `alloc - free`, and unlike macOS `leaks` or a sanitizer it runs
        on every platform the interpreter does.
        """
        return sorted(
            (self._label(value), self.refcounts[key])
            for key, value in self.tracked_objects.items()
        )

    def leak_report(self) -> tuple[list[tuple[str, int]], list[list[str]]]:
        """`(leaked, cycles)` — split, because they are different bugs.

        A value in a reference cycle is *expected* to survive until Omni
        has a cycle collector (M26c); spec/04 says so and pure
        refcounting cannot do otherwise. Anything leaked that is **not**
        in a cycle is a real accounting bug, and lumping the two together
        would hide it behind a known limitation.
        """
        cycles = self.find_cycles()
        in_a_cycle = {label for cycle in cycles for label in cycle}
        leaked = [entry for entry in self.live_objects() if entry[0] not in in_a_cycle]
        return leaked, cycles

    def find_cycles(self) -> list[list[str]]:
        """DFS over every still-tracked (refcount > 0) class instance.
        A back-edge to a node on the current DFS stack means those classes
        only keep each other alive — exactly the case pure refcounting
        can't reclaim. Returns one label list per cycle found.

        `weak`/`unowned` fields (M15) are skipped as graph edges — they
        never incremented the target's refcount in the first place, so a
        "cycle" that only closes through one isn't a real uncollectable
        cycle; that's the whole reason to mark a field non-owning.

        Iterative, not recursive: a long owning-reference chain (a real
        program can build one with a loop) would otherwise recurse once
        per edge and exceed Python's own recursion limit — found via a
        stress test on a 5,000-node chain (interpreter/tests/
        test_arc_stress.py), the same class of bug the self-hosted
        compiler's parser hit on deeply nested input (spec/10-self-
        hosting.md). An explicit stack of (key, neighbor-iterator) pairs
        gets the exact same traversal order and cycle-detection behavior
        as the original recursive version, without recursing at all."""
        visited: set[int] = set()
        cycles: list[list[str]] = []

        def neighbors(value: Any) -> list[Any]:
            if isinstance(value, ClassInstance):
                referenced = [
                    field
                    for name, field in value.fields.items()
                    if not self.is_non_owning(value.class_name, name)
                ]
            elif isinstance(value, dict):
                # Keys as well as values: a Map<K, V> owns both, and a
                # class instance is usable as neither today but will be.
                referenced = [*value.keys(), *value.values()]
            elif isinstance(value, list):
                referenced = list(value)
            else:  # pragma: no cover - nothing else is tracked
                referenced = []
            unwrapped = [self._unwrap(v) for v in referenced]
            return [v for v in unwrapped if self.is_heap(v) and id(v) in self.refcounts]

        for start_key in list(self.refcounts.keys()):
            if start_key in visited:
                continue

            stack: list[int] = []
            stack_set: set[int] = set()
            work: list[tuple[int, Any]] = []

            visited.add(start_key)
            stack.append(start_key)
            stack_set.add(start_key)
            work.append((start_key, iter(neighbors(self.tracked_objects[start_key]))))

            while work:
                key, pending_neighbors = work[-1]
                descended = False
                for neighbor in pending_neighbors:
                    nkey = id(neighbor)
                    if nkey in stack_set:
                        cycle_keys = stack[stack.index(nkey) :]
                        cycles.append([self._label(self.tracked_objects[k]) for k in cycle_keys])
                    elif nkey not in visited:
                        visited.add(nkey)
                        stack.append(nkey)
                        stack_set.add(nkey)
                        work.append((nkey, iter(neighbors(self.tracked_objects[nkey]))))
                        descended = True
                        break
                if not descended:
                    # `pending_neighbors` is exhausted for `key` — back up.
                    work.pop()
                    stack.pop()
                    stack_set.discard(key)

        return cycles

    def _nil_out_weak_refs(self, key: int) -> None:
        """Called when the object identified by `key` has just hit
        refcount zero (deallocated) — every `weak` field that was
        pointing at it gets set back to `none`, the real, observable
        effect that distinguishes `weak` from `unowned` (which instead
        raises a runtime error if read after this point — see
        interpreter.py's `_lookup_member`)."""
        for holder, field_name in self.weak_holders.pop(key, []):
            holder.fields[field_name] = NoneValue()
            self._record(lambda: f"weak-nil {holder.class_name}.{field_name} (target deallocated)")

    def _label(self, value: Any) -> str:
        if isinstance(value, ClassInstance):
            return value.class_name
        if isinstance(value, list):
            return "Array"
        if isinstance(value, dict):
            return "Map"
        return type(value).__name__

    def _log(self, message: str) -> None:
        self.events.append(message)
        if self.trace:
            print(f"[arc] {message}")

    def _record(self, build: "Any") -> None:
        """Log an event, but only build its text when someone is
        listening.

        Every retain and release used to format an f-string — including
        a `_label()` call and a hex `id()` — whether or not anything
        would ever read it. That was affordable when only class
        instances bound to names were counted; once temporaries joined,
        it ran on every expression in the program. `build` is a closure,
        so the cost of an unlogged event is one attribute test."""
        if self.recording:
            self._log(build())
