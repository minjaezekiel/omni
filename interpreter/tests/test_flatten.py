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


def test_an_aliased_import_is_removed(tmp_path):
    (tmp_path / "helper.om").write_text("export let N = 1\n")
    main = tmp_path / "main.om"
    main.write_text('import "./helper.om" as h\nprintln(h.N)\n')
    flattened = _flatten(main)
    assert "import " not in flattened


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
