"""Splitting a spliced program back into per-module units. ADR #84.

The loader flattens a program's whole import graph into one statement
list. Separate compilation needs it unflattened again -- not re-parsed
or re-resolved, just read back from the side tables the loader already
filled in on the way through.

The invariant worth most here is conservation: every statement lands in
exactly one unit, and no unit invents one. A partition that silently
dropped a module's statements would compile a program missing code,
and the binary would link.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.infer import TypeChecker
from omnilang.lexer import tokenize
from omnilang.parser import Parser
from omnilang.units import CompilationUnit, UnitError, partition, scope_to

REPO = Path(__file__).resolve().parents[2]


def _parse(path: Path):
    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    return parser, parser.parse_program(), source


def _corpus() -> list[Path]:
    paths: list[Path] = []
    for folder in ("examples", "std", "interpreter/stress", "compiler/omnic"):
        paths.extend(sorted((REPO / folder).rglob("*.om")))
    # `examples/errors/` holds programs that are *meant* not to parse.
    return [p for p in paths if "errors" not in p.parts]


@pytest.mark.parametrize("path", _corpus(), ids=lambda p: p.name)
def test_every_statement_lands_in_exactly_one_unit(path: Path):
    """Conservation, over every program in the repository.

    By `id`, not by equality: AST nodes are structurally-equal frozen
    dataclasses, so two `return 1` statements in different modules are
    equal and must still be counted separately -- the same reason the
    loader keys its own side tables this way.
    """
    parser, program, _ = _parse(path)
    units = partition(program, parser)

    seen: list[int] = []
    for unit in units:
        seen.extend(id(statement) for statement in unit.statements)

    assert len(seen) == len(set(seen)), f"{path.name}: a statement is in two units"
    assert set(seen) == {id(s) for s in program.statements}, (
        f"{path.name}: the units and the program disagree about which "
        f"statements exist"
    )


@pytest.mark.parametrize("path", _corpus(), ids=lambda p: p.name)
def test_exactly_one_entry_unit_and_it_comes_last(path: Path):
    """Dependencies before importers, entry module last.

    Link order and initialization order are the same question, so this
    ordering is what the driver calls `__init` in -- a dependency whose
    globals are stored after its importer reads them is the
    static-initialization-order fiasco, and it is not reproducible by
    reading the source.
    """
    parser, program, _ = _parse(path)
    units = partition(program, parser)

    assert [u.is_entry for u in units].count(True) == 1
    assert units[-1].is_entry
    assert units[-1].prefix == "", "the entry module's symbols are unprefixed"


def test_a_module_gets_its_own_statements_and_its_importers_do_not(tmp_path):
    """The partition follows the file a statement was written in, not
    the order the splice happened to put it in."""
    (tmp_path / "dep.om").write_text(
        "export var tally: Int = 0\nexport def bump() -> Int { tally = tally + 1\n"
        "return tally }\n"
    )
    entry = tmp_path / "main.om"
    entry.write_text('import "./dep.om"\nprint(bump())\n')

    parser, program, _ = _parse(entry)
    units = partition(program, parser)

    assert [u.describe() for u in units] == ["dep.om", "<root>"]
    dep, root = units
    assert dep.prefix == "dep"
    assert dep.init_symbol == "dep::__init"
    assert root.init_symbol == "__init"
    assert len(dep.statements) == 2, "the dependency's var and def"
    assert len(root.statements) == 1, "only the entry file's own print"


def test_a_program_with_no_imports_is_one_entry_unit(tmp_path):
    """The loader never runs, so `modules` is empty -- which must not
    be read as "this program has no statements"."""
    entry = tmp_path / "solo.om"
    entry.write_text("let x = 1\nprint(x)\n")
    parser, program, _ = _parse(entry)

    (unit,) = partition(program, parser)
    assert unit.is_entry and unit.prefix == ""
    assert len(unit.statements) == len(program.statements) == 2


def test_a_statement_from_nowhere_is_refused(tmp_path):
    """If `statement_files` and `modules` ever disagree, the partition
    says so. Dropping the statement instead would compile a program
    missing code, and it would link."""
    entry = tmp_path / "solo.om"
    entry.write_text("print(1)\n")
    parser, program, _ = _parse(entry)
    parser.statement_files[id(program.statements[0])] = tmp_path / "ghost.om"

    with pytest.raises(UnitError, match="the loader did not list"):
        partition(program, parser)


# -- the typed view ---------------------------------------------------------


def test_scoping_shares_the_checkers_tables_rather_than_rebuilding_them():
    """A scoped view re-derives nothing: the tables are the same
    objects. Rebuilding them would be a second implementation of the
    checker, free to disagree with the first -- the same reason `.omi`
    carries resolved types instead of type expressions.
    """
    path = REPO / "examples" / "05_classes_and_traits.om"
    parser, program, source = _parse(path)
    typed = TypeChecker().check_program(program, parser.positions, source)
    units = partition(program, parser)

    scoped = scope_to(typed, units[0])
    for table in ("expr_types", "class_is_ref", "class_fields", "class_methods", "stmt_types"):
        original = getattr(typed, table)
        assert original, f"{table} is empty here, so this proves nothing"
        assert getattr(scoped, table) is original, table
    assert scoped.program.statements == units[0].statements


def test_an_empty_table_is_the_one_thing_not_shared():
    """`TypedProgram.__init__` spells its defaults `table or {}`, and an
    empty dict is falsy -- so a view of a program that declares no
    classes gets a *fresh* empty `class_is_ref` rather than the
    original.

    Harmless, because an empty table has nothing to look up, and pinned
    here rather than worked around: the alternative is changing that
    constructor for every caller to make one identity assertion read
    more tidily.
    """
    path = REPO / "examples" / "01_hello.om"
    parser, program, source = _parse(path)
    typed = TypeChecker().check_program(program, parser.positions, source)
    scoped = scope_to(typed, partition(program, parser)[0])
    assert typed.class_is_ref == scoped.class_is_ref == {}


def test_a_scoped_view_pins_the_program_it_was_cut_from():
    """The tables are keyed by `id(node)`, and an id means nothing once
    its object is gone. If the whole program were collected between
    units, a recycled id could return another statement's type -- so
    the view holds the original rather than trusting a caller to.
    """
    path = REPO / "examples" / "12_modules_export_import.om"
    parser, program, source = _parse(path)
    typed = TypeChecker().check_program(program, parser.positions, source)
    scoped = scope_to(typed, partition(program, parser)[0])
    assert scoped._whole_program is typed


def test_a_whole_program_is_not_pinned_to_anything():
    """Only a view sets it, so the slot also says which kind of
    `TypedProgram` is in hand."""
    path = REPO / "examples" / "01_hello.om"
    parser, program, source = _parse(path)
    typed = TypeChecker().check_program(program, parser.positions, source)
    assert typed._whole_program is None
