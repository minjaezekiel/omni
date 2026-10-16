"""`omni lint` — warnings for legal Omni that is probably a mistake.

The roadmap has had this item since Phase B, described as the payoff for
a structured `Diagnostic`. Two things were true when it was written and
one was not: the `Diagnostic` did not exist (see `errors.py`), and
Omni's `import` does not survive into the AST, so the unused-import
check was impossible rather than merely unimplemented (see
`parser.ImportRecord`). Both are built now, and this is the consumer.

**A linter is not a type checker, and the distinction is the design.**
The type checker reports only what makes a program wrong, and a program
it accepts must run. Everything here is legal Omni that the compiler
will happily build; the output is advice, so it is `Severity.WARNING`,
it never blocks `omni run` or `omni build`, and it has to be
*suppressible* — a warning you cannot silence gets ignored wholesale,
and then so do the real ones.

**Suppression is an underscore prefix**, as in Rust, Go's convention and
Python's: a binding whose name starts with `_` is never reported as
unused. This is a *linter* convention and deliberately not a language
one — the type checker gives `_x` no special meaning, nothing in
codegen looks at it, and a program's behaviour cannot depend on it. That
is the point: a lint-silencing mechanism that changed what a program
does would be a worse bug than the lints it silences.

**What is checked, and what is deliberately not.**

Reported: an unused `let`/`var`, an unused function parameter, an unused
import, code after an unconditional exit, and a binding shadowing one
from an enclosing scope.

Not reported: an unused top-level `def`, `class`, `trait` or `enum`.
Omni's `import` splices a whole file (ADR #12), so a helper module's
every declaration lands in the importing program whether used or not —
warning on those would fire on `std/regex.om` for every function the
calling program happens not to call, which is noise in direct
proportion to how good the library is. An unused *export* is likewise
never reported: `export` is a declaration that something is public
surface, and public surface is used by definition from outside.

**Scope rules are duplicated here, and that is a known cost.** The type
checker resolves names already (`infer.TypeEnv`), but it does not record
*uses*, which is the whole input to this file — so this is a second
walk, and a second walk can disagree with the first. The guard is a
test that runs this over every example, every stress program and
`std/regex.om` and requires **zero findings that are wrong**: 36 real
programs is a stronger statement about a name resolver than any set of
unit tests about it, and a disagreement with the checker shows up there
as a false positive.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import ast_nodes as ast
from .errors import Diagnostic, Note, Severity, Span


@dataclass
class _Binding:
    name: str
    kind: str
    line: int
    column: int
    used: bool = False
    #: Set when this binding hides one from an enclosing scope.
    shadowed: "_Binding | None" = None
    #: Suppressed bindings are tracked anyway, so shadowing still
    #: resolves through them correctly; they are just never reported.
    silent: bool = False


@dataclass
class _Scope:
    parent: "_Scope | None" = None
    bindings: dict[str, _Binding] = field(default_factory=dict)
    #: A function boundary. A closure body may read an outer binding, so
    #: a use inside one still marks the outer binding used — but
    #: *shadowing* across a function boundary is ordinary and expected
    #: (a parameter named `n` in two functions is not shadowing), so the
    #: shadowing check stops here.
    is_function: bool = False

    def lookup(self, name: str) -> "_Binding | None":
        scope: "_Scope | None" = self
        while scope is not None:
            found = scope.bindings.get(name)
            if found is not None:
                return found
            scope = scope.parent
        return None

    def lookup_enclosing(self, name: str) -> "_Binding | None":
        """The nearest binding of `name` outside this scope, not crossing
        a function boundary."""
        scope = self.parent
        while scope is not None:
            found = scope.bindings.get(name)
            if found is not None:
                return found
            if scope.is_function:
                return None
            scope = scope.parent
        return None


#: Builtins that end a path of execution. `panic` and `exit` are the two
#: ways an Omni program stops without returning, so a statement after
#: either is as unreachable as one after `return`.
_EXITING_BUILTINS = ("panic", "exit")


class Linter:
    def __init__(
        self,
        source: str = "",
        positions: dict[int, tuple[int, int]] | None = None,
        imports: "tuple | list" = (),
        filename: str = "",
    ) -> None:
        self.source_lines = source.splitlines()
        self.positions = positions or {}
        self.imports = list(imports)
        self.filename = filename
        self.diagnostics: list[Diagnostic] = []
        #: Every name the program reads anywhere, for the import check —
        #: which is about a *file's* contribution rather than about one
        #: binding, so it cannot use the scope chain.
        self.all_reads: set[str] = set()
        self._here: tuple[int, int] = (1, 1)

    # -- entry point -----------------------------------------------------

    def run(self, program: ast.Program) -> list[Diagnostic]:
        top = _Scope(is_function=True)
        # Top-level declarations are visible to every statement
        # regardless of order (a function may call one declared below
        # it), so they are collected before the walk rather than during
        # it. Bindings are not: `let`/`var` are sequential.
        for stmt in program.statements:
            name = _declared_name(stmt)
            if name is not None:
                top.bindings[name] = _Binding(
                    name, _decl_kind(stmt), *self._position(stmt), used=True, silent=True
                )
        self._block_statements(program.statements, top)
        self._report_unused(top)
        self._check_imports()
        self.diagnostics.sort(key=lambda d: (d.span.line, d.span.column, d.code))
        return self.diagnostics

    # -- statements ------------------------------------------------------

    def _block_statements(self, statements: "tuple | list", scope: _Scope) -> None:
        exited_at: ast.Stmt | None = None
        for stmt in statements:
            if exited_at is not None:
                self._warn(
                    stmt,
                    "unreachable-code",
                    "this statement can never run",
                    Note(
                        "an earlier statement in this block always returns, breaks, "
                        "continues, panics or exits — remove this, or move it above"
                    ),
                )
                # One warning per block, not one per statement: a
                # misplaced `return` would otherwise bury the output in
                # repeats of the same finding.
                break
            self._statement(stmt, scope)
            if _always_exits(stmt):
                exited_at = stmt

    def _statement(self, stmt: ast.Stmt, scope: _Scope) -> None:
        if id(stmt) in self.positions:
            self._here = self.positions[id(stmt)]

        if isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
            self._expr(stmt.value, scope)
            if not stmt.exported:
                self._define(scope, stmt.name, "let" if isinstance(stmt, ast.LetStmt) else "var")
            return

        if isinstance(stmt, ast.Block):
            self._block_statements(stmt.statements, _Scope(parent=scope))
            return

        if isinstance(stmt, ast.ReturnStmt):
            if stmt.value is not None:
                self._expr(stmt.value, scope)
            return

        if isinstance(stmt, ast.IfStmt):
            self._expr(stmt.condition, scope)
            self._nested_block(stmt.then_block, scope)
            if isinstance(stmt.else_block, ast.IfStmt):
                self._statement(stmt.else_block, scope)
            elif stmt.else_block is not None:
                self._nested_block(stmt.else_block, scope)
            return

        if isinstance(stmt, ast.WhileStmt):
            self._expr(stmt.condition, scope)
            self._nested_block(stmt.body, scope)
            return

        if isinstance(stmt, ast.ForStmt):
            self._expr(stmt.iterable, scope)
            inner = _Scope(parent=scope)
            self._define(inner, stmt.var_name, "loop variable")
            self._block_statements(stmt.body.statements, inner)
            self._report_unused(inner)
            return

        if isinstance(stmt, ast.ExprStmt):
            self._expr(stmt.expr, scope)
            return

        if isinstance(stmt, ast.MatchStmt):
            self._expr(stmt.subject, scope)
            for arm in stmt.arms:
                inner = _Scope(parent=scope)
                if isinstance(arm.pattern, ast.VariantPattern):
                    for name in arm.pattern.bindings:
                        self._define(inner, name, "match binding")
                if isinstance(arm.body, ast.Block):
                    self._block_statements(arm.body.statements, inner)
                else:
                    self._statement(arm.body, inner)
                self._report_unused(inner)
            return

        if isinstance(stmt, ast.FunctionDecl):
            self._function(stmt.params, stmt.body, scope, stmt)
            return

        if isinstance(stmt, (ast.ClassDecl, ast.TraitDecl)):
            for field_decl in getattr(stmt, "fields", ()):
                default = getattr(field_decl, "default", None)
                if default is not None:
                    self._expr(default, scope)
            for method in stmt.methods:
                if id(method) in self.positions:
                    self._here = self.positions[id(method)]
                self._function(method.params, method.body, scope, method)
            return

        # BreakStmt, ContinueStmt, EnumDecl, ExternFunctionDecl: nothing
        # to resolve and nothing to bind.

    def _nested_block(self, block: ast.Block, scope: _Scope) -> None:
        inner = _Scope(parent=scope)
        self._block_statements(block.statements, inner)
        self._report_unused(inner)

    def _function(
        self,
        params: "tuple[ast.Param, ...]",
        body: ast.Block,
        scope: _Scope,
        origin: ast.Stmt | None,
    ) -> None:
        inner = _Scope(parent=scope, is_function=True)
        enclosing = self._here
        for param in params:
            # A parameter has its own recorded position (see
            # `Parser._param_list`), so the warning points at the
            # parameter rather than at the `def` line it sits on.
            self._here = self.positions.get(id(param), enclosing)
            self._define(inner, param.name, "parameter")
        self._here = enclosing
        self._block_statements(body.statements, inner)
        self._report_unused(inner)

    # -- expressions -----------------------------------------------------

    def _expr(self, expr: ast.Expr | None, scope: _Scope) -> None:
        if expr is None:
            return

        if isinstance(expr, ast.Identifier):
            self.all_reads.add(expr.name)
            binding = scope.lookup(expr.name)
            if binding is not None:
                binding.used = True
            return

        if isinstance(expr, ast.AssignExpr):
            # **A bare assignment is not a use.** `var x = 0; x = 5`
            # leaves `x` never read, and saying so is the finding. A
            # *compound* assignment reads it, and that falls out for
            # free: `x = x + 1`'s value expression contains the read.
            # A `MemberExpr`/`IndexExpr` target *is* a use, because
            # storing through one dereferences the object.
            if not isinstance(expr.target, ast.Identifier):
                self._expr(expr.target, scope)
            else:
                self.all_reads.add(expr.target.name)
            self._expr(expr.value, scope)
            return

        if isinstance(expr, ast.FunctionExpr):
            self._function(expr.params, expr.body, scope, None)
            return

        if isinstance(expr, ast.ClassLiteral):
            self.all_reads.add(expr.class_name)
            for _, value in expr.fields:
                self._expr(value, scope)
            return

        if isinstance(expr, ast.MapLiteral):
            for key, value in expr.pairs:
                self._expr(key, scope)
                self._expr(value, scope)
            return

        if isinstance(expr, ast.MemberExpr):
            # The member *name* is a field or method, not a binding, so
            # only the object is resolved. It still counts as a read of
            # the name for the import check — `Shape.area` makes the
            # file declaring `Shape` used.
            self.all_reads.add(expr.name)
            self._expr(expr.object, scope)
            return

        # Everything else is a container of sub-expressions. Walking the
        # dataclass fields rather than naming each node type is what
        # stops a new expression kind from silently resolving nothing:
        # `TryExpr`, `AwaitExpr`, `SpawnExpr`, `OptionalChainExpr` and
        # `NilCoalesceExpr` all arrived after this kind of walk existed
        # elsewhere in the codebase, and each would have been a silent
        # hole in a hand-written dispatch.
        for value in _child_nodes(expr):
            self._expr(value, scope)

    # -- bindings and reporting ------------------------------------------

    def _define(self, scope: _Scope, name: str, kind: str) -> None:
        line, column = self._here
        binding = _Binding(name, kind, line, column, silent=name.startswith("_"))
        outer = scope.lookup_enclosing(name)
        if outer is not None and not binding.silent:
            binding.shadowed = outer
            self._emit(
                Diagnostic(
                    message=(
                        f"this {kind} '{name}' hides the {outer.kind} '{name}' "
                        f"from an enclosing scope"
                    ),
                    span=_name_span(line, column, name, self._source_line(line)),
                    severity=Severity.WARNING,
                    code="shadowed-binding",
                    notes=(
                        Note(
                            f"the {outer.kind} it hides is declared here",
                            span=Span(outer.line, outer.column),
                        ),
                        Note(
                            f"rename one of them if the two are different things",
                            suggestion=f"{name}_inner",
                        ),
                    ),
                    source_line=self._source_line(line),
                    filename=self.filename,
                )
            )
        scope.bindings[name] = binding

    def _report_unused(self, scope: _Scope) -> None:
        for binding in scope.bindings.values():
            if binding.used or binding.silent:
                continue
            self._emit(
                Diagnostic(
                    message=f"{binding.kind} '{binding.name}' is never used",
                    # The name's own extent, not the statement's. An
                    # editor draws the range, so a squiggle under the
                    # whole `def` line reads as "something about this
                    # function" where one under `label` reads as "this
                    # parameter" — which is the finding.
                    span=_name_span(
                        binding.line, binding.column, binding.name, self._source_line(binding.line)
                    ),
                    severity=Severity.WARNING,
                    code="unused-binding",
                    notes=(
                        Note(
                            "remove it, or rename it with a leading underscore if it "
                            "is deliberately unused",
                            suggestion=f"_{binding.name}",
                        ),
                    ),
                    source_line=self._source_line(binding.line),
                    filename=self.filename,
                )
            )

    def _check_imports(self) -> None:
        for record in self.imports:
            if record.duplicate:
                self._emit(
                    Diagnostic(
                        message=(
                            f"'{record.path}' is already imported, so this import "
                            f"brings in nothing"
                        ),
                        span=Span(record.line, record.column),
                        severity=Severity.WARNING,
                        code="duplicate-import",
                        notes=(Note("remove this line"),),
                        source_line=self._source_line(record.line),
                        filename=self.filename,
                    )
                )
                continue
            # A `from ... import a, b` names exactly what it wants, so
            # each name is checked on its own. A plain `import` asks for
            # everything, so it is unused only when *nothing* the file
            # contributed is read.
            #
            # Asked of the *symbols*, not the names. An import binds a
            # module-qualified symbol (`geometry::PI`) under the name the
            # programmer wrote (`PI`), and the program references the
            # symbol — so comparing names against reads would find every
            # import unused. `contributed` is still what the warning
            # says, because the symbol is not what anyone typed.
            wanted = record.contributed
            bound = record.symbols or wanted
            unused = [
                name
                for name, symbol in zip(wanted, bound)
                if symbol not in self.all_reads
            ]
            if not unused or len(unused) != len(wanted):
                continue
            if record.names is not None:
                detail = (
                    f"nothing imported from '{record.path}' is used "
                    f"({', '.join(unused)})"
                )
            else:
                detail = f"nothing from '{record.path}' is used"
            self._emit(
                Diagnostic(
                    message=detail,
                    span=Span(record.line, record.column),
                    severity=Severity.WARNING,
                    code="unused-import",
                    notes=(Note("remove the import"),),
                    source_line=self._source_line(record.line),
                    filename=self.filename,
                )
            )

    def _emit(self, diagnostic: Diagnostic) -> None:
        self.diagnostics.append(diagnostic)

    def _warn(self, stmt: ast.Stmt, code: str, message: str, *notes: Note) -> None:
        line, column = self._position(stmt)
        self._emit(
            Diagnostic(
                message=message,
                span=Span(line, column),
                severity=Severity.WARNING,
                code=code,
                notes=notes,
                source_line=self._source_line(line),
                filename=self.filename,
            )
        )

    def _position(self, stmt: ast.Stmt) -> tuple[int, int]:
        return self.positions.get(id(stmt), self._here)

    def _source_line(self, line: int) -> str:
        if 1 <= line <= len(self.source_lines):
            return self.source_lines[line - 1]
        return ""


# -- helpers --------------------------------------------------------------


def _child_nodes(node) -> list:
    """Every `Expr` reachable one level down, in field order.

    Walks the dataclass fields rather than switching on the node type.
    A new expression kind then resolves its children by default instead
    of silently resolving none, which is the failure mode a hand-written
    dispatch has — and this linter's whole output depends on seeing
    every read.
    """
    out: list = []
    for value in getattr(node, "__dataclass_fields__", {}):
        attribute = getattr(node, value)
        if isinstance(attribute, (ast.Expr,)):
            out.append(attribute)
        elif isinstance(attribute, tuple):
            for item in attribute:
                if isinstance(item, ast.Expr):
                    out.append(item)
                elif isinstance(item, tuple):
                    out.extend(i for i in item if isinstance(i, ast.Expr))
    return out


def _name_span(line: int, column: int, name: str, source_line: str) -> Span:
    """The span covering `name`, if it really is at `column` on that line.

    Checked rather than assumed: a `let` statement's recorded position is
    the `let` keyword, not the name, so the column is the statement's for
    a binding and the identifier's for a parameter. Where the text does
    not match, the span stays a bare point and `to_lsp` falls back to
    the rest of the line — a range that underlines the wrong characters
    is worse than one that underlines the statement.
    """
    index = column - 1
    if 0 <= index and source_line[index : index + len(name)] == name:
        return Span(line, column, line, column + len(name))
    # A `let x = 1` points at `let`; find the name just after it.
    found = source_line.find(name, index)
    if found != -1 and _is_word_boundary(source_line, found, name):
        return Span(line, found + 1, line, found + 1 + len(name))
    return Span(line, column)


def _is_word_boundary(text: str, start: int, name: str) -> bool:
    before = text[start - 1] if start > 0 else " "
    after_index = start + len(name)
    after = text[after_index] if after_index < len(text) else " "
    word = lambda ch: ch.isalnum() or ch == "_"
    return not word(before) and not word(after)


def _declared_name(stmt: ast.Stmt) -> str | None:
    if isinstance(
        stmt,
        (ast.FunctionDecl, ast.ClassDecl, ast.TraitDecl, ast.EnumDecl, ast.ExternFunctionDecl),
    ):
        return stmt.name
    return None


def _decl_kind(stmt: ast.Stmt) -> str:
    return {
        ast.FunctionDecl: "function",
        ast.ClassDecl: "class",
        ast.TraitDecl: "trait",
        ast.EnumDecl: "enum",
        ast.ExternFunctionDecl: "extern function",
    }.get(type(stmt), "declaration")


def _always_exits(stmt: ast.Stmt) -> bool:
    """Whether control can never continue past `stmt`.

    Conservative in the direction that matters: answering "no" when the
    truth is "yes" misses a warning, while answering "yes" wrongly
    reports working code as unreachable. So an `if` counts only with an
    `else` where *both* sides exit, and a `match` only when every arm
    does — which is sound because the checker already proved the match
    exhaustive.
    """
    if isinstance(stmt, (ast.ReturnStmt, ast.BreakStmt, ast.ContinueStmt)):
        return True
    if isinstance(stmt, ast.ExprStmt):
        call = stmt.expr
        return (
            isinstance(call, ast.CallExpr)
            and isinstance(call.callee, ast.Identifier)
            and call.callee.name in _EXITING_BUILTINS
        )
    if isinstance(stmt, ast.Block):
        return any(_always_exits(inner) for inner in stmt.statements)
    if isinstance(stmt, ast.IfStmt):
        if stmt.else_block is None:
            return False
        return _always_exits(stmt.then_block) and _always_exits(stmt.else_block)
    if isinstance(stmt, ast.MatchStmt):
        return bool(stmt.arms) and all(_always_exits(arm.body) for arm in stmt.arms)
    return False


def lint_program(
    program: ast.Program,
    source: str = "",
    positions: dict[int, tuple[int, int]] | None = None,
    imports: "tuple | list" = (),
    filename: str = "",
) -> list[Diagnostic]:
    """Every warning for `program`, ordered by position."""
    return Linter(source, positions, imports, filename).run(program)
