"""`omni test` — the `test "..." { }` block and the runner over it.

A test block is lowered to a zero-argument `FunctionDecl` under an
unspellable name (`Parser._test_decl`), so the interesting claims are
that the lowering is invisible from the outside: both runtimes run the
bodies, the formatter prints the source spelling back, and `omni run`
does not execute them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from omnilang.cli import main as omni_main
from omnilang.errors import OmniError
from omnilang.fmt import format_source
from omnilang.lexer import tokenize
from omnilang.parser import Parser

INTERPRETER = Path(__file__).resolve().parents[1]

SUITE = (
    'def add(a: Int, b: Int) -> Int { return a + b }\n'
    '\n'
    'test "adds two numbers" {\n'
    '    assert(add(1, 2) == 3, "should be 3")\n'
    '}\n'
    '\n'
    'test "this one is wrong" {\n'
    '    assert(add(1, 2) == 4, "deliberately broken")\n'
    '}\n'
    '\n'
    'test "and this passes" {\n'
    '    assert(add(0, 0) == 0, "zero")\n'
    '}\n'
)


def _cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
            *argv,
        ],
        capture_output=True,
        text=True,
        input="",
        cwd=str(INTERPRETER),
    )


# -- the front end -----------------------------------------------------


def test_a_test_block_becomes_a_function_nothing_calls():
    source = 'test "checks" { assert(true, "x") }\n'
    parser = Parser(tokenize(source), source)
    module = parser.parse_module()
    (decl,) = module.statements
    assert decl.params == ()
    assert decl.return_type is None
    # Unspellable, so it can never collide with a name someone wrote.
    assert "<" in decl.name
    assert parser.test_names[id(decl)] == "checks"


def test_a_test_needs_a_quoted_name():
    source = "test checks { assert(true, \"x\") }\n"
    with pytest.raises(OmniError, match="expected a quoted name"):
        Parser(tokenize(source), source).parse_module()


def test_a_test_needs_a_body():
    source = 'test "checks"\n'
    with pytest.raises(OmniError, match="expected '{'"):
        Parser(tokenize(source), source).parse_module()


def test_the_formatter_prints_the_source_spelling_back():
    """Not the lowering — `omni fmt` must not rewrite a file's tests
    into `def <test 0>()`, which does not even parse."""
    assert format_source(SUITE) == SUITE


def test_a_one_line_test_stays_on_one_line():
    source = 'test "short" { assert(true, "ok") }\nprintln(1)\n'
    assert format_source(source) == source


# -- the two runtimes --------------------------------------------------


def test_a_test_body_is_type_checked(tmp_path):
    program = tmp_path / "bad.om"
    program.write_text('test "bad" { assert(1 + "x" == 2, "nope") }\n')
    done = _cli("test", str(program))
    assert done.returncode == 1
    assert "cannot add Int and String" in done.stderr


def test_omni_run_does_not_execute_test_blocks(tmp_path):
    """A test block is dead code under `omni run`: the runner is a
    separate question, and a program that silently ran its own tests
    when executed would be surprising in both directions."""
    program = tmp_path / "p.om"
    program.write_text(
        'test "must not run" { println("LEAKED") }\nprintln("the program")\n'
    )
    for extra in ((), ("--interpret",)):
        done = _cli("run", *extra, str(program))
        assert done.returncode == 0, done.stderr
        assert done.stdout == "the program\n", extra
        assert "LEAKED" not in done.stdout


@pytest.mark.parametrize("extra", [(), ("--interpret",)], ids=["native", "interpreted"])
def test_every_test_is_reported_not_just_up_to_the_first_failure(tmp_path, extra):
    """The reason each test is isolated.

    A failed `assert` ends the process in *both* runtimes, so a single
    run could only ever report the first failure. "One test failed,
    the rest unknown" is the least useful thing a runner can say.
    """
    program = tmp_path / "suite.om"
    program.write_text(SUITE)
    done = _cli("test", *extra, str(program))
    assert done.returncode == 1, done.stderr
    assert "PASS  adds two numbers" in done.stdout
    assert "FAIL  this one is wrong" in done.stdout
    # The one *after* the failure is the whole point.
    assert "PASS  and this passes" in done.stdout
    assert "2 passed, 1 failed" in done.stdout
    assert "deliberately broken" in done.stdout


def test_both_runtimes_report_the_same_thing(tmp_path):
    """The two runtimes are each other's oracle (ADR #1), and a test
    body is ordinary code — so it is covered by that too."""
    program = tmp_path / "suite.om"
    program.write_text(SUITE)
    native = _cli("test", str(program))
    interpreted = _cli("test", "--interpret", str(program))
    assert native.stdout == interpreted.stdout
    assert native.returncode == interpreted.returncode


def test_a_passing_suite_exits_zero(tmp_path):
    program = tmp_path / "ok.om"
    program.write_text('test "passes" { assert(1 == 1, "x") }\n')
    done = _cli("test", str(program))
    assert done.returncode == 0, done.stderr
    assert "1 passed, 0 failed" in done.stdout


def test_a_directory_is_walked(tmp_path):
    (tmp_path / "a.om").write_text('test "in a" { assert(true, "x") }\n')
    (tmp_path / "b.om").write_text('test "in b" { assert(true, "x") }\n')
    done = _cli("test", str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert "in a" in done.stdout and "in b" in done.stdout
    assert "2 passed, 0 failed" in done.stdout


def test_a_tree_with_no_tests_says_so_and_succeeds(tmp_path):
    """Exit 0: "there is nothing to run" is not a failure, and a CI
    step that went red on it would be wrong on every new package."""
    program = tmp_path / "p.om"
    program.write_text('println("hello")\n')
    done = _cli("test", str(program))
    assert done.returncode == 0
    assert "no tests found" in done.stderr


def test_a_missing_path_is_an_error_not_an_empty_run(tmp_path):
    """A typo'd directory would otherwise look like a tree with no
    tests in it, and report success."""
    done = _cli("test", str(tmp_path / "nope"))
    assert done.returncode == 1
    assert "no such file or directory" in done.stderr


@pytest.mark.parametrize("extra", [(), ("--interpret",)], ids=["native", "interpreted"])
def test_tests_are_found_in_a_file_that_imports(tmp_path, extra):
    """The splice rebuilds statements, which broke discovery silently.

    `test_names` is keyed by node identity, and `parse_program`
    rebuilds each statement to scope it to its module — so the
    `FunctionDecl` in the spliced program was a different object and
    every test in a file with an `import` went unfound. The failure
    mode is the dangerous one: "no tests found", exit 0, green CI.
    """
    (tmp_path / "lib.om").write_text("export def double(n: Int) -> Int { return n * 2 }\n")
    main = tmp_path / "main.om"
    main.write_text(
        'import "./lib.om"\n'
        '\n'
        'test "uses an imported function" {\n'
        '    assert(double(21) == 42, "should be 42")\n'
        '}\n'
    )
    done = _cli("test", *extra, str(main))
    assert done.returncode == 0, done.stderr + done.stdout
    assert "no tests found" not in done.stderr
    assert "PASS  uses an imported function" in done.stdout
    assert "1 passed, 0 failed" in done.stdout


def test_a_files_own_tests_are_run_not_its_dependencies(tmp_path):
    """A directory walk covers the dependency on its own terms; running
    its tests again here would report them once per importer."""
    (tmp_path / "lib.om").write_text(
        'export def double(n: Int) -> Int { return n * 2 }\n'
        'test "belongs to lib" { assert(double(1) == 2, "x") }\n'
    )
    main = tmp_path / "main.om"
    main.write_text(
        'import "./lib.om"\ntest "belongs to main" { assert(double(2) == 4, "x") }\n'
    )
    done = _cli("test", str(main))
    assert done.returncode == 0, done.stderr + done.stdout
    assert "belongs to main" in done.stdout
    assert "belongs to lib" not in done.stdout
    assert "1 passed, 0 failed" in done.stdout
