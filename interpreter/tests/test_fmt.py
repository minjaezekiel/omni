"""`omni fmt` — the formatter, and the three properties that make it safe.

A formatter is only worth having if you can stop reading its output.
That trust comes from properties checked over the **whole repository**,
not from a handful of hand-written before/after pairs:

1. *Meaning is preserved* — re-parsing the output gives an AST equal to
   the input's. A formatter that changes what a program does is a
   miscompiler with a friendly name.
2. *It is a fixed point* — formatting twice changes nothing the second
   time, so `omni fmt --check` cannot oscillate in CI.
3. *Nothing is lost* — every comment survives. The lexer throws
   comments away before the parser sees them, so this is the property
   that an AST pretty-printer gets wrong by default; `std/json.om`
   opens with twenty-four lines of design prose that a naive formatter
   would silently delete.

The single-construct tests below are not a style gallery. Each one is a
bug this formatter actually had, found by property 1 on the corpus: the
spelling of an operator or a keyword that round-tripped into a
*different program*. They are here so it cannot come back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.errors import OmniError
from omnilang.fmt import format_source
from omnilang.lexer import tokenize, tokenize_with_comments
from omnilang.parser import Parser

ROOT = Path(__file__).resolve().parents[2]


def _parse(source: str, path: Path | None = None):
    """One file's AST, with imports recorded rather than followed.

    `parse_program` splices every imported file in, so comparing two of
    those would compare `std/os.om` *plus* `std/os/path.om` and happily
    agree while the formatter pasted one into the other. `parse_module`
    is the unit the formatter actually writes.
    """
    parser = Parser(tokenize(source), source, file_path=path)
    module = parser.parse_module()
    return module.statements, module.imports


def _corpus() -> list[Path]:
    patterns = (
        "examples/**/*.om",
        "std/**/*.om",
        "interpreter/stress/*.om",
        "interpreter/benchmarks/**/*.om",
        "compiler/omnic/*.om",
    )
    found = sorted({p for pat in patterns for p in ROOT.glob(pat)})
    assert found, "no .om files found — the corpus glob is wrong"
    return found


def _parseable() -> list[Path]:
    """Corpus files that parse today.

    `examples/errors/` holds fixtures that are *meant* to fail, and some
    fail at parse rather than at type-check. A file with no AST is not
    the formatter's business, so it is skipped rather than xfailed.
    """
    out = []
    for path in _corpus():
        try:
            _parse(path.read_text(encoding="utf-8"), path)
        except OmniError:
            continue
        out.append(path)
    return out


CORPUS = _parseable()


def _id(path: Path) -> str:
    return str(path.relative_to(ROOT))


@pytest.mark.parametrize("path", CORPUS, ids=_id)
def test_formatting_preserves_the_program(path: Path):
    """Property 1, the one that matters."""
    source = path.read_text(encoding="utf-8")
    assert _parse(format_source(source, path), path) == _parse(source, path)


@pytest.mark.parametrize("path", CORPUS, ids=_id)
def test_formatting_is_a_fixed_point(path: Path):
    """Property 2 — `--check` in CI would otherwise never settle."""
    once = format_source(path.read_text(encoding="utf-8"), path)
    assert format_source(once, path) == once


@pytest.mark.parametrize("path", CORPUS, ids=_id)
def test_formatting_keeps_every_comment(path: Path):
    """Property 3 — the one an AST pretty-printer fails by default."""
    source = path.read_text(encoding="utf-8")
    before = len(tokenize_with_comments(source)[1])
    after = len(tokenize_with_comments(format_source(source, path))[1])
    assert after >= before, f"{before - after} comment(s) deleted"


# -- the round-trips that were wrong ------------------------------------
#
# Each of these printed something that re-parsed as a *different*
# program. They are the reason property 1 is checked over the corpus
# rather than asserted over samples.


def test_an_optional_chain_keeps_its_own_spelling():
    """`a.?b`, not `a?.b`.

    Omni puts the `?` after the dot. Printing it the other way round is
    still valid Omni -- which is what makes it dangerous: `a?.b` parses
    as `(a?).b`, a `TryExpr` inside a `MemberExpr`, and the mistake
    shows up as behaviour rather than as a syntax error.
    """
    source = "class Box { value: Int }\nlet b = Box { value: 5 }\nprintln(b.?value)\n"
    assert ".?value" in format_source(source)
    assert _parse(format_source(source)) == _parse(source)


def test_an_empty_map_literal_is_braces():
    """`{}`, not `{:}` -- the latter is not Omni at all."""
    source = "def empty() -> Map<String, Int> {\n    return {}\n}\nprintln(empty())\n"
    assert _parse(format_source(source)) == _parse(source)


def test_a_catch_all_arm_has_no_case_keyword():
    """`else =>`, not `case else =>`.

    `Parser._match_arm` consumes `ELSE` directly, so the `case` belongs
    only to a variant pattern.
    """
    source = (
        "enum Shape {\n    Circle(Int),\n    Square(Int)\n}\n\n"
        "def name(s: Shape) -> String {\n"
        "    match s {\n        case Circle(r) => return \"circle\"\n"
        "        else => return \"other\"\n    }\n}\n"
        "println(name(Circle(1)))\n"
    )
    formatted = format_source(source)
    assert "case else" not in formatted
    assert _parse(formatted) == _parse(source)


def test_a_compute_modifier_keeps_its_def():
    """`compute(pure) def f()`, not `compute(pure) f()`."""
    source = "compute(pure) def square(n: Int) -> Int {\n    return n * n\n}\nprintln(square(3))\n"
    assert "compute(pure) def square" in format_source(source)
    assert _parse(format_source(source)) == _parse(source)


# -- comment placement ---------------------------------------------------


def test_a_trailing_comment_stays_on_its_line():
    source = "let x = 1  // why one\nlet y = 2\n"
    formatted = format_source(source)
    line = next(l for l in formatted.splitlines() if l.startswith("let x"))
    assert "// why one" in line


def test_a_leading_comment_stays_above_what_it_describes():
    source = "// describes x\nlet x = 1\n"
    lines = format_source(source).splitlines()
    assert lines[0] == "// describes x"
    assert lines[1].startswith("let x")


def test_a_dollar_sign_in_a_string_is_escaped():
    """Otherwise the output opens an interpolation the input did not."""
    source = 'let price = "costs $5"\nprintln(price)\n'
    assert _parse(format_source(source)) == _parse(source)


# -- the CLI -------------------------------------------------------------


def test_check_reports_without_writing(tmp_path, capsys):
    from omnilang.cli import cmd_fmt

    target = tmp_path / "m.om"
    target.write_text("let  x=1\n", encoding="utf-8")
    before = target.read_text(encoding="utf-8")

    assert cmd_fmt([str(target)], check=True) == 1
    assert target.read_text(encoding="utf-8") == before, "--check must not write"

    assert cmd_fmt([str(target)]) == 0
    assert target.read_text(encoding="utf-8") == "let x = 1\n"
    assert cmd_fmt([str(target)], check=True) == 0, "already formatted"


def test_a_file_that_does_not_parse_is_left_alone(tmp_path):
    from omnilang.cli import cmd_fmt

    target = tmp_path / "broken.om"
    target.write_text("def (((\n", encoding="utf-8")
    assert cmd_fmt([str(target)]) == 1
    assert target.read_text(encoding="utf-8") == "def (((\n"


def test_a_directory_is_walked(tmp_path):
    from omnilang.cli import cmd_fmt

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.om").write_text("let  a=1\n", encoding="utf-8")
    (tmp_path / "b.om").write_text("let  b=2\n", encoding="utf-8")
    assert cmd_fmt([str(tmp_path)]) == 0
    assert (tmp_path / "pkg" / "a.om").read_text(encoding="utf-8") == "let a = 1\n"
    assert (tmp_path / "b.om").read_text(encoding="utf-8") == "let b = 2\n"


# -- what the AST throws away -----------------------------------------
#
# Each of these is a thing the parser desugars or normalises away, and
# each was found by formatting the tree and reading the diff. They all
# pass the three properties above -- same AST, idempotent, comments
# kept -- which is exactly why they need tests of their own: "the
# program did not change" does not mean "the code did not change".


def test_redundant_parentheses_are_kept():
    """`s ^ (s << 13)` -- correct without them, unreadable without them."""
    source = "var s = 1\ns = s ^ (s << 13)\nprintln(s)\n"
    assert format_source(source) == source


def test_a_comparison_keeps_the_parentheses_around_its_operands():
    source = "let a = 1\nlet b = -1\nprintln((a < 0) != (b < 0))\n"
    assert format_source(source) == source


def test_a_hex_literal_stays_hexadecimal():
    """`0x100000001b3` is an FNV prime; `1099511628211` is a number."""
    source = "let prime = 0x100000001b3\nprintln(prime)\n"
    assert format_source(source) == source


def test_compound_assignment_is_not_expanded():
    """`total += 1`, not the `total = total + 1` the AST holds."""
    source = "var total = 0\ntotal += 1\ntotal <<= 2\nprintln(total)\n"
    assert format_source(source) == source


def test_the_optional_shorthand_survives():
    """`Target?`, not the `Option<Target>` the parser desugars it to."""
    source = (
        "ref class Target { id: Int }\n"
        "ref class Holder { weak target: Target? }\n"
        "println(1)\n"
    )
    assert format_source(source) == source


def test_a_multi_line_string_stays_multi_line():
    source = 'let s = "\n    line one\n    line two\n"\nprintln(s)\n'
    assert format_source(source) == source


def test_a_collection_keeps_the_grouping_it_was_written_with():
    source = "let k: Array<Int> = [\n    1, 2, 3,\n    4, 5, 6,\n]\nprintln(k[0])\n"
    assert format_source(source) == source


def test_a_collection_without_a_trailing_comma_does_not_gain_one():
    source = "let k: Array<Int> = [\n    1, 2,\n    3, 4\n]\nprintln(k[0])\n"
    assert format_source(source) == source


def test_a_one_line_class_stays_on_one_line():
    source = "class Point { x: Int, y: Int }\nprintln(Point { x: 1, y: 2 }.x)\n"
    assert format_source(source) == source


def test_a_one_line_enum_stays_on_one_line():
    source = "enum Tree { Leaf(Int), Node(Array<Tree>) }\nprintln(1)\n"
    assert format_source(source) == source


def test_a_guard_clause_keeps_its_trailing_comment():
    """The comment is past the `}`, so the one-line form still works."""
    source = 'def f(n: Int) -> Int {\n    if n == 0 { return 1 }  // the base case\n    return n\n}\nprintln(f(0))\n'
    assert format_source(source) == source


def test_a_trailing_comment_keeps_the_column_it_was_aligned_to():
    source = "let a = 1\nprintln(a)       // why\nprintln(a + 1)   // and why\n"
    assert format_source(source) == source


def test_a_detached_header_comment_keeps_the_blank_line_under_it():
    source = "// a file header, not a doc comment\n\nlet x = 1\nprintln(x)\n"
    assert format_source(source) == source


def test_a_doc_comment_keeps_the_blank_line_above_it():
    source = "let x = 1\n\n// what the next one is for\nlet y = 2\nprintln(x + y)\n"
    assert format_source(source) == source


def test_a_comment_above_a_class_member_stays_above_it():
    """Members had no recorded position, so every one of these used to
    fall through into the body of the first method."""
    source = (
        "class Counter {\n"
        "    // what this counts\n"
        "    total: Int\n"
        "    // and how it reads back\n"
        "    def read() -> Int { return self.total }\n"
        "}\n"
        "println(Counter { total: 1 }.read())\n"
    )
    assert format_source(source) == source


def test_a_long_operator_chain_is_wrapped_at_the_loosest_operator():
    source = (
        "let alpha = 100000\n"
        "let total = " + " + ".join(["alpha"] * 14) + "\n"
        "println(total)\n"
    )
    out = format_source(source)
    assert "\n    + alpha" in out, out
    assert max(len(line) for line in out.splitlines()) <= 88, out
    assert _parse(out) == _parse(source)
