import pytest

from omnilang.errors import LexError
from omnilang.lexer import tokenize
from omnilang.tokens import TokenType


def token_types(source: str) -> list[TokenType]:
    return [t.type for t in tokenize(source)]


def test_empty_source_is_just_eof():
    assert token_types("") == [TokenType.EOF]


def test_identifiers_and_keywords():
    types = token_types("let x = foo")
    assert types == [
        TokenType.LET,
        TokenType.IDENT,
        TokenType.ASSIGN,
        TokenType.IDENT,
        TokenType.EOF,
    ]


def test_int_and_float_literals():
    tokens = tokenize("42 3.14")
    assert [t.type for t in tokens[:2]] == [TokenType.INT, TokenType.FLOAT]
    assert tokens[0].literal == 42
    assert tokens[1].literal == 3.14


def test_string_literal_with_escapes():
    tokens = tokenize(r'"hello\nworld"')
    assert tokens[0].type == TokenType.STRING
    assert tokens[0].literal == "hello\nworld"


def test_escaped_dollar_produces_literal_dollar_not_interpolation():
    # \$ escapes to a literal '$' before the '${' interpolation check
    # ever runs, so `\${` never starts an interpolation — previously
    # there was no way to write a literal "${" in a string at all.
    tokens = tokenize(r'"price: \${5}"')
    assert tokens[0].type == TokenType.STRING
    assert tokens[0].literal == "price: ${5}"


def test_escaped_dollar_not_followed_by_brace():
    tokens = tokenize(r'"just a dollar: \$"')
    assert tokens[0].type == TokenType.STRING
    assert tokens[0].literal == "just a dollar: $"


def test_bool_keywords_carry_literal_value():
    tokens = tokenize("true false")
    assert tokens[0].type == TokenType.TRUE and tokens[0].literal is True
    assert tokens[1].type == TokenType.FALSE and tokens[1].literal is False


def test_punctuation_and_operators():
    types = token_types("{}()[]:,;+-*/% = == != < > <= >= && || !")
    assert types == [
        TokenType.LBRACE, TokenType.RBRACE,
        TokenType.LPAREN, TokenType.RPAREN,
        TokenType.LBRACKET, TokenType.RBRACKET,
        TokenType.COLON, TokenType.COMMA, TokenType.SEMICOLON,
        TokenType.PLUS, TokenType.MINUS, TokenType.STAR, TokenType.SLASH, TokenType.PERCENT,
        TokenType.ASSIGN, TokenType.EQ, TokenType.NEQ,
        TokenType.LT, TokenType.GT, TokenType.LE, TokenType.GE,
        TokenType.AND, TokenType.OR, TokenType.NOT,
        TokenType.EOF,
    ]


def test_line_comment_is_skipped():
    types = token_types("let x = 1 // this is a comment\nlet y = 2")
    assert types == [
        TokenType.LET, TokenType.IDENT, TokenType.ASSIGN, TokenType.INT,
        TokenType.LET, TokenType.IDENT, TokenType.ASSIGN, TokenType.INT,
        TokenType.EOF,
    ]


def test_block_comment_is_skipped():
    types = token_types("let /* skip\nthis */ x = 1")
    assert types == [TokenType.LET, TokenType.IDENT, TokenType.ASSIGN, TokenType.INT, TokenType.EOF]


def test_unterminated_string_raises_lex_error():
    with pytest.raises(LexError):
        tokenize('"unterminated')


def test_unterminated_block_comment_raises_lex_error():
    with pytest.raises(LexError):
        tokenize("/* never closes")


# -- M13: enum + match --------------------------------------------------


def test_enum_match_case_keywords():
    types = token_types("enum match case")
    assert types == [TokenType.ENUM, TokenType.MATCH, TokenType.CASE, TokenType.EOF]


def test_fat_arrow():
    types = token_types("case Foo(x) => x")
    assert types == [
        TokenType.CASE, TokenType.IDENT, TokenType.LPAREN, TokenType.IDENT, TokenType.RPAREN,
        TokenType.FATARROW, TokenType.IDENT, TokenType.EOF,
    ]


def test_fat_arrow_does_not_break_plain_assign_or_ge():
    # '=' and '>=' must still lex correctly now that '=' has a second
    # possible follow-up character to check for.
    assert token_types("x = 1") == [TokenType.IDENT, TokenType.ASSIGN, TokenType.INT, TokenType.EOF]
    assert token_types("x >= 1") == [TokenType.IDENT, TokenType.GE, TokenType.INT, TokenType.EOF]


# -- M14: export + from...import ----------------------------------------


def test_export_and_from_keywords():
    types = token_types("export from")
    assert types == [TokenType.EXPORT, TokenType.FROM, TokenType.EOF]


# -- M15: weak / unowned --------------------------------------------------


def test_weak_and_unowned_keywords():
    types = token_types("weak unowned")
    assert types == [TokenType.WEAK, TokenType.UNOWNED, TokenType.EOF]


def test_unexpected_character_raises_lex_error():
    with pytest.raises(LexError):
        tokenize("let x = @")


def test_new_keywords():
    types = token_types("while for in break continue")
    assert types == [
        TokenType.WHILE, TokenType.FOR, TokenType.IN,
        TokenType.BREAK, TokenType.CONTINUE, TokenType.EOF,
    ]


def test_dot_and_dotdot():
    assert token_types("0..10") == [TokenType.INT, TokenType.DOTDOT, TokenType.INT, TokenType.EOF]
    assert token_types("a.b") == [TokenType.IDENT, TokenType.DOT, TokenType.IDENT, TokenType.EOF]


def test_compound_assignment_operators():
    types = token_types("+= -= *= /= %=")
    assert types == [
        TokenType.PLUS_ASSIGN, TokenType.MINUS_ASSIGN, TokenType.STAR_ASSIGN,
        TokenType.SLASH_ASSIGN, TokenType.PERCENT_ASSIGN, TokenType.EOF,
    ]


def test_compute_keyword():
    assert token_types("compute") == [TokenType.COMPUTE, TokenType.EOF]


def test_async_keywords():
    types = token_types("async await spawn")
    assert types == [TokenType.ASYNC, TokenType.AWAIT, TokenType.SPAWN, TokenType.EOF]


def test_plain_string_has_no_interpolation_tokens():
    tokens = tokenize('"no interpolation here"')
    assert tokens[0].type == TokenType.STRING
    assert tokens[0].literal == "no interpolation here"


def test_string_interpolation_tokenizes_parts_and_expression():
    types = token_types('"hello ${name}!"')
    assert types == [
        TokenType.ISTRING_PART,
        TokenType.INTERP_START,
        TokenType.IDENT,
        TokenType.INTERP_END,
        TokenType.ISTRING_PART,
        TokenType.EOF,
    ]


def test_string_interpolation_part_literals():
    tokens = tokenize('"a${1}b"')
    parts = [t for t in tokens if t.type == TokenType.ISTRING_PART]
    assert [p.literal for p in parts] == ["a", "b"]


def test_multiple_interpolations_in_one_string():
    types = token_types('"${a}${b}"')
    assert types == [
        TokenType.ISTRING_PART,
        TokenType.INTERP_START, TokenType.IDENT, TokenType.INTERP_END,
        TokenType.ISTRING_PART,
        TokenType.INTERP_START, TokenType.IDENT, TokenType.INTERP_END,
        TokenType.ISTRING_PART,
        TokenType.EOF,
    ]


def test_interpolation_with_nested_map_literal_braces():
    # The '{' / '}' from the map literal must not be mistaken for the
    # interpolation's own closing brace.
    types = token_types('"${ {1: 2} }"')
    assert types.count(TokenType.INTERP_START) == 1
    assert types.count(TokenType.INTERP_END) == 1
    assert TokenType.LBRACE in types and TokenType.RBRACE in types


def test_unterminated_interpolation_raises_lex_error():
    with pytest.raises(LexError):
        tokenize('"hello ${name"')


@pytest.mark.parametrize(
    "source",
    [
        # Each of these reaches end-of-input *after* a trailing newline,
        # so the error's line number is one past the last line
        # `splitlines()` reports.
        'let x = "hello ${name\n',
        'let x = "unterminated\n',
        'println("a ${b\n\n',
        "/* unterminated\n",
        "\n",
    ],
)
def test_an_error_at_end_of_input_still_produces_a_diagnostic(source):
    """A raw `IndexError` is not a diagnostic.

    Five call sites each built their error's source line with
    `splitlines()[line - 1]`, guarded only against an *empty* source. A
    file ending in a newline has one fewer entry than its last line
    number, so an error reported at end-of-input crashed while
    constructing the message it was about to raise. `_line_text` is the
    one place that now clamps. Found by the corpus mutation fuzzer
    (`test_fuzz.py`) when M33's example joined the corpus.
    """
    try:
        tokenize(source)
    except LexError as exc:
        # Whatever it says, it is a LexError with a real message — which
        # is the property the fuzzer checks for every mutant.
        assert str(exc).strip()


def test_question_token():
    assert token_types("foo()?") == [
        TokenType.IDENT, TokenType.LPAREN, TokenType.RPAREN, TokenType.QUESTION, TokenType.EOF,
    ]


def test_arrow_token():
    types = token_types("def f() -> Int { }")
    assert TokenType.ARROW in types


def test_minus_is_not_confused_with_arrow():
    types = token_types("1 - 2")
    assert types == [TokenType.INT, TokenType.MINUS, TokenType.INT, TokenType.EOF]


def test_line_and_column_tracking():
    tokens = tokenize("let x\n  = 1")
    ident = tokens[1]
    assign = tokens[2]
    assert ident.line == 1
    assert assign.line == 2 and assign.column == 3


def test_optional_chain_dot_question():
    assert token_types("a.?b") == [TokenType.IDENT, TokenType.DOT_QUESTION, TokenType.IDENT, TokenType.EOF]


def test_nil_coalesce_double_question():
    assert token_types("a ?? b") == [
        TokenType.IDENT, TokenType.QUESTION_QUESTION, TokenType.IDENT, TokenType.EOF,
    ]


def test_try_operator_then_dot_access_is_unaffected_by_optional_chaining():
    # result?.field must still mean "unwrap the Result, then access a
    # field" (shipped since M7) — NOT optional chaining. See spec/03 for
    # why optional chaining is spelled '.?' instead of the colliding '?.'.
    assert token_types("foo()?.bar") == [
        TokenType.IDENT, TokenType.LPAREN, TokenType.RPAREN,
        TokenType.QUESTION, TokenType.DOT, TokenType.IDENT, TokenType.EOF,
    ]


def test_plain_dot_is_unaffected():
    assert token_types("a.b") == [TokenType.IDENT, TokenType.DOT, TokenType.IDENT, TokenType.EOF]


def test_and_or_tokenize_identically_to_symbol_forms():
    # `and`/`or` are additive synonyms for `&&`/`||` (both stay valid —
    # see docs/decisions.md's ADR). Same token types either way, so
    # every downstream stage (parser/infer/interpreter/llvm_codegen)
    # needs zero changes to support the word form.
    assert token_types("true and false") == token_types("true && false")
    assert token_types("true or false") == token_types("true || false")


def test_in_still_tokenizes_correctly_for_a_for_loop():
    assert token_types("for x in y") == [
        TokenType.FOR, TokenType.IDENT, TokenType.IN, TokenType.IDENT, TokenType.EOF,
    ]


def test_private_tokenizes_as_its_own_keyword():
    assert token_types("private health: Int") == [
        TokenType.PRIVATE, TokenType.IDENT, TokenType.COLON, TokenType.IDENT, TokenType.EOF,
    ]


# -- float exponents (the M39 audit's tracked defect) --------------------
#
# `1.0e300` was `error: expected ')'` — it lexed as `1.0` followed by the
# identifier `e300`. Omni had no exponent syntax at all and therefore no
# way to write a large float literal, which every systems language has.


@pytest.mark.parametrize(
    "source, value",
    [
        ("1.0e300", 1.0e300),
        ("2.5E-8", 2.5e-8),
        ("1.5e3", 1500.0),
        ("6.02214076e23", 6.02214076e23),
        ("1.0e+5", 100000.0),
        ("0.5e-1", 0.05),
    ],
)
def test_a_float_literal_may_carry_an_exponent(source, value):
    tokens = tokenize(source)
    assert tokens[0].type is TokenType.FLOAT
    assert tokens[0].literal == value
    assert tokens[0].lexeme == source


def test_the_fractional_part_is_still_required_before_an_exponent():
    """spec/01: `1e9` is not a Float literal, `1.0e9` is. C, Rust, Go and
    Python all accept the bare form and Omni deliberately does not —
    `Int` and `Float` never implicitly narrow into each other, so a
    literal that is a Float has to look like one. Refused with a message
    naming the fix, because `1e9` is exactly what a newcomer types."""
    with pytest.raises(LexError, match="write '1.0e9', not '1e9'"):
        tokenize("let x = 1e9")


def test_an_e_that_does_not_start_an_exponent_is_left_alone():
    """`1.0` followed by a name, not a malformed number: requiring a
    digit (after an optional sign) is what keeps an identifier beginning
    with `e` out of the literal."""
    tokens = tokenize("1.0 eight")
    assert [t.type for t in tokens[:2]] == [TokenType.FLOAT, TokenType.IDENT]
    assert tokens[1].lexeme == "eight"


def test_a_float_literal_too_large_to_represent_is_refused():
    """`1.0e400` is `inf` as an IEEE double. A literal the source wrote
    out and that cannot be held is the same class of mistake M39 refused
    for integers (ADR #45), and is refused the same way."""
    with pytest.raises(LexError, match="too large to represent"):
        tokenize("let x = 1.0e400")
