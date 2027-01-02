"""`.omi` — a module's interface, as a file.

ADR #84. This is the artifact separate compilation is built on: what an
importing module needs in order to type-check and monomorphize against
a module it is *not* recompiling.

**This module emits and reads the artifact and does nothing else.**
Nothing here is wired into `omni build`, no object file is cached, and
`compile_to_object` is untouched. That is deliberate: the format and
its hash are the part that is expensive to change later, because the
cache, the linker driver and the language server all read them, so the
format lands and is tested on its own first.

What is in it, and why each thing rather than a shorter list:

- **exported signatures** — to type a call without the body;
- **exported types with their layout, and whether value or `ref`** —
  ADR #66 made this part of the ABI, because a value `class` is copied
  inline and its *size* therefore crosses the module boundary;
- **the bodies of exported generics, as typed AST** — the fork in ADR
  #84. OmniIR is already monomorphized and already lowered, so it
  cannot be re-specialized for a type it has never seen; the template
  has to travel;
- **`extern` library names** — `ffi.link_flags` reads an
  `ExternFunctionDecl` out of the flattened program today, which stops
  working the moment the program is not flattened;
- **declaration sites** — so `omni lsp` answers cross-file
  go-to-definition from this file instead of growing a second index
  with its own staleness rules;
- **an interface hash** — the cache key, and, because `linkonce_odr`
  lets the linker silently pick one of two differing definitions, a
  correctness mechanism rather than a speed one.

The encoding is JSON. Not for elegance — a binary format would be
smaller and faster — but because the first property this needs is that
a human can read one when a cache produces a wrong answer, and the
second is a stable byte sequence for hashing. `json.dumps` with sorted
keys gives both. If profiling later says the parse cost matters, the
shape here is already a plain tree and can be re-encoded without
changing what it means.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

from . import ast_nodes as ast
from . import types

#: Bumped whenever the meaning of a field changes, or a field whose
#: absence cannot be detected is added.
#:
#: A stale `.omi` read by a newer compiler is a *wrong answer*, not a
#: parse error: the fields it does have still parse, and the compiler
#: proceeds against an interface that means something else. So the
#: version is checked before anything else is read, and a mismatch
#: discards the artifact rather than trying to migrate it -- an `.omi`
#: is derived data and regenerating it is cheap.
FORMAT_VERSION = 1

#: Every class the codec can rebuild, by name. Built from the modules
#: rather than listed, because a hand-written list is a second place to
#: remember node 49.
#:
#: Both `ast_nodes` *and* `types`. An interface carries the checker's
#: **resolved** `Type` for every signature, not the `TypeExpr` the
#: programmer wrote, for the reason `infer.py` gives where it keeps
#: them: a consumer that re-resolved a `TypeExpr` would be a second
#: implementation of `_resolve_type`, free to disagree with the first.
#: Across a module boundary that disagreement is exactly the bug
#: separate compilation must not have.
_NODE_TYPES: dict[str, type] = {
    name: value
    for module in (ast, types)
    for name, value in vars(module).items()
    if isinstance(value, type) and dataclasses.is_dataclass(value)
}
assert len(_NODE_TYPES) == sum(
    1
    for module in (ast, types)
    for value in vars(module).values()
    if isinstance(value, type) and dataclasses.is_dataclass(value)
), "a name collision between ast_nodes and types would silently decode to the wrong class"


class InterfaceError(Exception):
    """A `.omi` that cannot be trusted. Always recoverable by
    recompiling the module it describes."""


# -- the AST codec ---------------------------------------------------------
#
# Generic over dataclasses rather than one case per node. 48 node kinds
# exist today; a hand-written encoder would be 48 places to forget, and
# the round-trip test below would only catch the ones it happened to
# construct.


def encode_node(value: Any) -> Any:
    """An AST value as JSON-compatible data.

    A tuple becomes a list, which is why `decode_node` has to consult
    the field's declared type to put it back -- JSON cannot tell a
    `tuple[Param, ...]` from a `list`, and the AST is frozen with
    tuples so that nodes are hashable.
    """
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        kind = type(value).__name__
        if kind not in _NODE_TYPES:
            raise InterfaceError(f"cannot encode {kind}: not an AST node")
        encoded = {"__node__": kind}
        for field in dataclasses.fields(value):
            attribute = getattr(value, field.name)
            # A field left at its default is omitted, which keeps a
            # `.omi` readable and -- more to the point -- keeps the
            # interface hash from changing when a new optional field
            # with a default is added to a node nobody passed it to.
            if _is_default(field, attribute):
                continue
            encoded[field.name] = encode_node(attribute)
        return encoded
    if isinstance(value, (tuple, list)):
        return [encode_node(item) for item in value]
    if isinstance(value, dict):
        return {str(k): encode_node(v) for k, v in sorted(value.items())}
    raise InterfaceError(f"cannot encode a {type(value).__name__}")


def _is_default(field: dataclasses.Field, value: Any) -> bool:
    if field.default is not dataclasses.MISSING:
        return bool(value == field.default)
    if field.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
        return bool(value == field.default_factory())  # type: ignore[misc]
    return False


def decode_node(data: Any) -> Any:
    """The inverse of `encode_node`.

    Round-tripping to an *equal* node is the contract, and it is
    testable precisely because every AST class is a frozen dataclass
    with `eq=True`.
    """
    if isinstance(data, (str, int, float, bool)) or data is None:
        return data
    if isinstance(data, list):
        return [decode_node(item) for item in data]
    if not isinstance(data, dict):
        raise InterfaceError(f"cannot decode a {type(data).__name__}")
    kind = data.get("__node__")
    if kind is None:
        return {key: decode_node(value) for key, value in data.items()}
    node_type = _NODE_TYPES.get(kind)
    if node_type is None:
        raise InterfaceError(f"unknown AST node {kind!r} -- written by a newer compiler?")
    kwargs: dict[str, Any] = {}
    fields = {f.name: f for f in dataclasses.fields(node_type)}
    for key, value in data.items():
        if key == "__node__":
            continue
        field = fields.get(key)
        if field is None:
            raise InterfaceError(f"{kind} has no field {key!r}")
        decoded = decode_node(value)
        # JSON has one sequence type and the AST has two. The declared
        # type is the only record of which this was.
        if isinstance(decoded, list) and _wants_tuple(field):
            decoded = _deep_tuple(decoded)
        kwargs[key] = decoded
    return node_type(**kwargs)


def _wants_tuple(field: dataclasses.Field) -> bool:
    return "tuple[" in str(field.type)


def _deep_tuple(value: Any) -> Any:
    """Every list inside a tuple field, made a tuple.

    Converting only the outer one is not enough and the shortfall is
    quiet: `MapLiteral.pairs` and `ClassLiteral.fields` are
    `tuple[tuple[...], ...]`, so a single-level conversion produces a
    tuple *of lists*, which compares unequal to the original and is
    unhashable besides. Found by round-tripping `std/time.om` rather
    than by reading the type, because the two nodes that have this
    shape are exactly the two a small hand-written fixture omits.

    Deep conversion is safe because **no AST field is a `list`** --
    every sequence in `ast_nodes` is a tuple, since the nodes are
    frozen and have to hash. `test_interface.py` asserts that, so this
    stays true rather than merely being true today.
    """
    if isinstance(value, list):
        return tuple(_deep_tuple(item) for item in value)
    return value


# -- what an interface holds -----------------------------------------------


@dataclasses.dataclass(frozen=True)
class Declaration:
    """One exported name, and where a reader can find it.

    `line`/`column` are for the language server; they are part of the
    interface rather than a side file so that there is one answer to
    "where is this declared" instead of two that can disagree.

    They are deliberately **not** in the interface hash: moving a
    declaration down a file changes where it is without changing what
    it means, and rebuilding every importer for that would make the
    cache useless in the one situation people hit most -- editing a
    file.
    """

    name: str
    kind: str  # "function" | "class" | "trait" | "enum" | "global"
    node: Any  # the AST declaration, signature-only unless it is generic
    line: int
    column: int
    #: The checker's resolved signature, where it has one. Carried so an
    #: importer reads a `Type` instead of re-resolving a `TypeExpr` --
    #: see `_NODE_TYPES` for why a second resolver is the bug to avoid.
    resolved_type: Any = None
    #: `True` for `ref class`, `False` for a value `class`, `None` for
    #: anything that is not a class. Part of the interface because ADR
    #: #66 made it part of the ABI: a value class is copied inline, so
    #: its size crosses the boundary.
    is_ref: "bool | None" = None


@dataclasses.dataclass(frozen=True)
class ModuleInterface:
    """Everything an importer needs about a module it is not compiling."""

    module_id: str
    declarations: tuple[Declaration, ...] = ()
    #: Library names from this module's `extern def`s. The driver unions
    #: these over the whole transitive closure -- see ADR #84's second
    #: edge, where relying on the entry file's own statements silently
    #: works until another dependency stops linking the same library.
    extern_libraries: tuple[str, ...] = ()
    #: The `::` prefixes this module imports, so the driver can build the
    #: closure and a topological initialization order without reparsing.
    imports: tuple[str, ...] = ()

    # -- serialization ----------------------------------------------------

    def to_data(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "module_id": self.module_id,
            "imports": list(self.imports),
            "extern_libraries": list(self.extern_libraries),
            "declarations": [
                {
                    "name": d.name,
                    "kind": d.kind,
                    "line": d.line,
                    "column": d.column,
                    "node": encode_node(d.node),
                    "resolved_type": encode_node(d.resolved_type),
                    "is_ref": d.is_ref,
                }
                for d in self.declarations
            ],
        }

    @classmethod
    def from_data(cls, data: dict) -> "ModuleInterface":
        version = data.get("format_version")
        if version != FORMAT_VERSION:
            raise InterfaceError(
                f"this .omi is format version {version!r}, and this compiler "
                f"writes version {FORMAT_VERSION} -- delete it and rebuild the "
                f"module; an interface file is derived data."
            )
        return cls(
            module_id=data["module_id"],
            imports=tuple(data.get("imports", ())),
            extern_libraries=tuple(data.get("extern_libraries", ())),
            declarations=tuple(
                Declaration(
                    name=d["name"],
                    kind=d["kind"],
                    line=d["line"],
                    column=d["column"],
                    node=decode_node(d["node"]),
                    resolved_type=decode_node(d.get("resolved_type")),
                    is_ref=d.get("is_ref"),
                )
                for d in data.get("declarations", ())
            ),
        )

    def to_json(self) -> str:
        """Deterministic bytes. `sort_keys` is not cosmetic: the hash is
        taken over this, so two compilations of identical source must
        produce the identical string."""
        return json.dumps(self.to_data(), sort_keys=True, indent=1, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> "ModuleInterface":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InterfaceError(f"not a readable .omi: {exc}") from exc
        if not isinstance(data, dict):
            raise InterfaceError("not a readable .omi: expected an object at the top")
        return cls.from_data(data)

    def write(self, path: "str | Path") -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def read(cls, path: "str | Path") -> "ModuleInterface":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    # -- the cache key ----------------------------------------------------

    def interface_hash(self) -> str:
        """What importers are rebuilt against.

        Over *meaning*, not over the file: declaration order is sorted
        and source positions are dropped, so reordering two functions or
        adding a blank line above them does not rebuild the world. A
        signature change does, and so does the body of an exported
        generic -- which is the price ADR #84 records for monomorphizing
        in the importer.
        """
        payload = {
            "format_version": FORMAT_VERSION,
            "module_id": self.module_id,
            "imports": sorted(self.imports),
            "extern_libraries": sorted(self.extern_libraries),
            "declarations": sorted(
                (
                    json.dumps(
                        {
                            "name": d.name,
                            "kind": d.kind,
                            "node": encode_node(d.node),
                            "resolved_type": encode_node(d.resolved_type),
                            "is_ref": d.is_ref,
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    for d in self.declarations
                )
            ),
        }
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- extraction: a type-checked program -> its interface -------------------


def _signature_only(decl: ast.FunctionDecl) -> ast.FunctionDecl:
    """A function declaration with its body emptied.

    A non-generic function's body is **not** part of its interface:
    the importer calls it, it does not re-emit it, so including the
    body would rebuild every importer on a private change to a public
    function. Exactly the cascade the cache key exists to avoid.

    A *generic* keeps its body, and that asymmetry is the price ADR #84
    records for monomorphizing in the importer.
    """
    if decl.type_params:
        return decl
    return dataclasses.replace(decl, body=ast.Block(()))


def _public_methods(decl: ast.ClassDecl) -> ast.ClassDecl:
    """A class with private method bodies dropped.

    The layout and the public signatures cross the boundary; a private
    method's body does not, unless it is generic -- same rule as
    `_signature_only`, for the same reason.
    """
    methods = tuple(
        _signature_only(m) for m in decl.methods if not getattr(m, "private", False)
    )
    return dataclasses.replace(decl, methods=methods)


def interface_from_typed_program(
    typed: Any,
    module_id: str,
    *,
    positions: "dict[int, tuple[int, int]] | None" = None,
    imports: "tuple[str, ...]" = (),
) -> ModuleInterface:
    """The `.omi` for a module the checker has just accepted.

    `typed` is an `infer.TypedProgram`, which already holds every
    resolved signature -- `function_types`, `class_fields`,
    `class_methods`, `class_is_ref`, `class_init`, `trait_method_types`,
    `enum_variants`. Those are read rather than recomputed, because the
    checker turning a `TypeExpr` into a `Type` is work that must not
    happen twice with two possible answers.

    `class_is_ref` is not an extra: ADR #66 made a plain `class` a value
    type, so whether a class is a value or a `ref` decides whether it is
    copied inline, which makes it part of the ABI rather than a detail
    of the defining module.

    Only `export`ed declarations are included. A module's private
    declarations are unreachable across the boundary by construction
    (spec/14), so putting them in the interface would rebuild importers
    for changes they cannot observe.
    """
    positions = positions or {}
    declarations: list[Declaration] = []

    def position(node: object) -> tuple[int, int]:
        line, column = positions.get(id(node), (0, 0))
        return line, column

    for statement in typed.program.statements:
        if not getattr(statement, "exported", False):
            continue
        name = getattr(statement, "name", None)
        if name is None:
            continue
        line, column = position(statement)
        if isinstance(statement, ast.FunctionDecl):
            node: Any = _signature_only(statement)
            kind = "function"
            resolved = typed.function_types.get(name)
        elif isinstance(statement, ast.ClassDecl):
            node = _public_methods(statement)
            kind = "class"
            resolved = None
        elif isinstance(statement, ast.TraitDecl):
            node = statement
            kind = "trait"
            resolved = None
        elif isinstance(statement, ast.EnumDecl):
            node = statement
            kind = "enum"
            resolved = None
        elif isinstance(statement, (ast.LetStmt, ast.VarStmt)):
            # A global's *value* is not interface -- only its type is,
            # and the checker has that. Dropping the initializer also
            # keeps a private helper called from it out of the hash.
            node = dataclasses.replace(statement, value=ast.IntLiteral(0))
            kind = "global"
            resolved = typed.stmt_types.get(id(statement))
        else:
            continue
        declarations.append(
            Declaration(
                name=name,
                kind=kind,
                node=node,
                line=line,
                column=column,
                resolved_type=resolved,
                is_ref=typed.class_is_ref.get(name) if kind == "class" else None,
            )
        )

    externs = tuple(
        sorted({s.lib for s in typed.program.statements if isinstance(s, ast.ExternFunctionDecl)})
    )
    return ModuleInterface(
        module_id=module_id,
        declarations=tuple(declarations),
        extern_libraries=externs,
        imports=tuple(imports),
    )
