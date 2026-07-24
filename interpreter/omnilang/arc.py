from __future__ import annotations

from typing import Any

from .values import ClassInstance, NoneValue, SomeValue


class ArcSimulator:
    """A parallel accounting system that models Omni's ARC memory model
    without actually managing memory — CPython's own GC still does that.
    The point is to validate the retain/release rules (spec/04) and surface
    reference cycles before Phase C has to implement this for real at the
    LLVM IR level.

    Scoped to class instances only for M8 (see spec/04-memory-model-arc.md)
    — arrays, maps, and closures are real heap values too, but classes are
    the only construct that can form a reference cycle today (a class
    field can point at another class instance; array/map elements can't
    yet point back at their own container), so they're the only ones
    tracked here.

    `Some(...)`-wrapped class instances are unwrapped transparently
    (`_unwrap`) before every retain/release/cycle-scan check — Option<T>
    (M11) is exactly the mechanism spec/04 predicted would eventually make
    real class-to-class cycles constructible (a field can now be left
    `none` and filled in later), so tracking has to see through the
    wrapper for that prediction to actually hold once it happens.
    """

    def __init__(self, trace: bool = False):
        self.trace = trace
        self.refcounts: dict[int, int] = {}
        self.tracked_objects: dict[int, Any] = {}
        self.events: list[str] = []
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

    @staticmethod
    def _unwrap(value: Any) -> Any:
        return value.value if isinstance(value, SomeValue) else value

    @staticmethod
    def is_heap(value: Any) -> bool:
        return isinstance(ArcSimulator._unwrap(value), ClassInstance)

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
        self._log(f"weak-bind {self._label(target)}@{key:x} <- {holder.class_name}.{field_name} ({reason})")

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
        self._log(f"weak-unbind {self._label(target)}@{id(target):x} <- {holder.class_name}.{field_name} ({reason})")

    def retain(self, value: Any, reason: str) -> None:
        value = self._unwrap(value)
        if not self.is_heap(value):
            return
        key = id(value)
        self.tracked_objects[key] = value
        self.refcounts[key] = self.refcounts.get(key, 0) + 1
        self._log(f"retain {self._label(value)}@{key:x} -> {self.refcounts[key]} ({reason})")

    def release(self, value: Any, reason: str) -> None:
        value = self._unwrap(value)
        if not self.is_heap(value):
            return
        key = id(value)
        count = self.refcounts.get(key, 0) - 1
        if count <= 0:
            self.refcounts.pop(key, None)
            self.tracked_objects.pop(key, None)
            self._log(f"release {self._label(value)}@{key:x} -> 0, deallocated ({reason})")
            self._nil_out_weak_refs(key)
        else:
            self.refcounts[key] = count
            self._log(f"release {self._label(value)}@{key:x} -> {count} ({reason})")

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

        def neighbors(value: ClassInstance) -> list[ClassInstance]:
            owning_fields = {
                name: v
                for name, v in value.fields.items()
                if not self.is_non_owning(value.class_name, name)
            }
            unwrapped = [self._unwrap(v) for v in owning_fields.values()]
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
            self._log(f"weak-nil {holder.class_name}.{field_name} (target deallocated)")

    def _label(self, value: Any) -> str:
        if isinstance(value, ClassInstance):
            return value.class_name
        return type(value).__name__

    def _log(self, message: str) -> None:
        self.events.append(message)
        if self.trace:
            print(f"[arc] {message}")
