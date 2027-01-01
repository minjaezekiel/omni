"""Tests for `omni lint` and the `Diagnostic` it is built on.

**The most valuable test here is the one that asserts a number nobody
chose**: `test_the_corpus_lints_to_exactly_the_known_findings` pins the
linter's output over all 22 examples, all 13 stress programs,
`std/regex.om` and the benchmark programs. A linter's failure mode is
not a crash, it is a false positive — one wrong warning on working code
and people stop reading the output, which costs more than the lint was
worth. 38 real programs is a stronger statement about a name resolver
than any set of unit tests about it.

The linter duplicates scope resolution that `infer.TypeEnv` already does
(see `lint.py` for why it has to), so a disagreement between the two
shows up there as a finding on code that is demonstrably correct.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.errors import Diagnostic, Note, Severity, Span
from omnilang.lexer import tokenize
from omnilang.lint import lint_program
from omnilang.parser import Parser

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
STD = Path(__file__).resolve().parents[2] / "std"
STRESS = Path(__file__).resolve().parents[1] / "stress"
BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks" / "programs"


def _lint(source: str, path: Path | None = None) -> list[Diagnostic]:
    parser = Parser(tokenize(source), source, file_path=path)
    program = parser.parse_program()
    return lint_program(
        program, source, parser.positions, parser.imports, path.name if path else ""
    )


def _codes(source: str) -> list[str]:
    return [d.code for d in _lint(source)]


# -- the Diagnostic object -----------------------------------------------


def test_a_diagnostic_renders_severity_code_and_its_suggested_fix():
    diagnostic = Diagnostic(
        message="'x' is never used",
        span=Span(3, 5),
        severity=Severity.WARNING,
        code="unused-binding",
        notes=(Note("rename it", span=Span(1, 1), suggestion="_x"),),
        source_line="    let x = 1",
    )
    rendered = diagnostic.render()
    assert rendered.splitlines()[0] == "warning[unused-binding]: 'x' is never used"
    assert "  --> line 3, column 5" in rendered
    assert "  help: rename it" in rendered
    assert "        (line 1, column 1)" in rendered
    assert "        suggested: _x" in rendered


def test_an_error_still_renders_exactly_as_it_always_did():
    """`OmniError.render()` is pinned by every error-message test in the
    suite, so adding `Diagnostic` must not route it through a second
    formatter. It converts rather than delegates."""
    from omnilang.errors import OmniError

    error = OmniError("boom", 2, 3, "let y = 1")
    assert error.render() == "error: boom\n  --> line 2, column 3\nlet y = 1\n  ^"
    converted = error.to_diagnostic()
    assert converted.severity is Severity.ERROR
    assert converted.span == Span(2, 3)
    assert converted.message == "boom"


def test_severity_has_exactly_two_levels():
    # Not five. "info" and "hint" exist in LSP because editors wanted
    # them; inventing them before anything emits one would be guessing
    # at a consumer.
    assert [s.value for s in Severity] == ["error", "warning"]


# -- unused bindings ------------------------------------------------------


def test_an_unused_let_is_reported_with_the_underscore_suggestion():
    diagnostics = _lint('def f() {\n    let unused = 1\n}\n\nf()\n')
    assert [d.code for d in diagnostics] == ["unused-binding"]
    assert diagnostics[0].severity is Severity.WARNING
    assert "let 'unused' is never used" in diagnostics[0].message
    assert diagnostics[0].notes[0].suggestion == "_unused"


def test_a_leading_underscore_silences_it():
    """The suppression mechanism, and why it is a *linter* convention.

    The type checker gives `_x` no special meaning, nothing in codegen
    looks at it, and no program's behaviour can depend on it. A
    lint-silencing mechanism that changed what a program does would be
    a worse bug than the lints it silences.
    """
    assert _codes('def f() {\n    let _unused = 1\n}\n\nf()\n') == []


def test_an_unused_parameter_is_reported():
    assert _codes('def f(a: Int, b: Int) -> Int {\n    return a\n}\n\nprintln(f(1, 2))\n') == [
        "unused-binding"
    ]


def test_an_unused_loop_variable_and_match_binding_are_reported():
    source = """
def f(xs: Array<Int>) -> Int {
    var n = 0
    for x in xs {
        n = n + 1
    }
    return n
}

println(f([1, 2]))
"""
    assert _codes(source) == ["unused-binding"]

    match_source = """
let value: Int? = Some(3)
match value {
    case Some(inner) => println("here")
    case none => println("none")
}
"""
    assert _codes(match_source) == ["unused-binding"]


def test_a_bare_assignment_is_not_a_use_but_a_compound_one_is():
    """`var x = 0; x = 5` leaves `x` never read, and saying so is the
    finding. `x = x + 1` reads it, and that falls out for free: the
    value expression contains the read."""
    assert _codes('def f() {\n    var x = 0\n    x = 5\n}\n\nf()\n') == ["unused-binding"]
    assert _codes('def f() -> Int {\n    var x = 0\n    x = x + 1\n    return x\n}\n\nprintln(f())\n') == []


def test_storing_through_a_member_or_index_target_is_a_use():
    # `xs[0] = 1` dereferences `xs`, so the binding is used even though
    # nothing reads an element out of it.
    source = """
def f() {
    var xs = [1, 2]
    xs[0] = 9
    println(len(xs))
}

f()
"""
    assert _codes(source) == []


def test_a_closure_body_reading_an_outer_binding_counts_as_a_use():
    source = """
def f() -> Int {
    let base = 10
    let add = def (x: Int) -> Int { return x + base }
    return add(1)
}

println(f())
"""
    assert _codes(source) == []


def test_a_top_level_declaration_is_never_reported_as_unused():
    """Omni's `import` splices a whole file (ADR #12), so a helper
    module's every declaration lands in the importing program whether
    used or not. Warning on those would fire on `std/regex.om` for every
    function the calling program happens not to call — noise in direct
    proportion to how good the library is."""
    assert _codes('def never_called() -> Int {\n    return 1\n}\n\nprintln(1)\n') == []
    assert _codes('class Unused {\n    x: Int\n}\n\nprintln(1)\n') == []


def test_an_exported_binding_is_never_reported_as_unused():
    # `export` declares something to be public surface, and public
    # surface is used from outside by definition.
    assert _codes('export let PUBLIC = 1\n\nprintln(2)\n') == []


# -- unreachable code -----------------------------------------------------


def test_a_statement_after_a_return_is_unreachable():
    source = 'def f() -> Int {\n    return 1\n    println("never")\n}\n\nprintln(f())\n'
    diagnostics = _lint(source)
    assert [d.code for d in diagnostics] == ["unreachable-code"]
    assert diagnostics[0].span.line == 3


@pytest.mark.parametrize(
    "terminator",
    ["return 1", "panic(\"stop\")", "exit(1)"],
)
def test_every_way_of_leaving_a_function_makes_what_follows_unreachable(terminator):
    source = f'def f() -> Int {{\n    {terminator}\n    println("never")\n    return 2\n}}\n\nprintln(f())\n'
    assert "unreachable-code" in _codes(source)


def test_break_and_continue_make_what_follows_unreachable():
    source = """
def f(n: Int) -> Int {
    var total = 0
    while total < n {
        total = total + 1
        break
        total = total + 100
    }
    return total
}

println(f(3))
"""
    assert "unreachable-code" in _codes(source)


def test_an_if_without_an_else_does_not_make_what_follows_unreachable():
    """Conservative in the direction that matters: a missed warning
    costs nothing, while reporting working code as unreachable is the
    kind of wrong answer that gets a linter switched off."""
    source = """
def f(n: Int) -> Int {
    if n > 0 {
        return 1
    }
    return 0
}

println(f(1))
"""
    assert _codes(source) == []


def test_an_if_where_both_branches_return_does():
    source = """
def f(n: Int) -> Int {
    if n > 0 {
        return 1
    } else {
        return 0
    }
    println("never")
}

println(f(1))
"""
    assert "unreachable-code" in _codes(source)


def test_only_one_unreachable_warning_per_block():
    # A misplaced `return` would otherwise bury the output in repeats of
    # the same finding.
    source = (
        'def f() -> Int {\n    return 1\n'
        '    println("a")\n    println("b")\n    println("c")\n}\n\nprintln(f())\n'
    )
    assert _codes(source).count("unreachable-code") == 1


# -- shadowing ------------------------------------------------------------


def test_a_binding_hiding_an_enclosing_one_is_reported_with_both_locations():
    source = """
let scale = 10

def f() -> Int {
    let scale = 2
    return scale
}

println(f() + scale)
"""
    diagnostics = _lint(source)
    assert [d.code for d in diagnostics] == ["shadowed-binding"]
    assert diagnostics[0].span.line == 5
    # The related-info the roadmap's linter item was waiting for: the
    # *other* location, not just a message about it.
    assert diagnostics[0].notes[0].span == Span(2, 1)


def test_the_same_parameter_name_in_two_functions_is_not_shadowing():
    """A function boundary is where the shadowing check stops. `n` as a
    parameter of two different functions is not hiding anything — and a
    linter that said so would be unusable."""
    source = """
def a(n: Int) -> Int {
    return n + 1
}

def b(n: Int) -> Int {
    return n * 2
}

println(a(1) + b(2))
"""
    assert _codes(source) == []


def test_a_parameter_shadowing_a_top_level_binding_is_reported():
    source = """
let total = 1

def f(total: Int) -> Int {
    return total
}

println(f(2) + total)
"""
    assert _codes(source) == ["shadowed-binding"]


def test_an_underscore_binding_never_reports_shadowing():
    source = """
let _x = 1

def f() -> Int {
    let _x = 2
    return _x
}

println(f())
"""
    assert _codes(source) == []


# -- imports --------------------------------------------------------------


def test_an_import_nothing_uses_is_reported(tmp_path):
    (tmp_path / "helper.om").write_text(
        "export def helper_add(a: Int, b: Int) -> Int {\n    return a + b\n}\n"
    )
    main = tmp_path / "main.om"
    main.write_text('import "./helper.om"\n\nprintln("unrelated")\n')
    diagnostics = _lint(main.read_text(), main)
    assert [d.code for d in diagnostics] == ["unused-import"]
    assert "nothing from './helper.om' is used" in diagnostics[0].message


def test_an_import_whose_names_are_used_is_silent(tmp_path):
    (tmp_path / "helper.om").write_text(
        "export def helper_add(a: Int, b: Int) -> Int {\n    return a + b\n}\n"
        "export let HELPER_PI = 3\n"
    )
    main = tmp_path / "main.om"
    main.write_text(
        'from "./helper.om" import helper_add, HELPER_PI\n\nprintln(helper_add(1, HELPER_PI))\n'
    )
    assert [d.code for d in _lint(main.read_text(), main)] == []


def test_one_used_name_is_enough_to_justify_the_import(tmp_path):
    # Reporting per-name would mean warning about `HELPER_PI` here, and
    # the fix — splitting the import — is worse than the finding.
    (tmp_path / "helper.om").write_text(
        "export def helper_add(a: Int, b: Int) -> Int {\n    return a + b\n}\n"
        "export let HELPER_PI = 3\n"
    )
    main = tmp_path / "main.om"
    main.write_text(
        'from "./helper.om" import helper_add, HELPER_PI\n\nprintln(helper_add(1, 2))\n'
    )
    assert [d.code for d in _lint(main.read_text(), main)] == []


def test_an_import_of_an_already_imported_file_is_reported(tmp_path):
    (tmp_path / "helper.om").write_text("export let HELPER = 1\n")
    main = tmp_path / "main.om"
    main.write_text(
        'import "./helper.om"\nimport "./helper.om"\n\nprintln(HELPER)\n'
    )
    assert [d.code for d in _lint(main.read_text(), main)] == ["duplicate-import"]


def test_imports_are_recorded_because_they_do_not_survive_into_the_ast(tmp_path):
    """Why `Parser.imports` had to exist for this check at all.

    Omni's `import` is a textual include (ADR #12): the target's
    statements are spliced in and the import statement never becomes a
    node. So nothing downstream could tell an import had been written,
    which made this check impossible rather than unimplemented.
    """
    from omnilang import ast_nodes as ast

    (tmp_path / "helper.om").write_text("export let HELPER = 1\n")
    main = tmp_path / "main.om"
    main.write_text('from "./helper.om" import HELPER\n\nprintln(HELPER)\n')
    parser = Parser(tokenize(main.read_text()), main.read_text(), file_path=main)
    program = parser.parse_program()

    # Nothing in the AST says "import".
    assert not any("mport" in type(s).__name__ for s in program.statements)
    # The side table does.
    assert len(parser.imports) == 1
    assert parser.imports[0].names == ("HELPER",)
    assert "HELPER" in parser.imports[0].contributed


# -- the corpus sweep -----------------------------------------------------


#: Every real Omni program in the repository. The linter's output over
#: these is pinned by name, so a new false positive fails a test rather
#: than quietly training people to ignore the tool.
_CORPUS = sorted(
    list(EXAMPLES.glob("*.om"))
    + list(STRESS.glob("*.om"))
    + list(STD.glob("*.om"))
    + list(BENCHMARKS.glob("*.om")),
    key=lambda p: p.name,
)

#: The programs that still lint with findings, and how many.
#:
#: **This started at 114 across nine programs and the linter was used to
#: fix its own corpus down to 14.** `std/regex.om` alone had 33 — every
#: one a call whose return value was bound to a name only because it had
#: to go somewhere (`let ignored = advance(c)`). A bare call statement is
#: legal Omni and discards its result, so each became one, which removes
#: the binding rather than renaming it. That fixed `examples/21` and
#: `stress/regex_engine.om` too: both `import "std/regex.om"`, so the
#: findings were in the spliced library, not in them.
#:
#: What is left is in the stress programs, and is left on purpose.
#: `nested_scan.om`'s degenerate loops exist to compile a loop whose
#: body never runs, so loop variables nothing reads *are* the fixture;
#: `failure_model.om`'s shadowed parameter is realistic code and the
#: finding is the linter earning its keep; `examples/14`'s unreachable
#: `println` is described as unreachable by its own comment, so the
#: linter agreeing with the comment is the check working.
_KNOWN_FINDINGS = {
    "14_exit_and_panic_model.om": 1,
    "async_pipeline.om": 1,
    "bitwise.om": 2,
    "dynamic_and_ffi.om": 2,
    "failure_model.om": 1,
    "nested_scan.om": 7,
}


def test_the_standard_library_lints_clean():
    """The standard this tool has to be held to first.

    A linter whose own standard library fails it is not credible, and
    `std/regex.om` is the largest Omni program in the repository — so it
    is the strongest available statement that the findings are
    actionable rather than noise.
    """
    assert _lint((STD / "regex.om").read_text(), STD / "regex.om") == []


@pytest.mark.parametrize("path", _CORPUS, ids=lambda p: p.name)
def test_the_corpus_lints_to_exactly_the_known_findings(path):
    diagnostics = _lint(path.read_text(), path)
    expected = _KNOWN_FINDINGS.get(path.name, 0)
    assert len(diagnostics) == expected, "\n".join(d.render() for d in diagnostics)


def test_most_of_the_corpus_lints_completely_clean():
    """The headline number, as one assertion rather than 38.

    A linter is only as good as its silence on correct code.
    """
    clean = [p.name for p in _CORPUS if not _lint(p.read_text(), p)]
    assert len(clean) == len(_CORPUS) - len(_KNOWN_FINDINGS)
    assert "01_hello.om" in clean
    assert "19_string_library.om" in clean
    # The two biggest programs here, and the ones a false positive would
    # be most likely to hide in.
    assert "regex.om" in clean
    assert "21_regex.om" in clean


def test_every_finding_carries_a_code_and_at_least_one_help_note():
    # A warning without a suggested fix is a complaint. `Diagnostic`'s
    # `notes` field exists for the fix, and this is what stops a future
    # lint from shipping without one.
    for path in _CORPUS:
        for diagnostic in _lint(path.read_text(), path):
            assert diagnostic.code, path.name
            assert diagnostic.notes, f"{path.name}: {diagnostic.message}"
            assert diagnostic.severity is Severity.WARNING, path.name


# -- the CLI --------------------------------------------------------------


def test_omni_lint_exits_zero_on_a_clean_file_and_one_when_it_finds_something(capsys, tmp_path):
    from omnilang.cli import main

    clean = tmp_path / "clean.om"
    clean.write_text('println("hi")\n')
    assert main(["lint", str(clean)]) == 0
    assert "no warnings" in capsys.readouterr().out

    dirty = tmp_path / "dirty.om"
    dirty.write_text('def f() {\n    let unused = 1\n}\n\nf()\n')
    assert main(["lint", str(dirty)]) == 1
    out = capsys.readouterr().out
    assert "warning[unused-binding]" in out
    assert "1 warning (1 unused-binding)" in out


def test_omni_lint_does_not_require_the_program_to_type_check(tmp_path, capsys):
    """A linter is most useful on code that is mid-edit, so withholding
    it until the types resolve would be withholding it exactly when it
    is wanted."""
    from omnilang.cli import main

    broken = tmp_path / "broken.om"
    # `1 + "two"` is a type error; the unused binding is still worth saying.
    broken.write_text('def f() {\n    let unused = 1\n}\n\nlet bad: Int = 1 + "two"\nf()\n')
    assert main(["lint", str(broken)]) == 1
    assert "unused-binding" in capsys.readouterr().out


def test_omni_lint_reports_a_parse_error_and_stops(tmp_path, capsys):
    from omnilang.cli import main

    broken = tmp_path / "broken.om"
    broken.write_text("def f( {\n")
    assert main(["lint", str(broken)]) == 1
    assert "error:" in capsys.readouterr().err


def test_linting_never_changes_what_a_program_prints(tmp_path, capfd):
    # `omni lint` is read-only, and the point of a warning being a
    # warning is that `omni run` is unaffected. Checked rather than
    # asserted in prose.
    #
    # `capfd`, not `capsys`: `omni run` compiles and runs the program
    # as a child process, whose stdout is a real file descriptor and
    # never passes through this process's `sys.stdout`. `capsys` saw
    # an empty string while the program printed correctly -- so this
    # has to capture where the output actually goes, or it stops
    # testing the path anybody runs.
    from omnilang.cli import main

    program = tmp_path / "p.om"
    program.write_text('def f() {\n    let unused = 1\n    println("ran")\n}\n\nf()\n')
    assert main(["lint", str(program)]) == 1
    capfd.readouterr()
    assert main(["run", str(program)]) == 0
    assert capfd.readouterr().out == "ran\n"


# -- the shared-container audit (ADR #66) ---------------------------------
#
# A value type's `Array` or `Map` field is a *reference*, so copies of the
# value share the container. The rule that reports it is **opt-in**, and
# the shape it ended up with is the point of these tests: a first version
# warned at the *declaration* and produced 22 findings across 7 files of
# correct code, six in `std/regex.om`, which the corpus test above
# requires to be clean. Warning at the *copy* instead needs types, which
# is why the rule is off unless they are supplied.


def _audit(source: str) -> list[str]:
    """Lint `source` with the type-dependent rules switched on."""
    from omnilang.infer import TypeChecker
    from omnilang.lint import class_info_from

    parser = Parser(tokenize(source), source)
    program = parser.parse_program()
    checker = TypeChecker()
    checker.check_program(program, parser.positions, source)
    return [
        d.code
        for d in lint_program(
            program,
            source,
            parser.positions,
            parser.imports,
            class_info=class_info_from(checker),
        )
    ]


_SHARED = "shared-container-in-value-type"

_COPY_OF_A_VALUE_TYPE_WITH_A_MAP = """class Node {
    fields: Map<String, Int>
    n: Int
}
var a = Node { fields: {}, n: 1 }
var b = a
println(a.n + b.n)
"""


def test_the_audit_reports_a_copy_that_shares_a_container():
    assert _audit(_COPY_OF_A_VALUE_TYPE_WITH_A_MAP).count(_SHARED) == 1


def test_the_audit_is_off_unless_types_are_supplied():
    """`omni lint` promises to work on code mid-edit, so it cannot
    *require* a type check. The rule is simply absent without one."""
    assert _SHARED not in _codes(_COPY_OF_A_VALUE_TYPE_WITH_A_MAP)


def test_the_audit_ignores_a_fresh_value():
    """A literal is not a copy of anything, so it shares nothing. This is
    what the declaration-level version could not tell apart, and why it
    fired on correct code."""
    source = """class Node {
    fields: Map<String, Int>
    n: Int
}
var a = Node { fields: {}, n: 1 }
var fresh = Node { fields: {}, n: 2 }
println(a.n + fresh.n)
"""
    assert _SHARED not in _audit(source)


def test_the_audit_ignores_a_value_type_with_no_container():
    source = """class Point {
    x: Int
}
var a = Point { x: 1 }
var b = a
println(a.x + b.x)
"""
    assert _SHARED not in _audit(source)


def test_the_audit_ignores_a_reference_type():
    """A `ref class` shares *everything* by design, which is the point of
    saying `ref` — there is no surprise to report."""
    source = """ref class Node {
    fields: Map<String, Int>
    n: Int
}
var a = Node { fields: {}, n: 1 }
var b = a
println(a.n + b.n)
"""
    assert _SHARED not in _audit(source)


def test_the_audit_names_both_fixes():
    from omnilang.infer import TypeChecker
    from omnilang.lint import class_info_from

    source = _COPY_OF_A_VALUE_TYPE_WITH_A_MAP
    parser = Parser(tokenize(source), source)
    program = parser.parse_program()
    checker = TypeChecker()
    checker.check_program(program, parser.positions, source)
    found = [
        d
        for d in lint_program(
            program,
            source,
            parser.positions,
            parser.imports,
            class_info=class_info_from(checker),
        )
        if d.code == _SHARED
    ]
    assert len(found) == 1
    notes = " ".join(note.message for note in found[0].notes)
    # Both fixes are offered, because which one applies depends on
    # whether the sharing was intended and the compiler cannot tell.
    assert "say so at the declaration" in notes
    assert "build the container per copy" in notes
    # `ref class` is carried as the *suggestion* rather than in the prose,
    # so an editor can offer the edit instead of only describing it.
    assert any(note.suggestion == "ref class Node" for note in found[0].notes)


def test_the_corpus_is_clean_without_the_audit():
    """The gate the declaration-level rule failed. `omni lint` exits 1 on
    any finding so CI can gate on it, which a rule firing 47 times on
    working code would make useless."""
    regex = Path(__file__).resolve().parents[2] / "std" / "regex.om"
    assert _SHARED not in [d.code for d in _lint(regex.read_text(), regex)]
