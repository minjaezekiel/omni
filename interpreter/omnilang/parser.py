from __future__ import annotations

import dataclasses
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from .ast_nodes import (
    ArrayLiteral,
    AssignExpr,
    AwaitExpr,
    BinaryExpr,
    Block,
    BoolLiteral,
    BreakStmt,
    CallExpr,
    ContinueStmt,
    ElsePattern,
    EnumDecl,
    EnumVariant,
    Expr,
    ExprStmt,
    ExternFunctionDecl,
    FloatLiteral,
    ForStmt,
    FunctionDecl,
    FunctionExpr,
    FunctionTypeExpr,
    Identifier,
    IfStmt,
    IndexExpr,
    IntLiteral,
    InterpolatedStringExpr,
    LetStmt,
    MapLiteral,
    MatchArm,
    MatchStmt,
    MemberExpr,
    NilCoalesceExpr,
    OptionalChainExpr,
    Param,
    Program,
    RangeExpr,
    ReturnStmt,
    Stmt,
    StringLiteral,
    ClassDecl,
    ClassField,
    ClassLiteral,
    SpawnExpr,
    TraitDecl,
    TryExpr,
    TypeExpr,
    TypeParam,
    UnaryExpr,
    VarStmt,
    VariantPattern,
    WhileStmt,
)
from .errors import ParseError
from .tokens import Token, TokenType

#: The Omni installation root, which a non-relative `import` resolves
#: against. The standard library is Omni source shipped with the
#: compiler — M37's regex engine is the first module in it — so it lives
#: at `std/` next to the spec and the examples rather than inside the
#: Python package: `omnilang` is one implementation of Omni, not the
#: home of Omni's own code.
def _omni_home() -> Path:
    """Where Omni's own standard library lives — its *sysroot*.

    Three sources, in order, and the order is the design:

    1. **`$OMNI_HOME`**, so a user can point at a checkout without
       reinstalling. Rust has the same escape hatch for the same reason.
    2. **The bundle**, when running as a self-contained binary. A frozen
       build has no source tree: `__file__` points inside a temporary
       extraction directory, so deriving the sysroot from it finds
       `/private/tmp/std/regex.om` and fails. This is the
       standard-library-location problem every shipped compiler has, and
       the answer is every shipped compiler's: **the standard library
       travels with the executable and is found relative to it**, the way
       `rustc` locates `../lib/rustlib`. Found by actually building a
       bundle and running it — `import "std/regex.om"` was the first
       thing that broke.
    3. **The source tree**, for a development checkout.
    """
    override = os.environ.get("OMNI_HOME")
    if override:
        return Path(override).resolve()
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled is not None:
        return Path(bundled).resolve()
    return Path(__file__).resolve().parents[2]


OMNI_HOME = _omni_home()

_EQUALITY_OPS = {TokenType.EQ: "==", TokenType.NEQ: "!="}
_COMPARISON_OPS = {
    TokenType.LT: "<",
    TokenType.GT: ">",
    TokenType.LE: "<=",
    TokenType.GE: ">=",
}
_TERM_OPS = {TokenType.PLUS: "+", TokenType.MINUS: "-"}
# M41 — one tier each, and every one of them binds *tighter* than a
# comparison. C put `&`/`^`/`|` below `==`, which is why `flags & MASK
# == 0` silently means `flags & (MASK == 0)` there; Rust, Python and Go
# all corrected it and so does this. See ADR #54.
_SHIFT_OPS = {TokenType.SHL: "<<", TokenType.SHR: ">>"}
_FACTOR_OPS = {TokenType.STAR: "*", TokenType.SLASH: "/", TokenType.PERCENT: "%"}
_COMPOUND_ASSIGN_OPS = {
    TokenType.PLUS_ASSIGN: "+",
    TokenType.MINUS_ASSIGN: "-",
    TokenType.STAR_ASSIGN: "*",
    TokenType.SLASH_ASSIGN: "/",
    TokenType.PERCENT_ASSIGN: "%",
    TokenType.AMP_ASSIGN: "&",
    TokenType.PIPE_ASSIGN: "|",
    TokenType.CARET_ASSIGN: "^",
    TokenType.SHL_ASSIGN: "<<",
    TokenType.SHR_ASSIGN: ">>",
}
_COMPUTE_MODIFIERS = {"gpu", "pure", "unsafe"}
# M14 — `export` may only prefix one of these; see spec/03-types-and-inference.md.
_EXPORTABLE_STARTS = (
    TokenType.LET,
    TokenType.VAR,
    TokenType.DEF,
    TokenType.COMPUTE,
    TokenType.ASYNC,
    TokenType.CLASS,
    TokenType.TRAIT,
    TokenType.ENUM,
)


def _mark_exported(stmt: Stmt) -> Stmt:
    if isinstance(stmt, (LetStmt, VarStmt, FunctionDecl, ClassDecl, TraitDecl, EnumDecl)):
        return dataclasses.replace(stmt, exported=True)
    raise TypeError(f"'export' cannot apply to {type(stmt).__name__}")  # pragma: no cover - guarded by caller


def _decl_name(stmt: Stmt) -> str | None:
    if isinstance(stmt, (LetStmt, VarStmt, FunctionDecl, ClassDecl, TraitDecl, EnumDecl)):
        return stmt.name
    return None


def _top_level_names(statements: "list[Stmt]") -> tuple[str, ...]:
    """The names a spliced file contributes to the importing program.

    Methods are deliberately not included: a method is reached through
    its class, so a program that uses `Widget` uses the file that
    declared it, and counting method names would make an import look
    used because of a name collision with an unrelated local function.
    """
    return tuple(name for name in (_decl_name(s) for s in statements) if name is not None)


@dataclasses.dataclass(frozen=True)
class ImportRecord:
    """One `import` or `from ... import` as it was written.

    Exists because the AST cannot hold this: Omni's import is a textual
    include (ADR #12) and the import statement is gone by the time
    anything downstream sees the program. `Parser.imports` is the side
    table, in the same spirit as `Parser.positions`.
    """

    path: str
    line: int
    column: int
    #: The names a `from "./x.om" import a, b` asked for, or None for a
    #: plain `import "./x.om"`, which asks for everything.
    names: tuple[str, ...] | None
    #: The top-level names the splice actually contributed here.
    contributed: tuple[str, ...]
    #: True when the target had already been spliced by another import,
    #: so this one contributed nothing at all.
    duplicate: bool = False


class Parser:
    def __init__(
        self,
        tokens: list[Token],
        source: str = "",
        file_path: "Path | None" = None,
        import_stack: "set[Path] | None" = None,
        parsing_stack: "set[Path] | None" = None,
    ):
        self.tokens = tokens
        self.source_lines = source.splitlines()
        self.pos = 0
        # Disabled while parsing if/while conditions and for-loop iterables,
        # so `if x { ... }` parses as condition `x` + block, not a class
        # literal `x { ... }` swallowing the block (same fix Rust uses).
        self._allow_class_literal = True
        # Statement-level source positions, keyed by id(node) rather than the
        # node itself (AST nodes are structurally-equal dataclasses, so two
        # different `return 1` statements would collide as dict keys).
        # M6's type checker reports diagnostics at the position of the
        # *statement* containing the error, not sub-expression-precise —
        # a deliberate scope cut, see spec/03-types-and-inference.md.
        self.positions: dict[int, tuple[int, int]] = {}
        # **Imports, recorded because they do not survive into the AST.**
        # `import "./x.om"` is a *textual include* (ADR #12): the target's
        # statements are spliced in and the import statement itself never
        # becomes a node. So nothing downstream could tell that an import
        # had been written, let alone whether anything from it was used —
        # which made `omni lint`'s unused-import check impossible rather
        # than merely unimplemented. One record per import, holding what
        # the linter needs and nothing else: where it was written, which
        # names were explicitly asked for (a `from ... import a, b`), and
        # which top-level names the target actually contributed.
        self.imports: list[ImportRecord] = []
        # `import "./other.om"` support (Phase B prerequisite — see
        # spec/10-self-hosting.md): file_path is needed to resolve a
        # relative import path. import_stack is a single *mutable* set
        # shared by reference across every parser spawned from the same
        # root parse (not a fresh copy per branch) — sibling imports (e.g.
        # both `a.om` and `b.om` importing `helper.om`) need to see each
        # other's already-imported files for dedup to work, not just their
        # own ancestor chain. Textual-include semantics, per
        # decisions.md's open items — not a real module/namespace system.
        self.file_path = file_path
        if import_stack is not None:
            self.import_stack = import_stack
        else:
            self.import_stack = {file_path} if file_path is not None else set()
        # M14 — tracks files whose parse_program() call is currently on the
        # stack (added at entry, removed at exit — see parse_program),
        # distinct from import_stack (which marks a file as permanently
        # already-spliced). Only consulted by `from...import`, to turn a
        # circular from-import (two files each naming an export the other
        # is still in the middle of parsing) into a clear error instead of
        # infinite recursion — see _resolve_from_import.
        self.parsing_stack = parsing_stack if parsing_stack is not None else set()

    @contextmanager
    def _no_class_literal(self):
        previous = self._allow_class_literal
        self._allow_class_literal = False
        try:
            yield
        finally:
            self._allow_class_literal = previous

    @contextmanager
    def _class_literal_allowed(self):
        """Re-enable class literals inside (...) / [...] even under _no_class_literal."""
        previous = self._allow_class_literal
        self._allow_class_literal = True
        try:
            yield
        finally:
            self._allow_class_literal = previous

    # -- entry point ----------------------------------------------------

    def parse_program(self) -> Program:
        if self.file_path is not None:
            self.parsing_stack.add(self.file_path)
        try:
            statements = []
            while not self._check(TokenType.EOF):
                if self._check(TokenType.IMPORT):
                    statements.extend(self._resolve_import())
                elif self._check(TokenType.FROM):
                    statements.extend(self._resolve_from_import())
                elif self._check(TokenType.EXPORT):
                    statements.append(self._export_decl())
                else:
                    statements.append(self._declaration())
            return Program(tuple(statements))
        except RecursionError:
            # Recursive-descent parsing recurses once per nesting level
            # (nested parens/brackets/if-blocks/unary operators/...), so
            # pathologically deep input can exceed Python's own recursion
            # limit. That must surface as a normal, typed ParseError —
            # not a raw traceback — same standard as every other parse
            # failure. Found via fuzzing (interpreter/tests/test_fuzz.py).
            raise self._error("input is nested too deeply to parse") from None
        finally:
            if self.file_path is not None:
                self.parsing_stack.discard(self.file_path)

    def _export_decl(self) -> Stmt:
        """`export def/class/trait/enum/let/var ...` at top level — marks
        the declaration as eligible to be named in another file's
        `from "..." import name` (see _resolve_from_import). Purely a
        parse-time/validation-time concept: the type checker and
        interpreter never consult `exported` — every declaration a file
        pulls in (via plain `import` *or* `from...import`) is spliced and
        visible exactly the same way either way; `export` doesn't hide
        anything by itself. Real per-symbol visibility enforcement needs a
        real module system — tracked, not yet built (decisions.md ADR
        #12). M14."""
        tok = self._peek()
        self._advance()  # 'export'
        if self._peek().type not in _EXPORTABLE_STARTS:
            raise self._error(
                "'export' must be followed by a top-level let/var/def/class/trait/enum declaration"
            )
        stmt = self._declaration_body()
        exported = _mark_exported(stmt)
        self.positions[id(exported)] = (tok.line, tok.column)
        return exported

    def _consume_import_path(self, keyword: str) -> Token:
        if self._check(TokenType.IDENT):
            tok = self._peek()
            raise ParseError(
                f"package imports aren't supported yet — '{keyword}' needs a quoted relative "
                f'path, e.g. {keyword} "./{tok.lexeme}.om"',
                tok.line,
                tok.column,
                self.source_lines[tok.line - 1] if tok.line - 1 < len(self.source_lines) else "",
            )
        return self._consume(TokenType.STRING, f"expected a string literal path after '{keyword}'")

    def _resolve_target_path(self, path_tok: Token, is_from: bool) -> Path:
        keyword = "from" if is_from else "import"
        if self.file_path is None:
            raise ParseError(
                f"'{keyword}' can only be used when parsing from a real file (no file path was given)",
                path_tok.line,
                path_tok.column,
                self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
            )
        literal = path_tok.literal
        if literal.startswith("./") or literal.startswith("../"):
            target = (self.file_path.parent / literal).resolve()
        else:
            # M37 — a path that is not explicitly relative resolves
            # against the Omni installation (`import "std/regex.om"`).
            # Two rules, not a search path with precedence: `./` means
            # "next to me" and anything else means "shipped with Omni",
            # so which file an import names never depends on what
            # happens to sit in the current directory.
            target = (OMNI_HOME / literal).resolve()
        if not target.exists():
            verb = "import from" if is_from else "import"
            raise ParseError(
                f"cannot {verb} '{literal}' — no such file: {target}",
                path_tok.line,
                path_tok.column,
                self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
            )
        return target

    def _parse_target(self, target: Path) -> list[Stmt]:
        from .lexer import tokenize

        target_source = target.read_text()
        sub_parser = Parser(
            tokenize(target_source),
            target_source,
            file_path=target,
            import_stack=self.import_stack,
            parsing_stack=self.parsing_stack,
        )
        sub_program = sub_parser.parse_program()
        self.positions.update(sub_parser.positions)
        # A nested import is an import of this program too — the splice is
        # transitive, so the names it contributed are in scope here.
        self.imports.extend(sub_parser.imports)
        return list(sub_program.statements)

    def _resolve_import(self) -> list[Stmt]:
        """`import "./other.om"` — textual include, resolved eagerly at
        parse time: the imported file's top-level declarations are
        spliced directly into this program's statement list, in place of
        the import itself (which never appears in the resulting AST).
        Not a real module/namespace system — decisions.md ADR #12
        explicitly scopes this as "minimal textual include," and that's
        all Phase B's self-hosted compiler needs to split across files.
        Unchanged by M14's `export`/`from...import` — this still splices
        everything in a file regardless of what's exported.
        """
        self._advance()  # 'import'
        path_tok = self._consume_import_path("import")
        self._skip_optional_semicolon()
        target = self._resolve_target_path(path_tok, is_from=False)
        if target in self.import_stack:
            # Already spliced elsewhere, so this import contributes
            # nothing — but it was still *written*, and an import that
            # contributes nothing is exactly what the linter should say
            # so. Recorded with no contributed names.
            self.imports.append(
                ImportRecord(
                    path=str(path_tok.literal),
                    line=path_tok.line,
                    column=path_tok.column,
                    names=None,
                    contributed=(),
                    duplicate=True,
                )
            )
            return []  # already imported (dedupes diamonds, breaks cycles)
        self.import_stack.add(target)  # mark before recursing — visible to every parser sharing this set
        spliced = self._parse_target(target)
        self.imports.append(
            ImportRecord(
                path=str(path_tok.literal),
                line=path_tok.line,
                column=path_tok.column,
                names=None,
                contributed=_top_level_names(spliced),
            )
        )
        return spliced

    def _resolve_from_import(self) -> list[Stmt]:
        """`from "./math.om" import add, subtract` — like plain `import`,
        this still splices the *whole* target file (same textual-include
        machinery, same diamond-dedup via the shared import_stack) — real
        per-symbol visibility enforcement needs a real module system,
        tracked but not yet built (decisions.md ADR #12). What
        `from...import` actually adds: only `export`ed names may be named
        here at all (checked below — a real parse error if you name
        something private or nonexistent), so the import line is a
        self-documenting, *checked* declaration of "this is the public
        surface I depend on" — even though the target's other (private)
        declarations still end up in scope too, exactly as with plain
        `import`. M14."""
        self._advance()  # 'from'
        path_tok = self._consume_import_path("from")
        self._consume(TokenType.IMPORT, "expected 'import' after the path in a 'from' import")
        # No trailing comma here (unlike every other comma-separated list
        # in the grammar) — this list has no closing bracket/brace to
        # unambiguously detect one against; a comma with no name after it
        # would otherwise risk swallowing the next statement's first
        # token. Names are always separated, never trailing.
        names: list[str] = []
        while True:
            names.append(self._consume(TokenType.IDENT, "expected a name to import").lexeme)
            if not self._match(TokenType.COMMA):
                break
        self._skip_optional_semicolon()

        target = self._resolve_target_path(path_tok, is_from=True)
        if target in self.parsing_stack:
            raise ParseError(
                f"circular 'from' import involving '{path_tok.literal}' — cannot resolve its "
                f"exports while still parsing it",
                path_tok.line,
                path_tok.column,
                self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
            )

        already_spliced = target in self.import_stack
        if not already_spliced:
            self.import_stack.add(target)
        # Parsed either way (even if already spliced elsewhere) — the
        # names below need validating against the target's own
        # declarations regardless of whether this splice contributes
        # anything new. Nested imports inside the target are unaffected
        # (they check the same shared import_stack), so this never
        # double-splices — it can only do harmless, redundant work.
        sub_statements = self._parse_target(target)

        exported_names = {_decl_name(s) for s in sub_statements if getattr(s, "exported", False)}
        all_names = {_decl_name(s) for s in sub_statements if _decl_name(s) is not None}
        for name in names:
            if name in exported_names:
                continue
            if name in all_names:
                raise ParseError(
                    f"'{name}' is not exported from '{path_tok.literal}' — add 'export' before its declaration",
                    path_tok.line,
                    path_tok.column,
                    self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
                )
            raise ParseError(
                f"'{name}' is not declared in '{path_tok.literal}'",
                path_tok.line,
                path_tok.column,
                self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
            )

        self.imports.append(
            ImportRecord(
                path=str(path_tok.literal),
                line=path_tok.line,
                column=path_tok.column,
                names=tuple(names),
                contributed=() if already_spliced else _top_level_names(sub_statements),
                duplicate=already_spliced,
            )
        )
        return [] if already_spliced else sub_statements

    # -- token helpers ----------------------------------------------------

    def _peek(self) -> Token:
        return self.tokens[self.pos]

    def _previous(self) -> Token:
        return self.tokens[self.pos - 1]

    def _at_end(self) -> bool:
        return self._peek().type is TokenType.EOF

    def _check(self, type_: TokenType) -> bool:
        return self._peek().type is type_

    def _advance(self) -> Token:
        if not self._at_end():
            self.pos += 1
        return self._previous()

    def _match(self, *types: TokenType) -> bool:
        if self._peek().type in types:
            self._advance()
            return True
        return False

    def _consume(self, type_: TokenType, message: str) -> Token:
        if self._check(type_):
            return self._advance()
        raise self._error(message)

    #: The tokens that *begin* with `>` and so can close a generic
    #: argument list while carrying more `>`-ish characters after it.
    _SPLIT_GT = {
        TokenType.SHR: (">", TokenType.GT),
        TokenType.GE: ("=", TokenType.ASSIGN),
        TokenType.SHR_ASSIGN: (">=", TokenType.GE),
    }

    def _consume_type_gt(self) -> Token:
        """Close a generic argument list, splitting the token if it is
        one of the compounds that starts with `>`.

        `Box<Box<Int>>` lexes its tail as a single `>>`, which is the
        C++ ambiguity every language with angle-bracket generics has to
        answer. C++11, Rust, Java and C# all answer it the same way and
        this does too: the *parser* splits the token, because only the
        parser knows it is in a type context — a lexer that special-cased
        `>>` would break `a >> b` everywhere else.

        The remainder is put back as a fresh token one column along, so
        a diagnostic after the split still points at the right character.
        """
        token = self._peek()
        split = self._SPLIT_GT.get(token.type)
        if split is not None:
            rest, rest_type = split
            self.tokens[self.pos] = dataclasses.replace(
                token, type=rest_type, lexeme=rest, column=token.column + 1
            )
            return dataclasses.replace(token, type=TokenType.GT, lexeme=">")
        return self._consume(TokenType.GT, "expected '>' to close generic type arguments")

    def _error(self, message: str) -> ParseError:
        tok = self._peek()
        line_text = self.source_lines[tok.line - 1] if tok.line - 1 < len(self.source_lines) else ""
        return ParseError(message, tok.line, tok.column, line_text)

    def _skip_optional_semicolon(self) -> None:
        self._match(TokenType.SEMICOLON)

    # -- declarations / statements ----------------------------------------

    def _declaration(self) -> Stmt:
        tok = self._peek()
        stmt = self._declaration_body()
        self.positions[id(stmt)] = (tok.line, tok.column)
        return stmt

    def _declaration_body(self) -> Stmt:
        if self._check(TokenType.LET):
            return self._let_statement()
        if self._check(TokenType.VAR):
            return self._var_statement()
        if self._check(TokenType.DEF) or self._check(TokenType.COMPUTE) or self._check(TokenType.ASYNC):
            return self._function_decl()
        if self._check(TokenType.CLASS):
            return self._class_decl()
        if self._check(TokenType.TRAIT):
            return self._trait_decl()
        if self._check(TokenType.ENUM):
            return self._enum_decl()
        if self._check(TokenType.EXTERN):
            return self._extern_decl()
        return self._statement()

    def _statement(self) -> Stmt:
        if self._check(TokenType.RETURN):
            return self._return_statement()
        if self._check(TokenType.IF):
            return self._if_statement()
        if self._check(TokenType.WHILE):
            return self._while_statement()
        if self._check(TokenType.FOR):
            return self._for_statement()
        if self._check(TokenType.MATCH):
            return self._match_statement()
        if self._check(TokenType.BREAK):
            self._advance()
            self._skip_optional_semicolon()
            return BreakStmt()
        if self._check(TokenType.CONTINUE):
            self._advance()
            self._skip_optional_semicolon()
            return ContinueStmt()
        if self._check(TokenType.LBRACE):
            return self._block()
        return self._expr_statement()

    def _while_statement(self) -> WhileStmt:
        self._advance()  # 'while'
        with self._no_class_literal():
            condition = self._expression()
        body = self._block()
        return WhileStmt(condition, body)

    def _for_statement(self) -> ForStmt:
        self._advance()  # 'for'
        var_name = self._consume(TokenType.IDENT, "expected a loop variable name after 'for'").lexeme
        self._consume(TokenType.IN, f"expected 'in' after 'for {var_name}'")
        with self._no_class_literal():
            iterable = self._range_or_expression()
        body = self._block()
        return ForStmt(var_name, iterable, body)

    def _range_or_expression(self) -> Expr:
        start = self._term()
        if self._match(TokenType.DOTDOT):
            end = self._term()
            return RangeExpr(start, end)
        return start

    def _let_statement(self) -> LetStmt:
        self._advance()  # 'let'
        name = self._consume(TokenType.IDENT, "expected a variable name after 'let'").lexeme
        type_annotation = self._optional_type_annotation()
        self._consume(TokenType.ASSIGN, f"expected '=' after 'let {name}'")
        value = self._expression()
        self._skip_optional_semicolon()
        return LetStmt(name, type_annotation, value)

    def _var_statement(self) -> VarStmt:
        self._advance()  # 'var'
        name = self._consume(TokenType.IDENT, "expected a variable name after 'var'").lexeme
        type_annotation = self._optional_type_annotation()
        self._consume(TokenType.ASSIGN, f"expected '=' after 'var {name}'")
        value = self._expression()
        self._skip_optional_semicolon()
        return VarStmt(name, type_annotation, value)

    def _return_statement(self) -> ReturnStmt:
        self._advance()  # 'return'
        value = None
        if not self._check(TokenType.SEMICOLON) and not self._check(TokenType.RBRACE):
            value = self._expression()
        self._skip_optional_semicolon()
        return ReturnStmt(value)

    def _if_statement(self) -> IfStmt:
        self._advance()  # 'if'
        with self._no_class_literal():
            condition = self._expression()
        then_block = self._block()
        else_block = None
        if self._match(TokenType.ELSE):
            if self._check(TokenType.IF):
                else_block = self._if_statement()
            else:
                else_block = self._block()
        return IfStmt(condition, then_block, else_block)

    def _block(self) -> Block:
        self._consume(TokenType.LBRACE, "expected '{' to start a block")
        statements = []
        while not self._check(TokenType.RBRACE) and not self._at_end():
            statements.append(self._declaration())
        self._consume(TokenType.RBRACE, "expected '}' to close a block")
        return Block(tuple(statements))

    def _expr_statement(self) -> ExprStmt:
        expr = self._expression()
        self._skip_optional_semicolon()
        return ExprStmt(expr)

    def _function_decl(self, private: bool = False) -> FunctionDecl:
        compute_modifier = self._optional_compute_modifier()
        is_async = bool(self._match(TokenType.ASYNC))
        self._consume(TokenType.DEF, "expected 'def'")
        name = self._consume(TokenType.IDENT, "expected a function name after 'def'").lexeme
        type_params = self._optional_type_param_list()
        self._consume(TokenType.LPAREN, f"expected '(' after function name '{name}'")
        params = self._param_list()
        self._consume(TokenType.RPAREN, "expected ')' after parameter list")
        return_type = None
        if self._match(TokenType.ARROW):
            return_type = self._type_expr()
        body = self._block()
        return FunctionDecl(
            name, tuple(params), return_type, body, compute_modifier, is_async, type_params, private=private
        )

    def _function_expr(self) -> FunctionExpr:
        """`def (params) -> Ret { body }` as an expression — the same
        function syntax with the name omitted (M35). No type parameters,
        `compute` modifier or `async`: a closure is a plain synchronous
        value in v1, and a generic or async one is a named `def`."""
        self._consume(TokenType.DEF, "expected 'def'")
        self._consume(TokenType.LPAREN, "expected '(' after 'def' in a function expression")
        params = self._param_list()
        self._consume(TokenType.RPAREN, "expected ')' after parameter list")
        return_type = None
        if self._match(TokenType.ARROW):
            return_type = self._type_expr()
        body = self._block()
        return FunctionExpr(tuple(params), return_type, body)

    def _optional_type_param_list(self) -> tuple[TypeParam, ...]:
        """`<T>` or `<T: Trait, U>` after a function/class name — declaration
        position only, so there's no ambiguity with `<`/`>` as comparison
        operators (we're never inside _expression() here). M6b."""
        if not self._match(TokenType.LT):
            return ()
        params: list[TypeParam] = []
        while True:
            pname = self._consume(TokenType.IDENT, "expected a type parameter name").lexeme
            bound = None
            if self._match(TokenType.COLON):
                bound = self._consume(TokenType.IDENT, "expected a trait name after ':'").lexeme
            params.append(TypeParam(pname, bound))
            if not self._match(TokenType.COMMA):
                break
            if self._check(TokenType.GT):  # trailing comma
                break
        self._consume(TokenType.GT, "expected '>' to close type parameter list")
        return tuple(params)

    def _optional_compute_modifier(self) -> str | None:
        if not self._match(TokenType.COMPUTE):
            return None
        self._consume(TokenType.LPAREN, "expected '(' after 'compute'")
        name_tok = self._consume(TokenType.IDENT, "expected an intent name inside compute(...)")
        if name_tok.lexeme not in _COMPUTE_MODIFIERS:
            valid = ", ".join(sorted(_COMPUTE_MODIFIERS))
            raise ParseError(
                f"unknown compute intent '{name_tok.lexeme}' — expected one of: {valid}",
                name_tok.line,
                name_tok.column,
                self.source_lines[name_tok.line - 1] if name_tok.line - 1 < len(self.source_lines) else "",
            )
        self._consume(TokenType.RPAREN, "expected ')' after compute(...) intent")
        return name_tok.lexeme

    def _param_list(self) -> list[Param]:
        params: list[Param] = []
        if self._check(TokenType.RPAREN):
            return params
        while True:
            name_tok = self._consume(TokenType.IDENT, "expected a parameter name")
            ptype = self._optional_type_annotation()
            param = Param(name_tok.lexeme, ptype)
            # Recorded in the same side table statements use. The type
            # checker reports at statement granularity and does not need
            # this, but `omni lint` does: without it an unused-parameter
            # warning underlines the whole `def` line, which in an editor
            # reads as "something about this function" rather than
            # "this parameter".
            self.positions[id(param)] = (name_tok.line, name_tok.column)
            params.append(param)
            if not self._match(TokenType.COMMA):
                break
            if self._check(TokenType.RPAREN):  # trailing comma
                break
        return params

    def _optional_type_annotation(self) -> TypeExpr | None:
        if self._match(TokenType.COLON):
            return self._type_expr()
        return None

    def _type_expr(self) -> TypeExpr | FunctionTypeExpr:
        result: TypeExpr | FunctionTypeExpr
        if self._check(TokenType.LPAREN):
            result = self._function_type_expr()
        else:
            name = self._consume(TokenType.IDENT, "expected a type name").lexeme
            args: list[TypeExpr] = []
            if self._match(TokenType.LT):
                while True:
                    args.append(self._type_expr())
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.GT):  # trailing comma
                        break
                self._consume_type_gt()
            result = TypeExpr(name, tuple(args))
        if self._match(TokenType.QUESTION):
            # `T?` sugar for `Option<T>` — desugared entirely here, so the
            # rest of the checker/interpreter never has to know it wasn't
            # spelled out as Option<T> in the first place. M6b.
            result = TypeExpr("Option", (result,))
        return result

    def _function_type_expr(self) -> FunctionTypeExpr:
        """`(Int, String) -> Bool` — a function-type annotation, e.g. for
        a higher-order function's callback parameter. Found missing
        entirely while stress-testing generic higher-order functions —
        see FunctionTypeExpr's own docstring."""
        self._consume(TokenType.LPAREN, "expected '(' to start a function type")
        params: list[TypeExpr] = []
        if not self._check(TokenType.RPAREN):
            while True:
                params.append(self._type_expr())
                if not self._match(TokenType.COMMA):
                    break
                if self._check(TokenType.RPAREN):  # trailing comma
                    break
        self._consume(TokenType.RPAREN, "expected ')' to close a function type's parameter list")
        self._consume(TokenType.ARROW, "expected '->' after a function type's parameter list")
        ret = self._type_expr()
        return FunctionTypeExpr(tuple(params), ret)

    def _class_decl(self) -> ClassDecl:
        self._advance()  # 'class'
        name = self._consume(TokenType.IDENT, "expected a class name after 'class'").lexeme
        type_params = self._optional_type_param_list()
        trait_name = None
        if self._match(TokenType.COLON):
            trait_name = self._consume(TokenType.IDENT, "expected a trait name after ':'").lexeme
        self._consume(TokenType.LBRACE, f"expected '{{' to start class '{name}' body")
        fields: list[ClassField] = []
        methods: list[FunctionDecl] = []
        while not self._check(TokenType.RBRACE) and not self._at_end():
            # M22 — `private` prefixes either a field or a method; which
            # one is decided by what follows it, same as `weak`/`unowned`
            # already only make sense on fields.
            is_private = bool(self._match(TokenType.PRIVATE))
            if self._check(TokenType.DEF) or self._check(TokenType.COMPUTE) or self._check(TokenType.ASYNC):
                methods.append(self._function_decl(private=is_private))
            else:
                # M15 — `weak`/`unowned` field modifiers, mutually
                # exclusive; see spec/04-memory-model-arc.md. Orthogonal
                # to `private` (M22) — combinable, e.g. `private weak
                # parent: Node?`.
                is_weak = bool(self._match(TokenType.WEAK))
                is_unowned = False if is_weak else bool(self._match(TokenType.UNOWNED))
                fname = self._consume(TokenType.IDENT, "expected a field name or 'def' inside class body").lexeme
                self._consume(TokenType.COLON, f"expected ':' after field name '{fname}'")
                ftype = self._type_expr()
                fields.append(ClassField(fname, ftype, weak=is_weak, unowned=is_unowned, private=is_private))
                self._match(TokenType.COMMA)
        self._consume(TokenType.RBRACE, f"expected '}}' to close class '{name}'")
        return ClassDecl(name, trait_name, tuple(fields), tuple(methods), type_params)

    def _trait_decl(self) -> TraitDecl:
        self._advance()  # 'trait'
        name = self._consume(TokenType.IDENT, "expected a trait name after 'trait'").lexeme
        self._consume(TokenType.LBRACE, f"expected '{{' to start trait '{name}' body")
        methods: list[FunctionDecl] = []
        while not self._check(TokenType.RBRACE) and not self._at_end():
            # M22 — `private` methods inside a trait are Java 9's
            # interface-private-method pattern: usable only from this
            # trait's own other default method bodies, never part of the
            # public contract implementers/callers see. See infer.py.
            is_private = bool(self._match(TokenType.PRIVATE))
            methods.append(self._function_decl(private=is_private))
        self._consume(TokenType.RBRACE, f"expected '}}' to close trait '{name}'")
        return TraitDecl(name, tuple(methods))

    def _enum_decl(self) -> EnumDecl:
        """`enum Shape { Circle(Float), Square(Float) }` — payload-carrying
        variants; a payload-less variant (`North`) is also legal. Non-
        generic in v1 — see spec/03-types-and-inference.md. M13."""
        self._advance()  # 'enum'
        name = self._consume(TokenType.IDENT, "expected an enum name after 'enum'").lexeme
        self._consume(TokenType.LBRACE, f"expected '{{' to start enum '{name}' body")
        variants: list[EnumVariant] = []
        if not self._check(TokenType.RBRACE):
            while True:
                vname = self._consume(TokenType.IDENT, "expected a variant name").lexeme
                fields: list[TypeExpr] = []
                if self._match(TokenType.LPAREN):
                    if not self._check(TokenType.RPAREN):
                        while True:
                            fields.append(self._type_expr())
                            if not self._match(TokenType.COMMA):
                                break
                            if self._check(TokenType.RPAREN):  # trailing comma
                                break
                    self._consume(TokenType.RPAREN, f"expected ')' to close variant '{vname}'")
                variants.append(EnumVariant(vname, tuple(fields)))
                if not self._match(TokenType.COMMA):
                    break
                if self._check(TokenType.RBRACE):  # trailing comma
                    break
        self._consume(TokenType.RBRACE, f"expected '}}' to close enum '{name}'")
        return EnumDecl(name, tuple(variants))

    def _extern_decl(self) -> ExternFunctionDecl:
        """`extern def sqrt(x: Float) -> Float from "libm"` — a foreign
        function signature, no body. Parse + validate only (M18) — see
        ExternFunctionDecl's docstring and spec/03-types-and-inference.md
        for why real linking isn't in scope until Phase C."""
        self._advance()  # 'extern'
        self._consume(TokenType.DEF, "expected 'def' after 'extern'")
        name = self._consume(TokenType.IDENT, "expected a function name after 'extern def'").lexeme
        self._consume(TokenType.LPAREN, f"expected '(' after function name '{name}'")
        params = self._param_list()
        self._consume(TokenType.RPAREN, "expected ')' after parameter list")
        return_type = None
        if self._match(TokenType.ARROW):
            return_type = self._type_expr()
        self._consume(TokenType.FROM, f"expected 'from \"libname\"' after 'extern def {name}(...)'")
        lib_tok = self._consume(TokenType.STRING, "expected a string literal library name after 'from'")
        self._skip_optional_semicolon()
        return ExternFunctionDecl(name, tuple(params), return_type, lib_tok.literal)

    def _match_statement(self) -> MatchStmt:
        """`match subject { case Variant(bindings) => stmt  else => stmt }`
        — a statement, not an expression, in v1 (see spec/03). `else`
        reuses the existing keyword as the wildcard/default arm instead of
        introducing new wildcard punctuation. M13."""
        self._advance()  # 'match'
        with self._no_class_literal():
            subject = self._expression()
        self._consume(TokenType.LBRACE, "expected '{' to start 'match' body")
        arms: list[MatchArm] = []
        while not self._check(TokenType.RBRACE) and not self._at_end():
            arms.append(self._match_arm())
        self._consume(TokenType.RBRACE, "expected '}' to close 'match'")
        return MatchStmt(subject, tuple(arms))

    def _match_arm(self) -> MatchArm:
        if self._match(TokenType.ELSE):
            self._consume(TokenType.FATARROW, "expected '=>' after 'else'")
            return MatchArm(ElsePattern(), self._declaration())
        self._consume(TokenType.CASE, "expected 'case' or 'else' to start a 'match' arm")
        vname = self._consume(TokenType.IDENT, "expected a variant name after 'case'").lexeme
        bindings: list[str] = []
        if self._match(TokenType.LPAREN):
            if not self._check(TokenType.RPAREN):
                while True:
                    bindings.append(self._consume(TokenType.IDENT, "expected a binding name").lexeme)
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RPAREN):  # trailing comma
                        break
            self._consume(TokenType.RPAREN, f"expected ')' to close the pattern for '{vname}'")
        self._consume(TokenType.FATARROW, f"expected '=>' after pattern '{vname}'")
        return MatchArm(VariantPattern(vname, tuple(bindings)), self._declaration())

    # -- expressions (precedence climbing) --------------------------------

    def _expression(self) -> Expr:
        return self._assignment()

    def _assignment(self) -> Expr:
        expr = self._nil_coalesce()

        if self._match(TokenType.ASSIGN):
            self._require_assignable(expr)
            return AssignExpr(expr, self._assignment())

        if self._peek().type in _COMPOUND_ASSIGN_OPS:
            op = _COMPOUND_ASSIGN_OPS[self._advance().type]
            self._require_assignable(expr)
            value = self._assignment()
            return AssignExpr(expr, BinaryExpr(op, expr, value))

        return expr

    def _require_assignable(self, expr: Expr) -> None:
        if not isinstance(expr, (Identifier, IndexExpr, MemberExpr)):
            raise self._error("invalid assignment target")

    def _nil_coalesce(self) -> Expr:
        expr = self._logic_or()
        while self._match(TokenType.QUESTION_QUESTION):
            expr = NilCoalesceExpr(expr, self._logic_or())
        return expr

    def _logic_or(self) -> Expr:
        expr = self._logic_and()
        while self._match(TokenType.OR):
            expr = BinaryExpr("||", expr, self._logic_and())
        return expr

    def _logic_and(self) -> Expr:
        expr = self._equality()
        while self._match(TokenType.AND):
            expr = BinaryExpr("&&", expr, self._equality())
        return expr

    def _equality(self) -> Expr:
        expr = self._comparison()
        while self._peek().type in _EQUALITY_OPS:
            op = _EQUALITY_OPS[self._advance().type]
            expr = BinaryExpr(op, expr, self._comparison())
        return expr

    def _comparison(self) -> Expr:
        # `in` (membership test, e.g. `5 in numbers`) shares this
        # precedence tier with `<`/`>`/`<=`/`>=`, matching Python's own
        # grouping. Doesn't conflict with `for x in y`'s `in` — that
        # one is consumed directly by `_for_statement()` right after
        # the loop variable, never through expression parsing at all.
        expr = self._bit_or()
        while self._peek().type in _COMPARISON_OPS or self._check(TokenType.IN):
            if self._check(TokenType.IN):
                self._advance()
                expr = BinaryExpr("in", expr, self._bit_or())
            else:
                op = _COMPARISON_OPS[self._advance().type]
                expr = BinaryExpr(op, expr, self._bit_or())
        return expr

    # M41 — `|` then `^` then `&` then the shifts, loosest first, which
    # is Python's and Rust's order. The shifts sit just above `+`/`-`
    # so `1 << n - 1` is `1 << (n - 1)`: the mask you meant.

    def _bit_or(self) -> Expr:
        expr = self._bit_xor()
        while self._match(TokenType.PIPE):
            expr = BinaryExpr("|", expr, self._bit_xor())
        return expr

    def _bit_xor(self) -> Expr:
        expr = self._bit_and()
        while self._match(TokenType.CARET):
            expr = BinaryExpr("^", expr, self._bit_and())
        return expr

    def _bit_and(self) -> Expr:
        expr = self._shift()
        while self._match(TokenType.AMP):
            expr = BinaryExpr("&", expr, self._shift())
        return expr

    def _shift(self) -> Expr:
        expr = self._term()
        while self._peek().type in _SHIFT_OPS:
            op = _SHIFT_OPS[self._advance().type]
            expr = BinaryExpr(op, expr, self._term())
        return expr

    def _term(self) -> Expr:
        expr = self._factor()
        while self._peek().type in _TERM_OPS:
            op = _TERM_OPS[self._advance().type]
            expr = BinaryExpr(op, expr, self._factor())
        return expr

    def _factor(self) -> Expr:
        expr = self._unary()
        while self._peek().type in _FACTOR_OPS:
            op = _FACTOR_OPS[self._advance().type]
            expr = BinaryExpr(op, expr, self._unary())
        return expr

    def _unary(self) -> Expr:
        if self._match(TokenType.AWAIT):
            return AwaitExpr(self._unary())
        if self._match(TokenType.SPAWN):
            return SpawnExpr(self._unary())
        if self._peek().type in (TokenType.NOT, TokenType.MINUS, TokenType.TILDE):
            op = {TokenType.NOT: "!", TokenType.MINUS: "-", TokenType.TILDE: "~"}[
                self._advance().type
            ]
            return UnaryExpr(op, self._unary())
        return self._call()

    def _call(self) -> Expr:
        expr = self._primary()
        while True:
            if self._match(TokenType.LPAREN):
                with self._class_literal_allowed():
                    args = self._argument_list()
                self._consume(TokenType.RPAREN, "expected ')' after call arguments")
                expr = CallExpr(expr, tuple(args))
            elif self._match(TokenType.LBRACKET):
                with self._class_literal_allowed():
                    index = self._expression()
                self._consume(TokenType.RBRACKET, "expected ']' after index expression")
                expr = IndexExpr(expr, index)
            elif self._match(TokenType.DOT):
                name = self._consume(TokenType.IDENT, "expected a field or method name after '.'").lexeme
                expr = MemberExpr(expr, name)
            elif self._match(TokenType.DOT_QUESTION):
                name = self._consume(TokenType.IDENT, "expected a field or method name after '.?'").lexeme
                expr = OptionalChainExpr(expr, name)
            elif self._match(TokenType.QUESTION):
                expr = TryExpr(expr)
            else:
                break
        return expr

    def _argument_list(self) -> list[Expr]:
        args: list[Expr] = []
        if self._check(TokenType.RPAREN):
            return args
        while True:
            args.append(self._expression())
            if not self._match(TokenType.COMMA):
                break
            if self._check(TokenType.RPAREN):  # trailing comma
                break
        return args

    def _primary(self) -> Expr:
        tok = self._peek()
        if self._check(TokenType.DEF):
            # An anonymous function literal — `def (x: Int) -> Int { ... }`
            # (M35). Only reachable in expression position: a `def` at
            # statement level is dispatched to `_function_decl` before it
            # ever gets here, so a named declaration is never ambiguous
            # with a literal.
            return self._function_expr()
        if self._match(TokenType.INT):
            return IntLiteral(tok.literal)
        if self._match(TokenType.FLOAT):
            return FloatLiteral(tok.literal)
        if self._match(TokenType.STRING):
            return StringLiteral(tok.literal)
        if self._check(TokenType.ISTRING_PART):
            return self._interpolated_string()
        if self._match(TokenType.TRUE):
            return BoolLiteral(True)
        if self._match(TokenType.FALSE):
            return BoolLiteral(False)
        if self._match(TokenType.IDENT):
            if self._allow_class_literal and self._check(TokenType.LBRACE):
                return self._class_literal(tok.lexeme)
            return Identifier(tok.lexeme)
        if self._match(TokenType.LPAREN):
            with self._class_literal_allowed():
                expr = self._expression()
            self._consume(TokenType.RPAREN, "expected ')' after expression")
            return expr
        if self._match(TokenType.LBRACKET):
            return self._array_literal()
        if self._match(TokenType.LBRACE):
            return self._map_literal()
        raise self._error(f"unexpected token '{tok.lexeme or tok.type.name}'")

    def _interpolated_string(self) -> InterpolatedStringExpr:
        parts: list[Expr] = []
        part_tok = self._consume(TokenType.ISTRING_PART, "expected string content")
        parts.append(StringLiteral(part_tok.literal))
        while self._match(TokenType.INTERP_START):
            with self._class_literal_allowed():
                parts.append(self._expression())
            self._consume(TokenType.INTERP_END, "expected '}' to close string interpolation")
            part_tok = self._consume(TokenType.ISTRING_PART, "expected string content after interpolation")
            parts.append(StringLiteral(part_tok.literal))
        return InterpolatedStringExpr(tuple(parts))

    def _class_literal(self, class_name: str) -> ClassLiteral:
        self._consume(TokenType.LBRACE, f"expected '{{' to start a '{class_name}' class literal")
        fields: list[tuple[str, Expr]] = []
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACE):
                while True:
                    fname = self._consume(TokenType.IDENT, "expected a field name in class literal").lexeme
                    self._consume(TokenType.COLON, f"expected ':' after field name '{fname}'")
                    fields.append((fname, self._expression()))
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACE):  # trailing comma
                        break
        self._consume(TokenType.RBRACE, f"expected '}}' to close '{class_name}' class literal")
        return ClassLiteral(class_name, tuple(fields))

    def _array_literal(self) -> ArrayLiteral:
        elements: list[Expr] = []
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACKET):
                while True:
                    elements.append(self._expression())
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACKET):  # trailing comma
                        break
        self._consume(TokenType.RBRACKET, "expected ']' after array elements")
        return ArrayLiteral(tuple(elements))

    def _map_literal(self) -> MapLiteral:
        pairs: list[tuple[Expr, Expr]] = []
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACE):
                while True:
                    key = self._expression()
                    self._consume(TokenType.COLON, "expected ':' between map key and value")
                    value = self._expression()
                    pairs.append((key, value))
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACE):  # trailing comma
                        break
        self._consume(TokenType.RBRACE, "expected '}' after map entries")
        return MapLiteral(tuple(pairs))


def parse(source: str) -> Program:
    from .lexer import tokenize

    tokens = tokenize(source)
    return Parser(tokens, source).parse_program()
