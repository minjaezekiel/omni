"""Free-variable analysis for closures (M35).

A closure captures the outer variables its body reads, **by value at
creation time**. To do that both runtimes need the same answer to one
question: which names does this function body use that it does not itself
bind? This module is that single answer, so the tree-walking interpreter
and the native backend can never disagree about what a closure captures.

The result is an *over-approximation on purpose*: it includes every free
name, including ones that turn out to be globals (`println`, another
top-level `def`, a type name used as a constructor). Each runtime then
keeps only the ones that resolve to an enclosing **local** — a global is
reached the same way it always was and is never copied into the closure.
Over-approximating here and filtering there keeps this module ignorant of
scopes it cannot see, which is what makes it shared.
"""

from __future__ import annotations

from . import ast_nodes as ast


def free_names(fn: ast.FunctionExpr) -> list[str]:
    """The outer names `fn`'s body reads, minus the ones it binds itself.

    Deterministic order (first appearance), so a capture list is stable
    across runs — the native backend lays the closure box out in this
    order and the two runtimes must agree on it.
    """
    bound = {p.name for p in fn.params}
    found: dict[str, None] = {}  # insertion-ordered set
    _block(fn.body, bound, found)
    return list(found)


def _use(name: str, bound: set[str], found: dict[str, None]) -> None:
    if name not in bound:
        found[name] = None


def _block(block: ast.Block, bound: set[str], found: dict[str, None]) -> None:
    # A block is its own scope: `let`/`var`/`for` bind for the *rest of
    # this block* but not for the enclosing one, so we thread a copy.
    inner = set(bound)
    for stmt in block.statements:
        _stmt(stmt, inner, found)


def _stmt(stmt: ast.Stmt, bound: set[str], found: dict[str, None]) -> None:
    if isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
        _expr(stmt.value, bound, found)
        bound.add(stmt.name)  # visible only to later statements, by design
    elif isinstance(stmt, ast.ReturnStmt):
        if stmt.value is not None:
            _expr(stmt.value, bound, found)
    elif isinstance(stmt, ast.ExprStmt):
        _expr(stmt.expr, bound, found)
    elif isinstance(stmt, ast.IfStmt):
        _expr(stmt.condition, bound, found)
        _block(stmt.then_block, bound, found)
        if isinstance(stmt.else_block, ast.Block):
            _block(stmt.else_block, bound, found)
        elif isinstance(stmt.else_block, ast.IfStmt):
            _stmt(stmt.else_block, bound, found)
    elif isinstance(stmt, ast.WhileStmt):
        _expr(stmt.condition, bound, found)
        _block(stmt.body, bound, found)
    elif isinstance(stmt, ast.ForStmt):
        _expr(stmt.iterable, bound, found)
        inner = set(bound)
        inner.add(stmt.var_name)
        _block(stmt.body, inner, found)
    elif isinstance(stmt, ast.MatchStmt):
        _expr(stmt.subject, bound, found)
        for arm in stmt.arms:
            arm_bound = set(bound)
            if isinstance(arm.pattern, ast.VariantPattern):
                arm_bound.update(arm.pattern.bindings)
            _stmt(arm.body, arm_bound, found)
    elif isinstance(stmt, ast.Block):
        _block(stmt, bound, found)
    # break/continue and declarations (no nested `def`/`class` inside a
    # closure body reaches here in v1) bind and use nothing.


def _expr(expr: ast.Expr, bound: set[str], found: dict[str, None]) -> None:
    if isinstance(expr, ast.Identifier):
        _use(expr.name, bound, found)
    elif isinstance(expr, (ast.IntLiteral, ast.FloatLiteral, ast.StringLiteral, ast.BoolLiteral)):
        return
    elif isinstance(expr, ast.InterpolatedStringExpr):
        for part in expr.parts:
            _expr(part, bound, found)
    elif isinstance(expr, ast.UnaryExpr):
        _expr(expr.operand, bound, found)
    elif isinstance(expr, ast.BinaryExpr):
        _expr(expr.left, bound, found)
        _expr(expr.right, bound, found)
    elif isinstance(expr, ast.AssignExpr):
        _expr(expr.target, bound, found)
        _expr(expr.value, bound, found)
    elif isinstance(expr, ast.CallExpr):
        _expr(expr.callee, bound, found)
        for arg in expr.args:
            _expr(arg, bound, found)
    elif isinstance(expr, ast.ArrayLiteral):
        for element in expr.elements:
            _expr(element, bound, found)
    elif isinstance(expr, ast.MapLiteral):
        for key, value in expr.pairs:
            _expr(key, bound, found)
            _expr(value, bound, found)
    elif isinstance(expr, ast.IndexExpr):
        _expr(expr.object, bound, found)
        _expr(expr.index, bound, found)
    elif isinstance(expr, ast.RangeExpr):
        _expr(expr.start, bound, found)
        _expr(expr.end, bound, found)
    elif isinstance(expr, ast.MemberExpr):
        _expr(expr.object, bound, found)  # `.name` is a field, not a variable
    elif isinstance(expr, ast.ClassLiteral):
        for _field_name, value in expr.fields:
            _expr(value, bound, found)
    elif isinstance(expr, (ast.TryExpr, ast.AwaitExpr, ast.SpawnExpr)):
        _expr(expr.expr, bound, found)
    elif isinstance(expr, ast.OptionalChainExpr):
        _expr(expr.object, bound, found)
    elif isinstance(expr, ast.NilCoalesceExpr):
        _expr(expr.left, bound, found)
        _expr(expr.right, bound, found)
    elif isinstance(expr, ast.FunctionExpr):
        # A nested closure: its own params shadow, and the names *it*
        # captures are free in *us* too (we must capture them so the
        # inner closure can, in turn, capture them from our environment).
        nested_bound = set(bound)
        nested_bound.update(p.name for p in expr.params)
        _block(expr.body, nested_bound, found)
