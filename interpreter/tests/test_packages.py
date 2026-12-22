"""Bare package imports — `import geo`, `import geo.vec`, `from geo import a`.

This is the syntax Omni has been holding open since ADR #12: `import http`
was a deliberate, specific parse error rather than a confusing one,
reserved for a package manager. It is real now, and it is the thing a
package manager actually needs from the language.

Two rules are what these tests are about.

**Every import binds exactly one name.** `import geo` binds `geo`;
`import geo.vec` binds `vec`. That is Go's rule, and it is the largest
simplification available: a qualified reference is always exactly two
segments, so there is no namespace tree to walk, and the
"partially imported package" state — the single most confusing corner of
Python's import system, where `import a` sometimes makes `a.b.c()` work
depending on what else got imported first — cannot exist.

**A package boundary is where `export` becomes real.** A quoted path is a
file in this project and offers everything it declares, which is the
compatibility hinge that kept every existing program working. A package
is somebody else's code reached by name, and offers only what it
`export`s.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from omnilang.errors import OmniError, ResolveNameError
from omnilang.infer import TypeChecker
from omnilang.lexer import tokenize
from omnilang.linker import executable_path, have_linker, link
from omnilang.loader import splice
from omnilang.parser import Parser
from omnilang.resolver import DefaultResolver


@pytest.fixture
def workspace(tmp_path):
    """Two packages and a program, the way a manifest would lay them out."""
    (tmp_path / "json").mkdir()
    (tmp_path / "toml").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / "json" / "lib.om").write_text(
        "export def parse(s: String) -> Int { return len(s) }\n"
        "def internal(s: String) -> Int { return 0 }\n"
    )
    (tmp_path / "toml" / "lib.om").write_text(
        "export def parse(s: String) -> Int { return len(s) * 2 }\n"
    )
    (tmp_path / "toml" / "table.om").write_text(
        "export def rows() -> Int { return 7 }\n"
    )
    return tmp_path


def _build(workspace: Path, source: str):
    """Parse, resolve and type-check `source` as the program's entry.

    The `packages` map is exactly what a package manager supplies after
    reading a manifest and a lockfile — nothing else in the compiler
    knows that packages exist.
    """
    entry = workspace / "app" / "main.om"
    entry.write_text(source)
    resolver = DefaultResolver(
        entry=entry,
        packages={"json": workspace / "json", "toml": workspace / "toml"},
    )
    parser = Parser(tokenize(source), source, file_path=entry)
    program = splice(parser, parser.parse_module(), resolver)
    typed = TypeChecker().check_program(program, parser.positions, source)
    return program, typed


def _error(workspace: Path, source: str):
    try:
        _build(workspace, source)
    except OmniError as exc:
        return exc
    return None


# -- the acceptance case --------------------------------------------------


def test_two_packages_may_each_export_the_same_name(workspace):
    """The case the whole module system exists for.

    `infer.py` rejected this outright with "'parse' is already in use",
    and there was no namespace to disambiguate with — so two
    dependencies that both defined `parse` could not be used in one
    program at all. That makes a package manager meaningless, which is
    why this landed before one.
    """
    program, _ = _build(
        workspace,
        "import json\nimport toml\n"
        'println(json.parse("abcd"))\n'
        'println(toml.parse("abcd"))\n',
    )
    symbols = [getattr(s, "name", None) for s in program.statements]
    assert "json::lib::parse" in symbols
    assert "toml::lib::parse" in symbols


def test_the_native_binary_and_the_interpreter_agree(workspace):
    """The oracle. A package import must not be a backend-only feature."""
    pytest.importorskip("llvmlite")
    if not have_linker():
        pytest.skip("no system linker")
    from omnilang.ffi import link_flags
    from omnilang.interpreter import Interpreter
    from omnilang.llvm_codegen import compile_to_object

    source = (
        "import json\nimport toml\nimport toml.table\nfrom json import parse\n"
        'println(json.parse("abcd"))\n'
        'println(toml.parse("abcd"))\n'
        "println(table.rows())\n"
        'println(parse("abcd"))\n'
    )
    program, typed = _build(workspace, source)

    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        Interpreter(typed=typed).run_sync(program)
    interpreted = buffer.getvalue()

    with tempfile.TemporaryDirectory() as directory:
        obj = Path(directory) / "a.o"
        obj.write_bytes(compile_to_object(program, module_name="app"))
        binary = Path(executable_path(str(Path(directory) / "a")))
        link(str(obj), str(binary), link_flags(program)).check_returncode()
        compiled = subprocess.run([str(binary)], capture_output=True, text=True).stdout

    assert compiled == interpreted == "4\n8\n7\n4\n"


# -- one name per import --------------------------------------------------


def test_a_package_import_binds_the_package_name(workspace):
    program, _ = _build(workspace, 'import json\nprintln(json.parse("ab"))\n')
    assert program is not None


def test_a_submodule_import_binds_the_last_segment(workspace):
    """`import toml.table` binds `table`, not `toml`.

    `toml.table.rows()` is therefore an error: `toml` is not bound at
    all. Reaching it would need a namespace tree, and then `import toml`
    alone making `toml.table.rows()` work or not would depend on import
    order — the Python behaviour worth refusing to reproduce.

    M49's `export import` does not weaken this. A third segment exists
    only where the imported module *declared* the middle name itself, so
    it is never discovered from elsewhere in the program.
    """
    _build(workspace, "import toml.table\nprintln(table.rows())\n")
    error = _error(workspace, "import toml.table\nprintln(toml.table.rows())\n")
    assert error is not None


def test_a_package_can_be_aliased(workspace):
    _build(workspace, 'import json as j\nprintln(j.parse("ab"))\n')
    error = _error(workspace, 'import json as j\nprintln(json.parse("ab"))\n')
    assert error is not None, "the original name is not also bound"


def test_a_package_is_not_a_value(workspace):
    error = _error(workspace, "import json\nlet m = json\n")
    assert isinstance(error, ResolveNameError), error
    assert "is a module, not a value" in str(error)


# -- the export boundary --------------------------------------------------


def test_a_non_exported_name_is_unreachable_through_a_package(workspace):
    """What `export` means, for the first time.

    The manual said plainly that it meant nothing: "`export` doesn't
    hide anything; it only *checks*". Across a package boundary it
    hides.
    """
    error = _error(workspace, 'import json\nprintln(json.internal("x"))\n')
    assert isinstance(error, ResolveNameError), error
    assert "'internal' is not declared in 'json'" in str(error)
    assert "it has: parse" in str(error), "says what is actually public"


def test_a_from_import_cannot_take_a_non_exported_name(workspace):
    error = _error(workspace, 'from json import internal\nprintln(internal("x"))\n')
    assert error is not None
    assert "not exported from" in str(error)


def test_a_from_import_binds_only_what_it_names(workspace):
    _build(workspace, 'from json import parse\nprintln(parse("abcd"))\n')
    error = _error(workspace, 'from json import parse\nprintln(internal("x"))\n')
    assert error is not None


# -- without a package map ------------------------------------------------


def test_a_package_import_with_no_manifest_says_so(tmp_path):
    """The reserved parse error became a resolver question.

    It used to be "package imports aren't supported yet", which was the
    truth. They are supported now; what is missing in a bare file is
    somewhere to look, and the message says that and offers the quoted
    path that does work.
    """
    entry = tmp_path / "main.om"
    entry.write_text("import http\n")
    source = entry.read_text()
    parser = Parser(tokenize(source), source, file_path=entry)
    with pytest.raises(OmniError) as excinfo:
        splice(parser, parser.parse_module(), DefaultResolver(entry=entry))
    message = str(excinfo.value)
    assert "no package named 'http' is available" in message
    assert "omni.toml" in message
    assert 'import "./http.om"' in message, "offers the thing that does work"


def test_an_unknown_package_names_the_ones_that_exist(workspace):
    error = _error(workspace, "import yaml\nprintln(1)\n")
    assert error is not None
    message = str(error)
    assert "no package named 'yaml'" in message
    assert "json" in message and "toml" in message


def test_a_package_with_no_such_module_says_where_it_looked(workspace):
    error = _error(workspace, "import toml.missing\nprintln(1)\n")
    assert error is not None
    assert "has no module 'toml.missing'" in str(error)


# -- the parser accepts the syntax on its own -----------------------------


def test_the_parser_records_a_dotted_package_path(tmp_path):
    entry = tmp_path / "main.om"
    source = 'import geo.vec\nfrom http import get\nimport "./x.om"\n'
    entry.write_text(source)
    module = Parser(tokenize(source), source, file_path=entry).parse_module()
    assert [(r.package, r.alias, r.names) for r in module.imports] == [
        (("geo", "vec"), "vec", None),
        (("http",), None, ("get",)),
        (None, None, None),
    ]
