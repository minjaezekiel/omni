from __future__ import annotations

from typing import Any

from .values import ClassInstance, SomeValue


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

    @staticmethod
    def _unwrap(value: Any) -> Any:
        return value.value if isinstance(value, SomeValue) else value

    @staticmethod
    def is_heap(value: Any) -> bool:
        return isinstance(ArcSimulator._unwrap(value), ClassInstance)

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

    def is_alive(self, value: Any) -> bool:
        return id(value) in self.refcounts

    def find_cycles(self) -> list[list[str]]:
        """DFS over every still-tracked (refcount > 0) class instance.
        A back-edge to a node on the current DFS stack means those classes
        only keep each other alive — exactly the case pure refcounting
        can't reclaim. Returns one label list per cycle found."""
        visited: set[int] = set()
        cycles: list[list[str]] = []

        def neighbors(value: ClassInstance) -> list[ClassInstance]:
            unwrapped = [self._unwrap(v) for v in value.fields.values()]
            return [v for v in unwrapped if self.is_heap(v) and id(v) in self.refcounts]

        def dfs(key: int, stack: list[int], stack_set: set[int]) -> None:
            visited.add(key)
            stack.append(key)
            stack_set.add(key)
            for neighbor in neighbors(self.tracked_objects[key]):
                nkey = id(neighbor)
                if nkey in stack_set:
                    cycle_keys = stack[stack.index(nkey):]
                    cycles.append([self._label(self.tracked_objects[k]) for k in cycle_keys])
                elif nkey not in visited:
                    dfs(nkey, stack, stack_set)
            stack.pop()
            stack_set.discard(key)

        for key in list(self.refcounts.keys()):
            if key not in visited:
                dfs(key, [], set())

        return cycles

    def _label(self, value: Any) -> str:
        if isinstance(value, ClassInstance):
            return value.class_name
        return type(value).__name__

    def _log(self, message: str) -> None:
        self.events.append(message)
        if self.trace:
            print(f"[arc] {message}")
