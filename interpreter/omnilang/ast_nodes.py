from __future__ import annotations

from dataclasses import dataclass, field


# -- type expressions (parsed now, resolved/checked starting M6) -------


@dataclass(frozen=True)
class TypeExpr:
    name: str
    args: tuple["TypeExpr", ...] = ()


@dataclass(frozen=True)
class FunctionTypeExpr:
    """`(Int, String) -> Bool` — a function-type annotation, e.g. for a
    higher-order function's callback parameter (`f: (Int) -> Int`).
    Found missing entirely while stress-testing generic higher-order
    functions — `map`/`filter`/`reduce` accept function-valued arguments
    as special-cased builtins, but a user's own function had no way to
    spell that type at all before this. A distinct node (not another
    `TypeExpr` variant) since its shape (params list + one return type)
    doesn't fit `TypeExpr`'s `name`+`args` convention cleanly."""

    params: tuple[TypeExpr, ...]
    ret: TypeExpr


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
class FunctionExpr(Expr):
    """`def (x: Int) -> Int { return x * 2 }` — an anonymous function
    literal (M35). Reuses FunctionDecl's parser with the name omitted, so
    the surface syntax is one way to write a function, named or not.

    A function value is a *closure*: it captures the outer variables its
    body reads, by value at the moment it is created (ADR — the same rule
    `spawn` settled on, so a loop variable captured late is not a bug
    factory). `params`/`return_type`/`body` mirror FunctionDecl; there is
    deliberately no `compute`/`is_async`/`type_params` — a closure is a
    plain synchronous value in v1."""

    params: tuple[Param, ...]
    return_type: TypeExpr | None
    body: Block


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
    exported: bool = False  # M14 — `export let ...` at top level; see spec/03


@dataclass(frozen=True)
class VarStmt(Stmt):
    name: str
    type_annotation: TypeExpr | None
    value: Expr
    exported: bool = False  # M14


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
    exported: bool = False  # M14 — `export def ...` at top level; see spec/03
    # M22 — real encapsulation. Meaningful only on a method declared
    # directly inside a `class { }` or `trait { }` body (parser-rejected
    # on top-level functions, which have no enclosing class/trait to be
    # private *to*). Inside a class: callable only from method bodies
    # declared directly in that same class's own body (the boundary is
    # "this class," not "this instance" — see infer.py's
    # `_current_class`). Inside a trait: callable only from that trait's
    # own other default method bodies (Java 9's private-interface-method
    # pattern) — never part of the public contract a conforming class
    # exposes. See docs/decisions.md's ADR for the full reasoning,
    # including why `protected` was deliberately not added (no
    # subclassing exists for it to mean anything).
    private: bool = False
    #: `mutating def take(amount: Int)` — this method writes `self`.
    #:
    #: Meaningful only on a method of a **value** class, where `self` is
    #: an inline struct the caller owns: writing it writes the caller's
    #: copy, so the caller has to be holding something writable. On a
    #: `ref class` the keyword is accepted and ignored, because every
    #: handle already reaches a shared, mutable object — the same
    #: position Swift takes, and the reason converting a declaration to
    #: `ref class` is a way to *silence* the error rather than a second
    #: thing to fix.
    #:
    #: **Required, never inferred.** Inferring it would make a method's
    #: contract change when its body changes, so a caller three files
    #: away stops compiling because someone added an assignment. The
    #: checker infers it anyway, and uses the inference only to write the
    #: error. See docs/value-types.md's M1.
    #:
    #: `__init__` is implicitly mutating and the keyword is rejected on
    #: it: it exists to assign every field, so making it say so would be
    #: noise with no alternative spelling.
    mutating: bool = False


@dataclass(frozen=True)
class ExternFunctionDecl(Stmt):
    """`extern def sqrt(x: Float) -> Float from "libm"` — a foreign
    function *signature*, no body (there's nothing to type-check the way
    an ordinary FunctionDecl's body is). Parsed and statically validated
    (M18) but not actually linkable until Phase C has native codegen —
    calling one from the Phase A/B interpreter is a clear runtime error,
    not a silent no-op (unlike `compute(gpu)`, which still has a real
    Omni body to execute). See spec/03-types-and-inference.md."""

    name: str
    params: tuple[Param, ...]
    return_type: TypeExpr | None
    lib: str
    #: The C symbol to resolve, when it differs from `name`.
    #:
    #: `name` is the Omni-side binding and is module-qualified like any
    #: other declaration, so that two packages may each declare
    #: `extern def sqrt` — which is the normal case, not an edge case,
    #: and was a hard "'sqrt' is already in use" error before. This is
    #: what the linker and `ctypes` actually look for, and it is never
    #: mangled, because the symbol belongs to the library that provides
    #: it. None means the two are the same.
    c_name: str | None = None

    @property
    def symbol(self) -> str:
        """The C symbol this declaration resolves to."""
        return self.c_name or self.name


@dataclass(frozen=True)
class ClassField:
    name: str
    type_annotation: TypeExpr
    # M15 — mutually exclusive (parser-enforced); non-owning references
    # that don't keep their target alive. `weak` must be Optional-typed
    # (auto-nils when the target deallocates); `unowned` must not be
    # (trusts the lifetime — a runtime error to read after the target's
    # gone). See spec/04-memory-model-arc.md.
    weak: bool = False
    unowned: bool = False
    # M22 — orthogonal to weak/unowned, freely combinable (e.g. `private
    # weak parent: Node?`). See FunctionDecl.private for the full
    # boundary rules (same "this class, not this instance" model).
    private: bool = False


@dataclass(frozen=True)
class ClassDecl(Stmt):
    """Parse-only stub through M4; evaluated starting M5."""

    name: str
    trait_name: str | None
    fields: tuple[ClassField, ...]
    methods: tuple[FunctionDecl, ...]
    type_params: tuple[TypeParam, ...] = ()
    exported: bool = False  # M14 — `export class ...` at top level; see spec/03
    #: Whether instances are reference counted and reached through a
    #: pointer (`ref class`), or stored inline and copied (`class`).
    #:
    #: **`class` is a value type.** Assigning one copies it; it needs no
    #: heap allocation, no ARC header and no reference counting. `ref
    #: class` is the explicit spelling for the other behaviour, for the
    #: cases that need identity, sharing or a reference cycle — ten
    #: declarations in this repository, each annotated with the rule that
    #: required it.
    #:
    #: The default is `False`, so a `ClassDecl` built by hand (in a test,
    #: or by a tool) gets what the language's own `class` keyword gets.
    #: That is the opposite choice from `ClassLayout.is_ref`, which
    #: defaults `True` — see there for why the two differ.
    #:
    #: See docs/value-types.md for the design and ADR #66 for the flip.
    is_ref: bool = False


@dataclass(frozen=True)
class TraitDecl(Stmt):
    """Parse-only stub through M4; evaluated starting M5."""

    name: str
    methods: tuple[FunctionDecl, ...]
    exported: bool = False  # M14 — `export trait ...` at top level; see spec/03


@dataclass(frozen=True)
class EnumVariant:
    """A single `Circle(Float)` or payload-less `North` entry in an
    `enum`'s body. Non-generic in v1 — see spec/03-types-and-inference.md.
    M13."""

    name: str
    fields: tuple[TypeExpr, ...] = ()


@dataclass(frozen=True)
class EnumDecl(Stmt):
    name: str
    variants: tuple[EnumVariant, ...]
    exported: bool = False  # M14 — `export enum ...` at top level; see spec/03


class Pattern:
    pass


@dataclass(frozen=True)
class VariantPattern(Pattern):
    """`case Circle(r)` (or a payload-less `case North`, bindings empty).
    Also used, unmodified, for the built-in `Some`/`none`/`Ok`/`Err` match
    arms — the type checker interprets `variant_name` against whichever
    of enum/Option/Result the match subject's type turns out to be."""

    variant_name: str
    bindings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ElsePattern(Pattern):
    """The wildcard/default match arm — spelled `else`, reusing the
    existing keyword instead of introducing new wildcard punctuation
    (e.g. Rust's `_`). M13."""


@dataclass(frozen=True)
class MatchArm:
    pattern: Pattern
    body: Stmt


@dataclass(frozen=True)
class MatchStmt(Stmt):
    subject: Expr
    arms: tuple[MatchArm, ...]


@dataclass(frozen=True)
class Program:
    statements: tuple[Stmt, ...]
