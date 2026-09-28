"""M37 — the regex engine, which is written in Omni (`std/regex.om`).

The engine has no Python in it, so these tests drive it the way a
program would: compile a small Omni driver that imports the module and
prints what it found. Every case is checked through **both** runtimes —
that is not redundant here the way it would be for a builtin, because
the point of writing the engine in Omni is that the tree-walker and the
compiled binary execute the same source, and a difference between them
would be a bug in the *language*, not in the engine.

The semantic reference is Python's `re`: leftmost-first with greedy
quantifiers, the same semantics Perl, Go and Rust give. The exhaustive
comparison lives in `stress/regex_sweep.py` (4836 cases, both runtimes);
what is here is the behaviour worth naming individually.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _run(body: str, *, native: bool) -> str:
    """Run `body` with `std/regex.om` imported, through one runtime."""
    source = 'import "std/regex.om"\n\n' + body
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "driver.om"
        path.write_text(source)
        from omnilang.cli import main as omni_main

        if native:
            binary = pathlib.Path(tmp) / "driver"
            assert omni_main(["build", str(path), "-o", str(binary)]) == 0
            done = subprocess.run([str(binary)], capture_output=True, text=True)
        else:
            done = subprocess.run(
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
        assert done.returncode == 0, done.stderr
        return done.stdout


#: Both runtimes, for every test below. `omni run` is fast; the native
#: path pays a compile per case, which is why the exhaustive sweep lives
#: in `stress/` and only the named behaviours are here.
RUNTIMES = pytest.mark.parametrize("native", (False, True), ids=("interpreted", "native"))


def _find_all(pattern: str, subject: str, *, native: bool) -> str:
    escaped = pattern.replace("\\", "\\\\").replace('"', '\\"')
    return _run(
        f'match regex("{escaped}") {{\n'
        f'    case Ok(re) => println(regex_find_all(re, "{subject}"))\n'
        f"    case Err(e) => println(e)\n"
        f"}}\n",
        native=native,
    )


# -- the semantics ---------------------------------------------------------


@RUNTIMES
@pytest.mark.parametrize(
    "pattern, subject, expected",
    [
        ("a+b", "xxaaab yy", '["aaab"]'),
        ("[0-9]+", "a1 bb22 ccc333", '["1", "22", "333"]'),
        ("colou?r", "color and colour", '["color", "colour"]'),
        ("(ab)+", "ababab c", '["ababab"]'),
        ("[^ ]+", "one two", '["one", "two"]'),
        (r"\d+\.\d+", "pi is 3.14159 ok", '["3.14159"]'),
        (r"\w+", "a_b1 c!", '["a_b1", "c"]'),
        # `*` on an empty match: one before and one after the `b`, which
        # is what Python's `re.findall` gives for the same reason.
        ("a*", "b", '["", ""]'),
        ("[a-c][x-z]", "ax by cq dz", '["ax", "by"]'),
    ],
)
def test_find_all_matches_python_re(pattern, subject, expected, native):
    assert _find_all(pattern, subject, native=native) == expected + "\n"


@RUNTIMES
def test_alternation_is_leftmost_first_not_longest(native):
    """`a|ab` finds "a" and `ab|a` finds "ab" — the pattern's own branch
    order decides, which is Perl/Python/Go/Rust semantics and *not*
    POSIX leftmost-longest. The Pike VM gets it from thread priority."""
    assert _find_all("a|ab", "ab", native=native) == '["a"]\n'
    assert _find_all("ab|a", "ab", native=native) == '["ab"]\n'


@RUNTIMES
def test_anchors_bind_the_whole_subject(native):
    out = _run(
        'match regex("^[a-z_][a-z0-9_]*$") {\n'
        "    case Ok(re) => {\n"
        '        println(regex_match(re, "user_name2"))\n'
        '        println(regex_match(re, "2user"))\n'
        '        println(regex_match(re, "user name"))\n'
        "    }\n"
        '    case Err(e) => println(e)\n'
        "}\n",
        native=native,
    )
    assert out == "true\nfalse\nfalse\n"


@RUNTIMES
def test_dot_does_not_match_a_newline(native):
    """The one case the differential sweep cannot carry, because its
    records are line-based."""
    out = _run(
        'match regex("a.b") {\n'
        "    case Ok(re) => {\n"
        '        println(regex_match(re, "axb"))\n'
        '        println(regex_match(re, "a\\nb"))\n'
        "    }\n"
        '    case Err(e) => println(e)\n'
        "}\n",
        native=native,
    )
    assert out == "true\nfalse\n"


@RUNTIMES
def test_replace_and_split(native):
    out = _run(
        'match regex(" +") {\n'
        "    case Ok(re) => {\n"
        '        println(regex_replace(re, "one   two three", "_"))\n'
        '        println(regex_split(re, "one   two three"))\n'
        "    }\n"
        '    case Err(e) => println(e)\n'
        "}\n",
        native=native,
    )
    assert out == 'one_two_three\n["one", "two", "three"]\n'


# -- the guarantee ---------------------------------------------------------


@RUNTIMES
def test_a_catastrophic_backtracking_pattern_returns_immediately(native):
    """`(a+)+b` is the canonical ReDoS pattern: a backtracking engine
    takes exponential time in the length of the subject, and Python's
    own `re` needs roughly a third of a second for **22** characters.

    A Thompson simulation visits each program counter at most once per
    input position, so 2000 characters is 2000 steps. This test is the
    linear-time guarantee, stated as something that can fail: with a
    backtracking engine underneath it would not finish this decade.
    """
    out = _run(
        'match regex("(a+)+b") {\n'
        "    case Ok(re) => {\n"
        '        println(regex_match(re, repeat("a", 2000)))\n'
        '        println(regex_match(re, repeat("a", 2000) + "b"))\n'
        "    }\n"
        '    case Err(e) => println(e)\n'
        "}\n",
        native=native,
    )
    assert out == "false\ntrue\n"


# -- invalid patterns are a Result, never a panic --------------------------


@RUNTIMES
@pytest.mark.parametrize(
    "pattern, fragment",
    [
        ("a(", "missing ')'"),
        ("[unterminated", "missing ']'"),
        ("*a", "has nothing to repeat"),
        ("a)", "unexpected ')'"),
        ("[z-a]", "out of order"),
        ("a\\", "trailing"),
    ],
)
def test_an_invalid_pattern_is_an_error_value(pattern, fragment, native):
    escaped = pattern.replace("\\", "\\\\").replace('"', '\\"')
    out = _run(
        f'match regex("{escaped}") {{\n'
        f'    case Ok(re) => println("unexpectedly valid")\n'
        f"    case Err(e) => println(e)\n"
        f"}}\n",
        native=native,
    )
    assert fragment in out, out


# -- the module is reachable by name ---------------------------------------


def test_the_standard_library_resolves_from_anywhere():
    """`import "std/regex.om"` is not relative to the importing file —
    it resolves against the Omni installation, so a program in any
    directory reaches the same module."""
    from omnilang.parser import OMNI_HOME

    assert (OMNI_HOME / "std" / "regex.om").exists()
    with tempfile.TemporaryDirectory() as tmp:
        far = pathlib.Path(tmp) / "nested" / "deeper"
        far.mkdir(parents=True)
        path = far / "p.om"
        path.write_text(
            'import "std/regex.om"\n'
            'match regex("x+") {\n'
            '    case Ok(re) => println(regex_find_all(re, "axxb"))\n'
            "    case Err(e) => println(e)\n"
            "}\n"
        )
        from omnilang.cli import main as omni_main

        done = subprocess.run(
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
        assert done.returncode == 0, done.stderr
        assert done.stdout == '["xx"]\n'
