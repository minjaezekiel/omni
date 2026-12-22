"""`import "./x.om" as geo` and qualified `geo.name` access.

Two design decisions are what these tests are really about.

**A module is not a value.** `import geo` binds a *static path*, not an
object. Allowing `let m = geo` would need a runtime representation of a
module in both runtimes, dynamic member dispatch and ARC semantics for
it, for no expressive gain — and it would take module member calls off
the direct-call path in `ir/lower.py`, since that dispatches on the
callee being an `Identifier`. Rust, Go and OCaml all treat a module path
as static; Python's module-as-object is the outlier, and is why
`import a.b` has such famously confusing binding rules there.

**`geo.name` never reaches the type checker.** It parses as an ordinary
`MemberExpr` — no grammar change was needed — and `resolve.py` collapses
it to a single mangled `Identifier`. So `infer.py` keeps its invariant
that a `MemberExpr` is always a class field or a method, and needs no
`ModuleType`, no module entry in its environment, and no new branch.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from omnilang.errors import OmniError, ResolveNameError
from omnilang.infer import TypeChecker
from omnilang.lexer import tokenize
from omnilang.linker import have_linker
from omnilang.parser import Parser

REPO = Path(__file__).resolve().parents[2]


def _check(path: Path):
    source = path.read_text()
    try:
        parser = Parser(tokenize(source), source, file_path=path)
        program = parser.parse_program()
        TypeChecker().check_program(program, parser.positions, source)
    except OmniError as exc:
        return exc
    return None


def _library(tmp_path: Path) -> Path:
    (tmp_path / "geometry.om").write_text(
        "export let PI = 3.14159\n"
        "export def circle_area(r: Float) -> Float { return PI * r * r }\n"
        "def private_helper() -> Int { return 1 }\n"
    )
    return tmp_path / "geometry.om"


# -- the happy path -------------------------------------------------------


def test_an_aliased_import_reaches_its_members(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om" as geo\n'
        "println(geo.circle_area(2.0))\n"
        "println(geo.PI)\n"
    )
    assert _check(main) is None


def test_both_runtimes_agree_on_an_aliased_import(tmp_path):
    """The oracle that matters: the compiled binary and `omni run`."""
    if not __import__("importlib").util.find_spec("llvmlite"):
        pytest.skip("llvmlite not installed")
    if not have_linker():
        pytest.skip("no system linker")
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om" as geo\nprintln(geo.circle_area(2.0))\n'
    )

    def omni(*args):
        return subprocess.run(
            [sys.executable, "-m", "omnilang.cli", *args],
            capture_output=True,
            text=True,
            cwd=str(REPO / "interpreter"),
        )

    interpreted = omni("run", str(main))
    compiled = omni("exec", str(main))
    assert interpreted.returncode == 0, interpreted.stderr
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stdout == interpreted.stdout == "12.56636\n"


def test_an_alias_does_not_bind_the_targets_names_unqualified(tmp_path):
    """`as` replaces the direct binding rather than adding to it.

    Otherwise the alias would be a pure addition and `circle_area` would
    be reachable two ways, which is the "same name in two places"
    problem the module system exists to remove.
    """
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text('import "./geometry.om" as geo\nprintln(circle_area(2.0))\n')
    error = _check(main)
    assert error is not None
    assert "circle_area" in str(error)


def test_a_quoted_path_reaches_everything_it_declares_even_aliased(tmp_path):
    """One rule per kind of import, not three.

    A quoted path means "a file next to me, or one shipped with Omni" —
    the programmer's own code — and binds everything it declares,
    whether aliased or not. `export` is enforced across a *package*
    boundary, which is a different kind of import.
    """
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text('import "./geometry.om" as geo\nprintln(geo.private_helper())\n')
    assert _check(main) is None


# -- a module is not a value ---------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "let m = geo",
        "var m = geo",
        "println(geo)",
    ],
    ids=["let", "var", "argument"],
)
def test_a_module_cannot_be_used_as_a_value(tmp_path, line):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(f'import "./geometry.om" as geo\n{line}\n')
    error = _check(main)
    assert isinstance(error, ResolveNameError), error
    assert "is a module, not a value" in str(error)
    assert "geo.name" in str(error), "the message says what to do instead"


# -- precedence and collisions -------------------------------------------


def test_a_local_binding_shadows_a_module_alias(tmp_path):
    """`def f(geo: Point) { geo.x }` is a field access.

    A module alias is consulted only for a name with no enclosing local
    binder — the same precedence `ir/lower.py` already gives a user's
    `let args` over the `args` builtin.
    """
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om" as geo\n'
        "class Point { x: Int }\n"
        "def read(geo: Point) -> Int { return geo.x }\n"
        "println(read(Point { x: 5 }))\n"
    )
    assert _check(main) is None


def test_an_alias_may_not_collide_with_a_declaration(tmp_path):
    """Removes the last ambiguity in `geo.thing`."""
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om" as geo\n\ndef geo() -> Int { return 1 }\n'
    )
    error = _check(main)
    assert isinstance(error, ResolveNameError), error
    assert "rename one of them" in str(error)
    assert error.line == 3, "reported at the declaration, not at line 0"


def test_an_unknown_member_lists_what_the_module_has(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text('import "./geometry.om" as geo\nprintln(geo.nope())\n')
    error = _check(main)
    assert isinstance(error, ResolveNameError), error
    message = str(error)
    assert "'nope' is not declared in './geometry.om'" in message
    assert "imported as 'geo'" in message
    assert "circle_area" in message, "says what is actually there"


def test_two_aliases_of_two_modules_that_declare_the_same_name(tmp_path):
    """What aliasing is for.

    Two libraries that both declare `parse`, both used unqualified-free
    in one file. Before the module system this was impossible to express
    at all.
    """
    (tmp_path / "json.om").write_text(
        "export def parse(s: String) -> Int { return len(s) }\n"
    )
    (tmp_path / "toml.om").write_text(
        "export def parse(s: String) -> Int { return len(s) * 2 }\n"
    )
    main = tmp_path / "main.om"
    main.write_text(
        'import "./json.om" as json\n'
        'import "./toml.om" as toml\n'
        'println(json.parse("abcd"))\n'
        'println(toml.parse("abcd"))\n'
    )
    assert _check(main) is None


# -- `as` is contextual ---------------------------------------------------


def test_as_is_not_a_reserved_word():
    """It occurs in one grammar position, so reserving it would only
    break programs that use `as` as a name, for no gain."""
    source = "let as = 1\nprintln(as)\n"
    program = Parser(tokenize(source), source).parse_program()
    assert len(program.statements) == 2


def test_an_import_without_as_still_binds_directly(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text('import "./geometry.om"\nprintln(circle_area(2.0))\n')
    assert _check(main) is None


# -- "brings in nothing" has to mean that --------------------------------


def _codes(path: Path) -> list[str]:
    from omnilang.lint import lint_program

    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    program = parser.parse_program()
    return [
        d.code
        for d in lint_program(
            program, source, parser.positions, parser.imports, path.name
        )
    ]


def test_importing_a_file_by_name_and_by_alias_is_not_a_duplicate(tmp_path):
    """The second line binds a module that was not bound before.

    `duplicate-import` used to mean "was this module already imported",
    which flagged `examples/12` the moment it demonstrated both forms —
    a false positive on the documentation example for the feature.
    """
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'from "./geometry.om" import PI, circle_area\n'
        'import "./geometry.om" as geo\n'
        "println(PI)\n"
        "println(circle_area(1.0))\n"
        "println(geo.private_helper())\n"
    )
    assert _codes(main) == []


def test_importing_the_same_names_twice_is_a_duplicate(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om"\nimport "./geometry.om"\nprintln(PI)\n'
    )
    assert "duplicate-import" in _codes(main)


def test_two_aliases_of_one_module_are_not_duplicates(tmp_path):
    """Odd, but each binds a distinct name, so neither brings nothing."""
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'import "./geometry.om" as a\n'
        'import "./geometry.om" as b\n'
        "println(a.PI)\n"
        "println(b.PI)\n"
    )
    assert _codes(main) == []


def test_from_importing_disjoint_names_is_not_a_duplicate(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'from "./geometry.om" import PI\n'
        'from "./geometry.om" import circle_area\n'
        "println(PI)\n"
        "println(circle_area(1.0))\n"
    )
    assert _codes(main) == []


def test_from_importing_the_same_name_twice_is_a_duplicate(tmp_path):
    _library(tmp_path)
    main = tmp_path / "main.om"
    main.write_text(
        'from "./geometry.om" import PI\n'
        'from "./geometry.om" import PI\n'
        "println(PI)\n"
    )
    assert "duplicate-import" in _codes(main)
