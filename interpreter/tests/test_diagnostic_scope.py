"""Which file a diagnostic belongs to.

An import splices another module's statements into one program, so
everything that walks the program sees them — and everything that
*reports* on them used to attribute them to the file being compiled.
Three symptoms, all from that one cause, all reproduced here before
being fixed:

- `omni symbols` on a three-line file that imported `std/regex.om`
  returned **57** symbols: the library's 56 declarations plus one of
  yours, each positioned against a line number in a different file. An
  editor rendered 56 outline entries pointing at nothing.
- `omni lint` on a two-line `main.om` reported a warning about a binding
  in `helper.om` as `main.om:3:5` — a line `main.om` does not have, with
  a blank source line under it.
- `omni check` on the same program reported a type error from
  `broken.om:2` as line 2 of the *entry* file, pointing at a correct
  line and claiming it returned the wrong type.

The third is the worst of the three: a squiggle on working code.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from omnilang.cli import cmd_check, cmd_lint, cmd_symbols

REPO = Path(__file__).resolve().parents[2]


def _json_out(fn, *args) -> object:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        fn(*args)
    return json.loads(buffer.getvalue())


def _stderr(fn, *args) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stderr(buffer):
        code = fn(*args)
    return code, buffer.getvalue()


# -- the outline is about the open document ------------------------------


def test_symbols_returns_only_this_files_declarations(tmp_path):
    program = tmp_path / "tiny.om"
    program.write_text('import "std/regex.om"\n\ndef mine() -> Int { return 1 }\n')
    symbols = _json_out(cmd_symbols, str(program))
    assert [s["name"] for s in symbols] == ["mine"]


def test_symbols_does_not_read_the_imported_files(tmp_path, monkeypatch):
    """An editor runs this on every keystroke.

    `parse_module` records imports without following them, so the
    outline costs one file read rather than a dependency graph.
    """
    reads: list[str] = []
    real = Path.read_text

    def counting(self, *args, **kwargs):
        reads.append(self.name)
        return real(self, *args, **kwargs)

    program = tmp_path / "tiny.om"
    program.write_text('import "std/regex.om"\ndef mine() -> Int { return 1 }\n')
    monkeypatch.setattr(Path, "read_text", counting)
    _json_out(cmd_symbols, str(program))
    assert "regex.om" not in reads, reads


# -- a warning belongs to the file it is in ------------------------------


def _two_files(tmp_path: Path) -> Path:
    (tmp_path / "helper.om").write_text(
        "export def helper() -> Int {\n"
        "    let unused_in_helper = 99\n"
        "    return 1\n"
        "}\n"
    )
    main = tmp_path / "main.om"
    main.write_text('import "./helper.om"\nprintln(helper())\n')
    return main


def test_lint_does_not_report_an_imported_modules_warning(tmp_path):
    """`main.om` has nothing wrong with it, and is two lines long."""
    main = _two_files(tmp_path)
    assert cmd_lint(str(main)) == 0


def test_lint_still_finds_the_warning_in_the_file_that_has_it(tmp_path):
    """Scoping must not turn the check off, only point it correctly."""
    _two_files(tmp_path)
    code, _ = _stderr(cmd_lint, str(tmp_path / "helper.om"))
    assert code == 1


def test_lint_json_for_an_importing_file_is_empty(tmp_path):
    """What the editor consumes. `PublishDiagnosticsParams` carries one
    URI, so a diagnostic in it is a claim about *that* file."""
    main = _two_files(tmp_path)
    report = _json_out(cmd_lint, str(main), True)
    assert report["diagnostics"] == []
    assert report["uri"].endswith("main.om")


# -- a type error names the file it is in --------------------------------


def _broken_dependency(tmp_path: Path) -> Path:
    (tmp_path / "broken.om").write_text(
        "export def broken() -> Int {\n    return \"not an int\"\n}\n"
    )
    main = tmp_path / "uses_broken.om"
    main.write_text('import "./broken.om"\nprintln(broken())\n')
    return main


def test_a_type_error_in_a_dependency_names_the_dependency(tmp_path):
    main = _broken_dependency(tmp_path)
    code, message = _stderr(cmd_check, str(main))
    assert code == 1
    assert "broken.om:2:5" in message, message
    assert "uses_broken.om" not in message, "it is not this file's error"


def test_a_dependency_error_shows_no_misleading_source_line(tmp_path):
    """The entry file's line 2 is `println(broken())`, which is correct
    code. Printing it under this error claimed otherwise."""
    main = _broken_dependency(tmp_path)
    _, message = _stderr(cmd_check, str(main))
    assert "println" not in message


def test_an_error_in_the_file_itself_is_unchanged(tmp_path):
    """The ordinary case keeps its exact wording and its source line.

    Every error string in the suite and every `examples/errors/*.expected`
    fixture is pinned to this format, and a single-file program has no
    other file for an error to come from.
    """
    program = tmp_path / "own.om"
    program.write_text('def f() -> Int {\n    return "no"\n}\n')
    _, message = _stderr(cmd_check, str(program))
    assert "  --> line 2, column 5" in message
    assert 'return "no"' in message


def test_the_error_corpus_still_renders_identically():
    """The format change is gated on an origin being set, and none of
    these fixtures import anything."""
    errors = sorted((REPO / "examples" / "errors").glob("*.om"))
    assert errors, "the error corpus moved"
    for om in errors:
        expected = om.with_suffix(".expected")
        code, message = _stderr(cmd_check, str(om))
        assert code == 1, om.name
        assert message == expected.read_text(), om.name
