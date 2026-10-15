"""Tests for the editor-facing surface: diagnostics, symbols, and the
data files the VS Code extension is made of.

**The point of this file is that the extension re-implements nothing.**
Diagnostics come from `omni analyze` and the outline from
`omni symbols`, both built from the real parser and type checker, so an
extension cannot disagree with the compiler about what the language is.
The one exception is syntax *highlighting*, because TextMate grammars
are how VS Code colours text before anything has run — so the grammar is
the only part that can drift, and it is checked here against the lexer's
own keyword table rather than against a copy of it.

The zero-based conversion is tested by *reading the text the range
covers*, not by asserting numbers. LSP positions are zero-based and
Omni's are one-based, which is the single most likely thing to get wrong
here; an off-by-one that still produces plausible numbers would pass any
test that only compared integers.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from omnilang.diagnostics import analyze, to_json, to_lsp
from omnilang.errors import Severity

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples"
VSCODE = REPO / "editors" / "vscode"


def _covered(source: str, diagnostic: dict) -> str:
    """The exact text an editor would underline for this diagnostic."""
    lines = source.split("\n")
    start, end = diagnostic["range"]["start"], diagnostic["range"]["end"]
    if start["line"] == end["line"]:
        return lines[start["line"]][start["character"] : end["character"]]
    return lines[start["line"]][start["character"] :]


# -- the unified analysis -------------------------------------------------


def test_errors_and_warnings_come_back_together():
    source = (
        "let scale = 10\n"
        "\n"
        "def area(w: Int, h: Int, label: String) -> Int {\n"
        "    let scale = 2\n"
        "    return w * h * scale\n"
        "}\n"
        "\n"
        'let bad: Int = "not an int"\n'
        "\n"
        'println(area(2, 3, "m") + scale)\n'
    )
    diagnostics = analyze(source)
    codes = sorted({d.code for d in diagnostics})
    assert "type-error" in codes
    assert "unused-binding" in codes
    assert "shadowed-binding" in codes
    assert any(d.severity is Severity.ERROR for d in diagnostics)
    assert any(d.severity is Severity.WARNING for d in diagnostics)


def test_every_type_error_is_reported_not_only_the_first():
    """Why `collect_errors` exists.

    A compiler is right to stop at the first error. An editor is not —
    showing one squiggle at a time, and only revealing the second once
    the first is fixed and the file saved, is the difference between a
    language that feels supported and one that does not.
    """
    source = 'let a: Int = "x"\nlet b: Bool = 42\nlet c: String = true\n'
    errors = [d for d in analyze(source) if d.severity is Severity.ERROR]
    assert len(errors) == 3
    assert [d.span.line for d in errors] == [1, 2, 3]


def test_a_failed_let_does_not_cascade_into_undefined_variable_errors():
    """`_recover_binding`'s reason for existing.

    Without it, one bad `let total: Int = "x"` makes every later `total`
    a second error about an undefined variable — cascades that bury the
    one real finding and that an editor would draw as a wall of
    squiggles.
    """
    source = 'let total: Int = "x"\nprintln(total)\nprintln(total + 1)\n'
    errors = [d for d in analyze(source) if d.severity is Severity.ERROR]
    assert len(errors) == 1
    assert "total" in errors[0].message
    assert not any("not defined" in d.message or "undefined" in d.message for d in errors)


def test_a_parse_error_is_the_only_thing_reported():
    # No AST, so nothing else can run. One diagnostic is the only honest
    # answer.
    diagnostics = analyze("def f( {\n")
    assert len(diagnostics) == 1
    assert diagnostics[0].code == "parse-error"
    assert diagnostics[0].severity is Severity.ERROR


def test_linting_still_happens_on_a_file_that_does_not_type_check():
    # An unused variable is worth knowing about in a file that does not
    # yet compile, and withholding it until the types resolve would
    # withhold it exactly when it is wanted.
    source = 'def f() {\n    let unused = 1\n}\n\nlet bad: Int = "x"\nf()\n'
    codes = {d.code for d in analyze(source)}
    assert "type-error" in codes
    assert "unused-binding" in codes


# -- the LSP conversion ---------------------------------------------------


def test_every_range_lands_on_the_text_it_is_about():
    """Checked by reading the covered text, not by comparing numbers.

    An off-by-one that still produced plausible integers would pass any
    test that only compared integers.
    """
    source = (
        "let scale = 10\n"
        "\n"
        "def area(w: Int, h: Int, label: String) -> Int {\n"
        "    let scale = 2\n"
        "    return w * h * scale\n"
        "}\n"
        'let bad: Int = "not an int"\n'
        'println(area(2, 3, "m") + scale)\n'
    )
    payload = to_json(analyze(source))
    by_code = {}
    for d in payload["diagnostics"]:
        by_code.setdefault(d.get("code"), []).append(_covered(source, d))

    # A binding's squiggle underlines the *name*, not the whole line.
    assert "label" in by_code["unused-binding"]
    assert "bad" in by_code["unused-binding"]
    assert by_code["shadowed-binding"] == ["scale"]
    # A type error is reported at statement granularity, which is the
    # granularity the checker works at, so it covers the statement.
    assert by_code["type-error"] == ['let bad: Int = "not an int"']


def test_no_range_is_empty_anywhere_in_the_corpus():
    # A zero-width range draws nothing, so a diagnostic with one is
    # invisible — the worst possible outcome for a tool whose only job
    # is to be seen.
    for path in sorted(EXAMPLES.glob("*.om")):
        source = path.read_text()
        for d in to_json(analyze(source, path))["diagnostics"]:
            start, end = d["range"]["start"], d["range"]["end"]
            assert (end["line"], end["character"]) > (start["line"], start["character"]), (
                path.name,
                d,
            )


def test_lsp_positions_are_zero_based():
    source = "let x: Int = true\n"
    payload = to_json(analyze(source, lint=False))
    assert payload["diagnostics"][0]["range"]["start"]["line"] == 0
    assert analyze(source, lint=False)[0].span.line == 1


def test_a_note_without_a_location_survives_into_the_message():
    # LSP's `relatedInformation` needs a location, and the suggested fix
    # is the most useful thing a diagnostic carries — losing it to a
    # schema detail would be perverse.
    diagnostics = analyze('def f() {\n    let unused = 1\n}\n\nf()\n')
    payload = to_lsp(diagnostics[0])
    assert "help:" in payload["message"]
    assert "_unused" in payload["message"]


def test_severity_maps_to_lsps_own_numbers():
    assert to_lsp(analyze("let x: Int = true\n", lint=False)[0])["severity"] == 1
    warning = next(d for d in analyze('def f() {\n    let u = 1\n}\n\nf()\n') if d.severity is Severity.WARNING)
    assert to_lsp(warning)["severity"] == 2


# -- symbols --------------------------------------------------------------


def _symbols(path: Path) -> list:
    from omnilang.lexer import tokenize
    from omnilang.parser import Parser
    from omnilang.symbols import document_symbols

    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    return document_symbols(parser.parse_program(), parser.positions)


def test_the_outline_nests_methods_under_their_class():
    symbols = _symbols(EXAMPLES / "17_encapsulation.om")
    player = next(s for s in symbols if s["name"] == "Player")
    assert player["kind"] == 5  # LSP SymbolKind.Class
    assert player["detail"] == "class: Describable"
    names = {child["name"] for child in player["children"]}
    # Player's *own* members. `describe` is a trait default and lives
    # under `Describable`, because that is where the AST puts it —
    # showing inherited methods under the class would be the outline
    # inventing structure the source does not have.
    assert {"name_", "health", "__init__", "takeDamage", "sameNameAs"} <= names
    assert "describe" not in names
    describable = next(s for s in symbols if s["name"] == "Describable")
    assert "describe" in {c["name"] for c in describable["children"]}


def test_a_method_signature_is_rendered_from_the_annotations_as_written():
    # From the annotations, not the checker's resolved types, because
    # this has to work on a file that does not type-check — which is
    # most of the time an editor asks.
    symbols = _symbols(EXAMPLES / "17_encapsulation.om")
    player = next(s for s in symbols if s["name"] == "Player")
    damage = next(c for c in player["children"] if c["name"] == "takeDamage")
    assert damage["detail"] == "(amount: Int)"
    describable = next(s for s in symbols if s["name"] == "Describable")
    prefix = next(c for c in describable["children"] if c["name"] == "prefix")
    assert prefix["detail"] == "private () -> String"


def test_let_and_var_are_distinguished_in_the_outline():
    from omnilang.lexer import tokenize
    from omnilang.parser import Parser
    from omnilang.symbols import document_symbols

    source = "let fixed = 1\nvar moving = 2\nprintln(fixed + moving)\n"
    parser = Parser(tokenize(source), source)
    symbols = document_symbols(parser.parse_program(), parser.positions)
    kinds = {s["name"]: s["kind"] for s in symbols}
    assert kinds["fixed"] == 14  # Constant — a `let` cannot be reassigned
    assert kinds["moving"] == 13  # Variable


def test_an_enum_lists_its_variants():
    symbols = _symbols(EXAMPLES / "11_enums_and_pattern_matching.om")
    enums = [s for s in symbols if s["kind"] == 10]
    assert enums
    assert all("children" in e for e in enums)


@pytest.mark.parametrize("name", sorted(p.name for p in EXAMPLES.glob("*.om")))
def test_every_example_produces_a_well_formed_outline(name):
    # Not "a non-empty outline": `01_hello.om` is one `print` call and
    # declares nothing, so an empty outline is the correct answer. What
    # every symbol must have is a real position and a known kind.
    symbols = _symbols(EXAMPLES / name)
    for symbol in symbols:
        assert symbol["line"] >= 1
        assert symbol["column"] >= 1
        assert symbol["kind"] in {5, 6, 8, 10, 11, 12, 13, 14, 22}
    # And an example with a top-level `def` must produce a symbol for
    # it — the check that the outline is not simply always empty.
    if any(line.startswith("def ") for line in (EXAMPLES / name).read_text().splitlines()):
        assert any(s["kind"] == 12 for s in symbols), name


# -- the CLI the extension actually runs ----------------------------------


def _omni(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "omnilang.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(REPO / "interpreter"),
    )


def test_omni_analyze_always_exits_zero_and_prints_json(tmp_path):
    """A tool that had to distinguish "the file has errors" from "omni
    failed to run" by exit code could not, which is why the JSON carries
    it instead."""
    broken = tmp_path / "broken.om"
    broken.write_text('let bad: Int = "x"\n')
    result = _omni("analyze", str(broken))
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["uri"].startswith("file://")
    assert payload["diagnostics"]


def test_omni_analyze_on_an_unparseable_file_still_prints_json(tmp_path):
    broken = tmp_path / "broken.om"
    broken.write_text("def f( {\n")
    result = _omni("analyze", str(broken))
    assert result.returncode == 0
    assert len(json.loads(result.stdout)["diagnostics"]) == 1


def test_omni_symbols_on_an_unparseable_file_prints_an_empty_list(tmp_path):
    # An editor asks for symbols on every keystroke, including the ones
    # mid-token.
    broken = tmp_path / "broken.om"
    broken.write_text("class {\n")
    result = _omni("symbols", str(broken))
    assert result.returncode == 0
    assert json.loads(result.stdout) == []


def test_check_json_reports_every_error_where_the_human_form_reports_one(tmp_path):
    program = tmp_path / "p.om"
    program.write_text('let a: Int = "x"\nlet b: Bool = 42\n')

    human = _omni("check", str(program))
    assert human.returncode == 1
    assert human.stderr.count("error:") == 1

    machine = _omni("check", "--json", str(program))
    assert machine.returncode == 1
    assert len(json.loads(machine.stdout)["diagnostics"]) == 2


def test_check_json_carries_no_warnings_and_lint_json_carries_no_errors(tmp_path):
    program = tmp_path / "p.om"
    program.write_text('def f() {\n    let unused = 1\n}\n\nlet bad: Int = "x"\nf()\n')
    errors = json.loads(_omni("check", "--json", str(program)).stdout)["diagnostics"]
    warnings = json.loads(_omni("lint", "--json", str(program)).stdout)["diagnostics"]
    assert all(d["severity"] == 1 for d in errors)
    assert all(d["severity"] == 2 for d in warnings)


def test_every_existing_command_still_behaves_exactly_as_before(tmp_path):
    # `collect_errors` is off by default precisely so this holds, down
    # to which error is reported.
    program = tmp_path / "p.om"
    program.write_text('println("hi")\n')
    assert _omni("run", str(program)).stdout == "hi\n"
    assert _omni("check", str(program)).returncode == 0


# -- the extension's data files -------------------------------------------


def test_the_extension_manifest_is_valid_and_wires_up_the_language():
    manifest = json.loads((VSCODE / "package.json").read_text())
    assert manifest["main"] == "./src/extension.js"
    language = manifest["contributes"]["languages"][0]
    assert language["id"] == "omni"
    assert language["extensions"] == [".om"]
    grammar = manifest["contributes"]["grammars"][0]
    assert grammar["scopeName"] == "source.omni"
    for relative in (
        language["configuration"],
        grammar["path"],
        manifest["contributes"]["snippets"][0]["path"],
        manifest["main"],
    ):
        assert (VSCODE / relative).exists(), relative


def test_the_extension_declares_no_dependencies():
    """Zero dependencies and no build step, on purpose: the extension
    installs by copying the folder, with nothing to keep in step with a
    toolchain."""
    manifest = json.loads((VSCODE / "package.json").read_text())
    assert "dependencies" not in manifest
    assert "devDependencies" not in manifest
    assert not (VSCODE / "node_modules").exists()


def test_the_grammar_covers_every_keyword_the_lexer_knows():
    """The one part of the extension that can drift from the compiler.

    Highlighting has to happen before anything has run, so it cannot
    come from the parser — which makes this check the only thing
    standing between a new keyword and it rendering as a plain
    identifier.
    """
    from omnilang.tokens import KEYWORDS

    grammar = (VSCODE / "syntaxes" / "omni.tmLanguage.json").read_text()
    missing = [word for word in KEYWORDS if f"{word}" not in grammar]
    assert not missing, f"keywords absent from the grammar: {missing}"


def test_the_grammar_escape_set_matches_the_lexers():
    from omnilang.lexer import _ESCAPES

    grammar = json.loads((VSCODE / "syntaxes" / "omni.tmLanguage.json").read_text())
    pattern = grammar["repository"]["string"]["patterns"][0]["match"]
    for escape in _ESCAPES:
        assert escape in pattern or re.escape(escape) in pattern, escape


def test_every_grammar_regex_compiles():
    # Oniguruma is not Python's `re`, but the constructs used here are
    # the common subset, so this catches an unbalanced group or a stray
    # backslash — the mistakes that would silently disable a rule.
    grammar = json.loads((VSCODE / "syntaxes" / "omni.tmLanguage.json").read_text())

    def walk(node):
        if isinstance(node, dict):
            for key in ("match", "begin", "end"):
                if key in node and isinstance(node[key], str):
                    re.compile(node[key])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(grammar)


def test_the_language_configuration_is_valid_and_matches_omnis_comment_syntax():
    config = json.loads((VSCODE / "language-configuration.json").read_text())
    # Omni has line comments only — the lexer skips `//` to end of line
    # and knows no block form.
    assert config["comments"] == {"lineComment": "//"}
    assert "blockComment" not in config["comments"]
    assert ["{", "}"] in config["brackets"]


def _expand(body: str) -> str:
    """A snippet with its placeholders filled in, as the editor would.

    Handles **nested** placeholders — `${3:println(${2:value})}` is
    valid VS Code snippet syntax and is what makes a tab stop insert
    something useful rather than an empty hole. A single regex cannot
    strip those, which is the whole reason this is a loop: the first
    version of this helper reported three good snippets as broken.
    """
    out = []
    index = 0
    while index < len(body):
        if body.startswith("${", index):
            depth = 1
            cursor = index + 2
            while cursor < len(body) and depth:
                if body[cursor] == "{":
                    depth += 1
                elif body[cursor] == "}":
                    depth -= 1
                cursor += 1
            inner = body[index + 2 : cursor - 1]
            _, _, default = inner.partition(":")
            out.append(_expand(default))
            index = cursor
            continue
        if body[index] == "$" and body[index + 1 : index + 2].isdigit():
            index += 2
            while index < len(body) and body[index].isdigit():
                index += 1
            continue
        out.append(body[index])
        index += 1
    return "".join(out)


def test_the_snippets_are_valid_and_parse_as_omni():
    """A snippet that does not parse is worse than no snippet: it hands
    the programmer broken code and blames them for it. Each one is
    expanded with its placeholders filled and run through the parser."""
    from omnilang.lexer import tokenize
    from omnilang.parser import Parser

    snippets = json.loads((VSCODE / "snippets" / "omni.json").read_text())
    assert snippets
    for name, snippet in snippets.items():
        body = "\n".join(snippet["body"])
        filled = _expand(body)
        if "extern" in filled:
            continue  # needs a real library to link; checked by examples/16
        try:
            Parser(tokenize(filled), filled).parse_program()
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"snippet {name!r} does not parse: {exc}\n{filled}") from None
