"""M41 — bitwise operators, shifts, and modular arithmetic.

Two things are worth holding still here, and neither is "does `&` work".

**Precedence.** C put `&`/`^`/`|` below `==`, so `flags & MASK == 0`
silently means `flags & (MASK == 0)` there — the language's best-known
precedence mistake, and one that compiles. Omni follows Python and Rust
instead, and the parse tree is asserted directly rather than inferred
from a result that might be right by coincidence.

**Width.** A Python `int` has none, so every one of these runs through
*both* runtimes: `~x` on a `UInt8` is 8 bits of two's complement in a
compiled binary, and the tree-walker has to be told that by the static
type or it answers at unbounded width. That is the same gap M40 closed
for arithmetic, reopened by every new operator.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile

import pytest

from omnilang.errors import LexError, OmniTypeError
from omnilang.lexer import tokenize
from omnilang.parser import parse
from omnilang.tokens import TokenType

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _both_runtimes(body: str) -> str:
    """Run `body` under `omni run` and as a compiled binary, assert the
    two agree byte for byte, and return what they printed."""
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "b.om"
        path.write_text(body)
        interpreted = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                "run",
                str(path),
            ],
            capture_output=True,
            text=True,
            cwd=str(ROOT / "interpreter"),
        )
        assert interpreted.returncode == 0, interpreted.stderr

        from omnilang.cli import main as omni_main

        binary = pathlib.Path(tmp) / "b"
        assert omni_main(["build", str(path), "-o", str(binary)]) == 0
        native = subprocess.run([str(binary)], capture_output=True, text=True)
        assert native.returncode == 0, native.stderr

        assert native.stdout == interpreted.stdout, (
            f"the two runtimes disagree:\n"
            f"  omni run: {interpreted.stdout!r}\n"
            f"  native:   {native.stdout!r}"
        )
        return native.stdout


# -- literals ---------------------------------------------------------------


@pytest.mark.parametrize(
    "source, value",
    [
        ("0xFF", 255),
        ("0XdeadBEEF", 3735928559),
        ("0b1010_0110", 166),
        ("0o755", 493),
        ("1_000_000", 1000000),
        ("0x7fff_ffff_ffff_ffff", 2**63 - 1),
    ],
)
def test_a_non_decimal_literal_is_an_ordinary_int(source, value):
    """The base is notation, not a type: `0xFF == 255`, and there is no
    second integer family to convert between."""
    token = tokenize(source)[0]
    assert token.type is TokenType.INT
    assert token.literal == value


@pytest.mark.parametrize("source", ["0x", "0b", "0o", "0b2"])
def test_a_radix_prefix_with_no_digits_is_refused(source):
    with pytest.raises(LexError, match="needs at least one"):
        tokenize(source)


# -- precedence -------------------------------------------------------------


def test_bitwise_binds_tighter_than_comparison_unlike_c():
    """The whole reason this tier sits where it does. In C this parses
    as `flags & (MASK == 0)` and compiles."""
    stmt = parse("let a = flags & MASK != 0").statements[0]
    assert stmt.value.op == "!="
    assert stmt.value.left.op == "&"


@pytest.mark.parametrize(
    "source, outer, inner",
    [
        ("x | y & z", "|", "&"),
        ("x ^ y & z", "^", "&"),
        ("x | y ^ z", "|", "^"),
        # Shifts above `+`, so `1 << n - 1` is the mask you meant.
        ("1 << n - 1", "<<", "-"),
        ("a + b << 2", "<<", "+"),
    ],
)
def test_the_tiers_nest_in_pythons_order(source, outer, inner):
    value = parse(f"let a = {source}").statements[0].value
    assert value.op == outer
    nested = [side for side in (value.left, value.right) if getattr(side, "op", None) == inner]
    assert nested, f"{source} did not nest a '{inner}' under the '{outer}'"


def test_nested_generics_still_parse_with_a_shift_token_in_the_lexer():
    """`Box<Box<Int>>` lexes its tail as one `>>`. The parser splits it,
    which is the answer C++11, Rust, Java and C# all landed on — a lexer
    that special-cased `>>` would break `a >> b` everywhere else."""
    assert (
        _both_runtimes(
            "class Box<T> { value: T }\n"
            "let b: Box<Box<Int>> = Box { value: Box { value: 7 } }\n"
            "println(b.value.value)\n"
            "println(64 >> 3)\n"
        )
        == "7\n8\n"
    )


# -- semantics, in both runtimes --------------------------------------------


def test_the_operators_agree_across_runtimes():
    assert _both_runtimes(
        "println(0b1100 & 0b1010)\n"
        "println(0b1100 | 0b1010)\n"
        "println(0b1100 ^ 0b1010)\n"
        "println(~0)\n"
        "println(~5)\n"
        "println(1 << 10)\n"
        "println(1024 >> 3)\n"
    ) == "8\n14\n6\n-1\n-6\n1024\n128\n"


def test_shift_right_follows_the_operands_own_signedness():
    """Arithmetic for a signed type, logical for an unsigned one —
    decided by the operand's type, exactly as `<` already is."""
    assert _both_runtimes(
        "println(0 - 16 >> 2)\n"
        "let u: UInt8 = 0b1000_0000\n"
        "println(u >> 4)\n"
        "let s: Int8 = 0 - 128\n"
        "println(s >> 4)\n"
    ) == "-4\n8\n-8\n"


def test_a_shift_at_or_past_the_width_moves_every_bit_out():
    """Defined, not undefined. C leaves this UB and Rust panics; the
    answer here is 0 — or the sign fill for an arithmetic `>>` — because
    that is what shifting every bit out of a fixed width means.

    `hash >> (64 - k)` with `k == 0` is the ordinary code this protects.
    A hash is a `UInt64`, so its fill is zero and the answer is the top
    zero bits — zero — where C has undefined behaviour. The signed case
    fills with the sign instead, which is the same rule and why the two
    lines below differ."""
    assert _both_runtimes(
        "println(1 << 64)\n"
        "println(1 << 200)\n"
        "println(0 - 1 >> 64)\n"
        "def top(h: UInt64, k: UInt64) -> UInt64 { return h >> (64 - k) }\n"
        "let all_ones: UInt64 = 0xFFFF_FFFF_FFFF_FFFF\n"
        "println(top(all_ones, 0))\n"
        "println(top(all_ones, 4))\n"
    ) == "0\n0\n-1\n0\n15\n"


def test_bitwise_on_a_sized_type_stays_at_that_width():
    """`~` at 8 bits is not `~` at 64 bits truncated — the interpreter
    has to read the static type, or it answers at Python's unbounded
    width and the two runtimes part company."""
    assert _both_runtimes(
        "let b: UInt8 = 0b1010_1010\n"
        "println(~b)\n"
        "println(b & 0x0F)\n"
        "println(b << 1)\n"
        "let i: Int8 = 0b0101_0101\n"
        "println(~i)\n"
    ) == "85\n10\n84\n-86\n"


def test_an_integer_literal_adopts_the_other_operands_width():
    """M17 keeps its rule — `Int8 + Int16` is still an error — but a
    literal has no width until the context gives it one, exactly as in
    Rust. Without this the sized types cannot be used for the bit work
    they exist to serve."""
    assert _both_runtimes(
        "let b: UInt8 = 200\nprintln(b + 55)\n"
        "let f: UInt64 = 0xFF00\nprintln(f & 0x0F00)\n"
    ) == "255\n3840\n"


def test_a_literal_that_does_not_fit_the_adopted_width_is_refused():
    from omnilang.cli import _parse
    from omnilang.infer import TypeChecker

    source = "let b: UInt8 = 200\nprintln(b + 300)\n"
    program, positions = _parse(source, pathlib.Path("t.om"))
    with pytest.raises(OmniTypeError, match=r"300 doesn't fit in UInt8"):
        TypeChecker().check_program(program, positions, source)


def test_compound_assignment_covers_every_bitwise_operator():
    assert _both_runtimes(
        "var x = 0b1111\n"
        "x &= 0b1010\nprintln(x)\n"
        "x |= 0b0001\nprintln(x)\n"
        "x ^= 0b1000\nprintln(x)\n"
        "x <<= 2\nprintln(x)\n"
        "x >>= 1\nprintln(x)\n"
    ) == "10\n11\n3\n12\n6\n"


# -- what it unlocks --------------------------------------------------------


def test_xorshift64_matches_a_reference_implementation():
    """A real PRNG, in pure Omni, with no wrapping helpers: bits shifted
    out of a fixed width are simply gone, which is what makes shifts
    total. The expected values come from the reference algorithm, not
    from running Omni and recording what it said."""
    mask = (1 << 64) - 1
    state = 0x243F6A8885A308D3
    expected = []
    for _ in range(4):
        state ^= (state << 13) & mask
        state ^= state >> 7
        state ^= (state << 17) & mask
        expected.append(state & mask)

    assert _both_runtimes(
        "def xorshift(x: UInt64) -> UInt64 {\n"
        "    var s = x\n"
        "    s = s ^ (s << 13)\n"
        "    s = s ^ (s >> 7)\n"
        "    s = s ^ (s << 17)\n"
        "    return s\n"
        "}\n"
        "var state: UInt64 = 0x243F6A8885A308D3\n"
        "var i = 0\n"
        "while i < 4 {\n"
        "    state = xorshift(state)\n"
        "    println(state)\n"
        "    i = i + 1\n"
        "}\n"
    ) == "".join(f"{v}\n" for v in expected)


def test_wrapping_arithmetic_is_modular_where_the_operators_panic():
    """Omni's `+`/`-`/`*` panic on overflow because a wrapped sum is a
    wrong number. A multiplicative hash is the case where wrapping *is*
    the definition, so it gets named functions rather than an operator —
    wrapping is rare and load-bearing, and it should read as itself."""
    assert _both_runtimes(
        "println(wrapping_add(9223372036854775807, 1))\n"
        "println(wrapping_mul(9223372036854775807, 2))\n"
        "let a: UInt8 = 200\nlet b: UInt8 = 100\n"
        "println(wrapping_add(a, b))\n"
        "println(wrapping_sub(a, b))\n"
    ) == "-9223372036854775808\n-2\n44\n100\n"


def test_the_checked_operators_still_panic_where_wrapping_would_not():
    """The pair that makes the distinction real: same numbers, same
    width, and the modular spelling is the one you had to ask for.

    `wrapping_add(MAX, 1)` answers; `MAX + 1` stops the program — in
    *both* runtimes, with the same words and the same exit code."""
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "o.om"
        path.write_text("println(9223372036854775807 + 1)\n")
        interpreted = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                "run",
                str(path),
            ],
            capture_output=True,
            text=True,
            cwd=str(ROOT / "interpreter"),
        )
        from omnilang.cli import main as omni_main

        binary = pathlib.Path(tmp) / "o"
        assert omni_main(["build", str(path), "-o", str(binary)]) == 0
        native = subprocess.run([str(binary)], capture_output=True, text=True)

    assert "overflow in '+'" in interpreted.stderr
    assert native.stderr == interpreted.stderr
    assert native.returncode == interpreted.returncode == 1


def test_a_negative_shift_amount_panics_in_both_runtimes():
    """A shift at or past the width is defined; a *negative* count has
    no defined answer at any width, so it stops the program — the same
    standing a negative array index has. Not an `examples/errors/` case:
    that directory is for diagnostics `omni check` produces, and this
    one is only knowable at runtime."""
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "n.om"
        path.write_text("let places = 0 - 3\nprintln(1 << places)\n")
        interpreted = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                "run",
                str(path),
            ],
            capture_output=True,
            text=True,
            cwd=str(ROOT / "interpreter"),
        )
        from omnilang.cli import main as omni_main

        binary = pathlib.Path(tmp) / "n"
        assert omni_main(["build", str(path), "-o", str(binary)]) == 0
        native = subprocess.run([str(binary)], capture_output=True, text=True)

    assert "negative shift amount -3" in interpreted.stderr
    assert native.stderr == interpreted.stderr
    assert native.returncode == interpreted.returncode == 1
