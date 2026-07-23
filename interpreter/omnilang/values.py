from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

from .ast_nodes import FunctionDecl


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
