"""Tests for the module loader — who owns the import graph.

An `import` in Omni is a textual include (ADR #12), and it used to be
resolved by the parser as it went: a nested `Parser` per import edge,
with a dedup set and an in-progress set threaded through by reference.
`loader.py` took that over so that **a module is parsed exactly once per
program**, which is the property every test here is really about.

That property did not matter while an import was only a splice. It
matters as soon as a module has an identity, because parsing a file
twice would give it two — two sets of symbols, two definitions of every
function in it. The old parser parsed a popular module once per edge,
and `from ... import` re-parsed a file it had *already* spliced on
purpose, to validate names against it. Both were harmless then and are
load-bearing now, so both are pinned.

The refactor's acceptance test was byte-identity: the spliced statement
list, the `ImportRecord` side table and the position count for all 100
Omni sources in the repository, before and after, identical. That
comparison cannot survive as a test, so what survives is the behaviour
it was protecting — splice order, dedup, cycle handling — plus the read
counting that the old design could not have passed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang import ast_nodes as ast
from omnilang.errors import ParseError
from omnilang.lexer import tokenize
from omnilang.parser import Parser

REPO = Path(__file__).resolve().parents[2]


def _parse(path: Path):
    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    return parser.parse_program(), parser


class _ReadCounter:
    """Counts `Path.read_bytes` calls per file, without stubbing them out.

    A spy rather than a fake: the real read still happens, so the parse
    under test is the real parse and the count is the only thing added.
    """

    def __init__(self, monkeypatch):
        self.reads: dict[str, int] = {}
        real = Path.read_bytes

        def counting(inner_self, *args, **kwargs):
            self.reads[inner_self.name] = self.reads.get(inner_self.name, 0) + 1
            return real(inner_self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_bytes", counting)


# -- one parse per module -------------------------------------------------


def test_a_diamond_reads_the_shared_module_once(tmp_path, monkeypatch):
    """`h.om` is imported by two files that are both imported by a third.

    The old parser read it twice — once per edge — and relied on a shared
    dedup set to throw the second result away. Doing the work and
    discarding it was affordable; giving the module two identities is
    not.
    """
    (tmp_path / "h.om").write_text("def helper() -> Int { return 7 }\n")
    (tmp_path / "a.om").write_text('import "./h.om"\ndef from_a() -> Int { return helper() }\n')
    (tmp_path / "b.om").write_text('import "./h.om"\ndef from_b() -> Int { return helper() }\n')
    main = tmp_path / "main.om"
    main.write_text('import "./a.om"\nimport "./b.om"\nprintln(from_a() + from_b())\n')

    counter = _ReadCounter(monkeypatch)
    program, _ = _parse(main)

    assert counter.reads["h.om"] == 1, counter.reads
    # And it is spliced exactly once, not twice. Its declaration is
    # module-qualified, because `h.om` is not the entry module.
    helpers = [
        s
        for s in program.statements
        if isinstance(s, ast.FunctionDecl) and s.name == "h::helper"
    ]
    assert len(helpers) == 1
    # Both intermediates reach it, because both imported it themselves.
    assert {"a::from_a", "b::from_b"} <= {
        s.name for s in program.statements if isinstance(s, ast.FunctionDecl)
    }


def test_a_from_import_of_an_already_spliced_file_does_not_reparse_it(tmp_path, monkeypatch):
    """The re-parse that used to be deliberate.

    `from ... import` has to check its names against the target's
    declarations, so the old parser re-parsed the target even when a
    plain `import` had already spliced it. The names still get checked —
    against the cached parse.
    """
    (tmp_path / "h.om").write_text("export def helper() -> Int { return 7 }\n")
    main = tmp_path / "main.om"
    main.write_text('import "./h.om"\nfrom "./h.om" import helper\nprintln(helper())\n')

    counter = _ReadCounter(monkeypatch)
    program, parser = _parse(main)

    assert counter.reads["h.om"] == 1, counter.reads
    # The second import contributed nothing, and says so.
    assert [record.duplicate for record in parser.imports] == [False, True]
    # The name check still ran: this one passes, and a bad one fails.
    assert len([s for s in program.statements if isinstance(s, ast.FunctionDecl)]) == 1


def test_a_from_import_still_rejects_a_private_name_from_a_cached_module(tmp_path):
    """Caching must not weaken the check it made redundant."""
    (tmp_path / "h.om").write_text("def private_helper() -> Int { return 7 }\n")
    main = tmp_path / "main.om"
    main.write_text('import "./h.om"\nfrom "./h.om" import private_helper\n')

    with pytest.raises(ParseError) as excinfo:
        _parse(main)
    assert "not exported from" in str(excinfo.value)


# -- splice position ------------------------------------------------------


def test_an_import_splices_where_it_was_written(tmp_path):
    """Statement order is the only initialization order Omni has.

    A library's top-level statements run inside `main` in splice order
    (`ir/lower.py`), so moving a splice moves when its side effects
    happen. `ImportRequest.index` is what keeps it exact.
    """
    (tmp_path / "first.om").write_text('println("from first")\n')
    (tmp_path / "second.om").write_text('println("from second")\n')
    main = tmp_path / "main.om"
    main.write_text(
        'println("before")\n'
        'import "./first.om"\n'
        'println("between")\n'
        'import "./second.om"\n'
        'println("after")\n'
    )

    program, _ = _parse(main)
    printed = [
        s.expr.args[0].value
        for s in program.statements
        if isinstance(s, ast.ExprStmt)
    ]
    assert printed == ["before", "from first", "between", "from second", "after"]


def test_two_adjacent_imports_both_splice(tmp_path):
    """Two imports in a row share a statement index; neither is lost."""
    (tmp_path / "a.om").write_text('println("a")\n')
    (tmp_path / "b.om").write_text('println("b")\n')
    main = tmp_path / "main.om"
    main.write_text('import "./a.om"\nimport "./b.om"\nprintln("main")\n')

    program, _ = _parse(main)
    printed = [
        s.expr.args[0].value
        for s in program.statements
        if isinstance(s, ast.ExprStmt)
    ]
    assert printed == ["a", "b", "main"]


# -- cycles ---------------------------------------------------------------


def test_a_plain_import_cycle_terminates(tmp_path):
    """Two files importing each other. Dedup is what stops the recursion."""
    (tmp_path / "a.om").write_text('import "./b.om"\ndef from_a() -> Int { return 1 }\n')
    (tmp_path / "b.om").write_text('import "./a.om"\ndef from_b() -> Int { return 2 }\n')
    main = tmp_path / "main.om"
    main.write_text('import "./a.om"\nprintln(from_a() + from_b())\n')

    program, _ = _parse(main)
    names = {s.name for s in program.statements if isinstance(s, ast.FunctionDecl)}
    assert names == {"a::from_a", "b::from_b"}


def test_a_circular_from_import_is_an_error(tmp_path):
    """It cannot be answered: the target's exports are not known yet."""
    (tmp_path / "a.om").write_text('from "./b.om" import b_thing\nexport let a_thing = 1\n')
    (tmp_path / "b.om").write_text('from "./a.om" import a_thing\nexport let b_thing = 2\n')
    main = tmp_path / "main.om"
    main.write_text('from "./a.om" import a_thing\nprintln(a_thing)\n')

    with pytest.raises(ParseError) as excinfo:
        _parse(main)
    assert "circular 'from' import" in str(excinfo.value)


# -- the parser no longer walks -------------------------------------------


def test_parse_module_records_imports_without_following_them(tmp_path, monkeypatch):
    """`parse_module` is one file, and touches no other.

    This is the seam the whole change exists to create: a parse that
    needs no filesystem is what lets the loader decide what a path
    means — the resolver a package manager has to supply.
    """
    main = tmp_path / "main.om"
    main.write_text('import "./missing.om"\nfrom "./also-missing.om" import x\n')

    source = main.read_text()
    counter = _ReadCounter(monkeypatch)
    module = Parser(tokenize(source), source, file_path=main).parse_module()

    # Neither target exists, and parsing did not care.
    assert counter.reads == {}
    assert [(r.path, r.names) for r in module.imports] == [
        ("./missing.om", None),
        ("./also-missing.om", ("x",)),
    ]
    assert module.statements == ()


def test_a_missing_import_target_is_still_a_clear_error(tmp_path):
    """Deferred to the loader, not dropped."""
    main = tmp_path / "main.om"
    main.write_text('import "./nope.om"\n')
    with pytest.raises(ParseError) as excinfo:
        _parse(main)
    assert "cannot import './nope.om'" in str(excinfo.value)


def test_an_import_without_a_file_path_is_refused_at_parse_time(tmp_path):
    """An import needs to know which file is importing."""
    source = 'import "./x.om"\n'
    with pytest.raises(ParseError) as excinfo:
        Parser(tokenize(source), source).parse_program()
    assert "can only be used when parsing from a real file" in str(excinfo.value)


# -- the real corpus ------------------------------------------------------


_IMPORTERS = [
    REPO / "examples" / "12_modules_export_import.om",
    REPO / "examples" / "21_regex.om",
    REPO / "compiler" / "omnic" / "codegen.om",
    REPO / "compiler" / "omnic" / "types.om",
    REPO / "compiler" / "omnic" / "parser.om",
]


@pytest.mark.parametrize("path", _IMPORTERS, ids=lambda p: p.name)
def test_every_real_importer_parses_each_module_once(path, monkeypatch):
    """The repository's own multi-file programs, counted.

    `compiler/omnic`'s chain is the deepest one that exists
    (`codegen -> types -> parser -> lexer`), and `examples/21_regex.om`
    is the only program that imports the standard library.
    """
    counter = _ReadCounter(monkeypatch)
    _parse(path)
    repeated = {name: n for name, n in counter.reads.items() if n > 1}
    assert repeated == {}, repeated


# -- file scoping ---------------------------------------------------------


def _check(path: Path):
    """Parse and type-check, returning the error message or None."""
    from omnilang.errors import OmniError
    from omnilang.infer import TypeChecker

    source = path.read_text()
    try:
        parser = Parser(tokenize(source), source, file_path=path)
        program = parser.parse_program()
        TypeChecker().check_program(program, parser.positions, source)
    except OmniError as exc:
        return str(exc)
    return None


def test_a_library_no_longer_occupies_the_importing_programs_namespace(tmp_path):
    """The bug this whole change exists to fix, reproduced in miniature.

    `std/regex.om` has 56 top-level declarations and exports 9, so
    importing Omni's own standard library used to occupy 56 global
    names: a program that declared its own `search`, `Node` or `Cursor`
    simply would not compile.
    """
    (tmp_path / "lib.om").write_text(
        "export def public_thing() -> Int { return 1 }\n"
        "def search(s: String) -> Bool { return true }\n"
        "class Node { label: String }\n"
    )
    main = tmp_path / "main.om"
    main.write_text(
        'import "./lib.om"\n'
        "def search(a: Int) -> Int { return a }\n"
        "class Node { n: Int }\n"
        "println(search(1))\n"
        "println(public_thing())\n"
    )
    assert _check(main) is None


def test_a_name_imported_into_one_file_does_not_leak_into_another(tmp_path):
    """File-scoped means file-scoped.

    `a.om` imports the helper; `b.om` does not. Under the old flat
    splice `b.om` could call it anyway, because everything landed in one
    global scope and which file had asked for it was not recorded
    anywhere.
    """
    (tmp_path / "h.om").write_text("export def helper() -> Int { return 7 }\n")
    (tmp_path / "a.om").write_text(
        'import "./h.om"\ndef via_a() -> Int { return helper() }\n'
    )
    (tmp_path / "b.om").write_text("def via_b() -> Int { return helper() }\n")
    main = tmp_path / "main.om"
    main.write_text('import "./a.om"\nimport "./b.om"\nprintln(via_a() + via_b())\n')

    message = _check(main)
    assert message is not None, "b.om must not see a.om's import"
    assert "helper" in message


def test_export_finally_hides_what_it_always_claimed_to(tmp_path):
    """`from ... import a` binds `a`, and nothing else.

    The manual was explicit that this did not work: "`export` doesn't
    hide anything; it only *checks*". It hides now.
    """
    (tmp_path / "lib.om").write_text(
        "export def public_thing() -> Int { return 1 }\n"
        "def private_thing() -> Int { return 2 }\n"
    )
    main = tmp_path / "main.om"
    main.write_text(
        'from "./lib.om" import public_thing\nprintln(private_thing())\n'
    )
    message = _check(main)
    assert message is not None, "a non-exported name must not be reachable"
    assert "private_thing" in message


def test_a_plain_import_still_sees_everything_in_the_target(tmp_path):
    """The compatibility hinge.

    A quoted `import "./x.om"` binds *all* of the target's top-level
    names, exported or not — it consults what the module declares, not
    what it exports. Without that, every existing multi-file program in
    the repository would have broken.
    """
    (tmp_path / "lib.om").write_text(
        "export def public_thing() -> Int { return 1 }\n"
        "def private_thing() -> Int { return 2 }\n"
    )
    main = tmp_path / "main.om"
    main.write_text('import "./lib.om"\nprintln(public_thing() + private_thing())\n')
    assert _check(main) is None


def test_an_import_is_not_transitive(tmp_path):
    """Importing `a.om` does not hand you what `a.om` imported.

    This is what broke `compiler/omnic/codegen.om`, which referenced
    `Node` 54 times while importing only `types.om` — reaching the
    parser's declarations through a file that happened to import it.
    One added import line fixed it, and made a real dependency visible.
    """
    (tmp_path / "deep.om").write_text("export def deep_thing() -> Int { return 1 }\n")
    (tmp_path / "mid.om").write_text(
        'import "./deep.om"\nexport def mid_thing() -> Int { return deep_thing() }\n'
    )
    main = tmp_path / "main.om"
    main.write_text('import "./mid.om"\nprintln(deep_thing())\n')

    message = _check(main)
    assert message is not None, "deep.om's names must not arrive via mid.om"
    assert "deep_thing" in message

    # Importing it directly works, and does not duplicate the module.
    main.write_text(
        'import "./mid.om"\nimport "./deep.om"\nprintln(mid_thing() + deep_thing())\n'
    )
    assert _check(main) is None


def test_two_packages_may_each_declare_the_same_name(tmp_path):
    """The acceptance case for the whole design.

    Two independent libraries that each declare `parse`, both used in
    one program. Before this, `infer.py` rejected it outright with
    "'parse' is already in use" and there was no namespace to
    disambiguate with.
    """
    (tmp_path / "json.om").write_text(
        'export def parse(s: String) -> Int { return len(s) }\n'
    )
    (tmp_path / "toml.om").write_text(
        'export def parse(s: String) -> Int { return len(s) * 2 }\n'
    )
    (tmp_path / "use_json.om").write_text(
        'import "./json.om"\nexport def via_json(s: String) -> Int { return parse(s) }\n'
    )
    (tmp_path / "use_toml.om").write_text(
        'import "./toml.om"\nexport def via_toml(s: String) -> Int { return parse(s) }\n'
    )
    main = tmp_path / "main.om"
    main.write_text(
        'import "./use_json.om"\n'
        'import "./use_toml.om"\n'
        'println(via_json("abcd"))\n'
        'println(via_toml("abcd"))\n'
    )
    assert _check(main) is None


def test_importing_one_module_twice_in_one_file_is_reported(tmp_path):
    """And importing it from two *different* files is not.

    Program-wide duplication used to be the warning's definition, which
    made it fire on a legitimate diamond: two files importing one helper
    is how a helper gets used.
    """
    from omnilang.lint import lint_program

    (tmp_path / "h.om").write_text("export def helper() -> Int { return 1 }\n")
    (tmp_path / "a.om").write_text(
        'import "./h.om"\nexport def from_a() -> Int { return helper() }\n'
    )
    (tmp_path / "b.om").write_text(
        'import "./h.om"\nexport def from_b() -> Int { return helper() }\n'
    )

    twice = tmp_path / "twice.om"
    twice.write_text('import "./h.om"\nimport "./h.om"\nprintln(helper())\n')
    source = twice.read_text()
    parser = Parser(tokenize(source), source, file_path=twice)
    program = parser.parse_program()
    codes = [
        d.code
        for d in lint_program(program, source, parser.positions, parser.imports, "twice.om")
    ]
    assert "duplicate-import" in codes

    diamond = tmp_path / "diamond.om"
    diamond.write_text(
        'import "./a.om"\nimport "./b.om"\nprintln(from_a() + from_b())\n'
    )
    source = diamond.read_text()
    parser = Parser(tokenize(source), source, file_path=diamond)
    program = parser.parse_program()
    codes = [
        d.code
        for d in lint_program(
            program, source, parser.positions, parser.imports, "diamond.om"
        )
    ]
    assert "duplicate-import" not in codes, codes
