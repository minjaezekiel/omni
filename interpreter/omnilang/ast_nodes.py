from __future__ import annotations

from dataclasses import dataclass, field


# -- type expressions (parsed now, resolved/checked starting M6) -------


@dataclass(frozen=True)
class TypeExpr:
    name: str
    args: tuple["TypeExpr", ...] = ()


# -- expressions ---------------------------------------------------------


class Expr:
    pass


@dataclass(frozen=True)
class IntLiteral(Expr):
    value: int


@dataclass(frozen=True)
class FloatLiteral(Expr):
    value: float


@dataclass(frozen=True)
class StringLiteral(Expr):
    value: str


@dataclass(frozen=True)
class BoolLiteral(Expr):
    value: bool


@dataclass(frozen=True)
class Identifier(Expr):
    name: str


@dataclass(frozen=True)
class InterpolatedStringExpr(Expr):
    """`"a ${x} b"` — parts always alternates StringLiteral, Expr,
    StringLiteral, ..., StringLiteral (odd length, starts/ends with a
    literal segment, possibly empty)."""

    parts: tuple[Expr, ...]


@dataclass(frozen=True)
class UnaryExpr(Expr):
    op: str
    operand: Expr


@dataclass(frozen=True)
class BinaryExpr(Expr):
    op: str
    left: Expr
    right: Expr


@dataclass(frozen=True)
class AssignExpr(Expr):
    """target is Identifier or IndexExpr — validated by the parser."""

    target: Expr
    value: Expr


@dataclass(frozen=True)
class CallExpr(Expr):
    callee: Expr
    args: tuple[Expr, ...]


@dataclass(frozen=True)
class ArrayLiteral(Expr):
    elements: tuple[Expr, ...]


@dataclass(frozen=True)
class MapLiteral(Expr):
    pairs: tuple[tuple[Expr, Expr], ...]


@dataclass(frozen=True)
class IndexExpr(Expr):
    object: Expr
    index: Expr


@dataclass(frozen=True)
class RangeExpr(Expr):
    start: Expr
    end: Expr


@dataclass(frozen=True)
class MemberExpr(Expr):
    object: Expr
    name: str


@dataclass(frozen=True)
class ClassLiteral(Expr):
    class_name: str
    fields: tuple[tuple[str, Expr], ...]


@dataclass(frozen=True)
class TryExpr(Expr):
    """Postfix `expr?` — unwraps Ok(v) to v, or propagates Err(e) as an
    early return from the enclosing function."""

    expr: Expr


@dataclass(frozen=True)
class AwaitExpr(Expr):
    """Prefix `await expr` — unwraps a spawned Task<T> (or a direct async
    call, which the tree-walker already runs to completion) to its T."""

    expr: Expr


@dataclass(frozen=True)
class SpawnExpr(Expr):
    """Prefix `spawn expr` — expr must be a call to an async function.
    Schedules it as a child task on the enclosing async function's task
    scope and returns a Task<T> handle."""

    expr: Expr


@dataclass(frozen=True)
class OptionalChainExpr(Expr):
    """`obj?.field` — obj must be an Option value. `none` short-circuits
    to `none`; `Some(x)` does the ordinary field/method lookup on `x` and
    re-wraps the result in `Some(...)`."""

    object: Expr
    name: str


@dataclass(frozen=True)
class NilCoalesceExpr(Expr):
    """`left ?? right` — left must be an Option value. `Some(x)` evaluates
    to `x`; `none` evaluates the right-hand fallback."""

    left: Expr
    right: Expr


# -- declarations / statements -------------------------------------------


class Stmt:
    pass


@dataclass(frozen=True)
class Param:
    name: str
    type_annotation: TypeExpr | None = None


@dataclass(frozen=True)
class TypeParam:
    """A single `<T>` or `<T: Trait>` entry in a generic function/class's
    type-parameter list. M6b — see spec/03-types-and-inference.md."""

    name: str
    bound: str | None = None


@dataclass(frozen=True)
class Block(Stmt):
    statements: tuple[Stmt, ...]


@dataclass(frozen=True)
class LetStmt(Stmt):
    name: str
    type_annotation: TypeExpr | None
    value: Expr


@dataclass(frozen=True)
class VarStmt(Stmt):
    name: str
    type_annotation: TypeExpr | None
    value: Expr


@dataclass(frozen=True)
class ReturnStmt(Stmt):
    value: Expr | None


@dataclass(frozen=True)
class IfStmt(Stmt):
    condition: Expr
    then_block: Block
    else_block: Block | IfStmt | None


@dataclass(frozen=True)
class ExprStmt(Stmt):
    expr: Expr


@dataclass(frozen=True)
class WhileStmt(Stmt):
    condition: Expr
    body: Block


@dataclass(frozen=True)
class ForStmt(Stmt):
    var_name: str
    iterable: Expr
    body: Block


@dataclass(frozen=True)
class BreakStmt(Stmt):
    pass


@dataclass(frozen=True)
class ContinueStmt(Stmt):
    pass


@dataclass(frozen=True)
class FunctionDecl(Stmt):
    name: str
    params: tuple[Param, ...]
    return_type: TypeExpr | None
    body: Block
    compute: str | None = None  # "gpu" | "pure" | "unsafe" | None
    is_async: bool = False
    type_params: tuple[TypeParam, ...] = ()


@dataclass(frozen=True)
class ClassField:
    name: str
    type_annotation: TypeExpr


@dataclass(frozen=True)
class ClassDecl(Stmt):
    """Parse-only stub through M4; evaluated starting M5."""

    name: str
    trait_name: str | None
    fields: tuple[ClassField, ...]
    methods: tuple[FunctionDecl, ...]
    type_params: tuple[TypeParam, ...] = ()


@dataclass(frozen=True)
class TraitDecl(Stmt):
    """Parse-only stub through M4; evaluated starting M5."""

    name: str
    methods: tuple[FunctionDecl, ...]


@dataclass(frozen=True)
class Program:
    statements: tuple[Stmt, ...]
