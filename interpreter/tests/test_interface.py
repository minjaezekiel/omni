"""`.omi` — the module interface artifact (ADR #84).

The claim worth testing hardest is not any single field: it is that an
interface survives a round trip **unchanged**, over real code rather
than over nodes a test author thought to construct. A hand-built
fixture exercises the node kinds whoever wrote it remembered, and the
encoder is generic over 48 dataclasses precisely because that set will
grow.

The second claim is that the hash is stable and means what the cache
needs it to mean. `linkonce_odr` lets the linker silently choose
between two definitions that differ, so a hash that changes when it
should not merely makes builds slow -- but a hash that *fails to
change* when an interface changes is a wrong program.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang import ast_nodes as ast
from omnilang.interface import (
    FORMAT_VERSION,
    Declaration,
    InterfaceError,
    ModuleInterface,
    decode_node,
    encode_node,
)
from omnilang.lexer import tokenize
from omnilang.parser import Parser

REPO = Path(__file__).resolve().parents[2]

#: Every `.om` file in the repository, so the codec is exercised against
#: the language as it is actually written rather than as a test imagines
#: it. `std/` and `compiler/omnic/` are the densest real code here.
SOURCES = sorted(
    p
    for d in ("std", "examples", "compiler/omnic", "interpreter/stress")
    for p in (REPO / d).rglob("*.om")
    # `examples/errors/` exists to *fail* parsing -- each file there is a
    # fixture for one diagnostic. Excluded by path rather than by
    # catching the exception: a `pytest.skip` on any parse failure would
    # also go quiet the day `std/regex.om` stops parsing, which is the
    # one thing this test must not do.
    if "errors" not in p.parts
)
assert SOURCES, "no .om sources found -- the glob is wrong, not the repository"


def _module(path: Path):
    source = path.read_text(encoding="utf-8")
    # `parse_module`, not `parse_program`: an interface describes one
    # module, and `parse_program` splices its imports in.
    return Parser(tokenize(source), source, file_path=path).parse_module()


def _interface_for(path: Path) -> ModuleInterface:
    module = _module(path)
    declarations = []
    for statement in module.statements:
        name = getattr(statement, "name", None)
        if name is None or not getattr(statement, "exported", False):
            continue
        kind = {
            ast.FunctionDecl: "function",
            ast.ClassDecl: "class",
            ast.TraitDecl: "trait",
            ast.EnumDecl: "enum",
        }.get(type(statement), "global")
        declarations.append(
            Declaration(name=name, kind=kind, node=statement, line=0, column=0)
        )
    externs = tuple(
        sorted(
            {
                s.lib
                for s in module.statements
                if isinstance(s, ast.ExternFunctionDecl)
            }
        )
    )
    return ModuleInterface(
        module_id=path.stem, declarations=tuple(declarations), extern_libraries=externs
    )


# -- the codec -------------------------------------------------------------


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(REPO)))
def test_every_declaration_in_the_repository_round_trips(path):
    """Encode, decode, and get an *equal* node back.

    Equality is a real assertion here rather than identity theatre:
    every AST class is a frozen dataclass with `eq=True`, so this
    compares the whole tree field by field, to any depth.
    """
    interface = _interface_for(path)
    restored = ModuleInterface.from_json(interface.to_json())
    assert restored == interface


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(REPO)))
def test_encoding_is_deterministic(path):
    """Two encodings of the same interface are the same bytes.

    The hash is taken over this string, so a dict iterating in a
    different order would make a cache miss out of nothing.
    """
    interface = _interface_for(path)
    assert interface.to_json() == interface.to_json()
    assert ModuleInterface.from_json(interface.to_json()).to_json() == interface.to_json()


def test_a_node_kind_this_compiler_does_not_know_is_an_error_not_a_guess():
    """An `.omi` from a newer compiler holds nodes this one has never
    heard of. Silently dropping one produces an interface that is
    subtly wrong -- a missing method, a missing field -- and compiles."""
    with pytest.raises(InterfaceError, match="unknown AST node"):
        decode_node({"__node__": "QuantumDecl", "name": "x"})


def test_a_field_this_node_does_not_have_is_an_error():
    with pytest.raises(InterfaceError, match="no field"):
        decode_node({"__node__": "IntLiteral", "nonsense": 1})


def test_a_tuple_comes_back_a_tuple():
    """JSON has one sequence type; the AST has two, and its nodes are
    frozen so they can be hashed. A list where a tuple belongs is
    unhashable and fails far away from here."""
    node = ast.FunctionDecl(
        name="f",
        params=(ast.Param("a", ast.TypeExpr("Int")),),
        return_type=ast.TypeExpr("Int"),
        body=ast.Block(()),
    )
    restored = decode_node(encode_node(node))
    assert restored == node
    assert isinstance(restored.params, tuple)
    assert isinstance(restored.body.statements, tuple)
    hash(restored)  # frozen and hashable, as the lowerer requires


# -- the format version ----------------------------------------------------


def test_an_interface_from_another_format_version_is_refused():
    """Not migrated, and not read on a best-effort basis. The fields a
    stale file *does* have still parse, so proceeding means compiling
    against an interface that means something else."""
    data = ModuleInterface(module_id="m").to_data()
    data["format_version"] = FORMAT_VERSION + 1
    with pytest.raises(InterfaceError, match="format version"):
        ModuleInterface.from_data(data)


def test_a_truncated_file_is_an_error_naming_the_file_not_a_traceback():
    with pytest.raises(InterfaceError, match="not a readable .omi"):
        ModuleInterface.from_json('{"module_id": "m"')


# -- the hash --------------------------------------------------------------


def _iface(**kwargs) -> ModuleInterface:
    base = dict(
        module_id="lib",
        declarations=(
            Declaration(
                name="add",
                kind="function",
                node=ast.FunctionDecl(
                    name="add",
                    params=(ast.Param("a", ast.TypeExpr("Int")),),
                    return_type=ast.TypeExpr("Int"),
                    body=ast.Block(()),
                    exported=True,
                ),
                line=1,
                column=1,
            ),
        ),
    )
    base.update(kwargs)
    return ModuleInterface(**base)  # type: ignore[arg-type]


def test_the_hash_is_stable_across_processes():
    """`hash()` is randomized per process and `sha256` is not. A cache
    key that changes when the compiler restarts is not a cache key."""
    assert _iface().interface_hash() == _iface().interface_hash()
    assert len(_iface().interface_hash()) == 64


def test_moving_a_declaration_down_the_file_does_not_rebuild_the_world():
    """Source positions are carried for the language server and
    excluded from the hash. Adding a blank line above a function
    changes where it is, not what it means -- and rebuilding every
    importer for that makes the cache useless exactly when people are
    editing."""
    assert _iface().interface_hash() == _iface(
        declarations=(
            dataclass_replace(_iface().declarations[0], line=99, column=40),
        )
    ).interface_hash()


def test_reordering_declarations_does_not_change_the_hash():
    one = Declaration("a", "function", ast.TypeExpr("Int"), 1, 1)
    two = Declaration("b", "function", ast.TypeExpr("Int"), 2, 1)
    assert (
        _iface(declarations=(one, two)).interface_hash()
        == _iface(declarations=(two, one)).interface_hash()
    )


def test_changing_a_signature_changes_the_hash():
    changed = dataclass_replace(
        _iface().declarations[0],
        node=ast.FunctionDecl(
            name="add",
            params=(ast.Param("a", ast.TypeExpr("String")),),  # was Int
            return_type=ast.TypeExpr("Int"),
            body=ast.Block(()),
            exported=True,
        ),
    )
    assert _iface().interface_hash() != _iface(declarations=(changed,)).interface_hash()


def test_changing_a_generic_body_changes_the_hash():
    """The price ADR #84 records for monomorphizing in the importer: a
    generic's body is part of its interface, so editing it rebuilds
    every importer. Asserted, because it is the surprising half of the
    bargain and someone will later try to 'optimise' it away."""
    def generic(body: ast.Block) -> Declaration:
        return Declaration(
            name="identity",
            kind="function",
            node=ast.FunctionDecl(
                name="identity",
                params=(ast.Param("x", ast.TypeExpr("T")),),
                return_type=ast.TypeExpr("T"),
                body=body,
                type_params=(ast.TypeParam("T"),),
                exported=True,
            ),
            line=1,
            column=1,
        )

    empty = generic(ast.Block(()))
    with_body = generic(ast.Block((ast.ReturnStmt(ast.Identifier("x")),)))
    assert (
        _iface(declarations=(empty,)).interface_hash()
        != _iface(declarations=(with_body,)).interface_hash()
    )


def test_an_extern_library_is_part_of_the_interface():
    """It reaches the link line of every program that transitively
    imports this module, so a change to it has to rebuild them."""
    assert (
        _iface().interface_hash()
        != _iface(extern_libraries=("libm",)).interface_hash()
    )


def test_the_module_id_is_part_of_the_hash():
    """A module's symbols carry its `::` prefix, so the same source at
    a different place in the dependency graph is a different
    interface."""
    assert _iface().interface_hash() != _iface(module_id="other").interface_hash()


def dataclass_replace(instance, **changes):
    import dataclasses

    return dataclasses.replace(instance, **changes)


# -- the file ---------------------------------------------------------------


def test_an_interface_survives_a_trip_through_the_filesystem(tmp_path):
    path = tmp_path / "lib.omi"
    _iface().write(path)
    assert ModuleInterface.read(path) == _iface()
    assert ModuleInterface.read(path).interface_hash() == _iface().interface_hash()


def test_the_file_is_readable_by_a_person(tmp_path):
    """Not a style preference. When a cache serves a wrong answer, the
    first move is to read the artifact, and a binary blob makes that a
    tooling problem instead of a `cat`."""
    path = tmp_path / "lib.omi"
    _iface().write(path)
    text = path.read_text(encoding="utf-8")
    assert "\n" in text and '"module_id": "lib"' in text


def test_no_ast_field_is_a_list():
    """`_deep_tuple` converts every nested list inside a tuple field,
    which is only correct while the AST has no genuine `list` field.
    It has none -- the nodes are frozen and have to hash. If that ever
    changes, this fails before the decoder silently mangles it."""
    import dataclasses

    from omnilang import ast_nodes

    offenders = [
        f"{name}.{field.name}: {field.type}"
        for name, node in vars(ast_nodes).items()
        if isinstance(node, type) and dataclasses.is_dataclass(node)
        for field in dataclasses.fields(node)
        if "list[" in str(field.type)
    ]
    assert offenders == []


def test_a_tuple_of_tuples_comes_back_whole():
    """`MapLiteral.pairs` and `ClassLiteral.fields` are
    `tuple[tuple[...], ...]`. Converting only the outer level yields a
    tuple of lists: unequal to the original, and unhashable. This is
    the shape that a hand-written fixture misses and `std/time.om`
    caught."""
    node = ast.ClassLiteral(
        class_name="Point",
        fields=(("x", ast.IntLiteral(1)), ("y", ast.IntLiteral(2))),
    )
    restored = decode_node(encode_node(node))
    assert restored == node
    assert all(isinstance(pair, tuple) for pair in restored.fields)
    hash(restored)

    pairs = ast.MapLiteral(pairs=((ast.StringLiteral("k"), ast.IntLiteral(1)),))
    restored_map = decode_node(encode_node(pairs))
    assert restored_map == pairs
    assert all(isinstance(pair, tuple) for pair in restored_map.pairs)
