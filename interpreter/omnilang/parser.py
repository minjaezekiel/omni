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
    #: The names this import bound into the importing file, as the
    #: programmer wrote them — what a diagnostic should say.
    contributed: tuple[str, ...]
    #: True when *this file* already imported the same module, so the
    #: line brings in nothing. Program-wide duplication is not a
    #: mistake: two files importing one helper is how a helper gets
    #: used, and warning on the second one was a false positive.
    duplicate: bool = False
    #: The symbols `contributed` resolved to, in the same order. The
    #: names are what a human reads; these are what the program
    #: actually references, so "is this import used?" has to be asked
    #: of these.
    symbols: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class ImportRequest:
    """One import statement as written, before anything is resolved.

    The parser records these instead of following them; `loader` resolves
    and splices them. That split exists because an import is a question
    about the *program* ("which file is this, have I already taken it,
    is this a cycle") and the parser's job is one file.

    `index` is how many of the importing file's own statements precede
    this import, which is what makes the splice land in the right place:
    two consecutive imports share an index, and the second one's slice is
    simply empty.
    """

    path: str
    #: The names a `from "./x.om" import a, b` asked for, or None for a
    #: plain `import "./x.om"`, which asks for everything.
    names: "tuple[str, ...] | None"
    line: int
    column: int
    index: int
    #: `import "./x.om" as geo` — the single name the module is bound
    #: under, reached as `geo.thing`. None for an unaliased import,
    #: which binds the target's names directly instead.
    alias: "str | None" = None
    #: `import geo.vec` — the dotted package path, or None for a quoted
    #: path. A package import binds only what the target `export`s; a
    #: quoted path binds everything it declares. One rule per kind.
    package: "tuple[str, ...] | None" = None
    #: `export import "./x.om" as path` — M49. The alias becomes a
    #: member of *this* module, so a file importing this one reaches it
    #: as `thismodule.path.thing`.
    #:
    #: This is what makes a three-segment reference safe where a general
    #: namespace tree would not be. spec/14 ruled one out because
    #: `import a` making `a.b.c()` work would depend on whether
    #: something *else* had imported `a.b` — so the same source could
    #: compile or not for reasons nowhere in the file. An exported alias
    #: has no such dependence: `a.b` resolves because `a` itself says it
    #: does, always, and the importer's other imports cannot change it.
    exported: bool = False
    #: The last source line this statement occupies — `line` for the
    #: usual one-liner, more for a `from ... import a, b` broken across
    #: lines. Recorded so that removing an import means removing exactly
    #: the lines the parser consumed for it, rather than matching a
    #: pattern against the text. See `loader.source_without_imports`.
    end_line: int = 0


@dataclasses.dataclass(frozen=True)
class ParsedModule:
    """One file, parsed and not yet spliced into anything.

    This is the unit `loader` caches. The old parser re-read and
    re-tokenized a file once per import edge — and `from ... import`
    re-parsed a file it had already spliced, deliberately, to validate
    names against it. Harmless when an import was a textual include;
    not harmless once a module has an identity, because parsing it twice
    would give it two.
    """

    path: "Path | None"
    source: str
    statements: "tuple[Stmt, ...]"
    imports: "tuple[ImportRequest, ...]"
    positions: "dict[int, tuple[int, int]]"
    #: Where each `a.b` over a bare identifier starts — see
    #: `Parser.member_starts`. Defaulted so that constructing a
    #: `ParsedModule` by hand stays a four-field call.
    member_starts: "dict[int, tuple[int, int]]" = dataclasses.field(
        default_factory=dict
    )


class Parser:
    def __init__(
        self,
        tokens: list[Token],
        source: str = "",
        file_path: "Path | None" = None,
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
        #: id(Block) -> line of its closing '}', for `fmt.py`.
        self.block_ends: dict[int, int] = {}
        #: Source spellings the AST throws away, kept for `omni fmt`
        #: and read by nothing else. The parser is the only place that
        #: still knows them, and a formatter that cannot see them
        #: rewrites `0xFF` as `255` and deletes the parentheses an
        #: author put around `s ^ (s << 13)` -- both the same program,
        #: neither the same code.
        self.parenthesised: set[int] = set()
        self.raw_literals: dict[int, str] = {}
        self.trailing_commas: set[int] = set()
        #: `x += 1` desugars to `x = x + 1` in the AST, so the only
        #: record that the author wrote the short form is this one.
        self.compound_assigns: dict[int, str] = {}
        self.optional_sugar: set[int] = set()
        #: The human name of each `test "..." { }` block, keyed by the
        #: `FunctionDecl` it became. Read by `omni test` to report
        #: them and by `omni fmt` to print them back.
        self.test_names: dict[int, str] = {}
        #: Every node the tables above mention, kept alive on purpose.
        #:
        #: The tables are keyed by `id()`, and CPython reuses an `id()`
        #: once the object behind it is freed. That is safe only while
        #: every recorded node outlives the parse -- true today, since
        #: each one ends up in the tree, but an unstated invariant that
        #: a single speculative parse added later would break silently,
        #: handing the formatter another node's source spelling. Holding
        #: a reference makes it true by construction instead of by
        #: luck. `test_parser.py` asserts the tables stay reachable.
        self._pinned: list[object] = []
        # **Where a `a.b` chain starts in the source, for `MemberExpr`
        # nodes whose object is a bare identifier.** Those are the only
        # expressions that can turn out to be a module path
        # (`geo.area`): `resolve.py` collapses one into a single
        # `Identifier` and nothing downstream ever sees it, so by the
        # time anything could ask "which source text was that?" the node
        # is gone.
        #
        # `omni flatten` is what asks. It prints each module's source
        # with the imports removed, so a reference qualified by a module
        # name has to become the bare name — and deciding *which* `g.x`
        # is a module path and which is a field access on a local `g`
        # is the scope question `resolve.py` already answers. This table
        # is what lets that one answer be reused instead of reimplemented
        # against the token stream (see `cli.cmd_flatten`).
        #
        # Keyed by `id(node)` for the same reason `positions` is, and a
        # separate table rather than an entry in `positions` so that no
        # diagnostic's position can change: `positions` is
        # statement-level by design (spec/03) and adding expressions to
        # it would alter where errors are reported.
        self.member_starts: dict[int, tuple[int, int]] = {}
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
        # relative import path, and is the module's identity.
        self.file_path = file_path
        # **Imports as written, in source order, unresolved.** The parser
        # no longer follows an import; it records the request and lets
        # `loader` answer it. The dedup set and the in-progress set that
        # used to be threaded through every nested parser live there now,
        # as one cache and one recursion stack — which is also what lets
        # the cycle error name the whole cycle instead of two endpoints.
        self.import_requests: list[ImportRequest] = []
        # **This file's own statements, resolved** — written back by the
        # loader, like `imports` and `positions`. Whatever walks the
        # program needs the whole splice; whatever is about *this file*
        # needs only this. `omni lint` and `omni analyze` are about this
        # file: linting the spliced program reported a warning from an
        # imported module at the open file's name and line number, which
        # an editor draws as a squiggle on a line that may not exist.
        self.own_statements: "tuple[Stmt, ...]" = ()
        # Which file each top-level statement came from, written back by
        # the loader. What lets a type error inside a dependency be
        # reported against the dependency.
        self.statement_files: "dict[int, Path]" = {}
        # Every module in the program, dependencies first. Written back
        # by the loader; what `omni flatten` concatenates.
        self.modules: list = []
        # Each module's `ModuleId`, by path. Written back by the loader
        # beside `modules`, which carries paths and no identity; a
        # separately-compiled module needs both (ADR #84).
        self.module_ids: dict = {}
        # Every `alias.name` resolution decided was a module path, with
        # the file and span it was written at. Written back by the
        # loader; what `omni flatten` rewrites to the bare name. Empty
        # for a program that aliases nothing.
        self.module_paths: list = []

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
        """This file, with every import resolved and spliced into it.

        Unchanged for every caller: the result is still one flat
        `Program` with no import node anywhere in it, and `self.imports`
        and `self.positions` are still the side tables the linter and the
        type checker read. What changed is who does the walking — see
        `parse_module` and `loader.splice`.
        """
        from .loader import splice

        try:
            module = self.parse_module()
            return splice(self, module)
        except RecursionError:
            # Recursive-descent parsing recurses once per nesting level
            # (nested parens/brackets/if-blocks/unary operators/...), so
            # pathologically deep input can exceed Python's own recursion
            # limit. That must surface as a normal, typed ParseError —
            # not a raw traceback — same standard as every other parse
            # failure. Found via fuzzing (interpreter/tests/test_fuzz.py).
            # An import graph deep enough to do the same is caught here
            # too, which is why the loader call is inside the guard.
            raise self._error("input is nested too deeply to parse") from None

    def parse_module(self) -> ParsedModule:
        """**One file, and only this file.**

        Imports are recorded, not followed, so this never touches the
        filesystem and never recurses into another module. Everything
        that needs the whole program — resolution, dedup, cycles, splice
        order — is `loader`'s, which is the only place that can see the
        whole program.
        """
        statements: list[Stmt] = []
        while not self._check(TokenType.EOF):
            if self._check(TokenType.IMPORT):
                self._record_import(len(statements))
            elif self._check(TokenType.FROM):
                self._record_from_import(len(statements))
            elif self._check(TokenType.EXPORT) and self._peek_after().type is TokenType.IMPORT:
                # `export import "./x.om" as path` — an import, not a
                # declaration, so it is recorded rather than appended.
                self._advance()  # 'export'
                self._record_import(len(statements), exported=True)
            elif self._check(TokenType.EXPORT):
                statements.append(self._export_decl())
            else:
                statements.append(self._declaration())
        return ParsedModule(
            path=self.file_path,
            source="\n".join(self.source_lines),
            statements=tuple(statements),
            imports=tuple(self.import_requests),
            positions=self.positions,
            member_starts=self.member_starts,
        )

    def _export_decl(self) -> Stmt:
        """`export def/class/trait/enum/let/var ...` at top level — marks
        the declaration as eligible to be named in another file's
        `from "..." import name` (see loader.splice). Purely a
        parse-time/validation-time concept: the type checker and
        interpreter never consult `exported` — every declaration a file
        pulls in (via plain `import` *or* `from...import`) is spliced and
        visible exactly the same way either way; `export` doesn't hide
        anything by itself. Real per-symbol visibility enforcement needs a
        real module system — tracked, not yet built (decisions.md ADR
        #12). M14."""
        tok = self._peek()
        self._advance()  # 'export'
        if self._peek().type not in _EXPORTABLE_STARTS and not self._at_ref_class():
            raise self._error(
                "'export' must be followed by a top-level let/var/def/class/trait/enum declaration"
            )
        stmt = self._declaration_body()
        exported = _mark_exported(stmt)
        # `_mark_exported` returns a *new* node, so everything recorded
        # against the one just parsed -- where its body ends, above all
        # -- would otherwise be stranded on an object nothing points at
        # any more. `omni fmt` then cannot tell that `export enum Tag {
        # A, B }` was written on one line, and the stranded row is free
        # to be matched by a later node that reuses the freed `id()`.
        self._inherit(stmt, exported)
        self.positions[self._key(exported)] = (tok.line, tok.column)
        return exported

    def _consume_import_path(self, keyword: str) -> "tuple[Token, tuple[str, ...] | None]":
        """A quoted path, or a bare dotted package path.

        `import geo` / `import geo.vec` used to be a deliberate parse
        error holding the syntax open for a package manager. The syntax
        is now real; whether a given package *exists* is a question for
        the resolver, which is the only thing that knows where packages
        live.
        """
        if self._check(TokenType.IDENT):
            tok = self._peek()
            segments = [self._advance().lexeme]
            while self._match(TokenType.DOT):
                segments.append(
                    self._consume(TokenType.IDENT, "expected a module name after '.'").lexeme
                )
            return tok, tuple(segments)
        return (
            self._consume(TokenType.STRING, f"expected a string literal path after '{keyword}'"),
            None,
        )

    def _require_file_path(self, path_tok: Token, keyword: str) -> None:
        """An import needs to know which file is doing the importing.

        Raised here rather than in the loader so that parsing a string
        with no path behind it fails at exactly the point it always has,
        with the same message.
        """
        if self.file_path is None:
            raise ParseError(
                f"'{keyword}' can only be used when parsing from a real file (no file path was given)",
                path_tok.line,
                path_tok.column,
                self.source_lines[path_tok.line - 1] if path_tok.line - 1 < len(self.source_lines) else "",
            )

    def _match_alias(self) -> "str | None":
        """`as geo` after an import path, if it is there.

        **`as` is a contextual keyword, not a reserved word.** It occurs
        in exactly one grammar position — immediately after an import
        path — so adding it to the keyword table would break any program
        that uses `as` as a variable name, for no gain whatsoever.
        """
        if self._check(TokenType.IDENT) and self._peek().lexeme == "as":
            self._advance()
            return self._consume(TokenType.IDENT, "expected a name after 'as'").lexeme
        return None

    def _at_class_modifier(self, word: str) -> bool:
        """Is the parser looking at `<word> class`?

        **`ref` is a contextual keyword, not a reserved word**, for the
        same reason `as` is (`_match_alias` above): it occurs in exactly
        one grammar position, and reserving it would break every program
        that uses `ref` as a name — a short, obvious name for a
        reference. `class` cannot follow an identifier in any other
        construct, so two tokens of lookahead settle it with no
        ambiguity to resolve.

        Rust reserved `ref` and had to add raw identifiers (`r#ref`) to
        give it back. See docs/value-types.md.

        Still parameterised by `word` although only `ref` uses it now:
        the temporary `value class` spelling was the second caller, and
        the generalisation is what made deleting it a two-line change.
        """
        return (
            self._check(TokenType.IDENT)
            and self._peek().lexeme == word
            and self._peek_after().type is TokenType.CLASS
        )

    def _at_ref_class(self) -> bool:
        return self._at_class_modifier("ref")

    def _match_mutating(self) -> bool:
        """`mutating` before a method's `def`/`compute`/`async`, if it is
        there.

        **Contextual, like `ref` and `as`** (see `_at_ref_class`). Inside
        a class body a field is `IDENT ":" type` and a method is
        `[private] [mutating] def ...`, so two tokens settle it: a
        `mutating` followed by `:` is a field with an unfortunate name
        and keeps working.

        `private` is a reserved word and this is not, which is an
        inconsistency worth naming: `private` predates the rule written
        down in spec/01, and un-reserving it is a separate change with
        its own compatibility question.
        """
        if not (self._check(TokenType.IDENT) and self._peek().lexeme == "mutating"):
            return False
        following = self._peek_after().type
        if following in (TokenType.DEF, TokenType.COMPUTE, TokenType.ASYNC):
            self._advance()
            return True
        if following is TokenType.COLON:
            # `mutating: Int` — a field that happens to be called
            # `mutating`, which is the whole point of the keyword being
            # contextual. Not consumed.
            return False
        # Anything else is a misplaced modifier, and saying so beats the
        # error the field branch would otherwise produce ("expected ':'
        # after field name 'mutating'"), which points at the right line
        # and describes the wrong problem.
        raise self._error(
            "'mutating' goes immediately before 'def' — write "
            "'private mutating def ...' when both apply"
        )

    def _record_import(self, index: int, *, exported: bool = False) -> None:
        """`import "./other.om"` — recorded, not followed.

        The import statement still never becomes an AST node: it is a
        textual include (ADR #12), and by the time anything downstream
        sees the program the target's declarations are simply in it. What
        is new is that *this* method no longer reads the file. Resolving
        a path, deduping a diamond and catching a cycle are all questions
        about the whole program, and `loader` is the only thing that can
        see the whole program.
        """
        self._advance()  # 'import'
        path_tok, package = self._consume_import_path("import")
        alias = self._match_alias()
        if package is not None and alias is None:
            # **Every import binds exactly one name.** `import geo`
            # binds `geo`; `import geo.vec` binds `vec`. Go's rule, and
            # the largest simplification available here: a qualified
            # reference is two segments, so there is no namespace tree
            # to walk and no "partially imported package" state — the
            # single most confusing corner of Python's import system —
            # to reason about.
            #
            # M49 adds a third segment in exactly one case: a module the
            # target itself re-exported with `export import`. That has
            # no partial-import state either, because the middle name
            # belongs to the module being imported rather than to
            # whatever the importing file happened to import.
            alias = package[-1]
        if exported and alias is None:
            # **An exported import must name what it exports.** Without
            # an alias the target's declarations are spliced in
            # unqualified, and there is no single name to make a member
            # of this module — so `export` would have nothing to mean.
            raise self._error(
                "'export import' needs a name to export it under — write "
                "'export import \"./x.om\" as name'"
            )
        self._skip_optional_semicolon()
        self._require_file_path(path_tok, "import")
        self.import_requests.append(
            ImportRequest(
                path=".".join(package) if package else str(path_tok.literal),
                names=None,
                line=path_tok.line,
                column=path_tok.column,
                index=index,
                alias=alias,
                package=package,
                exported=exported,
                end_line=self._previous().line,
            )
        )

    def _record_from_import(self, index: int) -> None:
        """`from "./math.om" import add, subtract` — recorded, not followed.

        The names are parsed here and *checked* in the loader, which is
        where the target's own declarations are known. What
        `from...import` adds over a plain import is that only `export`ed
        names may be listed, so the line is a self-documenting, checked
        declaration of "this is the public surface I depend on" — even
        though the target's private declarations still end up in scope
        too, exactly as with a plain import. M14.
        """
        self._advance()  # 'from'
        path_tok, package = self._consume_import_path("from")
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
        self._require_file_path(path_tok, "from")
        self.import_requests.append(
            ImportRequest(
                path=".".join(package) if package else str(path_tok.literal),
                names=tuple(names),
                line=path_tok.line,
                column=path_tok.column,
                index=index,
                package=package,
                end_line=self._previous().line,
            )
        )

    # -- token helpers ----------------------------------------------------

    def _peek(self) -> Token:
        return self.tokens[self.pos]

    def _peek_after(self) -> Token:
        """The token after the current one, for the grammar's only
        two-token decision: `ref class` versus `ref` used as a name
        (`_at_ref_class`). Clamped to the last token, which is EOF, so a
        file ending mid-declaration asks about EOF rather than raising
        IndexError from inside a lookahead."""
        return self.tokens[min(self.pos + 1, len(self.tokens) - 1)]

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
        self.positions[self._key(stmt)] = (tok.line, tok.column)
        return stmt

    def _declaration_body(self) -> Stmt:
        if self._check(TokenType.LET):
            return self._let_statement()
        if self._check(TokenType.VAR):
            return self._var_statement()
        if self._check(TokenType.DEF) or self._check(TokenType.COMPUTE) or self._check(TokenType.ASYNC):
            return self._function_decl()
        if self._at_ref_class():
            self._advance()  # the contextual 'ref'
            return self._class_decl(is_ref=True)
        if self._at_class_modifier("value"):
            # **`value class` was the temporary migration spelling** and
            # is gone, because `class` now means it. Without this the
            # program still parses -- `value` is an ordinary identifier
            # again, so it becomes an expression statement followed by a
            # declaration -- and fails later with "undefined variable
            # 'value'", which points at the right line and names the
            # wrong problem. Anyone who wrote the temporary keyword
            # deserves the sentence that tells them to delete it.
            raise self._error(
                "the 'value class' keyword has been removed — 'class' is now a "
                "value type, so write 'class' (or 'ref class' if instances are "
                "meant to be shared)"
            )
        if self._check(TokenType.CLASS):
            return self._class_decl()
        if self._check(TokenType.TRAIT):
            return self._trait_decl()
        if self._check(TokenType.ENUM):
            return self._enum_decl()
        if self._check(TokenType.EXTERN):
            return self._extern_decl()
        if self._check(TokenType.TEST):
            return self._test_decl()
        return self._statement()

    def _test_decl(self) -> FunctionDecl:
        """`test "name" { ... }` — a named check, at top level only.

        Produces an ordinary zero-argument `FunctionDecl` under an
        unspellable name, with the name a person reads kept beside it
        in `test_names`. That is the whole implementation in both
        runtimes: the type checker, the interpreter, the IR and the
        LLVM backend each see a function, check it and compile it like
        any other, and the differential oracle covers test bodies for
        free. Nothing generates a call to it, so under `omni run` a
        test block is dead code rather than something to suppress.

        A dedicated AST node would have meant teaching four backends
        about a construct that behaves exactly like one they already
        have, and four chances to get it subtly different.

        Top level only: a test nested in a function would exist only
        while that function ran, which is not something `omni test`
        could discover or report. The name is a string rather than an
        identifier because it is read in a report -- "parses an empty
        object" beats `parses_an_empty_object`, and there is no reason
        to make it the second.
        """
        self._advance()  # 'test'
        if not self._check(TokenType.STRING):
            raise self._error(
                "expected a quoted name after 'test' — "
                'write `test "what this checks" { ... }`'
            )
        name_token = self._advance()
        if not self._check(TokenType.LBRACE):
            raise self._error(
                f"expected '{{' to start the body of test {name_token.literal!r}"
            )
        body = self._block()
        # Angle brackets, as `<closure>` already does here: no Omni
        # identifier can contain them, so a synthesized name can never
        # collide with one a person wrote.
        decl = FunctionDecl(f"<test {len(self.test_names)}>", (), None, body)
        self.test_names[self._key(decl)] = name_token.literal
        return decl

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
        closing = self._peek()
        self._consume(TokenType.RBRACE, "expected '}' to close a block")
        block = Block(tuple(statements))
        # Where the `}` is, for `omni fmt`: a comment on the last line
        # of a block has no following statement to be attached above,
        # so without this it drifts out past the brace and lands in
        # whatever comes next. Keyed by id() for the same reason
        # `positions` is -- equal dataclasses collide as dict keys.
        self.block_ends[self._key(block)] = closing.line
        return block

    def _expr_statement(self) -> ExprStmt:
        expr = self._expression()
        self._skip_optional_semicolon()
        return ExprStmt(expr)

    def _function_decl(self, private: bool = False, mutating: bool = False) -> FunctionDecl:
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
            name,
            tuple(params),
            return_type,
            body,
            compute_modifier,
            is_async,
            type_params,
            private=private,
            mutating=mutating,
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
            self.positions[self._key(param)] = (name_tok.line, name_tok.column)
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
            # `omni fmt` does have to know: printing the desugaring back
            # rewrites every `Target?` in the tree as `Option<Target>`.
            self.optional_sugar.add(self._key(result))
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

    def _class_decl(self, *, is_ref: bool = False) -> ClassDecl:
        """`class X { }`, or `ref class X { }`.

        `is_ref` defaults False because `class` is a **value type**:
        assigning one copies it. Only the `ref` keyword sets it. See
        docs/value-types.md and ADR #66.
        """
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
            # Where this member starts, modifiers included. Only `omni
            # fmt` reads it, and only to know which comments sit above
            # which member: without it every doc comment in a class
            # body stays pending until the first *statement* with a
            # position, which is inside the first method's body, and
            # the whole class's commentary ends up there.
            member_tok = self._peek()
            # M22 — `private` prefixes either a field or a method; which
            # one is decided by what follows it, same as `weak`/`unowned`
            # already only make sense on fields.
            is_private = bool(self._match(TokenType.PRIVATE))
            is_mutating = self._match_mutating()
            if self._check(TokenType.DEF) or self._check(TokenType.COMPUTE) or self._check(TokenType.ASYNC):
                method = self._function_decl(private=is_private, mutating=is_mutating)
                if is_mutating and method.name == "__init__":
                    raise self._error(
                        "'__init__' is already mutating — remove the keyword"
                    )
                self.positions[self._key(method)] = (member_tok.line, member_tok.column)
                methods.append(method)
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
                field = ClassField(fname, ftype, weak=is_weak, unowned=is_unowned, private=is_private)
                self.positions[self._key(field)] = (member_tok.line, member_tok.column)
                fields.append(field)
                if self._match(TokenType.COMMA):
                    self.trailing_commas.add(self._key(field))
        closing = self._peek()
        self._consume(TokenType.RBRACE, f"expected '}}' to close class '{name}'")
        decl = ClassDecl(
            name, trait_name, tuple(fields), tuple(methods), type_params, is_ref=is_ref
        )
        self.block_ends[self._key(decl)] = closing.line
        return decl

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
            member_tok = self._peek()  # see `_class_decl` -- for `omni fmt`
            is_private = bool(self._match(TokenType.PRIVATE))
            # M1 — `mutating` is part of a trait method's *signature*, so
            # a conforming class's override has to agree about it. The
            # trait's own default body is checked against it too, since
            # those bodies get monomorphized into each conforming class.
            is_mutating = self._match_mutating()
            method = self._function_decl(private=is_private, mutating=is_mutating)
            self.positions[self._key(method)] = (member_tok.line, member_tok.column)
            methods.append(method)
        closing = self._peek()
        self._consume(TokenType.RBRACE, f"expected '}}' to close trait '{name}'")
        decl = TraitDecl(name, tuple(methods))
        self.block_ends[self._key(decl)] = closing.line
        return decl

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
                variant = EnumVariant(vname, tuple(fields))
                variants.append(variant)
                if not self._match(TokenType.COMMA):
                    break
                self.trailing_commas.add(self._key(variant))
                if self._check(TokenType.RBRACE):  # trailing comma
                    break
        closing = self._peek()
        self._consume(TokenType.RBRACE, f"expected '}}' to close enum '{name}'")
        decl = EnumDecl(name, tuple(variants))
        self.block_ends[self._key(decl)] = closing.line
        return decl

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
            assignment = AssignExpr(expr, BinaryExpr(op, expr, value))
            self.compound_assigns[self._key(assignment)] = op + "="
            return assignment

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
        start = self._peek()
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
                base_is_identifier = isinstance(expr, Identifier)
                # M49 — and the *second* `.`, when the first was over a
                # bare identifier. `os.path.join` is a module path when
                # `path` is a module `os` re-exported with
                # `export import`, so `flatten` needs a span for it too.
                #
                # Capped at three segments by requiring the base to be
                # `Identifier.name`: `a.b.c.d` records `a.b` and `a.b.c`
                # and stops, because `export import` is one level deep
                # and a fourth segment has no meaning to record.
                #
                # `start` is the first token of the whole postfix chain,
                # so it is already the right position for either width.
                base_is_module_pair = (
                    isinstance(expr, MemberExpr)
                    and isinstance(expr.object, Identifier)
                    and id(expr) in self.member_starts
                )
                expr = MemberExpr(expr, name)
                if base_is_identifier or base_is_module_pair:
                    self.member_starts[id(expr)] = (start.line, start.column)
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
            arg_tok = self._peek()
            arg = self._expression()
            args.append(arg)
            self.positions[self._key(arg)] = (arg_tok.line, arg_tok.column)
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
            literal = IntLiteral(tok.literal)
            self.raw_literals[self._key(literal)] = tok.lexeme
            return literal
        if self._match(TokenType.FLOAT):
            literal = FloatLiteral(tok.literal)
            self.raw_literals[self._key(literal)] = tok.lexeme
            return literal
        if self._match(TokenType.STRING):
            literal = StringLiteral(tok.literal)
            # The lexeme is the raw slice between the quotes, so this
            # keeps a multi-line string multi-line and `\t` spelled
            # `\t` instead of re-escaped from the decoded value.
            self.raw_literals[self._key(literal)] = tok.lexeme
            return literal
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
            self.parenthesised.add(self._key(expr))
            return expr
        if self._match(TokenType.LBRACKET):
            return self._array_literal()
        if self._match(TokenType.LBRACE):
            return self._map_literal()
        raise self._error(f"unexpected token '{tok.lexeme or tok.type.name}'")

    def _interpolated_string(self) -> InterpolatedStringExpr:
        parts: list[Expr] = []

        def piece(token) -> StringLiteral:
            literal = StringLiteral(token.literal)
            self.raw_literals[self._key(literal)] = token.lexeme
            return literal

        part_tok = self._consume(TokenType.ISTRING_PART, "expected string content")
        parts.append(piece(part_tok))
        while self._match(TokenType.INTERP_START):
            with self._class_literal_allowed():
                parts.append(self._expression())
            self._consume(TokenType.INTERP_END, "expected '}' to close string interpolation")
            part_tok = self._consume(TokenType.ISTRING_PART, "expected string content after interpolation")
            parts.append(piece(part_tok))
        return InterpolatedStringExpr(tuple(parts))

    def _class_literal(self, class_name: str) -> ClassLiteral:
        self._consume(TokenType.LBRACE, f"expected '{{' to start a '{class_name}' class literal")
        fields: list[tuple[str, Expr]] = []
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACE):
                while True:
                    field_tok = self._peek()
                    fname = self._consume(TokenType.IDENT, "expected a field name in class literal").lexeme
                    self._consume(TokenType.COLON, f"expected ':' after field name '{fname}'")
                    value = self._expression()
                    fields.append((fname, value))
                    self.positions[self._key(value)] = (field_tok.line, field_tok.column)
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACE):  # trailing comma
                        break
        self._consume(TokenType.RBRACE, f"expected '}}' to close '{class_name}' class literal")
        return ClassLiteral(class_name, tuple(fields))

    def _key(self, node: object) -> int:
        """This node's table key, with the node pinned for the parse."""
        self._pinned.append(node)
        return id(node)

    def _inherit(self, old: object, new: object) -> None:
        """Move `old`'s source-spelling rows onto the node replacing it.

        Anywhere the parser rebuilds a node rather than mutating it,
        every table keyed on the original stops describing anything.
        """
        if old is new:
            return
        source, target = id(old), self._key(new)
        for table in (
            self.positions,
            self.block_ends,
            self.raw_literals,
            self.compound_assigns,
            self.test_names,
        ):
            if source in table:
                # Moved, not copied: a row left behind describes a node
                # nothing references, which is the dead row this whole
                # mechanism exists to prevent.
                table[target] = table.pop(source)
        for members in (self.parenthesised, self.trailing_commas, self.optional_sugar):
            if source in members:
                members.discard(source)
                members.add(target)

    def _previous_consumed_line(self) -> int:
        """The line of the token about to be consumed -- a closer."""
        return self._peek().line

    def _array_literal(self) -> ArrayLiteral:
        elements: list[Expr] = []
        had_trailing_comma = False
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACKET):
                while True:
                    element_tok = self._peek()
                    element = self._expression()
                    elements.append(element)
                    self.positions[self._key(element)] = (element_tok.line, element_tok.column)
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACKET):  # trailing comma
                        had_trailing_comma = True
                        break
        closing = self._previous_consumed_line()
        self._consume(TokenType.RBRACKET, "expected ']' after array elements")
        literal = ArrayLiteral(tuple(elements))
        self.block_ends[self._key(literal)] = closing
        if had_trailing_comma:
            self.trailing_commas.add(self._key(literal))
        return literal

    def _map_literal(self) -> MapLiteral:
        pairs: list[tuple[Expr, Expr]] = []
        had_trailing_comma = False
        with self._class_literal_allowed():
            if not self._check(TokenType.RBRACE):
                while True:
                    entry_tok = self._peek()
                    key = self._expression()
                    self.positions[self._key(key)] = (entry_tok.line, entry_tok.column)
                    self._consume(TokenType.COLON, "expected ':' between map key and value")
                    value = self._expression()
                    pairs.append((key, value))
                    if not self._match(TokenType.COMMA):
                        break
                    if self._check(TokenType.RBRACE):  # trailing comma
                        had_trailing_comma = True
                        break
        closing = self._previous_consumed_line()
        self._consume(TokenType.RBRACE, "expected '}' after map entries")
        literal = MapLiteral(tuple(pairs))
        self.block_ends[self._key(literal)] = closing
        if had_trailing_comma:
            self.trailing_commas.add(self._key(literal))
        return literal


def parse(source: str) -> Program:
    from .lexer import tokenize

    tokens = tokenize(source)
    return Parser(tokens, source).parse_program()
