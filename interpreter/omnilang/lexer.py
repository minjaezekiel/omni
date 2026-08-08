from __future__ import annotations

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


class Lexer:
    def __init__(self, source: str):
        self.source = source
        self.pos = 0
        self.line = 1
        self.column = 1
        self.tokens: list[Token] = []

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
                while not self._at_end() and self._peek() != "\n":
                    self._advance()
            elif ch == "/" and self._peek(1) == "*":
                self._advance()
                self._advance()
                while not self._at_end() and not (self._peek() == "*" and self._peek(1) == "/"):
                    self._advance()
                if self._at_end():
                    raise self._error("unterminated block comment")
                self._advance()
                self._advance()
            else:
                break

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
            if self._match("="):
                self._emit(TokenType.LE, "<=", None, start_line, start_col)
            else:
                self._emit(TokenType.LT, "<", None, start_line, start_col)
        elif ch == ">":
            if self._match("="):
                self._emit(TokenType.GE, ">=", None, start_line, start_col)
            else:
                self._emit(TokenType.GT, ">", None, start_line, start_col)
        elif ch == "&" and self._match("&"):
            self._emit(TokenType.AND, "&&", None, start_line, start_col)
        elif ch == "|" and self._match("|"):
            self._emit(TokenType.OR, "||", None, start_line, start_col)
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

    def _scan_number(self, line: int, col: int) -> None:
        start = self.pos - 1
        is_float = False
        while self._peek().isdigit():
            self._advance()
        if self._peek() == "." and self._peek(1).isdigit():
            is_float = True
            self._advance()
            while self._peek().isdigit():
                self._advance()
        text = self.source[start:self.pos]
        if is_float:
            self._emit(TokenType.FLOAT, text, float(text), line, col)
        else:
            self._emit(TokenType.INT, text, int(text), line, col)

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
