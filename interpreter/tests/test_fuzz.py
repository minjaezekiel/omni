"""Fuzz testing for the lexer/parser -- a robustness stress pass done
before Phase C (not a performance stress pass: Omni runs on Python
underneath either way right now, so throughput numbers wouldn't be
actionable; what's worth checking is that malformed/pathological input
always fails *cleanly*).

Goal: `tokenize()`/`Parser.parse_program()` must always either succeed,
or raise a clean `OmniError` subclass (`LexError`/`ParseError`) -- never
an unrelated Python exception (`IndexError`, `RecursionError`, ...)
leaking through, and never hang. This directly parallels the two real
bugs found while pushing the self-hosted compiler on a large input
during Phase B's bootstrap.sh work (a Python recursion-limit ceiling
and a scope-blind identifier collision) -- both only surfaced under
real, large, structurally unusual input, not from more small unit
tests. See spec/10-self-hosting.md.

Every fuzz case here uses a fixed seed, so any failure found is
immediately reproducible for a fix rather than a one-off flake.
"""

from __future__ import annotations

import random
import string
from pathlib import Path

import pytest

from omnilang.errors import OmniError
from omnilang.lexer import tokenize
from omnilang.parser import Parser

EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"
EXAMPLE_PATHS = sorted(EXAMPLES_DIR.glob("*.om"))

SEED = 20260723  # fixed -- any failure this finds must be reproducible
MUTANTS_PER_SEED_FILE = 200
RANDOM_STRING_COUNT = 500
RANDOM_STRING_MAX_LEN = 400

# Punctuation/operators/quotes/braces/backslashes, plus a handful of
# non-ASCII code points (via \N escapes, not literal source bytes, to
# avoid any editor/encoding round-trip surprises) -- the interesting
# lexer/parser bugs live in the symbol soup, not the identifiers, so
# this alphabet is deliberately not just alphanumeric.
NON_ASCII_SAMPLE = "αβγ日本語\U0001f642"
FUZZ_ALPHABET = (
    string.ascii_letters
    + string.digits
    + " \t\n"
    + "+-*/%<>=!&|^~.,;:()[]{}\"'\\_$?@#"
    + NON_ASCII_SAMPLE
)


def _lex_and_parse(source: str) -> None:
    """The same lex-then-parse pipeline `cli.py`'s `_parse` uses, minus
    `file_path` -- so an `import "..."` in fuzzed input hits parser.py's
    `_resolve_target_path` "no file path was given" branch and raises a
    clean `ParseError`, instead of touching the filesystem."""
    tokens = tokenize(source)
    Parser(tokens, source).parse_program()


def _assert_fails_cleanly_or_succeeds(source: str) -> None:
    try:
        _lex_and_parse(source)
    except OmniError:
        return  # a clean, typed diagnostic is a perfectly fine outcome
    except RecursionError:
        pytest.fail(
            "a raw RecursionError leaked out of lex/parse instead of a "
            f"clean OmniError, for source (len={len(source)}): "
            f"{source[:200]!r}..."
        )
    # any other exception type is left to propagate and fail the test --
    # that's the actual bug this fuzzer exists to catch


def _mutate(source: str, rng: random.Random, intensity: int) -> str:
    chars = list(source)
    for _ in range(intensity):
        if not chars:
            chars = [rng.choice(FUZZ_ALPHABET)]
            continue
        op = rng.choice(["flip", "delete", "insert", "duplicate", "truncate"])
        i = rng.randrange(len(chars))
        if op == "flip":
            chars[i] = rng.choice(FUZZ_ALPHABET)
        elif op == "delete":
            del chars[i]
        elif op == "insert":
            chars.insert(i, rng.choice(FUZZ_ALPHABET))
        elif op == "duplicate":
            chars.insert(i, chars[i])
        elif op == "truncate":
            chars = chars[:i]
    return "".join(chars)


@pytest.mark.parametrize(
    "example_path", EXAMPLE_PATHS, ids=[p.name for p in EXAMPLE_PATHS]
)
def test_corpus_mutation_fuzzing_never_leaks_a_raw_exception(example_path: Path):
    seed_source = example_path.read_text()
    rng = random.Random(SEED)
    for i in range(MUTANTS_PER_SEED_FILE):
        intensity = 1 + (i % 20)
        mutant = _mutate(seed_source, rng, intensity)
        _assert_fails_cleanly_or_succeeds(mutant)


def test_pure_random_fuzzing_never_leaks_a_raw_exception():
    rng = random.Random(SEED + 1)
    for _ in range(RANDOM_STRING_COUNT):
        length = rng.randrange(0, RANDOM_STRING_MAX_LEN)
        source = "".join(rng.choice(FUZZ_ALPHABET) for _ in range(length))
        _assert_fails_cleanly_or_succeeds(source)


@pytest.mark.parametrize("opener,closer", [("(", ")"), ("[", "]"), ("{", "}")])
def test_deeply_nested_brackets_do_not_leak_a_raw_recursion_error(opener, closer):
    depth = 3000
    source = "let x = " + opener * depth + "1" + closer * depth
    _assert_fails_cleanly_or_succeeds(source)


def test_deeply_nested_if_blocks_do_not_leak_a_raw_recursion_error():
    depth = 2000
    source = "if true {\n" * depth + "let x = 1\n" + "}\n" * depth
    _assert_fails_cleanly_or_succeeds(source)


def test_deeply_nested_unary_minus_does_not_leak_a_raw_recursion_error():
    depth = 3000
    source = "let x = " + "-" * depth + "1"
    _assert_fails_cleanly_or_succeeds(source)
