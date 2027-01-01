"""`omni fmt` — one way to write an Omni program.

A pretty-printer over the AST `parser.py` produces, plus the comments
`lexer.py` records alongside it. Both halves are needed: the AST alone
cannot reproduce a file, because the lexer throws comments away before
the parser ever sees them, and `std/json.om` opens with twenty-four
lines of design prose. A formatter that silently deleted that would be
worse than no formatter at all, so `tokenize_with_comments` exists and
this module puts the comments back.

**Correctness is a property, not a promise**, and there are three of
them, checked in `tests/test_fmt.py` over every `.om` file in the
repository:

1. *Meaning is preserved* — re-parsing the output yields an AST equal
   to the input's. This is the one that matters: a formatter that
   changes what a program does is a miscompiler with a friendly name.
2. *It is a fixed point* — formatting twice changes nothing the second
   time, so `omni fmt --check` cannot oscillate in CI.
3. *Nothing is lost* — every comment in the input appears in the
   output.

Property 1 is why expression printing is precedence-driven rather than
fully parenthesised: the parens have to come back in exactly the places
that change the parse, and nowhere else, which is checkable rather than
arguable.

**What this does not do.** It does not reflow comment text, preserve
blank lines inside expressions, or keep a hand-aligned table aligned.
It normalises indentation to four spaces, one statement per line.
"""

from __future__ import annotations

from pathlib import Path

from . import ast_nodes as ast
from .lexer import Comment, tokenize_with_comments
from .parser import Parser

INDENT = "    "

#: Marks a line break the *formatter* introduced, as opposed to one
#: that is part of a string literal's own text. Only the first kind
#: may be indented: indenting the second rewrites the string.
BREAK = "\x00"

#: Wraps the column a trailing comment was written at, so `_write` can
#: put it back there once it knows the statement's indentation.
ALIGN = "\x01"

#: Where a long operator chain gets broken. Not a hard limit -- a
#: single long call or string has nowhere to break and is left alone.
#: It exists because joining an expression the author had hand-wrapped
#: into one 150-column line is a worse file than the one we were given,
#: and a formatter that makes files worse does not get run twice.
WIDTH = 88

#: Binding power per binary operator, loosest first. This mirrors the
#: precedence-climbing chain in `parser.py` (`_nil_coalesce` down to
#: `_factor`) and has to keep mirroring it: the numbers here decide
#: where parentheses are *not* printed, so a tier that disagrees with
#: the parser silently changes what a formatted program means. M41's
#: ordering is the deliberate part — `&`/`^`/`|` bind tighter than a
#: comparison, unlike C. See ADR #54.
_BINARY_PRECEDENCE = {
    "??": 1,
    "||": 2,
    "&&": 3,
    "==": 4,
    "!=": 4,
    "<": 5,
    ">": 5,
    "<=": 5,
    ">=": 5,
    "in": 5,
    "|": 6,
    "^": 7,
    "&": 8,
    "<<": 9,
    ">>": 9,
    "+": 10,
    "-": 10,
    "*": 11,
    "/": 11,
    "%": 11,
}
_ASSIGN = 0
_RANGE = 1
_UNARY = 12
_POSTFIX = 13
_ATOM = 14

_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r"}


def _quote(value: str) -> str:
    """A string literal that lexes back to exactly `value`.

    Interpolation starts at `${`, not at a bare `$`, so only a `$`
    with a `{` after it has to be escaped -- escaping every one turns
    a regex anchor like `"...*$"` into `"...*\\$"`, which is the same
    string but not the same source, and the formatter would rewrite
    every such literal in the tree for nothing.
    """
    out = ["\""]
    for index, ch in enumerate(value):
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch == "$" and value[index + 1 : index + 2] == "{":
            out.append("\\$")
        else:
            out.append(ch)
    out.append("\"")
    return "".join(out)


def _precedence(node: ast.Expr) -> int:
    if isinstance(node, ast.AssignExpr):
        return _ASSIGN
    if isinstance(node, ast.NilCoalesceExpr):
        return 1
    if isinstance(node, ast.RangeExpr):
        return _RANGE
    if isinstance(node, ast.BinaryExpr):
        return _BINARY_PRECEDENCE.get(node.op, 1)
    if isinstance(node, (ast.UnaryExpr, ast.AwaitExpr, ast.SpawnExpr)):
        return _UNARY
    if isinstance(
        node,
        (ast.CallExpr, ast.IndexExpr, ast.MemberExpr, ast.OptionalChainExpr, ast.TryExpr),
    ):
        return _POSTFIX
    return _ATOM


def _type(
    node: ast.TypeExpr | ast.FunctionTypeExpr | None,
    sugar: "set[int] | None" = None,
) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.FunctionTypeExpr):
        params = ", ".join(_type(p, sugar) for p in node.params)
        return f"({params}) -> {_type(node.ret, sugar)}"
    if sugar and id(node) in sugar:
        # `T?`, as written. The parser desugars it to `Option<T>` on the
        # spot, so this is the only place the shorthand still exists.
        return _type(node.args[0], sugar) + "?"
    if node.args:
        return f"{node.name}<{', '.join(_type(a, sugar) for a in node.args)}>"
    return node.name


class Formatter:
    def __init__(
        self,
        comments: list[Comment],
        positions: dict[int, tuple[int, int]],
        source: str = "",
        block_ends: "dict[int, int] | None" = None,
        parenthesised: "set[int] | None" = None,
        raw_literals: "dict[int, str] | None" = None,
        trailing_commas: "set[int] | None" = None,
        compound_assigns: "dict[int, str] | None" = None,
        optional_sugar: "set[int] | None" = None,
        test_names: "dict[int, str] | None" = None,
    ):
        self._comments = sorted(comments, key=lambda c: (c.line, c.column))
        self._positions = positions
        self._source_lines = source.splitlines()
        self._block_ends = block_ends or {}
        self._parenthesised = parenthesised or set()
        self._raw = raw_literals or {}
        self._commas = trailing_commas or set()
        self._compound = compound_assigns or {}
        self._sugar = optional_sugar or set()
        self._tests = test_names or {}
        self._next = 0
        self.lines: list[str] = []

    # -- comments ------------------------------------------------------

    def _line_of(self, node: object) -> int | None:
        found = self._positions.get(id(node))
        return found[0] if found else None

    def _flush_before(self, line: int | None, depth: int) -> None:
        """Emit every recorded comment that started above `line`.

        A statement without a recorded position emits nothing here, and
        its comments are picked up by the next statement that does have
        one, or by `_flush_rest` at the end. That keeps a comment in the
        file even when it cannot be placed precisely.
        """
        if line is None:
            return
        previous_end: int | None = None
        while self._next < len(self._comments) and self._comments[self._next].line < line:
            comment = self._comments[self._next]
            # A blank line *between* two comment blocks is the author
            # separating a file header from the doc comment on the next
            # declaration. Both attach above the same statement, so
            # without this they are run together into one paragraph.
            if (
                previous_end is not None
                and comment.line > previous_end + 1
                and self.lines
                and self.lines[-1] != ""
            ):
                self.lines.append("")
            self._emit_comment(comment, depth)
            previous_end = comment.end_line
            self._next += 1

    def _take_trailing(self, node: object) -> "Comment | None":
        """The `// why` sitting after a statement on its own line."""
        line = self._line_of(node)
        if line is None:
            return None
        while self._next < len(self._comments):
            candidate = self._comments[self._next]
            if candidate.line != line or candidate.own_line:
                return None
            self._next += 1
            return candidate
        return None

    def _trailing(self, node: object) -> str:
        """The trailing comment, re-attached at the column it was at.

        A column the author chose is usually a column they lined up
        with the comments above and below it. Re-attaching at a fixed
        two spaces reflows whole blocks of annotated code, which is
        the largest diff `omni fmt` produced on `examples/` and all of
        it pure churn. The column is a *floor*: if the statement got
        longer, the comment moves right rather than being cut into it.
        """
        comment = self._take_trailing(node)
        if comment is None:
            return ""
        return f"{ALIGN}{comment.column}{ALIGN}{comment.text}"

    def _emit_comment(self, comment: Comment, depth: int) -> None:
        pad = INDENT * depth
        for piece in comment.text.split("\n"):
            self.lines.append(pad + piece.strip() if piece.strip() else "")

    def _flush_rest(self, depth: int = 0) -> None:
        while self._next < len(self._comments):
            self._emit_comment(self._comments[self._next], depth)
            self._next += 1

    # -- emitting ------------------------------------------------------

    def _blank_line_before(self, node: object) -> bool:
        """Did the author leave a blank line above this statement?

        Preserved rather than imposed. A rule like "a blank line before
        every declaration" moves the author's paragraph breaks around
        and makes the formatter's first run a large, noisy diff over a
        codebase that was already grouped deliberately. gofmt keeps the
        author's single blank lines for the same reason.

        The group starts at the first comment attached above the
        statement, if there is one, so the blank goes above the comment
        rather than between the comment and what it describes.
        """
        line = self._line_of(node)
        if line is None:
            return False
        return self._blank_line_at(line)

    def _blank_line_at(self, line: int) -> bool:
        first = line
        # Walk the comment block upwards, but only through comments
        # that *touch* what is below them. A comment the author put a
        # blank line under is a file header or a section marker, not a
        # doc comment, so the group does not start there and the blank
        # stays where it was written -- between the header and the
        # code. Absorbing it unconditionally deleted that blank.
        above = [c for c in self._comments[self._next :] if c.line < line and c.own_line]
        for comment in reversed(above):
            if comment.end_line == first - 1:
                first = comment.line
            else:
                break
        if first <= 1 or first - 2 >= len(self._source_lines):
            return False
        return self._source_lines[first - 2].strip() == ""

    def _separate_after_comments(self, line: int | None) -> None:
        """The blank between a detached comment block and the code.

        `_separate*` runs before the comments are flushed, so it can
        only put a blank *above* them. This is the other side: once a
        header has been emitted, a blank line directly above the
        statement in the source has to be put back under it.
        """
        if line is None or line < 2 or line - 2 >= len(self._source_lines):
            return
        if self.lines and self.lines[-1] != "" and self._source_lines[line - 2].strip() == "":
            self.lines.append("")

    def _lead(self, node: object, depth: int) -> None:
        """Everything that belongs above a node: blank, comments, blank."""
        self._separate(node)
        line = self._line_of(node)
        before = len(self.lines)
        self._flush_before(line, depth)
        if len(self.lines) > before:
            # Only when a comment block was actually emitted. Otherwise
            # this reads the blank line above a one-line `def f() { x }`
            # and puts it *inside* the braces, where the author's blank
            # above the declaration never was.
            self._separate_after_comments(line)

    def _separate(self, node: object) -> None:
        if self.lines and self.lines[-1] != "" and self._blank_line_before(node):
            self.lines.append("")

    def _separate_at(self, line: int) -> None:
        if self.lines and self.lines[-1] != "" and self._blank_line_at(line):
            self.lines.append("")

    def _write(self, depth: int, text: str) -> None:
        if ALIGN in text:
            head, column, comment = text.split(ALIGN, 2)
            line = INDENT * depth + head
            self.lines.append(line.ljust(max(int(column) - 1, len(line) + 2)) + comment)
            return
        if BREAK in text:
            # A collection literal laid out over several lines arrives
            # as one string with its own relative indentation; the
            # statement's indentation is added to every line of it.
            pad = INDENT * depth
            for piece in text.split(BREAK):
                self.lines.append(pad + piece if piece else "")
            return
        self.lines.append(INDENT * depth + text if text else "")

    def module(self, statements, imports) -> str:
        """One file: its own statements, with its imports put back.

        `parse_module` records imports in a side table instead of
        leaving a node in the tree, so a formatter that printed only
        the statements would delete every `import` line in the file.
        `index` says how many of this file's statements precede each
        one, which is enough to put them back exactly where they were.
        """
        pending: dict[int, list] = {}
        for request in imports:
            pending.setdefault(request.index, []).append(request)

        def flush_imports(slot: int) -> None:
            for request in sorted(pending.get(slot, []), key=lambda r: r.line):
                self._separate_at(request.line)
                self._flush_before(request.line, 0)
                self._separate_after_comments(request.line)
                self._write(0, _import_line(request))

        for index, stmt in enumerate(statements):
            flush_imports(index)
            self._lead(stmt, 0)
            self.statement(stmt, 0)
        flush_imports(len(statements))
        self._flush_rest(0)
        text = "\n".join(self.lines).rstrip("\n")
        return text + "\n" if text else ""

    def program(self, node: ast.Program) -> str:
        return self.module(node.statements, ())

    def block(self, node: ast.Block, depth: int) -> None:
        for stmt in node.statements:
            self._lead(stmt, depth)
            self.statement(stmt, depth)
        # A comment on the block's last line belongs *inside* it. With
        # no statement after it to be flushed above, it would otherwise
        # escape the closing brace and reappear indented into whatever
        # follows.
        self._flush_before(self._block_ends.get(id(node)), depth)

    # -- statements ----------------------------------------------------

    def statement(self, node: ast.Stmt, depth: int) -> None:
        method = getattr(self, "_stmt_" + type(node).__name__, None)
        if method is None:
            raise NotImplementedError(f"omni fmt cannot print {type(node).__name__}")
        method(node, depth)

    def _chain_pieces(self, node: ast.Expr) -> list[tuple[str | None, str]] | None:
        """A binary chain split at its loosest operators, or None.

        `[(None, first), (op, operand), ...]`. Only the top precedence
        tier is split, so `a * b + c * d` breaks at `+` and keeps each
        product whole -- breaking at the tightest operator would scatter
        the parts that belong together. Each operand is rendered through
        `_sub` with the same binding power `_expr_BinaryExpr` would have
        used, so the pieces joined back together are character for
        character the unwrapped line.
        """
        if not isinstance(node, ast.BinaryExpr):
            return None
        level = _BINARY_PRECEDENCE.get(node.op, 1)
        pieces: list[tuple[str | None, str]] = []

        def walk(current: ast.Expr) -> None:
            if (
                isinstance(current, ast.BinaryExpr)
                and _BINARY_PRECEDENCE.get(current.op, 1) == level
            ):
                walk(current.left)
                pieces.append((current.op, self._sub(current.right, level + 1)))
            else:
                pieces.append((None, self._sub(current, level)))

        walk(node)
        return pieces if len(pieces) > 1 else None

    def _write_expr(self, depth: int, prefix: str, node: ast.Expr, suffix: str) -> None:
        """One statement whose body is an expression, wrapped if long."""
        single = prefix + self.expr(node) + suffix
        pieces = None
        # A rendering that already spans lines -- a multi-line string,
        # a grouped collection -- has its own shape; "too long" is not
        # a meaningful measurement of it.
        multiline = "\n" in single or BREAK in single
        if not multiline and len(INDENT) * depth + len(single) > WIDTH:
            pieces = self._chain_pieces(node)
        if pieces is None:
            self._write(depth, single)
            return
        self._write(depth, prefix + pieces[0][1])
        for index, (op, text) in enumerate(pieces[1:], start=1):
            tail = suffix if index == len(pieces) - 1 else ""
            self._write(depth + 1, f"{op} {text}{tail}")

    def _binding(self, keyword: str, node, depth: int) -> None:
        prefix = "export " if node.exported else ""
        annotation = f": {_type(node.type_annotation, self._sugar)}" if node.type_annotation else ""
        head = f"{prefix}{keyword} {node.name}{annotation} = "
        self._write_expr(depth, head, node.value, self._trailing(node))

    def _stmt_LetStmt(self, node: ast.LetStmt, depth: int) -> None:
        self._binding("let", node, depth)

    def _stmt_VarStmt(self, node: ast.VarStmt, depth: int) -> None:
        self._binding("var", node, depth)

    def _stmt_ExprStmt(self, node: ast.ExprStmt, depth: int) -> None:
        self._write_expr(depth, "", node.expr, self._trailing(node))

    def _stmt_ReturnStmt(self, node: ast.ReturnStmt, depth: int) -> None:
        if node.value is None:
            self._write(depth, "return" + self._trailing(node))
            return
        self._write_expr(depth, "return ", node.value, self._trailing(node))

    def _stmt_BreakStmt(self, node: ast.BreakStmt, depth: int) -> None:
        self._write(depth, "break" + self._trailing(node))

    def _stmt_ContinueStmt(self, node: ast.ContinueStmt, depth: int) -> None:
        self._write(depth, "continue" + self._trailing(node))

    def _stmt_Block(self, node: ast.Block, depth: int) -> None:
        self._write(depth, "{")
        self.block(node, depth + 1)
        self._write(depth, "}")

    def _comments_inside(self, block: ast.Block) -> bool:
        end = self._block_ends.get(id(block))
        if end is None:
            return False
        return any(c.line <= end for c in self._comments[self._next :])

    def _scratch(self) -> "Formatter":
        """A second formatter over the same tables, for trial renders.

        It carries no comments: anything it produces is discarded if it
        does not fit on one line, and a comment consumed by a discarded
        render would be a comment deleted from the file.
        """
        return Formatter(
            [],
            self._positions,
            block_ends=self._block_ends,
            parenthesised=self._parenthesised,
            raw_literals=self._raw,
            trailing_commas=self._commas,
            compound_assigns=self._compound,
            optional_sugar=self._sugar,
            test_names=self._tests,
        )

    def _inline_members(self, node: object, members: "tuple[str, ...] | None") -> str | None:
        """`class Point { x: Int, y: Int }` when that is how it reads.

        Same rule as `_inline_block`: the author's line break is the
        signal. A one-line declaration is a record, and expanding it
        to four lines says nothing the one line did not.
        """
        line = self._line_of(node)
        if line is None or self._block_ends.get(id(node)) != line:
            return None
        if members is None:
            return None
        if any(c.line == line and c.block for c in self._comments[self._next :]):
            return None
        return " ".join(members) if members else ""

    def _inline_block(self, block: ast.Block, owner_line: int | None) -> str | None:
        """`{ return "" }` when the author wrote it on one line.

        Preserved rather than expanded. Short guard clauses are the
        house style throughout `std/` -- `if at_end(c) { return "" }` --
        and a formatter that exploded every one of them would rewrite
        most of the standard library to say the same thing in three
        times the lines. Expanded if the author expanded it, kept if
        they kept it: the author's line break is the signal.

        Declined when a comment lives inside the block, since there is
        nowhere to put it on one line.
        """
        if owner_line is None or len(block.statements) != 1:
            return None
        if self._block_ends.get(id(block)) != owner_line:
            return None
        inner = block.statements[0]
        if isinstance(inner, (ast.Block, ast.IfStmt, ast.WhileStmt, ast.ForStmt, ast.MatchStmt)):
            return None
        if any(owner_line == c.line and c.block for c in self._comments[self._next :]):
            # Only a `/* */` can sit *inside* a one-line block. A `//`
            # runs to the end of the line, so one on this line is past
            # the closing brace -- it is the statement's own trailing
            # comment, and declining here expanded every annotated
            # guard clause in `compiler/omnic`.
            return None
        scratch = self._scratch()
        scratch.statement(inner, 0)
        if len(scratch.lines) != 1:
            return None
        return scratch.lines[0].strip()

    def _stmt_IfStmt(self, node: ast.IfStmt, depth: int) -> None:
        line = self._line_of(node)
        if node.else_block is None or isinstance(node.else_block, ast.Block):
            inline = self._inline_block(node.then_block, line)
            otherwise = (
                None if node.else_block is None else self._inline_block(node.else_block, line)
            )
            if inline is not None and (node.else_block is None or otherwise is not None):
                text = f"if {self.condition(node.condition)} {{ {inline} }}"
                if otherwise is not None:
                    text += f" else {{ {otherwise} }}"
                self._write(depth, text + self._trailing(node))
                return
        self._write(depth, f"if {self.condition(node.condition)} {{")
        self.block(node.then_block, depth + 1)
        branch = node.else_block
        while isinstance(branch, ast.IfStmt):
            self._write(depth, f"}} else if {self.condition(branch.condition)} {{")
            self.block(branch.then_block, depth + 1)
            branch = branch.else_block
        if branch is not None:
            self._write(depth, "} else {")
            self.block(branch, depth + 1)
        self._write(depth, "}")

    def _stmt_WhileStmt(self, node: ast.WhileStmt, depth: int) -> None:
        inline = self._inline_block(node.body, self._line_of(node))
        if inline is not None:
            self._write(depth, f"while {self.condition(node.condition)} {{ {inline} }}")
            return
        self._write(depth, f"while {self.condition(node.condition)} {{")
        self.block(node.body, depth + 1)
        self._write(depth, "}")

    def _stmt_ForStmt(self, node: ast.ForStmt, depth: int) -> None:
        inline = self._inline_block(node.body, self._line_of(node))
        if inline is not None:
            head = f"for {node.var_name} in {self.condition(node.iterable)}"
            self._write(depth, f"{head} {{ {inline} }}")
            return
        self._write(depth, f"for {node.var_name} in {self.condition(node.iterable)} {{")
        self.block(node.body, depth + 1)
        self._write(depth, "}")

    def _stmt_MatchStmt(self, node: ast.MatchStmt, depth: int) -> None:
        self._write(depth, f"match {self.condition(node.subject)} {{")
        for arm in node.arms:
            self._arm(arm, depth + 1)
        self._write(depth, "}")

    def _arm(self, arm: ast.MatchArm, depth: int) -> None:
        if isinstance(arm.pattern, ast.ElsePattern):
            # `else => ...`, with no `case` in front of it -- see
            # `Parser._match_arm`, which consumes ELSE directly.
            head = "else"
        else:
            bindings = f"({', '.join(arm.pattern.bindings)})" if arm.pattern.bindings else ""
            head = f"case {arm.pattern.variant_name}{bindings}"
        if isinstance(arm.body, ast.Block):
            if not arm.body.statements and not self._comments_inside(arm.body):
                # `case Ok(_done) => {}` — "deliberately nothing", which
                # two lines of empty braces says less clearly.
                self._write(depth, f"{head} => {{}}")
                return
            inline = self._inline_block(arm.body, self._block_ends.get(id(arm.body)))
            if inline is not None:
                self._write(depth, f"{head} => {{ {inline} }}")
                return
            self._write(depth, f"{head} => {{")
            self.block(arm.body, depth + 1)
            self._write(depth, "}")
        else:
            head = f"{head} => "
            before = len(self.lines)
            self.statement(arm.body, depth)
            self.lines[before] = INDENT * depth + head + self.lines[before].lstrip()

    def _signature(self, node: ast.FunctionDecl) -> str:
        parts = []
        if node.exported:
            parts.append("export")
        if node.private:
            parts.append("private")
        # `__init__` is mutating by definition, and writing the keyword
        # on it is a parse error ("'__init__' is already mutating"), so
        # printing what the AST records would produce a file that no
        # longer compiles.
        if node.mutating and node.name != "__init__":
            parts.append("mutating")
        if node.is_async:
            parts.append("async")
        if node.compute:
            parts.append(f"compute({node.compute})")
        parts.append("def")
        generics = (
            "<" + ", ".join(_type_param(p) for p in node.type_params) + ">"
            if node.type_params
            else ""
        )
        params = ", ".join(_param(p, self._sugar) for p in node.params)
        ret = f" -> {_type(node.return_type, self._sugar)}" if node.return_type else ""
        return f"{' '.join(parts)} {node.name}{generics}({params}){ret}"

    def _stmt_FunctionDecl(self, node: ast.FunctionDecl, depth: int) -> None:
        # A `test "..." { }` block is a zero-argument function under a
        # synthesized name (see `Parser._test_decl`); printing the
        # function back would replace the source with its lowering.
        test_name = self._tests.get(id(node))
        signature = f"test {_quote(test_name)}" if test_name is not None else self._signature(node)
        inline = self._inline_block(node.body, self._line_of(node))
        if inline is not None:
            self._write(depth, f"{signature} {{ {inline} }}" + self._trailing(node))
            return
        self._write(depth, signature + " {")
        self.block(node.body, depth + 1)
        self._write(depth, "}")

    def _stmt_ExternFunctionDecl(self, node: ast.ExternFunctionDecl, depth: int) -> None:
        params = ", ".join(_param(p, self._sugar) for p in node.params)
        ret = f" -> {_type(node.return_type, self._sugar)}" if node.return_type else ""
        tail = f' from "{node.lib}"'
        if node.c_name:
            tail += f' as "{node.c_name}"'
        self._write(depth, f"extern def {node.name}({params}){ret}{tail}")

    def _member_texts(self, node: object) -> "tuple[str, ...] | None":
        """Every field and method of a class or trait, one line each.

        None when a method needs more than a line, which is what makes
        the whole declaration too big to keep on one.
        """
        out: list[str] = []
        for field in getattr(node, "fields", ()):
            out.append(_field(field, self._sugar) + ("," if id(field) in self._commas else ""))
        scratch = self._scratch()
        for method in node.methods:
            scratch.lines = []
            scratch._stmt_FunctionDecl(method, 0)
            if len(scratch.lines) != 1:
                return None
            out.append(scratch.lines[0].strip())
        return tuple(out)

    def _stmt_ClassDecl(self, node: ast.ClassDecl, depth: int) -> None:
        parts = []
        if node.exported:
            parts.append("export")
        if node.is_ref:
            parts.append("ref")
        parts.append("class")
        generics = (
            "<" + ", ".join(_type_param(p) for p in node.type_params) + ">"
            if node.type_params
            else ""
        )
        conforms = f": {node.trait_name}" if node.trait_name else ""
        head = f"{' '.join(parts)} {node.name}{generics}{conforms}"
        members = self._inline_members(node, self._member_texts(node))
        if members is not None:
            body = f"{{ {members} }}" if members else "{}"
            self._write(depth, f"{head} {body}" + self._trailing(node))
            return
        self._write(depth, head + " {")
        for field in node.fields:
            self._lead(field, depth + 1)
            comma = "," if id(field) in self._commas else ""
            self._write(depth + 1, _field(field, self._sugar) + comma + self._trailing(field))
        for method in node.methods:
            self._lead(method, depth + 1)
            self._stmt_FunctionDecl(method, depth + 1)
        self._flush_before(self._block_ends.get(id(node)), depth + 1)
        self._write(depth, "}")

    def _stmt_TraitDecl(self, node: ast.TraitDecl, depth: int) -> None:
        prefix = "export " if node.exported else ""
        members = self._inline_members(node, self._member_texts(node))
        if members is not None:
            body = f"{{ {members} }}" if members else "{}"
            self._write(depth, f"{prefix}trait {node.name} {body}" + self._trailing(node))
            return
        self._write(depth, f"{prefix}trait {node.name} {{")
        for method in node.methods:
            self._lead(method, depth + 1)
            self._stmt_FunctionDecl(method, depth + 1)
        self._flush_before(self._block_ends.get(id(node)), depth + 1)
        self._write(depth, "}")

    def _stmt_EnumDecl(self, node: ast.EnumDecl, depth: int) -> None:
        prefix = "export " if node.exported else ""
        variants = tuple(
            f"{v.name}"
            + (f"({', '.join(_type(f, self._sugar) for f in v.fields)})" if v.fields else "")
            + ("," if id(v) in self._commas else "")
            for v in node.variants
        )
        members = self._inline_members(node, variants)
        if members is not None:
            body = f"{{ {members} }}" if members else "{}"
            self._write(depth, f"{prefix}enum {node.name} {body}" + self._trailing(node))
            return
        self._write(depth, f"{prefix}enum {node.name} {{")
        for index, variant in enumerate(node.variants):
            payload = f"({', '.join(_type(f, self._sugar) for f in variant.fields)})" if variant.fields else ""
            comma = "," if id(variant) in self._commas else ""
            self._write(depth + 1, f"{variant.name}{payload}{comma}")
        self._write(depth, "}")

    # -- expressions ---------------------------------------------------

    def condition(self, node: ast.Expr) -> str:
        """An expression in a position a `{` follows.

        A bare `Point { x: 1 }` there would read as the start of the
        body rather than a value, which is the same ambiguity
        `parser.py` resolves with `_class_literal_allowed`. Parenthesise
        it so the output parses as what the AST says.
        """
        text = self.expr(node)
        return f"({text})" if isinstance(node, ast.ClassLiteral) else text

    def _sub(self, node: ast.Expr, minimum: int) -> str:
        # One set of parentheses, whichever reason called for them:
        # going through `expr` here would add the author's pair on top
        # of the precedence pair, and each pass would add another.
        text = self._expr(node)
        needed = _precedence(node) < minimum or id(node) in self._parenthesised
        return f"({text})" if needed else text

    def expr(self, node: ast.Expr) -> str:
        text = self._expr(node)
        # Parentheses the author wrote but the grammar did not need.
        # The AST has no node for them, so dropping them is invisible
        # to every test that compares trees -- and `s ^ (s << 13)`
        # becoming `s ^ s << 13` is exactly the kind of "same program,
        # now unreadable" edit that gets a formatter turned off.
        return f"({text})" if id(node) in self._parenthesised else text

    def _expr(self, node: ast.Expr) -> str:
        method = getattr(self, "_expr_" + type(node).__name__, None)
        if method is None:
            raise NotImplementedError(f"omni fmt cannot print {type(node).__name__}")
        return method(node)

    def _expr_IntLiteral(self, node: ast.IntLiteral) -> str:
        # `0x243F6A8885A308D3` is a hash constant; `2611923443488327891`
        # is the same number and no longer recognisable as one.
        return self._raw.get(id(node)) or str(node.value)

    def _expr_FloatLiteral(self, node: ast.FloatLiteral) -> str:
        raw = self._raw.get(id(node))
        if raw:
            return raw
        text = repr(node.value)
        return text if ("." in text or "e" in text or "n" in text) else text + ".0"

    def _expr_BoolLiteral(self, node: ast.BoolLiteral) -> str:
        return "true" if node.value else "false"

    def _expr_StringLiteral(self, node: ast.StringLiteral) -> str:
        raw = self._raw.get(id(node))
        if raw is not None:
            return '"' + raw + '"'
        return _quote(node.value)

    def _expr_Identifier(self, node: ast.Identifier) -> str:
        return node.name

    def _expr_InterpolatedStringExpr(self, node: ast.InterpolatedStringExpr) -> str:
        out = ["\""]
        for part in node.parts:
            if isinstance(part, ast.StringLiteral):
                raw = self._raw.get(id(part))
                out.append(raw if raw is not None else _quote(part.value)[1:-1])
            else:
                out.append("${" + self.expr(part) + "}")
        out.append("\"")
        return "".join(out)

    def _expr_UnaryExpr(self, node: ast.UnaryExpr) -> str:
        return f"{node.op}{self._sub(node.operand, _UNARY)}"

    def _expr_AwaitExpr(self, node: ast.AwaitExpr) -> str:
        return f"await {self._sub(node.expr, _UNARY)}"

    def _expr_SpawnExpr(self, node: ast.SpawnExpr) -> str:
        return f"spawn {self._sub(node.expr, _UNARY)}"

    def _expr_BinaryExpr(self, node: ast.BinaryExpr) -> str:
        level = _BINARY_PRECEDENCE.get(node.op, 1)
        left = self._sub(node.left, level)
        right = self._sub(node.right, level + 1)
        return f"{left} {node.op} {right}"

    def _expr_NilCoalesceExpr(self, node: ast.NilCoalesceExpr) -> str:
        return f"{self._sub(node.left, 1)} ?? {self._sub(node.right, 2)}"

    def _expr_AssignExpr(self, node: ast.AssignExpr) -> str:
        target = self.expr(node.target)
        op = self._compound.get(id(node))
        if op is not None:
            # The AST holds the desugaring, `x = x + 1`. Printing that
            # back is a correct program and a worse one, and on a
            # `self.counts[key(i)] += 1` it evaluates the subscript
            # twice in the source a reader is looking at.
            assert isinstance(node.value, ast.BinaryExpr)
            return f"{target} {op} {self._sub(node.value.right, _ASSIGN)}"
        return f"{target} = {self._sub(node.value, _ASSIGN)}"

    def _expr_RangeExpr(self, node: ast.RangeExpr) -> str:
        return f"{self._sub(node.start, _RANGE + 1)}..{self._sub(node.end, _RANGE + 1)}"

    def _expr_CallExpr(self, node: ast.CallExpr) -> str:
        callee = self._sub(node.callee, _POSTFIX)
        if not node.args:
            return f"{callee}()"
        items = [(self._line_of(a), self.expr(a)) for a in node.args]
        return callee + self._grouped(items, "(", ")")

    def _expr_IndexExpr(self, node: ast.IndexExpr) -> str:
        return f"{self._sub(node.object, _POSTFIX)}[{self.expr(node.index)}]"

    def _expr_MemberExpr(self, node: ast.MemberExpr) -> str:
        return f"{self._sub(node.object, _POSTFIX)}.{node.name}"

    def _expr_OptionalChainExpr(self, node: ast.OptionalChainExpr) -> str:
        # `.?`, not `?.`: Omni spells it the other way round, and
        # `b?.value` parses as `(b?).value` -- a TryExpr wrapped in a
        # MemberExpr, which is a different program.
        return f"{self._sub(node.object, _POSTFIX)}.?{node.name}"

    def _expr_TryExpr(self, node: ast.TryExpr) -> str:
        return f"{self._sub(node.expr, _POSTFIX)}?"

    def _grouped(
        self,
        items: list[tuple[int | None, str]],
        open_: str,
        close: str,
        pad: str = "",
        trailing_comma: bool = False,
    ) -> str:
        """A collection literal, laid out the way it was written.

        One line if the author used one. Otherwise the same grouping
        they chose: a 64-entry table packed four to a line stays four
        to a line, and a map written one entry per line stays that way.
        gofmt makes the same call for composite literals, and for the
        same reason -- the grouping is information the author put there
        that the AST cannot hold, so the formatter must not invent its
        own. A trailing comma is added on the multi-line form so a
        later entry is a one-line diff.
        """
        lines = [line for line, _ in items if line is not None]
        if not lines or len(set(lines)) <= 1:
            return open_ + pad + ", ".join(text for _, text in items) + pad + close
        out = [open_]
        row: list[str] = []
        current = lines[0]
        for line, text in items:
            if row and line is not None and line != current:
                out.append(INDENT + " ".join(row))
                row = []
            if line is not None:
                current = line
            row.append(text + ",")
        if row:
            if not trailing_comma:
                row[-1] = row[-1][:-1]
            out.append(INDENT + " ".join(row))
        out.append(close)
        return BREAK.join(out)

    def _expr_ArrayLiteral(self, node: ast.ArrayLiteral) -> str:
        if not node.elements:
            return "[]"
        items = [(self._line_of(e), self.expr(e)) for e in node.elements]
        return self._grouped(items, "[", "]", trailing_comma=id(node) in self._commas)

    def _expr_MapLiteral(self, node: ast.MapLiteral) -> str:
        if not node.pairs:
            return "{}"
        items = [(self._line_of(k), f"{self.expr(k)}: {self.expr(v)}") for k, v in node.pairs]
        return self._grouped(
            items, "{", "}", pad=" ", trailing_comma=id(node) in self._commas
        )

    def _expr_ClassLiteral(self, node: ast.ClassLiteral) -> str:
        if not node.fields:
            return f"{node.class_name} {{}}"
        items = [
            (self._line_of(value), f"{name}: {self.expr(value)}")
            for name, value in node.fields
        ]
        return f"{node.class_name} " + self._grouped(items, "{", "}", pad=" ")

    def _expr_FunctionExpr(self, node: ast.FunctionExpr) -> str:
        params = ", ".join(_param(p, self._sugar) for p in node.params)
        ret = f" -> {_type(node.return_type, self._sugar)}" if node.return_type else ""
        # `def (x: Int)`, with the space: `def` is a keyword here as
        # much as in a named declaration, and that is how the one
        # function literal in the tree is written.
        head = f"def ({params}){ret}"
        inline = self._inline_block(node.body, self._block_ends.get(id(node.body)))
        if inline is not None:
            return f"{head} {{ {inline} }}"
        inner = self._scratch()
        inner.block(node.body, 1)
        body = BREAK.join(inner.lines)
        return f"{head} {{{BREAK}{body}{BREAK}}}"


def _import_line(request) -> str:
    target = ".".join(request.package) if request.package else f'"{request.path}"'
    if request.names is not None:
        return f"from {target} import {', '.join(request.names)}"
    prefix = "export " if request.exported else ""
    alias = f" as {request.alias}" if request.alias else ""
    return f"{prefix}import {target}{alias}"


def _param(param: ast.Param, sugar: "set[int] | None" = None) -> str:
    annotation = f": {_type(param.type_annotation, sugar)}" if param.type_annotation else ""
    return f"{param.name}{annotation}"


def _type_param(param: ast.TypeParam) -> str:
    return f"{param.name}: {param.bound}" if param.bound else param.name


def _field(field: ast.ClassField, sugar: "set[int] | None" = None) -> str:
    parts = []
    if field.private:
        parts.append("private")
    if field.weak:
        parts.append("weak")
    if field.unowned:
        parts.append("unowned")
    parts.append(f"{field.name}: {_type(field.type_annotation, sugar)}")
    return " ".join(parts)


def format_source(source: str, path: "Path | None" = None) -> str:
    """`source`, formatted. Raises `OmniError` if it does not parse.

    `path` is forwarded to the parser because `import "std/time.om"` is
    only parseable when the parser knows which file it is reading —
    without it, every module that imports anything is unformattable.
    """
    tokens, comments = tokenize_with_comments(source)
    parser = Parser(tokens, source, file_path=path)
    # `parse_module`, emphatically not `parse_program`: the latter
    # splices every imported file into this one, so formatting
    # `std/os.om` would paste the whole of `std/os/path.om` into it and
    # write that to disk. A formatter's unit is the file on screen.
    module = parser.parse_module()
    formatter = Formatter(
        comments,
        parser.positions,
        source,
        parser.block_ends,
        parser.parenthesised,
        parser.raw_literals,
        parser.trailing_commas,
        parser.compound_assigns,
        parser.optional_sugar,
        parser.test_names,
    )
    return formatter.module(module.statements, module.imports)
