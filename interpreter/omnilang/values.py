from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

from .ast_nodes import FunctionDecl
from .resolve import display_name


class UndefinedVariable(Exception):
    def __init__(self, name: str):
        self.name = name


class ImmutableAssignment(Exception):
    def __init__(self, name: str):
        self.name = name


class Environment:
    __slots__ = ("parent", "values", "mutable")

    def __init__(self, parent: "Environment | None" = None):
        self.parent = parent
        self.values: dict[str, Any] = {}
        self.mutable: dict[str, bool] = {}

    def define(self, name: str, value: Any, mutable: bool) -> None:
        self.values[name] = value
        self.mutable[name] = mutable

    def _owner(self, name: str) -> "Environment | None":
        env: Environment | None = self
        while env is not None:
            if name in env.values:
                return env
            env = env.parent
        return None

    def get(self, name: str) -> Any:
        owner = self._owner(name)
        if owner is None:
            raise UndefinedVariable(name)
        return owner.values[name]

    def assign(self, name: str, value: Any) -> None:
        owner = self._owner(name)
        if owner is None:
            raise UndefinedVariable(name)
        if not owner.mutable[name]:
            raise ImmutableAssignment(name)
        owner.values[name] = value


@dataclass
class OmniFunction:
    decl: FunctionDecl
    closure: Environment

    @property
    def name(self) -> str:
        return self.decl.name

    @property
    def arity(self) -> int:
        return len(self.decl.params)


@dataclass
class NativeFunction:
    name: str
    arity: int  # -1 means variadic
    fn: Callable[..., Any]


@dataclass
class OkValue:
    value: Any


@dataclass
class ErrValue:
    error: Any


@dataclass
class SomeValue:
    value: Any


@dataclass
class NoneValue:
    """The singleton payload-less `none` — see types.OptionType."""


@dataclass
class TaskValue:
    """Runtime handle for a `spawn`ed child task — `await` unwraps it."""

    task: "asyncio.Task[Any]"


@dataclass
class ClassInstance:
    class_name: str
    fields: dict[str, Any]


def copy_instance(instance: "ClassInstance", is_value_class) -> "ClassInstance":
    """A fresh instance holding the same field values — what assigning a
    **value class** does.

    **Shallow for every reference-typed field** and recursive for one
    that is itself a value class. A String, an Array, a Map or a `ref
    class` handle is a pointer to something this struct does not own, so
    the copy points at the same thing: two copies of a value class share
    any container either holds, which is the wart `docs/value-types.md`
    records and the reason step 8 ships a lint rule for it. Swift has the
    same wart and is rescued by copy-on-write, which Omni deliberately
    does not have.

    A value-class field, by contrast, is part of *this* value's storage
    rather than a pointer to someone else's, so it has to be copied too
    — and recursively, at every depth. M5 guarantees the recursion
    terminates by rejecting a value class that contains itself.

    `is_value_class` is a predicate rather than a registry so this stays
    a free function: `values.py` cannot import the checker, and the
    interpreter and the ARC simulator both need to call it.
    """
    fields = {
        name: (
            copy_instance(value, is_value_class)
            if isinstance(value, ClassInstance) and is_value_class(value.class_name)
            else value
        )
        for name, value in instance.fields.items()
    }
    return ClassInstance(instance.class_name, fields)


@dataclass
class EnumInstance:
    """A user-defined `enum`'s runtime value — M13. `values` holds the
    variant's payload in declaration order (empty for a payload-less
    variant like `North`)."""

    enum_name: str
    variant_name: str
    values: tuple[Any, ...] = ()


@dataclass
class BoundMethod:
    receiver: ClassInstance
    decl: FunctionDecl

    @property
    def name(self) -> str:
        return f"{self.receiver.class_name}.{self.decl.name}"

    @property
    def arity(self) -> int:
        return len(self.decl.params)


def as_bytes(text: str) -> bytes:
    """An Omni String's actual contents.

    Omni strings are **byte arrays** (spec/09): `len` counts bytes, `s[i]`
    indexes bytes, and `find` returns a byte offset. The native backend
    gets that for free — a String there is an `i8*` — while this
    interpreter carries one as a Python `str`, which counts *code
    points*. So `len("Ω")` was 1 under `omni run` and 2 in a compiled
    binary, and had been since M3: nothing in the suite used a non-ASCII
    string until M33's differential fuzzing did.

    Every counting or indexing operation therefore goes through here.
    `surrogateescape` is what makes the round trip total: `chars` and
    `substring` can cut a multi-byte character in half — the native
    backend does exactly that, because bytes are what it has — and the
    resulting slice is not valid UTF-8. Encoded back, it is the same
    bytes it came from.
    """
    return text.encode("utf-8", "surrogateescape")


def from_bytes(raw: bytes) -> str:
    """The inverse of `as_bytes`, including for slices that are not
    valid UTF-8."""
    return raw.decode("utf-8", "surrogateescape")


def stringify(value: Any) -> str:
    """A value as Omni displays it — what `print`, string interpolation
    and a panic's message all render through.

    Lives here for the reason `equals` does, and it became load-bearing
    in M31: `panic(msg)` and `assert(cond, msg)` accept any value, and
    while this function was private to interpreter.py, builtins.py had no
    way to reach it and fell back to a Python f-string. That prints
    `True` where every other part of the language prints `true`, and the
    native backend's `to_str` prints `true` — so the two implementations
    disagreed on the text of a failure, which is exactly the thing M31
    has to keep byte-identical.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        # The unit value. `None`, not `nil`: it is what the type prints
        # (`NoneType.__str__`), what the `Any` box's `to_string` emits in
        # the native backend, and since M49 what the program can write.
        # `nil` was a word that appeared nowhere else in the language.
        return "None"
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "[" + ", ".join(repr_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{repr_value(k)}: {repr_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, ClassInstance):
        fields = ", ".join(f"{k}: {repr_value(v)}" for k, v in value.fields.items())
        return f"{display_name(value.class_name)} {{ {fields} }}"
    if isinstance(value, EnumInstance):
        if not value.values:
            return display_name(value.variant_name)
        return (
            f"{display_name(value.variant_name)}("
            + ", ".join(repr_value(v) for v in value.values)
            + ")"
        )
    if isinstance(value, OkValue):
        return f"Ok({repr_value(value.value)})"
    if isinstance(value, ErrValue):
        return f"Err({repr_value(value.error)})"
    if isinstance(value, SomeValue):
        return f"Some({repr_value(value.value)})"
    if isinstance(value, NoneValue):
        return "none"
    return str(value)


def repr_value(value: Any) -> str:
    """Like `stringify`, but quotes strings — used for nested container
    display (`[1, "two"]`, not `[1, two]`)."""
    if isinstance(value, str):
        return f'"{value}"'
    return stringify(value)


def equals(left: Any, right: Any) -> bool:
    """Structural equality used throughout the interpreter and builtins
    (`==`, Array/Map membership, `has()`) — not raw Python `==`, which
    would treat `True == 1` as equal (Python's own `bool`-is-an-`int`
    quirk) and wouldn't know how to compare ClassInstance/EnumInstance/
    Option/Result payloads structurally. Lives here (not interpreter.py)
    so builtins.py can use it too without a circular import — builtins.py
    is imported BY interpreter.py, so the reverse import isn't possible.

    **Recursive all the way down, deliberately.** An earlier version
    compared an Array with `left == right` and a class's fields with
    `left.fields == right.fields`, handing the contents to Python's `==`
    -- which meant the two rules this function exists to enforce stopped
    applying one level in, and the interpreter contradicted *itself*:

    - `nan == nan` was false but `[nan] == [nan]` was true, because
      Python's list comparison checks identity before equality;
    - `true == 1` was false but `[true] == [1]` was true -- the very
      `bool`-is-an-`int` quirk the first line above guards against.

    Both were also divergences from the native backend, which compares
    element by element because it has no Python to defer to. Rust and
    Swift answer false to the `[NaN]` case for the same reason:
    structural equality is element-wise or it is not structural.
    """
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            equals(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        if len(left) != len(right):
            return False
        # Keys are tagged with their bool-ness for the lookup, because a
        # plain `right[key]` would match a `true` key against a `1` one:
        # Python hashes them alike and calls them equal. Containment in
        # one direction is enough once the sizes match, since keys are
        # unique.
        other = {(isinstance(k, bool), k): v for k, v in right.items()}
        for key, value in left.items():
            probe = (isinstance(key, bool), key)
            if probe not in other or not equals(value, other[probe]):
                return False
        return True
    if isinstance(left, ClassInstance) and isinstance(right, ClassInstance):
        if left.class_name != right.class_name:
            return False
        if left.fields.keys() != right.fields.keys():
            return False
        return all(
            equals(value, right.fields[name]) for name, value in left.fields.items()
        )
    if isinstance(left, EnumInstance) and isinstance(right, EnumInstance):
        return (
            left.enum_name == right.enum_name
            and left.variant_name == right.variant_name
            and len(left.values) == len(right.values)
            and all(equals(a, b) for a, b in zip(left.values, right.values))
        )
    if isinstance(left, OkValue) or isinstance(right, OkValue) or isinstance(left, ErrValue) or isinstance(right, ErrValue):
        if type(left) is not type(right):
            return False
        if isinstance(left, OkValue):
            return equals(left.value, right.value)
        return equals(left.error, right.error)
    if isinstance(left, (SomeValue, NoneValue)) or isinstance(right, (SomeValue, NoneValue)):
        if type(left) is not type(right):
            return False
        if isinstance(left, SomeValue):
            return equals(left.value, right.value)
        return True  # both NoneValue
    return left == right
