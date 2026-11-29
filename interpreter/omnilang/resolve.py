"""Name resolution — the pass that gives Omni a module system.

A module's top-level declarations are renamed to module-qualified
symbols, and every reference to them is renamed to match. Everything
downstream then keeps working unchanged, because everything downstream
already treats a name as an opaque string: `ir/lower.py` keys
`function_decls[stmt.name]` and `class_decls[stmt.name]`,
`llvm_from_ir.py` keys `_functions_by_name` and `_layouts`, and
`IRToLLVM._symbol` is the identity function. Renaming at the source is
what lets all of that stay flat while the language stops being.

**Why here and not somewhere else.** Three places were possible:

- *The parser.* It has no scopes, and it cannot get them: Omni hoists
  top-level declarations, so `def f() { return g() }` above `def g` is
  legal, and the parser does not yet know the module's name table when
  it parses the first body in the file. It would also be a second
  implementation of "which names does this body bind?", which
  `freevars.py` already owns.
- *The type checker and the interpreter.* That is where a from-scratch
  language would put it, and it is the one place this project cannot
  afford it: module scoping implemented twice is a permanent source of
  disagreement between the two runtimes, in the single subsystem where
  a disagreement is a silently wrong answer rather than a crash. It
  would also leave `lower.py` and `llvm_from_ir.py` still keyed on flat
  names, needing a third and fourth implementation.
- *Here*, between parse and typecheck. Both runtimes consume the
  rewritten AST, so they cannot disagree about it — the same property
  that makes `freevars.py` shareable, and the reason this is a module
  rather than a method.

`freevars.py` is the structural template: same walk, same "a block is
its own scope, thread a copy" discipline. The difference is that this
rewrites instead of collecting.

**The rewrite preserves identity where nothing changed.** Every function
here returns the node it was given unless a name or a child actually
differs. That matters for more than allocation: `Parser.positions` is
keyed by `id(node)` (AST nodes are structurally-equal frozen
dataclasses, so two `return 1` statements would collide as dict keys),
so rebuilding a node unnecessarily would silently detach it from its
source position and move every diagnostic about it. Nodes that *are*
rebuilt have their position carried across explicitly.

The walk is **default-deny**: an AST node this module has not been
taught about raises rather than passing through. A name silently not
rewritten is exactly the bug class that would be hardest to find — the
program would compile and call the wrong function.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from . import ast_nodes as ast
from .errors import ResolveNameError

if TYPE_CHECKING:  # pragma: no cover - a type hint, not a dependency
    from .resolver import ModuleId

# `resolver` is imported only for type checking so that this module
# depends on nothing but `ast_nodes`. `display_name` is needed by
# `types.py` and `values.py`, which are leaves of the import graph, and
# a runtime import of `resolver` (which imports `parser`) would make
# that a cycle.

#: The separator between a module's prefix and a declared name.
#:
#: **Not `$`, and that is the whole point.** `ir/lower.py` already owns
#: `$` for monomorphization (`Box<Int>` becomes `Box$Int`, a nested
#: method `Box$Int$$get`) and for closures (`closure$1$impl`), and `.`
#: for method qualification (`Point.area`). Two mangling schemes sharing
#: a separator makes a symbol ambiguous to take apart: `geo$vec$Point`
#: wants its *last* component and `Box$Int` wants its *first*, and those
#: are the same shape. Trying it produced a real failure —
#: `cannot use a Int value where Int is expected`, because the display
#: rule had reduced `Box$Int` to `Int`.
#:
#: `::` cannot appear in an Omni identifier (the lexer requires a letter
#: or `_` to start and alphanumerics or `_` to continue), it survives
#: object emission and linking on both platforms (verified by building
#: and running a binary with such a symbol, not assumed), and it is the
#: spelling programmers already read as "module path" from Rust and C++.
#: The earlier objection to it — that it would force llvmlite to quote
#: symbols and change the textual IR the codegen tests assert on — was
#: simply wrong: llvmlite quotes *every* symbol, `@"add"` included.
SEPARATOR = "::"

#: `ir/lower.py`'s separator, which this module must not confuse with
#: its own. Monomorphization appends type arguments to a name, so it
#: produces a *suffix* where a module prefix is a *prefix*.
_MONOMORPHIZATION_SEPARATOR = "$"

#: Whether a module's declarations are module-qualified.
#:
#: This was a staging gate, False while the resolution pass was built so
#: that the whole walk — every scope, every node — ran on every parse
#: and in every oracle while being unable to change a program. The
#: generated LLVM IR was diffed over the corpus to prove it. Switching
#: it on is what makes imports file-scoped; the gate is kept as a named
#: constant because "a program with no imports emits exactly the symbols
#: it always did" is still a property worth being able to check by
#: turning one thing off.
MANGLING_ENABLED = True


def active_prefix(module_id: "ModuleId") -> str:
    """The prefix a module's declarations actually get.

    One function so the staging gate is consulted in exactly one place
    — the loader needs the same answer when it works out what an import
    binds into the importing file.
    """
    return module_id.prefix if MANGLING_ENABLED else ""


def display_name(symbol: str) -> str:
    """The name the programmer wrote, recovered from a mangled symbol.

    Needed because a declaration's name reaches *program output*: both
    runtimes print a class name when a class instance is stringified,
    and an enum variant's name when one is. So `println(r)` on a value
    of an imported class would print `std$regex$Regex { … }` without
    this — and it would print that *consistently in both runtimes*, so
    the differential oracle would pass and only a golden-output test
    would catch it. That makes this function a correctness requirement
    with no oracle coverage behind it, rather than cosmetic.

    Two layers come off, in this order:

    1. **Monomorphization**, which *appends* — `Box$Int` is `Box<Int>`
       specialized (`ir/lower.py`'s `_mangle`). Taken off first, because
       a type argument may itself be a module-qualified class, as in
       `Box$geo::vec::Point`.
    2. **The module prefix**, which *prepends* — `geo::vec::Point`.

    Stripping the monomorphization suffix also fixes a divergence that
    predates modules entirely: `println(b)` on a `Box<Int>` printed
    `Box { value: 42 }` under `omni run` and `Box$Int { value: 42 }`
    from a compiled binary. The two runtimes disagreed in shipped code,
    and no program in the corpus printed a generic instance, so no
    oracle ever looked. The interpreter was right.

    One function, used by both runtimes, so a mangled name cannot reach
    a human from only one of them.
    """
    if not symbol:
        return symbol
    base = symbol.partition(_MONOMORPHIZATION_SEPARATOR)[0] or symbol
    return base.rpartition(SEPARATOR)[2] or base


def mangle(prefix: str, name: str) -> str:
    return f"{prefix}{SEPARATOR}{name}" if prefix else name


#: Declarations that contribute a top-level name. Methods are reached
#: through their class and enum variants are handled separately, because
#: a variant is bound as a value but declared inside its enum.
_NAMED_DECLS = (
    ast.LetStmt,
    ast.VarStmt,
    ast.FunctionDecl,
    ast.ClassDecl,
    ast.TraitDecl,
    ast.EnumDecl,
)


def _declared_name(stmt: ast.Stmt) -> "str | None":
    """The top-level name `stmt` declares, or None."""
    return getattr(stmt, "name", None) if isinstance(stmt, _NAMED_DECLS) else None


@dataclasses.dataclass(frozen=True)
class ModulePath:
    """One `alias.name` that resolution decided was a module path.

    Carries the source span's start, the two names as written, and which
    file wrote them, which is everything needed to rewrite it back to
    `name` in that file's text. Produced only when a caller asks — see
    `Resolver._record_module_path`.
    """

    #: The module this was written in, as `resolve_module` was told it.
    owner: object
    line: int
    column: int
    alias: str
    name: str
    #: M49 — the middle segment of `os.path.join`, or None for the
    #: ordinary two-segment `geo.area`. `flatten` needs it because the
    #: span to replace is five tokens rather than three.
    extra: "str | None" = None


def module_symbols(
    statements: "tuple[ast.Stmt, ...]", prefix: str, *, exported_only: bool = False
) -> dict[str, str]:
    """Every top-level name this module declares, mapped to its symbol.

    Includes enum variants, which `infer.py` hoists as ordinary global
    bindings — `case North =>` and `Circle(3.0)` reference them by bare
    name, so they are part of the module's namespace and have to be
    renamed with it.

    `extern def` is included, which looks wrong and is not: what gets
    qualified is the *Omni binding*, so that two packages may each
    declare `extern def sqrt` — the normal case, and previously a hard
    "'sqrt' is already in use" error. The C symbol it resolves to is
    kept, unmangled, in `ExternFunctionDecl.c_name`, because that name
    belongs to the library providing it and renaming it would make the
    linker look for something that does not exist.
    """
    symbols: dict[str, str] = {}
    for stmt in statements:
        if exported_only and not getattr(stmt, "exported", False):
            continue
        if isinstance(stmt, (*_NAMED_DECLS, ast.ExternFunctionDecl)):
            symbols[stmt.name] = mangle(prefix, stmt.name)
        if isinstance(stmt, ast.EnumDecl):
            for variant in stmt.variants:
                symbols[variant.name] = mangle(prefix, variant.name)
    return symbols


class Resolver:
    """One module's rewrite.

    `symbols` maps a source name to the symbol it becomes. A name that
    is not in it is left alone, which is how builtins (`println`, `Ok`,
    `len`) and `extern def` names pass through untouched: they are not
    declared by this module, so this module does not rename them.
    """

    def __init__(
        self,
        symbols: dict[str, str],
        positions: "dict[int, tuple[int, int]] | None" = None,
        aliases: "dict[str, tuple[str, dict[str, str], dict[str, tuple[str, dict[str, str]]]]] | None" = None,
        source_lines: "list[str] | None" = None,
        owners: "dict[int, object] | None" = None,
        owner: "object | None" = None,
        member_starts: "dict[int, tuple[int, int]] | None" = None,
        module_paths: "list[ModulePath] | None" = None,
    ):
        self.symbols = symbols
        self.positions = positions if positions is not None else {}
        #: `import "./x.om" as geo` — the alias, how to name the module
        #: in a message, and its symbol table. A module lives in its own
        #: table rather than in `symbols` precisely so that it cannot be
        #: used as a value.
        self.aliases = aliases or {}
        self.source_lines = source_lines or []
        #: Which file each statement belongs to, and which file this
        #: module is. A rewritten node is a *new object* with a new
        #: `id`, so the claim has to travel with it or the statement
        #: would lose track of the file it came from.
        self.owners = owners if owners is not None else {}
        self.owner = owner
        #: The statement being walked, for error positions.
        #: `Parser.positions` is statement-level — the granularity the
        #: type checker already reports at — so a resolution error is
        #: attributed to its statement rather than to a sub-expression.
        self._statement: "ast.Stmt | None" = None
        #: Where each `a.b` over a bare identifier starts in the source
        #: (`Parser.member_starts`), and where to report the ones that
        #: turn out to be module paths. Both optional: only
        #: `omni flatten` asks, and resolution must cost the same when
        #: nobody does.
        self.member_starts = member_starts or {}
        self.module_paths = module_paths

    # -- entry -----------------------------------------------------------

    def module(self, statements: "tuple[ast.Stmt, ...]") -> "tuple[ast.Stmt, ...]":
        """Top-level statements, with declarations renamed in place.

        Top level is the one scope where nothing shadows: a module's own
        declarations are exactly its `symbols`, and `bound` starts empty.
        """
        self._check_alias_collisions(statements)
        return self._seq(statements, self._at_top_level)

    def _at_top_level(self, stmt: ast.Stmt) -> ast.Stmt:
        """Walk `stmt`, remembering it as the position for any error."""
        previous = self._statement
        self._statement = stmt
        try:
            return self._top_level(stmt, frozenset())
        finally:
            self._statement = previous

    def _check_alias_collisions(self, statements: "tuple[ast.Stmt, ...]") -> None:
        """A module alias may not also be a declaration in this file.

        One rule, and it removes the last ambiguity in `geo.thing`: if
        `geo` could be both a module and a local declaration, which one
        `geo.thing` meant would depend on resolution order.

        Reported at the *declaration*, because that is the position this
        pass can name precisely — and because the import line is right
        there in the message.
        """
        for alias, (described, _symbols, _nested) in self.aliases.items():
            if alias not in self.symbols:
                continue
            self._statement = next(
                (s for s in statements if _declared_name(s) == alias), None
            )
            raise self._error(
                f"'{alias}' is both the name this file imports '{described}' "
                f"under and a declaration here — rename one of them"
            )

    def _error(self, message: str) -> ResolveNameError:
        line, column = (0, 1)
        if self._statement is not None:
            line, column = self.positions.get(id(self._statement), (0, 1))
        source_line = (
            self.source_lines[line - 1]
            if 0 < line <= len(self.source_lines)
            else ""
        )
        return ResolveNameError(message, line, column, source_line)

    def _record_module_path(
        self, expr: "ast.MemberExpr", alias: str, *, extra: "str | None" = None
    ) -> None:
        """Note that this `alias.name` was a module path, and where.

        `extra` is the middle segment of a three-segment reference
        (`os.path.join`), which `flatten` needs because the text to
        replace is five tokens wide rather than three.

        **This is the only place in the compiler that knows.** The
        decision needs the scope — a local `g` shadows the alias `g`,
        and then `g.area` is an ordinary field access — and this walk is
        the one implementation of that question (see this module's
        docstring on why it is not two). Recording what it decided lets
        `omni flatten` reuse the answer instead of re-deriving it from
        the token stream, which would be the second implementation.

        Costs nothing when nobody is listening: `module_paths` is None
        for every caller but `flatten`.
        """
        if self.module_paths is None:
            return
        where = self.member_starts.get(id(expr))
        if where is None:
            # No recorded start means this node did not come from a
            # parser that kept the table (a synthesised or hand-built
            # AST). Nothing to point at, so nothing is claimed.
            return
        line, column = where
        self.module_paths.append(
            ModulePath(
                owner=self.owner,
                line=line,
                column=column,
                alias=alias,
                name=expr.name,
                extra=extra,
            )
        )

    # -- statements ------------------------------------------------------

    def _top_level(self, stmt: ast.Stmt, types: frozenset) -> ast.Stmt:
        """A top-level statement: its *declared name* is renamed too."""
        if isinstance(stmt, ast.FunctionDecl):
            return self._function_decl(stmt, rename=True)
        if isinstance(stmt, ast.ClassDecl):
            return self._class_decl(stmt)
        if isinstance(stmt, ast.TraitDecl):
            return self._trait_decl(stmt)
        if isinstance(stmt, ast.EnumDecl):
            return self._enum_decl(stmt)
        if isinstance(stmt, ast.ExternFunctionDecl):
            # The Omni binding is qualified; the C symbol is remembered
            # as it was written. Both runtimes read `decl.symbol` to
            # decide what to resolve — `ffi.bind` for the interpreter and
            # `ir/lower.py` for the native backend — and they have to
            # agree, or `omni run` finds `sqrt` in libm while
            # `omni build` links `geo$vec$sqrt` and fails.
            renamed = self.symbols.get(stmt.name, stmt.name)
            return self._rebuild(
                stmt,
                name=renamed,
                c_name=stmt.symbol if renamed != stmt.name else stmt.c_name,
                params=self._params(stmt.params, frozenset()),
                return_type=self._opt_type(stmt.return_type, frozenset()),
            )
        if isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
            return self._rebuild(
                stmt,
                name=self.symbols.get(stmt.name, stmt.name),
                type_annotation=self._opt_type(stmt.type_annotation, frozenset()),
                value=self._expr(stmt.value, frozenset()),
            )
        # Anything else at top level is ordinary code — it runs inside
        # `main` (see ir/lower.py) and binds nothing module-wide.
        return self._stmt(stmt, set())

    def _stmt(self, stmt: ast.Stmt, bound: set[str]) -> ast.Stmt:
        """A statement inside a body. `bound` is the local names in scope.

        Mutated in place for `let`/`var`, which bind for the rest of the
        enclosing block only — the same contract `freevars.py` relies on.
        """
        previous = self._statement
        self._statement = stmt
        try:
            return self._stmt_inner(stmt, bound)
        finally:
            self._statement = previous

    def _stmt_inner(self, stmt: ast.Stmt, bound: set[str]) -> ast.Stmt:
        if isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
            rewritten = self._rebuild(
                stmt,
                type_annotation=self._opt_type(stmt.type_annotation, frozenset()),
                value=self._expr(stmt.value, bound),
            )
            bound.add(stmt.name)  # visible only to later statements, by design
            return rewritten
        if isinstance(stmt, ast.ReturnStmt):
            return self._rebuild(
                stmt,
                value=None if stmt.value is None else self._expr(stmt.value, bound),
            )
        if isinstance(stmt, ast.ExprStmt):
            return self._rebuild(stmt, expr=self._expr(stmt.expr, bound))
        if isinstance(stmt, ast.IfStmt):
            else_block = stmt.else_block
            if isinstance(else_block, ast.Block):
                else_block = self._block(else_block, bound)
            elif isinstance(else_block, ast.IfStmt):
                else_block = self._stmt(else_block, set(bound))
            return self._rebuild(
                stmt,
                condition=self._expr(stmt.condition, bound),
                then_block=self._block(stmt.then_block, bound),
                else_block=else_block,
            )
        if isinstance(stmt, ast.WhileStmt):
            return self._rebuild(
                stmt,
                condition=self._expr(stmt.condition, bound),
                body=self._block(stmt.body, bound),
            )
        if isinstance(stmt, ast.ForStmt):
            inner = set(bound)
            inner.add(stmt.var_name)
            return self._rebuild(
                stmt,
                iterable=self._expr(stmt.iterable, bound),
                body=self._block(stmt.body, inner),
            )
        if isinstance(stmt, ast.MatchStmt):
            return self._rebuild(
                stmt,
                subject=self._expr(stmt.subject, bound),
                arms=self._seq(stmt.arms, lambda arm: self._arm(arm, bound)),
            )
        if isinstance(stmt, ast.Block):
            return self._block(stmt, bound)
        if isinstance(stmt, (ast.BreakStmt, ast.ContinueStmt)):
            return stmt
        # A nested declaration. Its name is local to the enclosing body,
        # not a module symbol, so only its insides are rewritten.
        if isinstance(stmt, ast.FunctionDecl):
            return self._function_decl(stmt, rename=False)
        if isinstance(stmt, ast.ClassDecl):
            return self._class_decl(stmt)
        if isinstance(stmt, ast.TraitDecl):
            return self._trait_decl(stmt)
        if isinstance(stmt, ast.EnumDecl):
            return self._enum_decl(stmt)
        if isinstance(stmt, ast.ExternFunctionDecl):
            return self._top_level(stmt, frozenset())
        raise AssertionError(
            f"resolve.py has not been taught about {type(stmt).__name__} — "
            f"a statement that walks past unrewritten would keep a stale name"
        )

    def _block(self, block: ast.Block, bound: set[str]) -> ast.Block:
        # A block is its own scope: `let`/`var`/`for` bind for the rest
        # of *this* block but not for the enclosing one, so thread a copy.
        inner = set(bound)
        return self._rebuild(
            block, statements=self._seq(block.statements, lambda s: self._stmt(s, inner))
        )

    def _arm(self, arm: ast.MatchArm, bound: set[str]) -> ast.MatchArm:
        pattern = arm.pattern
        inner = set(bound)
        # `ast.ElsePattern` binds nothing and names nothing, so it is
        # returned as-is by the fall-through below.
        if isinstance(pattern, ast.VariantPattern):
            inner.update(pattern.bindings)
            # The variant's own name is a module-level binding, so it is
            # renamed; its payload bindings are fresh locals and are not.
            pattern = self._rebuild(
                pattern,
                variant_name=self.symbols.get(pattern.variant_name, pattern.variant_name),
            )
        return self._rebuild(arm, pattern=pattern, body=self._stmt(arm.body, inner))

    # -- declarations ----------------------------------------------------

    def _function_decl(self, decl: ast.FunctionDecl, *, rename: bool) -> ast.FunctionDecl:
        """`rename` is False for a method and for a nested function.

        A method keeps its bare name because it is reached through its
        class: `ir/lower.py` builds its symbol as `Class.method`, and
        since `.` and `$` are different separators that composes with a
        mangled class name without either of them having to know.
        """
        types = self._type_params(decl.type_params)
        bound = {p.name for p in decl.params}
        return self._rebuild(
            decl,
            name=self.symbols.get(decl.name, decl.name) if rename else decl.name,
            params=self._params(decl.params, types),
            return_type=self._opt_type(decl.return_type, types),
            body=self._block(decl.body, bound),
            type_params=self._seq(
                decl.type_params, lambda tp: self._type_param(tp, types)
            ),
        )

    def _class_decl(self, decl: ast.ClassDecl) -> ast.ClassDecl:
        types = self._type_params(decl.type_params)
        return self._rebuild(
            decl,
            name=self.symbols.get(decl.name, decl.name),
            trait_name=(
                None
                if decl.trait_name is None
                else self.symbols.get(decl.trait_name, decl.trait_name)
            ),
            fields=self._seq(decl.fields, lambda f: self._field(f, types)),
            methods=self._seq(
                decl.methods, lambda m: self._function_decl(m, rename=False)
            ),
            type_params=self._seq(
                decl.type_params, lambda tp: self._type_param(tp, types)
            ),
        )

    def _trait_decl(self, decl: ast.TraitDecl) -> ast.TraitDecl:
        return self._rebuild(
            decl,
            name=self.symbols.get(decl.name, decl.name),
            methods=self._seq(
                decl.methods, lambda m: self._function_decl(m, rename=False)
            ),
        )

    def _enum_decl(self, decl: ast.EnumDecl) -> ast.EnumDecl:
        return self._rebuild(
            decl,
            name=self.symbols.get(decl.name, decl.name),
            variants=self._seq(decl.variants, self._variant),
        )

    def _variant(self, variant: ast.EnumVariant) -> ast.EnumVariant:
        return self._rebuild(
            variant,
            name=self.symbols.get(variant.name, variant.name),
            fields=self._seq(variant.fields, lambda t: self._type(t, frozenset())),
        )

    def _field(self, field: ast.ClassField, types: frozenset) -> ast.ClassField:
        # A field's *name* is reached through its class, like a method's.
        return self._rebuild(
            field, type_annotation=self._opt_type(field.type_annotation, types)
        )

    def _params(self, params, types: frozenset):
        return self._seq(params, lambda p: self._param(p, types))

    def _param(self, param: ast.Param, types: frozenset) -> ast.Param:
        return self._rebuild(
            param, type_annotation=self._opt_type(param.type_annotation, types)
        )

    def _type_params(self, type_params) -> frozenset:
        """Generic parameter names shadow type names for the declaration."""
        return frozenset(tp.name for tp in type_params)

    def _type_param(self, tp: ast.TypeParam, types: frozenset) -> ast.TypeParam:
        """`<T: Displayable>` — the bound is a bare *trait name*, not a type.

        The parser stores it as a plain string (`parser._type_params`),
        so it is renamed through `symbols` like any other reference to a
        declaration. The default-deny walk is what caught this: treating
        it as a `TypeExpr` raised rather than silently leaving a trait
        reference unqualified, which would have resolved to nothing once
        prefixes were real.
        """
        if tp.bound is None:
            return tp
        return self._rebuild(tp, bound=self.symbols.get(tp.bound, tp.bound))

    # -- types -----------------------------------------------------------

    def _opt_type(self, type_expr, types: frozenset):
        return None if type_expr is None else self._type(type_expr, types)

    def _type(self, type_expr, types: frozenset):
        if isinstance(type_expr, ast.FunctionTypeExpr):
            return self._rebuild(
                type_expr,
                params=self._seq(type_expr.params, lambda t: self._type(t, types)),
                ret=self._type(type_expr.ret, types),
            )
        if isinstance(type_expr, ast.TypeExpr):
            # A type parameter in scope wins: inside `def f<T>(x: T)`, `T`
            # is that parameter even if the module also declares a class
            # called `T`.
            name = type_expr.name
            if name not in types:
                name = self.symbols.get(name, name)
            return self._rebuild(
                type_expr,
                name=name,
                args=self._seq(type_expr.args, lambda t: self._type(t, types)),
            )
        raise AssertionError(
            f"resolve.py has not been taught about the type {type(type_expr).__name__}"
        )

    # -- expressions -----------------------------------------------------

    def _expr(self, expr: ast.Expr, bound) -> ast.Expr:
        if isinstance(expr, ast.Identifier):
            # A local binding always wins over a module symbol. This is
            # the same precedence `ir/lower.py` already gives a user's
            # `let args` over the `args` builtin.
            if expr.name in bound:
                return expr
            if expr.name in self.aliases:
                # **A module is not a value.** Allowing `let m = geo`
                # would mean a runtime representation of a module in
                # both runtimes, dynamic member dispatch, and ARC
                # semantics for it — for no expressive gain. Rust, Go
                # and OCaml all treat a module path as static; Python's
                # module-as-object is the outlier, and is why
                # `import a.b` has such confusing binding rules there.
                raise self._error(
                    f"'{expr.name}' is a module, not a value — it cannot be "
                    f"assigned, passed or returned. Use '{expr.name}.name' to "
                    f"reach something in it"
                )
            renamed = self.symbols.get(expr.name)
            return expr if renamed is None else self._rebuild(expr, name=renamed)
        if isinstance(
            expr,
            (ast.IntLiteral, ast.FloatLiteral, ast.StringLiteral, ast.BoolLiteral),
        ):
            return expr
        if isinstance(expr, ast.InterpolatedStringExpr):
            return self._rebuild(
                expr, parts=self._seq(expr.parts, lambda p: self._expr(p, bound))
            )
        if isinstance(expr, ast.UnaryExpr):
            return self._rebuild(expr, operand=self._expr(expr.operand, bound))
        if isinstance(expr, ast.BinaryExpr):
            return self._rebuild(
                expr,
                left=self._expr(expr.left, bound),
                right=self._expr(expr.right, bound),
            )
        if isinstance(expr, ast.AssignExpr):
            return self._rebuild(
                expr,
                target=self._expr(expr.target, bound),
                value=self._expr(expr.value, bound),
            )
        if isinstance(expr, ast.CallExpr):
            return self._rebuild(
                expr,
                callee=self._expr(expr.callee, bound),
                args=self._seq(expr.args, lambda a: self._expr(a, bound)),
            )
        if isinstance(expr, ast.ArrayLiteral):
            return self._rebuild(
                expr,
                elements=self._seq(expr.elements, lambda e: self._expr(e, bound)),
            )
        if isinstance(expr, ast.MapLiteral):
            return self._rebuild(
                expr,
                pairs=self._seq(
                    expr.pairs,
                    lambda pair: self._pair(pair, bound),
                ),
            )
        if isinstance(expr, ast.IndexExpr):
            return self._rebuild(
                expr,
                object=self._expr(expr.object, bound),
                index=self._expr(expr.index, bound),
            )
        if isinstance(expr, ast.RangeExpr):
            return self._rebuild(
                expr,
                start=self._expr(expr.start, bound),
                end=self._expr(expr.end, bound),
            )
        if isinstance(expr, ast.MemberExpr):
            base = expr.object
            if (
                isinstance(base, ast.Identifier)
                and base.name not in bound
                and base.name in self.aliases
            ):
                # `geo.circle_area` — a **static path**, not a field
                # access. Collapsed to a single mangled `Identifier`
                # here, so nothing downstream ever sees a module: the
                # type checker, both runtimes and the IR keep their
                # invariant that a `MemberExpr` is always a class field
                # or a method, and the call stays on the direct-call
                # path rather than becoming dynamic dispatch.
                described, symbols, nested = self.aliases[base.name]
                symbol = symbols.get(expr.name)
                if symbol is None:
                    if expr.name in nested:
                        # `os.path` on its own — a module, reached but
                        # not called. Same rule as a bare alias: a
                        # module is not a value.
                        raise self._error(
                            f"'{base.name}.{expr.name}' is a module, not a value "
                            f"— use '{base.name}.{expr.name}.name' to reach "
                            f"something in it"
                        )
                    known = ", ".join(sorted(symbols) + sorted(nested)) or "nothing"
                    raise self._error(
                        f"'{expr.name}' is not declared in '{described}' "
                        f"(imported as '{base.name}') — it has: {known}"
                    )
                self._record_module_path(expr, base.name)
                return ast.Identifier(symbol)
            if (
                isinstance(base, ast.MemberExpr)
                and isinstance(base.object, ast.Identifier)
                and base.object.name not in bound
                and base.object.name in self.aliases
            ):
                # M49 — `os.path.join`: three segments, where the middle
                # one is a module `os` itself re-exported with
                # `export import "..." as path`.
                #
                # This is not a namespace tree. `os.path` resolves
                # because `std/os.om` declares it, so it cannot work or
                # not depending on what else the importing file
                # imported — which is the hazard spec/14 ruled out when
                # it fixed a qualified reference at two segments. One
                # level only; the loader refuses a second.
                outer = base.object.name
                described, _symbols, nested = self.aliases[outer]
                entry = nested.get(base.name)
                if entry is not None:
                    nested_described, nested_symbols = entry
                    symbol = nested_symbols.get(expr.name)
                    if symbol is None:
                        known = ", ".join(sorted(nested_symbols)) or "nothing"
                        raise self._error(
                            f"'{expr.name}' is not declared in "
                            f"'{nested_described}' (reached as "
                            f"'{outer}.{base.name}') — it has: {known}"
                        )
                    # Recorded against the *outer* alias, because that is
                    # the name `omni flatten` removes: the whole
                    # `os.path.join` becomes the bare `join`.
                    self._record_module_path(expr, outer, extra=base.name)
                    return ast.Identifier(symbol)
            # `.name` is a field or a method, reached through the object,
            # so it is not a module symbol and is left alone.
            return self._rebuild(expr, object=self._expr(expr.object, bound))
        if isinstance(expr, ast.OptionalChainExpr):
            return self._rebuild(expr, object=self._expr(expr.object, bound))
        if isinstance(expr, ast.ClassLiteral):
            return self._rebuild(
                expr,
                class_name=self.symbols.get(expr.class_name, expr.class_name),
                fields=self._seq(expr.fields, lambda f: self._pair(f, bound)),
            )
        if isinstance(expr, (ast.TryExpr, ast.AwaitExpr, ast.SpawnExpr)):
            return self._rebuild(expr, expr=self._expr(expr.expr, bound))
        if isinstance(expr, ast.NilCoalesceExpr):
            return self._rebuild(
                expr,
                left=self._expr(expr.left, bound),
                right=self._expr(expr.right, bound),
            )
        if isinstance(expr, ast.FunctionExpr):
            inner = set(bound)
            inner.update(p.name for p in expr.params)
            return self._rebuild(
                expr,
                params=self._params(expr.params, frozenset()),
                return_type=self._opt_type(expr.return_type, frozenset()),
                body=self._block(expr.body, inner),
            )
        raise AssertionError(
            f"resolve.py has not been taught about {type(expr).__name__} — "
            f"an expression that walks past unrewritten would keep a stale name"
        )

    def _pair(self, pair, bound):
        """A `(key, value)` or `(field_name, value)` tuple.

        A class literal's field name is a field, not a module symbol, and
        a map literal's key is an expression. The two are told apart by
        what the key actually is.
        """
        key, value = pair
        new_value = self._expr(value, bound)
        new_key = key if isinstance(key, str) else self._expr(key, bound)
        if new_key is key and new_value is value:
            return pair
        return (new_key, new_value)

    # -- identity-preserving rebuild -------------------------------------

    def _rebuild(self, node, **changes):
        """`node` with `changes` applied, or `node` itself if nothing moved.

        Identity preservation is what makes an empty prefix a true no-op,
        and what keeps `positions` (keyed by `id(node)`) attached to the
        statements it describes.
        """
        for field, value in changes.items():
            current = getattr(node, field)
            if value is not current and value != current:
                break
        else:
            return node
        replacement = dataclasses.replace(node, **changes)
        position = self.positions.get(id(node))
        if position is not None:
            self.positions[id(replacement)] = position
        if self.owner is not None and id(node) in self.owners:
            self.owners[id(replacement)] = self.owner
        return replacement

    @staticmethod
    def _seq(items, rewrite):
        """Map over a tuple, returning the original if nothing changed."""
        rewritten = [rewrite(item) for item in items]
        if all(new is old for new, old in zip(rewritten, items)):
            return items
        return tuple(rewritten)


def resolve_module(
    statements: "tuple[ast.Stmt, ...]",
    module_id: "ModuleId",
    positions: "dict[int, tuple[int, int]] | None" = None,
    imported: "dict[str, str] | None" = None,
    aliases: "dict[str, tuple[str, dict[str, str], dict[str, tuple[str, dict[str, str]]]]] | None" = None,
    source: str = "",
    owners: "dict[int, object] | None" = None,
    owner: "object | None" = None,
    member_starts: "dict[int, tuple[int, int]] | None" = None,
    module_paths: "list[ModulePath] | None" = None,
) -> "tuple[ast.Stmt, ...]":
    """One module's statements, with its declarations module-qualified.

    `imported` is what this file's own imports bind into it, name to
    symbol. It is passed in rather than discovered because an import is
    a fact about the program, which only the loader can see — and it is
    what makes an import *file-scoped*: a name is in scope here because
    **this file** imported it, not because some other file in the
    program did.

    Returns the input unchanged while `MANGLING_ENABLED` is False — the
    walk still happens, so its cost and its correctness are exercised on
    every parse, but nothing is renamed.
    """
    symbols = dict(imported or {})
    # A module's own declarations win over anything it imported: a file
    # that imports `parse` and also declares one means its own.
    symbols.update(module_symbols(statements, active_prefix(module_id)))
    return Resolver(
        symbols,
        positions,
        aliases,
        source.splitlines(),
        owners,
        owner,
        member_starts,
        module_paths,
    ).module(statements)
