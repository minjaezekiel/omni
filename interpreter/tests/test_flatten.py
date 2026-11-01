"""`omni flatten` — the whole program as one source file.

This exists because something else was already doing it.
`compiler/bootstrap.sh` has to hand omnic's own source to omnic, and the
self-hosted parser does not splice imports at all
(spec/10-self-hosting.md), so the four files had to become one. The
script did that by concatenating them in a hand-written order and
stripping their imports with `grep -v '^import "\\./'`.

That was a second, independent answer to two questions the compiler
already answers — what an import is, and what order modules come in —
and it had drifted. The pattern matches `import "./x.om"` and does not
match `from "./x.om" import a`, so a from-import survived into the
flattened file and reached a parser that cannot splice it. Nothing in
omnic happened to use that form, which is why nobody noticed; a
verification harness that reimplements part of what it verifies is not
one.

The strongest test here is that `omni flatten` on omnic produces output
byte-identical to what the shell did, so the replacement is provably a
drop-in, and then that the old approach demonstrably breaks on a case
the new one handles.
"""

from __future__ import annotations

import io
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from omnilang.cli import cmd_flatten
from omnilang.lexer import tokenize
from omnilang.loader import source_without_imports
from omnilang.parser import Parser

REPO = Path(__file__).resolve().parents[2]
OMNIC = REPO / "compiler" / "omnic"


def _flatten(path: Path) -> str:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = cmd_flatten(str(path))
    assert code == 0
    return buffer.getvalue()


def _modules(path: Path):
    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    parser.parse_program()
    return parser.modules


# -- the drop-in claim ----------------------------------------------------


def test_flattening_omnic_matches_what_the_shell_script_did():
    """Byte for byte, so replacing it is not a leap of faith."""
    shell_equivalent = "".join(
        "\n".join(
            line
            for line in (OMNIC / name).read_text().splitlines()
            if not line.startswith('import "./')
        )
        + "\n"
        for name in ("lexer.om", "parser.om", "types.om", "codegen.om")
    )
    flattened = _flatten(OMNIC / "codegen.om")
    assert flattened.strip() == shell_equivalent.strip()


def test_the_flattened_program_still_type_checks():
    """It is handed to a compiler, so it has to be a valid program."""
    from omnilang.infer import TypeChecker

    flattened = _flatten(OMNIC / "codegen.om")
    parser = Parser(tokenize(flattened), flattened)
    program = parser.parse_program()
    TypeChecker().check_program(program, parser.positions, flattened)


def test_dependencies_come_before_the_modules_that_import_them():
    """The order used to be a literal list in a shell script, which is a
    dependency graph maintained by hand."""
    order = [m.path.name for m in _modules(OMNIC / "codegen.om")]
    assert order == ["lexer.om", "parser.om", "types.om", "codegen.om"]


def test_no_import_survives_flattening():
    flattened = _flatten(OMNIC / "codegen.om")
    offenders = [
        line
        for line in flattened.splitlines()
        if line.lstrip().startswith(("import ", 'from "'))
    ]
    assert offenders == []


# -- the hole the pattern had ---------------------------------------------


def test_a_from_import_is_removed_and_the_old_pattern_missed_it(tmp_path):
    """The drift, demonstrated rather than asserted.

    `grep -v '^import "\\./'` leaves a `from "./x.om" import a` line
    exactly where it was. Removing *the lines the parser consumed*
    cannot miss a form of import, because it never looks at the text.
    """
    (tmp_path / "helper.om").write_text("export def helper() -> Int { return 1 }\n")
    main = tmp_path / "main.om"
    main.write_text('from "./helper.om" import helper\nprintln(helper())\n')

    flattened = _flatten(main)
    assert "from " not in flattened
    assert "helper" in flattened, "the declaration itself is kept"

    # What the old approach would have produced, for contrast.
    old = [
        line
        for line in main.read_text().splitlines()
        if not line.startswith('import "./')
    ]
    assert any(line.startswith("from ") for line in old), (
        "the pattern really does miss this form"
    )


def test_an_aliased_import_line_is_removed(tmp_path):
    """The line-removal mechanism handles `as`, and that is all it can.

    This test used to call `cmd_flatten` and assert only that no
    `import` survived — which passed while the output it checked was a
    program that cannot compile, because `h.N` has nothing left to refer
    to. The *stripping* is still right and is what is asserted here; the
    whole-program refusal is
    `test_an_aliased_module_is_refused_rather_than_silently_broken`.
    """
    (tmp_path / "helper.om").write_text("export let N = 1\n")
    main = tmp_path / "main.om"
    main.write_text('import "./helper.om" as h\nprintln(h.N)\n')
    source = main.read_text()
    parser = Parser(tokenize(source), source, file_path=main)
    module = parser.parse_module()
    assert module.imports[0].alias == "h"
    assert source_without_imports(module).strip() == "println(h.N)"


def test_a_multi_line_from_import_is_removed_entirely(tmp_path):
    """Why the extent is recorded and not assumed to be one line."""
    (tmp_path / "helper.om").write_text(
        "export let A = 1\nexport let B = 2\nexport let C = 3\n"
    )
    main = tmp_path / "main.om"
    main.write_text('from "./helper.om" import A,\n    B,\n    C\nprintln(A + B + C)\n')
    source = main.read_text()
    parser = Parser(tokenize(source), source, file_path=main)
    module = parser.parse_module()
    request = module.imports[0]
    assert request.line == 1 and request.end_line == 3, (request.line, request.end_line)
    assert source_without_imports(module).strip() == "println(A + B + C)"


def test_a_diamond_is_emitted_once(tmp_path):
    (tmp_path / "h.om").write_text("export def helper() -> Int { return 7 }\n")
    (tmp_path / "a.om").write_text(
        'import "./h.om"\nexport def from_a() -> Int { return helper() }\n'
    )
    (tmp_path / "b.om").write_text(
        'import "./h.om"\nexport def from_b() -> Int { return helper() }\n'
    )
    main = tmp_path / "main.om"
    main.write_text(
        'import "./a.om"\nimport "./b.om"\nprintln(from_a() + from_b())\n'
    )
    flattened = _flatten(main)
    assert flattened.count("def helper()") == 1


# -- the script actually uses it -----------------------------------------


def test_bootstrap_calls_omni_flatten_and_not_a_grep():
    """The point of the change: one answer, in the compiler."""
    script = (REPO / "compiler" / "bootstrap.sh").read_text()
    assert "omnilang.cli flatten" in script
    # Executable lines only: the comment above it still explains what the
    # `grep -v` was and why it was wrong, which is the part worth keeping.
    code = [
        line
        for line in script.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not any("grep -v" in line for line in code), [
        line for line in code if "grep -v" in line
    ]


# -- module-qualified references ------------------------------------------


def _package(root: Path, name: str, body: str) -> Path:
    from omnilang.manifest import MANIFEST_NAME

    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MANIFEST_NAME).write_text(
        f'[package]\nname = "{name}"\nversion = "1.0.0"\n'
    )
    (directory / "lib.om").write_text(body)
    return directory


def _project(root: Path, deps: str, source: str) -> Path:
    from omnilang.manifest import MANIFEST_NAME

    app = root / "app"
    app.mkdir(parents=True, exist_ok=True)
    (app / MANIFEST_NAME).write_text(
        f'[package]\nname = "app"\nversion = "0.1.0"\n\n[dependencies]\n{deps}'
    )
    entry = app / "main.om"
    entry.write_text(source)
    return entry


def _run_source(source: str, tmp_path: Path, name: str = "flat.om") -> str:
    """Run a standalone program and return its stdout.

    Written outside any project directory, so the flattened program is
    run the way `bootstrap.sh` would hand it over: one file, no manifest,
    no imports.
    """
    import subprocess

    standalone = tmp_path / name
    standalone.write_text(source)
    done = subprocess.run(
        [sys.executable, "-m", "omnilang.cli", "run", str(standalone)],
        capture_output=True,
        text=True,
        cwd=str(REPO / "interpreter"),
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_an_aliased_reference_becomes_the_bare_name(tmp_path):
    """`g.area(2, 3)` is `area(2, 3)` once there is no module to qualify.

    The old behaviour printed `g.area(2, 3)` with no `g` in the file —
    a program that cannot compile, emitted silently.
    """
    (tmp_path / "m.om").write_text(
        "export def area(w: Int, h: Int) -> Int { return w * h }\n"
    )
    entry = tmp_path / "main.om"
    entry.write_text('import "./m.om" as g\nprintln(g.area(2, 3))\n')
    flattened = _flatten(entry)
    assert "g.area" not in flattened
    assert "println(area(2, 3))" in flattened
    assert "import" not in flattened


def test_the_flattened_program_prints_what_the_original_printed(tmp_path):
    """The claim, tested as a claim: same program, same output.

    A rewrite that compiles but means something else would pass every
    other test here.
    """
    (tmp_path / "m.om").write_text(
        "export def area(w: Int, h: Int) -> Int { return w * h }\n"
        "export let SCALE = 10\n"
    )
    entry = tmp_path / "main.om"
    entry.write_text(
        'import "./m.om" as g\n'
        "def total(n: Int) -> Int { return g.area(n, n) * g.SCALE }\n"
        "println(total(3))\n"
        "println(g.area(2, 3))\n"
    )
    original = _run_source_in_place(entry)
    assert _run_source(_flatten(entry), tmp_path) == original


def _run_source_in_place(entry: Path) -> str:
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "omnilang.cli", "run", str(entry)],
        capture_output=True,
        text=True,
        cwd=str(REPO / "interpreter"),
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_package_qualified_reference_is_rewritten_too(tmp_path):
    """`import geo` binds `geo`, the same shape as `as` (spec/14)."""
    _package(tmp_path, "geo", "export def area() -> Int { return 12 }\n")
    entry = _project(
        tmp_path, 'geo = { path = "../geo" }\n', "import geo\nprintln(geo.area())\n"
    )
    flattened = _flatten(entry)
    assert "println(area())" in flattened
    assert _run_source(flattened, tmp_path).strip() == "12"


def test_a_local_that_shadows_the_alias_is_left_alone(tmp_path):
    """The reason this is driven by `resolve.py` and not by the tokens.

    A local binding wins over an alias, so inside `f` the `g.x` is an
    ordinary field access and rewriting it to `x` would change the
    program. Resolution already knows which is which; a second pass over
    the token stream would have to learn it again, and that is the one
    thing `resolve.py`'s docstring says not to do.
    """
    (tmp_path / "m.om").write_text("export def area() -> Int { return 1 }\n")
    entry = tmp_path / "main.om"
    entry.write_text(
        'import "./m.om" as g\n'
        "class Box { area: Int }\n"
        "def f() -> Int { let g = Box { area: 7 } return g.area }\n"
        "println(f())\n"
        "println(g.area())\n"
    )
    original = _run_source_in_place(entry)
    flattened = _flatten(entry)
    assert "return g.area" in flattened, "the field access survives untouched"
    assert "println(area())" in flattened, "the module path does not"
    assert _run_source(flattened, tmp_path) == original


def test_a_module_path_inside_a_string_or_comment_is_not_text(tmp_path):
    """Found in the token stream, so text that merely looks like one is
    not an edit."""
    (tmp_path / "m.om").write_text("export def area() -> Int { return 5 }\n")
    entry = tmp_path / "main.om"
    entry.write_text(
        'import "./m.om" as g\n'
        "// g.area is the module path\n"
        'println("g.area")\n'
        "println(g.area())\n"
    )
    flattened = _flatten(entry)
    assert "// g.area is the module path" in flattened
    assert 'println("g.area")' in flattened
    assert "println(area())" in flattened


def test_a_path_split_across_lines_is_one_edit(tmp_path):
    (tmp_path / "m.om").write_text("export def area() -> Int { return 9 }\n")
    entry = tmp_path / "main.om"
    entry.write_text('import "./m.om" as g\nprintln(g\n  .area())\n')
    flattened = _flatten(entry)
    assert "g" not in flattened.replace("area", "")
    assert _run_source(flattened, tmp_path).strip() == "9"


def test_two_modules_declaring_one_name_is_refused_naming_both(tmp_path, capsys):
    """What qualification is *for*, and the one case a flat file cannot
    hold. Renaming one would mean printing from the AST — `omni fmt`,
    which does not exist yet."""
    _package(tmp_path, "json", "export def parse(s: String) -> Int { return 1 }\n")
    _package(tmp_path, "toml", "export def parse(s: String) -> Int { return 2 }\n")
    entry = _project(
        tmp_path,
        'json = { path = "../json" }\ntoml = { path = "../toml" }\n',
        'import json\nimport toml\nprintln(json.parse("a") + toml.parse("b"))\n',
    )
    assert _run_source_in_place(entry).strip() == "3", "the program itself is fine"
    assert cmd_flatten(str(entry)) == 1
    error = capsys.readouterr().err
    assert "'parse' is declared in both" in error
    assert "json" in error and "toml" in error


def test_a_private_helper_collides_too(tmp_path, capsys):
    """Not only exported names: everything a module declares is emitted,
    so two modules' private `helper`s collide in one file even though
    they are different symbols in a real program."""
    _package(
        tmp_path,
        "a",
        "def helper() -> Int { return 1 }\nexport def one() -> Int { return helper() }\n",
    )
    _package(
        tmp_path,
        "b",
        "def helper() -> Int { return 2 }\nexport def two() -> Int { return helper() }\n",
    )
    entry = _project(
        tmp_path,
        'a = { path = "../a" }\nb = { path = "../b" }\n',
        "import a\nimport b\nprintln(a.one() + b.two())\n",
    )
    assert cmd_flatten(str(entry)) == 1
    assert "'helper' is declared in both" in capsys.readouterr().err


def test_a_rewritten_program_is_type_checked_before_it_is_printed(tmp_path, monkeypatch):
    """The structural guarantee: a wrong rewrite fails loudly.

    The old code could not have this property — it printed whatever the
    concatenation produced. Forced here by breaking the rewrite, which
    is the only way to test that the check is load-bearing.
    """
    from omnilang import cli

    (tmp_path / "m.om").write_text("export def area() -> Int { return 1 }\n")
    entry = tmp_path / "main.om"
    entry.write_text('import "./m.om" as g\nprintln(g.area())\n')
    assert cmd_flatten(str(entry)) == 0, "it works before it is sabotaged"

    monkeypatch.setattr(
        cli, "_rewrite_module_paths", lambda parser: list(parser.modules)
    )
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        assert cmd_flatten(str(entry)) == 1


def test_a_program_with_no_module_paths_is_still_a_plain_concatenation(tmp_path):
    """The proven path pays nothing and changes nothing.

    Every program `compiler/bootstrap.sh` flattens is in this shape, and
    `test_flattening_omnic_matches_what_the_shell_script_did` pins the
    bytes. This pins the *mechanism*: no rewrite, so no type-check pass
    either.
    """
    (tmp_path / "m.om").write_text("export def area() -> Int { return 1 }\n")
    entry = tmp_path / "main.om"
    entry.write_text('from "./m.om" import area\nprintln(area())\n')
    source = entry.read_text()
    parser = Parser(tokenize(source), source, file_path=entry)
    parser.parse_program()
    assert parser.module_paths == []
    assert (
        _flatten(entry) == "export def area() -> Int { return 1 }\nprintln(area())\n"
    )


# -- the script actually uses it -----------------------------------------


def test_bootstrap_calls_omni_flatten_and_not_a_grep():
    """The point of the change: one answer, in the compiler."""
    script = (REPO / "compiler" / "bootstrap.sh").read_text()
    assert "omnilang.cli flatten" in script
    # Executable lines only: the comment above it still explains what the
    # `grep -v` was and why it was wrong, which is the part worth keeping.
    code = [
        line
        for line in script.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not any("grep -v" in line for line in code), [
        line for line in code if "grep -v" in line
    ]
