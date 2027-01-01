from __future__ import annotations

import codecs
import dataclasses
from pathlib import Path

from .errors import LexError
from .tokens import KEYWORDS, Token, TokenType

_SINGLE_CHAR = {
    "{": TokenType.LBRACE,
    "}": TokenType.RBRACE,
    "(": TokenType.LPAREN,
    ")": TokenType.RPAREN,
    "[": TokenType.LBRACKET,
    "]": TokenType.RBRACKET,
    ",": TokenType.COMMA,
    ":": TokenType.COLON,
    ";": TokenType.SEMICOLON,
    "?": TokenType.QUESTION,
}

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "$": "$"}


def read_source(path: Path) -> str:
    """The text of an Omni source file, which is UTF-8 everywhere.

    Never the platform's default encoding: on Windows that is a legacy
    code page, and `println("é")` read through it is a different
    program. The byte-order marks are the ones Windows editors write —
    Notepad for UTF-8, PowerShell's `>` for UTF-16 — and a first program
    saved by either should simply run.
    """
    data = path.read_bytes()
    encoding = "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
        raise LexError(f"'{path}' is not UTF-8 text — save it as UTF-8", line, 1) from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclasses.dataclass(frozen=True)
class Comment:
    """A comment, which is *not* a token.

    The lexer discards comments so the parser never has to step over
    them, and that is still what `tokenize()` does. But discarding them
    at the only place that can see them means nothing downstream can
    ever put them back: a formatter built on the AST would delete every
    comment in the file, and `std/json.om` opens with twenty-four lines
    of design prose. So they are *recorded* here as well as skipped —
    `tokenize()` is unchanged, and `tokenize_with_comments()` is how a
    tool that needs them asks.

    `own_line` separates a comment that is the whole line from one
    trailing code (`let x = 1  // why`), because a formatter has to keep
    the first above its declaration and the second on its line.
    """

    #: Raw source text, `//` or `/* */` delimiters included.
    text: str
    line: int
    column: int
    block: bool
    #: True when only whitespace precedes it on its line.
    own_line: bool
    #: Line the comment ends on; differs from `line` for a block comment.
    end_line: int


class Lexer:
    def __init__(self, source: str):
        self.source = source
        self.pos = 0
        self.line = 1
        self.column = 1
        self.tokens: list[Token] = []
        self.comments: list[Comment] = []

    def tokenize(self) -> list[Token]:
        while not self._at_end():
            self._skip_whitespace_and_comments()
            if self._at_end():
                break
            self._scan_token()
        self.tokens.append(Token(TokenType.EOF, "", None, self.line, self.column))
        return self.tokens

    # -- helpers -----------------------------------------------------

    def _at_end(self) -> bool:
        return self.pos >= len(self.source)

    def _peek(self, offset: int = 0) -> str:
        i = self.pos + offset
        return self.source[i] if i < len(self.source) else "\0"

    def _advance(self) -> str:
        ch = self.source[self.pos]
        self.pos += 1
        if ch == "\n":
            self.line += 1
            self.column = 1
        else:
            self.column += 1
        return ch

    def _match(self, expected: str) -> bool:
        if self._peek() != expected:
            return False
        self._advance()
        return True

    def _line_text(self, line: int) -> str:
        """The source line an error points at, or `""` when there isn't
        one.

        There isn't one more often than it looks. A source ending in a
        newline has `splitlines()` one shorter than its last line
        number, so an error reported at end-of-input — an unterminated
        string, an unterminated interpolation — indexes past the end and
        crashed with a raw `IndexError` instead of producing the
        diagnostic it was in the middle of building. Five call sites had
        their own copy of this expression and their own copy of the bug;
        found by the corpus mutation fuzzer when M33's example joined
        the corpus.
        """
        lines = self.source.splitlines()
        return lines[line - 1] if 0 < line <= len(lines) else ""

    def _error(self, message: str) -> LexError:
        return LexError(message, self.line, self.column, self._line_text(self.line))

    def _skip_whitespace_and_comments(self) -> None:
        while not self._at_end():
            ch = self._peek()
            if ch in " \t\r\n":
                self._advance()
            elif ch == "/" and self._peek(1) == "/":
                start, s_line, s_col = self.pos, self.line, self.column
                while not self._at_end() and self._peek() != "\n":
                    self._advance()
                self._record_comment(start, s_line, s_col, block=False)
            elif ch == "/" and self._peek(1) == "*":
                start, s_line, s_col = self.pos, self.line, self.column
                self._advance()
                self._advance()
                while not self._at_end() and not (self._peek() == "*" and self._peek(1) == "/"):
                    self._advance()
                if self._at_end():
                    raise self._error("unterminated block comment")
                self._advance()
                self._advance()
                self._record_comment(start, s_line, s_col, block=True)
            else:
                break

    def _record_comment(self, start: int, line: int, column: int, *, block: bool) -> None:
        text = self.source[start : self.pos]
        before = self.source.rfind("\n", 0, start)
        own_line = self.source[before + 1 : start].strip() == ""
        self.comments.append(
            Comment(
                text=text,
                line=line,
                column=column,
                block=block,
                own_line=own_line,
                end_line=self.line,
            )
        )

    # -- scanning ------------------------------------------------------

    def _scan_token(self) -> None:
        start_line, start_col = self.line, self.column
        ch = self._advance()

        if ch.isalpha() or ch == "_":
            self._scan_identifier(start_line, start_col)
        elif ch.isdigit():
            self._scan_number(start_line, start_col)
        elif ch == '"':
            self._scan_string(start_line, start_col)
        elif ch == "?" and self._peek() == "?":
            self._advance()
            self._emit(TokenType.QUESTION_QUESTION, "??", None, start_line, start_col)
        elif ch in _SINGLE_CHAR:
            self._emit(_SINGLE_CHAR[ch], ch, None, start_line, start_col)
        elif ch == "-":
            if self._match(">"):
                self._emit(TokenType.ARROW, "->", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.MINUS_ASSIGN, "-=", None, start_line, start_col)
            else:
                self._emit(TokenType.MINUS, "-", None, start_line, start_col)
        elif ch == "+":
            if self._match("="):
                self._emit(TokenType.PLUS_ASSIGN, "+=", None, start_line, start_col)
            else:
                self._emit(TokenType.PLUS, "+", None, start_line, start_col)
        elif ch == "*":
            if self._match("="):
                self._emit(TokenType.STAR_ASSIGN, "*=", None, start_line, start_col)
            else:
                self._emit(TokenType.STAR, "*", None, start_line, start_col)
        elif ch == "%":
            if self._match("="):
                self._emit(TokenType.PERCENT_ASSIGN, "%=", None, start_line, start_col)
            else:
                self._emit(TokenType.PERCENT, "%", None, start_line, start_col)
        elif ch == "=":
            if self._match(">"):
                self._emit(TokenType.FATARROW, "=>", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.EQ, "==", None, start_line, start_col)
            else:
                self._emit(TokenType.ASSIGN, "=", None, start_line, start_col)
        elif ch == "!":
            if self._match("="):
                self._emit(TokenType.NEQ, "!=", None, start_line, start_col)
            else:
                self._emit(TokenType.NOT, "!", None, start_line, start_col)
        elif ch == "<":
            if self._match("<"):
                if self._match("="):
                    self._emit(TokenType.SHL_ASSIGN, "<<=", None, start_line, start_col)
                else:
                    self._emit(TokenType.SHL, "<<", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.LE, "<=", None, start_line, start_col)
            else:
                self._emit(TokenType.LT, "<", None, start_line, start_col)
        elif ch == ">":
            # `>>` is only ever a shift: Omni writes a generic argument
            # list as `Box<Int>` and never nests one to `Box<Box<Int>>`
            # without the parser seeing two separate `>` tokens — type
            # arguments are parsed with their own `>` handling, so there
            # is no C++-style `>>` ambiguity to resolve here.
            if self._match(">"):
                if self._match("="):
                    self._emit(TokenType.SHR_ASSIGN, ">>=", None, start_line, start_col)
                else:
                    self._emit(TokenType.SHR, ">>", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.GE, ">=", None, start_line, start_col)
            else:
                self._emit(TokenType.GT, ">", None, start_line, start_col)
        elif ch == "&":
            if self._match("&"):
                self._emit(TokenType.AND, "&&", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.AMP_ASSIGN, "&=", None, start_line, start_col)
            else:
                self._emit(TokenType.AMP, "&", None, start_line, start_col)
        elif ch == "|":
            if self._match("|"):
                self._emit(TokenType.OR, "||", None, start_line, start_col)
            elif self._match("="):
                self._emit(TokenType.PIPE_ASSIGN, "|=", None, start_line, start_col)
            else:
                self._emit(TokenType.PIPE, "|", None, start_line, start_col)
        elif ch == "^":
            if self._match("="):
                self._emit(TokenType.CARET_ASSIGN, "^=", None, start_line, start_col)
            else:
                self._emit(TokenType.CARET, "^", None, start_line, start_col)
        elif ch == "~":
            self._emit(TokenType.TILDE, "~", None, start_line, start_col)
        elif ch == "/":
            if self._match("="):
                self._emit(TokenType.SLASH_ASSIGN, "/=", None, start_line, start_col)
            else:
                self._emit(TokenType.SLASH, "/", None, start_line, start_col)
        elif ch == ".":
            if self._match("."):
                self._emit(TokenType.DOTDOT, "..", None, start_line, start_col)
            elif self._match("?"):
                # Optional chaining, spelled `.?` rather than the more
                # familiar `?.` — deliberately, to avoid colliding with the
                # existing `?` try-operator: `result?.field` (unwrap a
                # Result, then access a field) already meant something
                # different and shipped in M7. See spec/03.
                self._emit(TokenType.DOT_QUESTION, ".?", None, start_line, start_col)
            else:
                self._emit(TokenType.DOT, ".", None, start_line, start_col)
        else:
            raise LexError(
                f"unexpected character {ch!r}",
                start_line,
                start_col,
                self._line_text(start_line),
            )

    def _scan_identifier(self, line: int, col: int) -> None:
        start = self.pos - 1
        while self._peek().isalnum() or self._peek() == "_":
            self._advance()
        text = self.source[start:self.pos]
        if text in KEYWORDS:
            token_type = KEYWORDS[text]
            literal = True if token_type is TokenType.TRUE else False if token_type is TokenType.FALSE else None
            self._emit(token_type, text, literal, line, col)
        else:
            self._emit(TokenType.IDENT, text, None, line, col)

    #: M41 — the non-decimal bases, with the digits each admits. Bit
    #: work is unreadable in decimal: `0xFF` and `0b1010_0110` say what
    #: they are, and `255` does not.
    _RADIX_PREFIX = {
        "x": (16, "0123456789abcdefABCDEF"),
        "b": (2, "01"),
        "o": (8, "01234567"),
    }

    def _scan_number(self, line: int, col: int) -> None:
        start = self.pos - 1
        if self.source[start] == "0" and self._peek().lower() in self._RADIX_PREFIX:
            self._scan_radix_number(line, col, start)
            return
        is_float = False
        while self._peek().isdigit() or self._peek() == "_":
            self._advance()
        if self._peek() == "." and self._peek(1).isdigit():
            is_float = True
            self._advance()
            while self._peek().isdigit() or self._peek() == "_":
                self._advance()
        # `1.0e300`, `2.5E-8`, `6.02e23`. Scientific notation is the only
        # way to write a Float outside a few hundred digits, and before
        # this Omni had no way to write one at all — `1.0e300` lexed as
        # `1.0` followed by the identifier `e300`, which the parser then
        # reported as a missing `)`.
        #
        # **The fractional part stays required** (spec/01): `1e9` is not
        # a Float literal, `1.0e9` is. C, Rust, Go and Python all accept
        # the bare form, and Omni deliberately does not — `Int` and
        # `Float` are distinct types that never implicitly narrow, so a
        # literal that is a Float has to *look* like one. Refused with a
        # message naming the fix rather than left to lex as an
        # identifier, because `1e9` is exactly what a newcomer types.
        if self._peek() in ("e", "E") and self._exponent_follows():
            if not is_float:
                exponent_col = self.column
                raise LexError(
                    "a float literal needs a fractional part before its exponent — "
                    "write '1.0e9', not '1e9'",
                    line,
                    exponent_col,
                    self._line_text(line),
                )
            self._advance()
            if self._peek() in ("+", "-"):
                self._advance()
            while self._peek().isdigit() or self._peek() == "_":
                self._advance()
        text = self.source[start:self.pos]
        # `1_000_000` and `0xFF_FF` read better and mean the same thing;
        # Rust, Go, Java and Python all allow the separator, and `float`
        # and `int` below both accept it, so it costs nothing to carry.
        digits = text.replace("_", "")
        if is_float:
            value = float(digits)
            # `1e400` is `inf` as a Python float and as an IEEE double
            # alike, so this is not a representation quirk to paper over
            # — but a literal the source *wrote out* and that cannot be
            # held is the same class of mistake M39 refused for integers
            # (ADR #45), and it is refused the same way.
            if value in (float("inf"), float("-inf")):
                raise LexError(
                    f"float literal '{text}' is too large to represent — "
                    f"the largest Float is about 1.8e308",
                    line,
                    col,
                    self._line_text(line),
                )
            self._emit(TokenType.FLOAT, text, value, line, col)
        else:
            self._emit(TokenType.INT, text, int(digits), line, col)

    def _scan_radix_number(self, line: int, col: int, start: int) -> None:
        """`0xFF`, `0b1010_0110`, `0o755` — always an Int, never a Float.

        The value is the same `Int` a decimal literal produces: the base
        is notation, not a type, so `0xFF == 255` and there is no second
        integer family to convert between. Out-of-range is caught by the
        same literal check every other Int literal goes through.
        """
        marker = self._advance().lower()
        base, allowed = self._RADIX_PREFIX[marker]
        digit_start = self.pos
        while self._peek() in allowed or self._peek() == "_":
            self._advance()
        text = self.source[start:self.pos]
        digits = self.source[digit_start:self.pos].replace("_", "")
        if not digits:
            raise LexError(
                f"'0{marker}' needs at least one {'hex' if base == 16 else 'binary' if base == 2 else 'octal'} digit",
                line,
                col,
                self._line_text(line),
            )
        self._emit(TokenType.INT, text, int(digits, base), line, col)

    def _exponent_follows(self) -> bool:
        """Whether the `e`/`E` at the cursor really starts an exponent.

        `1.0e300` does; `1.to_string` would not, and neither does a
        hypothetical `1exp`. Requiring a digit — after an optional sign —
        is what keeps a bare identifier starting with `e` from being
        swallowed into the number."""
        if self._peek(1) in ("+", "-"):
            return self._peek(2).isdigit()
        return self._peek(1).isdigit()

    def _scan_string(self, line: int, col: int) -> None:
        """Scans a string literal, possibly containing `${expr}`
        interpolations. A plain string (no interpolation) emits a single
        STRING token, exactly as before. A string containing `${` instead
        emits a sequence of ISTRING_PART tokens (the literal segments)
        interleaved with INTERP_START ... (real tokens for the embedded
        expression) ... INTERP_END — see parser.py's _interpolated_string
        for how these get reassembled. `\\$` escapes a literal `$` (see
        _ESCAPES) — since it's consumed together with the backslash in
        the same iteration that handles escapes, the `{` that may follow
        is examined fresh on the next iteration as an ordinary character,
        so `\\${` never triggers interpolation."""
        seg_line, seg_col = line, col
        seg_start = self.pos
        chars: list[str] = []
        any_interpolation = False

        while True:
            if self._at_end():
                raise LexError(
                    "unterminated string literal",
                    seg_line,
                    seg_col,
                    self._line_text(seg_line),
                )
            if self._peek() == '"':
                raw = self.source[seg_start:self.pos]
                self._advance()  # closing quote
                token_type = TokenType.ISTRING_PART if any_interpolation else TokenType.STRING
                self._emit(token_type, raw, "".join(chars), seg_line, seg_col)
                return
            if self._peek() == "$" and self._peek(1) == "{":
                any_interpolation = True
                raw = self.source[seg_start:self.pos]
                self._emit(TokenType.ISTRING_PART, raw, "".join(chars), seg_line, seg_col)
                self._advance()  # '$'
                interp_line, interp_col = self.line, self.column
                self._advance()  # '{'
                self._emit(TokenType.INTERP_START, "${", None, interp_line, interp_col)
                self._scan_interpolation_body()
                chars = []
                seg_line, seg_col = self.line, self.column
                seg_start = self.pos
                continue
            ch = self._advance()
            if ch == "\\":
                if self._at_end():
                    break
                esc = self._advance()
                if esc not in _ESCAPES:
                    raise self._error(f"unknown escape sequence '\\{esc}'")
                chars.append(_ESCAPES[esc])
            else:
                chars.append(ch)

        raise LexError(
            "unterminated string literal",
            seg_line,
            seg_col,
            self._line_text(seg_line),
        )

    def _scan_interpolation_body(self) -> None:
        """Scans real tokens for the `expr` inside `${expr}`, tracking
        brace depth so a nested map/class literal's own `{`/`}` doesn't
        get mistaken for the interpolation's closing brace. A `"` here
        recurses into _scan_string, so nested/further-interpolated string
        literals inside `${...}` work too."""
        depth = 1
        while True:
            self._skip_whitespace_and_comments()
            if self._at_end():
                raise LexError(
                    "unterminated string interpolation",
                    self.line,
                    self.column,
                    self._line_text(self.line),
                )
            ch = self._peek()
            if ch == "}":
                depth -= 1
                if depth == 0:
                    end_line, end_col = self.line, self.column
                    self._advance()  # the interpolation's own closing '}'
                    self._emit(TokenType.INTERP_END, "}", None, end_line, end_col)
                    return
            elif ch == "{":
                depth += 1
            elif ch == '"':
                start_line, start_col = self.line, self.column
                self._advance()  # opening quote
                self._scan_string(start_line, start_col)
                continue
            self._scan_token()

    def _emit(self, type_: TokenType, lexeme: str, literal, line: int, col: int) -> None:
        self.tokens.append(Token(type_, lexeme, literal, line, col))


def tokenize(source: str) -> list[Token]:
    return Lexer(source).tokenize()


def tokenize_with_comments(source: str) -> tuple[list[Token], list[Comment]]:
    """`tokenize`, plus the comments it skipped over, in source order.

    For tools that have to reproduce the file rather than understand it
    -- `omni fmt` above all. The parser keeps using `tokenize`.
    """
    lexer = Lexer(source)
    tokens = lexer.tokenize()
    return tokens, lexer.comments
