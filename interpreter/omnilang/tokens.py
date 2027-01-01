from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import Any


class TokenType(Enum):
    # Literals
    INT = auto()
    FLOAT = auto()
    STRING = auto()
    ISTRING_PART = auto()
    INTERP_START = auto()
    INTERP_END = auto()
    IDENT = auto()

    # Keywords
    DEF = auto()
    LET = auto()
    VAR = auto()
    IF = auto()
    ELSE = auto()
    RETURN = auto()
    CLASS = auto()
    TRAIT = auto()
    TRUE = auto()
    FALSE = auto()
    WHILE = auto()
    FOR = auto()
    IN = auto()
    BREAK = auto()
    CONTINUE = auto()
    COMPUTE = auto()
    ASYNC = auto()
    AWAIT = auto()
    SPAWN = auto()
    IMPORT = auto()
    ENUM = auto()
    MATCH = auto()
    CASE = auto()
    EXPORT = auto()
    TEST = auto()
    FROM = auto()
    WEAK = auto()
    UNOWNED = auto()
    EXTERN = auto()
    PRIVATE = auto()

    # Punctuation
    LBRACE = auto()
    RBRACE = auto()
    LPAREN = auto()
    RPAREN = auto()
    LBRACKET = auto()
    RBRACKET = auto()
    COMMA = auto()
    COLON = auto()
    SEMICOLON = auto()
    DOT = auto()
    DOTDOT = auto()
    DOT_QUESTION = auto()
    QUESTION = auto()
    QUESTION_QUESTION = auto()
    FATARROW = auto()

    # Operators
    PLUS = auto()
    MINUS = auto()
    STAR = auto()
    SLASH = auto()
    PERCENT = auto()
    ASSIGN = auto()
    PLUS_ASSIGN = auto()
    MINUS_ASSIGN = auto()
    STAR_ASSIGN = auto()
    SLASH_ASSIGN = auto()
    PERCENT_ASSIGN = auto()
    EQ = auto()
    NEQ = auto()
    LT = auto()
    GT = auto()
    LE = auto()
    GE = auto()
    AND = auto()
    OR = auto()
    NOT = auto()
    ARROW = auto()

    # M41 — bitwise. `&&`/`||` stay the logical operators; these are the
    # single-character forms, and the lexer must try the doubled ones
    # first. `~` is unary-only, so it needs no counterpart.
    AMP = auto()
    PIPE = auto()
    CARET = auto()
    TILDE = auto()
    SHL = auto()
    SHR = auto()
    AMP_ASSIGN = auto()
    PIPE_ASSIGN = auto()
    CARET_ASSIGN = auto()
    SHL_ASSIGN = auto()
    SHR_ASSIGN = auto()

    EOF = auto()


KEYWORDS: dict[str, TokenType] = {
    "def": TokenType.DEF,
    "let": TokenType.LET,
    "var": TokenType.VAR,
    "if": TokenType.IF,
    "else": TokenType.ELSE,
    "return": TokenType.RETURN,
    "class": TokenType.CLASS,
    "trait": TokenType.TRAIT,
    "true": TokenType.TRUE,
    "false": TokenType.FALSE,
    "while": TokenType.WHILE,
    "for": TokenType.FOR,
    "in": TokenType.IN,
    "break": TokenType.BREAK,
    "continue": TokenType.CONTINUE,
    "compute": TokenType.COMPUTE,
    "async": TokenType.ASYNC,
    "await": TokenType.AWAIT,
    "spawn": TokenType.SPAWN,
    "import": TokenType.IMPORT,
    "enum": TokenType.ENUM,
    "match": TokenType.MATCH,
    "case": TokenType.CASE,
    "export": TokenType.EXPORT,
    "test": TokenType.TEST,
    "from": TokenType.FROM,
    "weak": TokenType.WEAK,
    "unowned": TokenType.UNOWNED,
    "extern": TokenType.EXTERN,
    # `and`/`or` — additive synonyms for `&&`/`||` (both stay valid;
    # this isn't a replacement). TokenType.AND/OR already existed,
    # produced only by the `&&`/`||` symbols in lexer.py — the parser
    # only ever checks the token type, always building the same
    # BinaryExpr("&&"/"||", ...) regardless of surface spelling, so
    # this keyword-table entry is the entire change needed. See
    # docs/decisions.md's ADR for the full rationale, including why
    # `is` was deliberately *not* added alongside these.
    "and": TokenType.AND,
    "or": TokenType.OR,
    # M22 — real encapsulation. Field/method modifier, only meaningful
    # inside a `class { }` or `trait { }` body — see ast_nodes.py's
    # FunctionDecl.private/ClassField.private for the full rules.
    "private": TokenType.PRIVATE,
}


@dataclass(frozen=True, slots=True)
class Token:
    type: TokenType
    lexeme: str
    literal: Any
    line: int
    column: int

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"Token({self.type.name}, {self.lexeme!r}, {self.line}:{self.column})"
