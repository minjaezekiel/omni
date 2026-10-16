from __future__ import annotations

from dataclasses import dataclass


class Type:
    def __str__(self) -> str:  # pragma: no cover - overridden everywhere
        raise NotImplementedError


@dataclass(frozen=True)
class IntType(Type):
    def __str__(self) -> str:
        return "Int"


@dataclass(frozen=True)
class FloatType(Type):
    def __str__(self) -> str:
        return "Float"


@dataclass(frozen=True)
class BoolType(Type):
    def __str__(self) -> str:
        return "Bool"


@dataclass(frozen=True)
class StringType(Type):
    def __str__(self) -> str:
        return "String"


@dataclass(frozen=True)
class NoneType(Type):
    """The type of an expression that yields no value — the result of a
    function or closure with no `-> T`, and of the mutating builtins
    (`push`, `remove`, `sort`, ...). Prints as `None`. Distinct from
    `Option`'s `none` variant, which is a *value* of an `Option<T>`."""

    def __str__(self) -> str:
        return "None"


@dataclass(frozen=True)
class RangeType(Type):
    def __str__(self) -> str:
        return "Range"


@dataclass(frozen=True)
class AnyType(Type):
    """The type of anything left unannotated — a deliberate gradual-typing
    escape hatch. Assignable to/from everything; operators involving it
    don't get checked further. This is what makes annotations optional
    rather than mandatory."""

    def __str__(self) -> str:
        return "Any"


@dataclass(frozen=True)
class ArrayType(Type):
    element: Type

    def __str__(self) -> str:
        return f"Array<{self.element}>"


@dataclass(frozen=True)
class MapType(Type):
    key: Type
    value: Type

    def __str__(self) -> str:
        return f"Map<{self.key}, {self.value}>"


@dataclass(frozen=True)
class ResultType(Type):
    ok: Type
    err: Type

    def __str__(self) -> str:
        return f"Result<{self.ok}, {self.err}>"


@dataclass(frozen=True)
class OptionType(Type):
    """`Option<T>` — `Some(v)` or `none`. A concrete (non-generic-system)
    sum type, mirroring how ResultType already exists without a general
    generics story; see docs/decisions.md's open items and
    spec/09-standard-library.md."""

    some: Type

    def __str__(self) -> str:
        return f"Option<{self.some}>"


@dataclass(frozen=True)
class TaskType(Type):
    """The type of calling an `async def` function: `Task<T>`. `await`
    unwraps it back to `T`. See spec/06-concurrency.md."""

    inner: Type

    def __str__(self) -> str:
        return f"Task<{self.inner}>"


@dataclass(frozen=True)
class ClassTypeRef(Type):
    name: str
    type_args: tuple[Type, ...] = ()  # M6b — e.g. Box<Int>; () for a non-generic class

    def __str__(self) -> str:
        # **Lossless, deliberately.** `ir/lower.py`'s `_mangle` uses
        # `str(Type)` as the discriminant that tells two instantiations
        # of a generic apart, so shortening this to the source spelling
        # would make `Box<a::Point>` and `Box<b::Point>` the same
        # specialization. Showing the source name in a *diagnostic* is a
        # separate job, for whatever renders the diagnostic.
        if not self.type_args:
            return self.name
        return f"{self.name}<{', '.join(str(a) for a in self.type_args)}>"


@dataclass(frozen=True)
class SizedIntType(Type):
    """A fixed-width integer type — `Int8`/`Int16`/`Int32`/`Int64`/
    `UInt8`/`UInt16`/`UInt32`/`UInt64` (M17). Deliberately distinct from
    the ordinary `IntType` (`Int`), which stays Omni's default, ergonomic,
    unsized integer with no width or overflow tracking — `Int` is NOT an
    alias for `Int64` at the type level (see spec/03-types-and-inference.md
    for why aliasing them would have meant overflow-checking every
    existing arithmetic operation in the language, a much bigger and
    riskier change than "add explicit-width types" called for).

    Two *different* sized types never implicitly interconvert (Int8 +
    Int16 is a compile-time error), and an out-of-range literal is caught
    at compile time.

    **Arithmetic overflow is checked, at every width, in both runtimes**
    — M40 (ADR #49). Until then it was a documented scope cut, on the
    reasoning that catching it would need sized ints to carry their
    width at runtime. That turned out to be the wrong shape for the
    problem: the width is a *static* fact the checker already knew, and
    what was missing was only that the reference interpreter was handed
    the AST with the checker's results discarded. Threading `TypedProgram`
    into `Interpreter` gave it the type at each arithmetic site, and the
    value representation never had to change — a SizedIntType value is
    still a plain Python int underneath, and still an `iN` natively.
    """

    bits: int  # 8, 16, 32, or 64
    signed: bool

    def __str__(self) -> str:
        return f"{'Int' if self.signed else 'UInt'}{self.bits}"


def sized_int_bounds(t: SizedIntType) -> tuple[int, int]:
    if t.signed:
        half = 1 << (t.bits - 1)
        return (-half, half - 1)
    return (0, (1 << t.bits) - 1)


@dataclass(frozen=True)
class EnumTypeRef(Type):
    """A user-defined `enum` type — non-generic in v1 (M13). Equality is
    plain dataclass name-equality, so `assignable()`/`substitute()` need
    no special-casing beyond what they already do for every other Type."""

    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class TypeVar(Type):
    """An unbound type parameter — `T` inside a generic function/class's
    own signature and body, before any concrete type has been substituted
    in for a specific call/instantiation. M6b — see
    spec/03-types-and-inference.md. Not directly involved in
    `assignable()`: by the time assignability is checked at a use site,
    TypeVars should already be resolved via `substitute()`."""

    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class FunctionType(Type):
    params: tuple[Type, ...]
    ret: Type

    def __str__(self) -> str:
        return f"({', '.join(str(p) for p in self.params)}) -> {self.ret}"


@dataclass(frozen=True)
class VariadicAnyFunctionType(Type):
    """The type of native variadic builtins (print/println): any arguments,
    any count. Not expressible as a FunctionType."""

    def __str__(self) -> str:
        return "(...) -> nil"


def is_numeric(t: Type) -> bool:
    return isinstance(t, (IntType, FloatType))


def numeric_result(left: Type, right: Type) -> Type | None:
    """Int op Int -> Int; (Int|Float) op (Int|Float) with a Float -> Float
    (widening, matching the interpreter's existing runtime behavior).
    Returns None if either side isn't numeric.

    For `/` and `%` specifically: Int/Int truly is Int at runtime too
    (not just statically) — `interpreter.py`'s `_eval_BinaryExpr`
    performs C/Rust/Java-style truncating division/modulo (via
    `_truncating_divmod`) whenever both operands are Int, matching this
    type. Any Float operand still gets real float `/`/`%`. See ADR #19
    (stabilization pass, S4) for why this changed from the previous,
    unsound behavior (Int/Int silently ran real float division at
    runtime despite being typed Int here).

    M17 — a SizedIntType operand requires an *exact* match on the other
    side (same bits and signedness) and produces that same type; mixed
    sized types, or a sized type mixed with plain Int/Float, return None
    (a checked compile-time error at the call site) rather than picking a
    result type — no implicit widening/narrowing between distinct sized
    types, or between a sized type and the ordinary unsized Int/Float."""
    if isinstance(left, SizedIntType) or isinstance(right, SizedIntType):
        if left == right:
            return left
        return None
    if not is_numeric(left) or not is_numeric(right):
        return None
    if isinstance(left, FloatType) or isinstance(right, FloatType):
        return FloatType()
    return IntType()


def assignable(expected: Type, actual: Type) -> bool:
    """Can a value of type `actual` be used where `expected` is required?

    Recurses into containers so a still-`Any` type parameter (e.g. the
    element type of an empty `[]`, or the unused side of `Ok(v)`/`Err(e)`)
    is treated as a wildcard rather than requiring exact equality.
    """
    if isinstance(expected, AnyType) or isinstance(actual, AnyType):
        return True
    if expected == actual:
        return True
    if isinstance(expected, FloatType) and isinstance(actual, IntType):
        return True  # Int widens to Float
    if isinstance(expected, IntType) and isinstance(actual, SizedIntType):
        return True  # M17 — a sized int always flows into a plain Int slot
    if isinstance(expected, SizedIntType) and isinstance(actual, IntType):
        # M17 — and vice versa (needed so `let x: Int8 = 5` even works,
        # since an IntLiteral always synthesizes as plain IntType — see
        # SizedIntType's docstring on why this is type-erased, not
        # runtime-checked, except for the literal-range check the
        # checker does separately at the let/var declaration site).
        return True
    if isinstance(expected, ArrayType) and isinstance(actual, ArrayType):
        return assignable(expected.element, actual.element)
    if isinstance(expected, MapType) and isinstance(actual, MapType):
        return assignable(expected.key, actual.key) and assignable(expected.value, actual.value)
    if isinstance(expected, ResultType) and isinstance(actual, ResultType):
        return assignable(expected.ok, actual.ok) and assignable(expected.err, actual.err)
    if isinstance(expected, TaskType) and isinstance(actual, TaskType):
        return assignable(expected.inner, actual.inner)
    if isinstance(expected, OptionType) and isinstance(actual, OptionType):
        return assignable(expected.some, actual.some)
    if isinstance(expected, ClassTypeRef) and isinstance(actual, ClassTypeRef):
        if expected.name != actual.name or len(expected.type_args) != len(actual.type_args):
            return False
        return all(assignable(e, a) for e, a in zip(expected.type_args, actual.type_args))
    return False


def substitute(type_: Type, bindings: dict[str, Type]) -> Type:
    """Recursively replace TypeVars with concrete types from `bindings` —
    used both when checking a generic function/class's own body (bindings
    just map each type param back to itself, symbolically) and when
    resolving the concrete type of a specific call/instantiation site
    (bindings map each type param to the inferred argument type). A
    TypeVar with no binding (it only ever appears in a return type, never
    in a parameter or provided field, so inference had nothing to bind it
    from) defaults to AnyType — a pragmatic scope cut, not full soundness.
    """
    if isinstance(type_, TypeVar):
        return bindings.get(type_.name, AnyType())
    if isinstance(type_, ArrayType):
        return ArrayType(substitute(type_.element, bindings))
    if isinstance(type_, MapType):
        return MapType(substitute(type_.key, bindings), substitute(type_.value, bindings))
    if isinstance(type_, ResultType):
        return ResultType(substitute(type_.ok, bindings), substitute(type_.err, bindings))
    if isinstance(type_, OptionType):
        return OptionType(substitute(type_.some, bindings))
    if isinstance(type_, TaskType):
        return TaskType(substitute(type_.inner, bindings))
    if isinstance(type_, ClassTypeRef):
        return ClassTypeRef(type_.name, tuple(substitute(a, bindings) for a in type_.type_args))
    if isinstance(type_, FunctionType):
        return FunctionType(
            tuple(substitute(p, bindings) for p in type_.params), substitute(type_.ret, bindings)
        )
    return type_
