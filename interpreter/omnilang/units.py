"""One program, split into per-module compilation units. ADR #84.

A program reaching the backend today is one flat `Program`: the loader
splices every import into the entry file's statement list, and the
result is compiled to a single object. Separate compilation needs the
opposite shape -- each module's own statements, on their own, in an
order a linker can be handed.

**This does not re-resolve or re-check anything.** The loader already
computed all of it on the way in: `parser.modules` is every module with
dependencies before their importers, `parser.module_ids` says which
`ModuleId` each file has, and `parser.statement_files` says which file
each statement came from. Partitioning is reading those back, not
deriving them again -- which matters for the same reason the `.omi`
format carries resolved types rather than type expressions. A second
derivation is free to disagree with the first, and across a module
boundary that disagreement is the bug separate compilation must not
have.

The front end this runs against is the whole-program checker, and that
is deliberate: splitting *emission* first means the linker acceptance
gate tests linkage alone. Per-module checking against `.omi` replaces
the front end underneath this, later, without emission changing.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING

from . import ast_nodes as ast
from .resolver import ROOT_MODULE, ModuleId

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .infer import TypedProgram
    from .parser import Parser


class UnitError(Exception):
    """A program that cannot be split into units.

    A compiler bug rather than a user error -- every program the loader
    accepted has a well-defined partition -- so it is raised eagerly
    rather than tolerated.
    """


@dataclasses.dataclass(frozen=True)
class CompilationUnit:
    """One module's own statements, and who it is."""

    module_id: ModuleId
    #: The file this came from. `None` only for a program parsed from a
    #: string with no path, which cannot have imports and is therefore
    #: always the single entry unit.
    path: "Path | None"
    statements: tuple[ast.Stmt, ...]
    #: Exactly one unit per program is the entry: the module that gets
    #: `main`, and the one that defines process-wide runtime state.
    is_entry: bool

    @property
    def role(self) -> str:
        """The `unit_role` this compiles under — see `llvm_codegen`."""
        return "entry" if self.is_entry else "import"

    @property
    def prefix(self) -> str:
        """The `::` prefix on every symbol this module declares.

        Empty for the entry module, which is the compatibility promise
        `ModuleId.prefix` records: a program with no imports emits the
        symbols it always did.
        """
        return self.module_id.prefix

    @property
    def init_symbol(self) -> str:
        """The initializer the driver calls for this module.

        A module's non-constant globals are stored by code, and under
        separate compilation that code cannot live in another object's
        `main`. Each module gets its own, called in topological order.
        """
        return f"{self.prefix}::__init" if self.prefix else "__init"

    def describe(self) -> str:
        return self.module_id.describe()


def partition(program: ast.Program, parser: "Parser") -> tuple[CompilationUnit, ...]:
    """Split a spliced program into one unit per module, dependencies
    first and the entry module last.

    The order is the loader's `order`, which is already topological --
    it appends a module only after the imports it took, and it is both
    "the initialization order and the only order the whole program can
    be concatenated in". Initialization order and link order are the
    same question, so there is one answer and this reuses it.
    """
    owners: dict[int, Path] = parser.statement_files
    entry_path = _entry_path(parser)

    grouped: dict[Path | None, list[ast.Stmt]] = {}
    for statement in program.statements:
        grouped.setdefault(owners.get(id(statement), entry_path), []).append(statement)

    units: list[CompilationUnit] = []
    seen: set[Path | None] = set()
    for module in getattr(parser, "modules", ()):
        path = module.path
        if path in seen:
            continue
        seen.add(path)
        units.append(
            CompilationUnit(
                module_id=parser.module_ids.get(path, ROOT_MODULE),
                path=path,
                statements=tuple(grouped.pop(path, ())),
                is_entry=path == entry_path,
            )
        )

    if entry_path not in seen:
        # A program with no imports: the loader never ran, so `modules`
        # is empty and every statement is the entry module's.
        units.append(
            CompilationUnit(
                module_id=ROOT_MODULE,
                path=entry_path,
                statements=tuple(grouped.pop(entry_path, ())),
                is_entry=True,
            )
        )

    if grouped:
        # Every statement belongs to some module the loader walked. One
        # that does not means `statement_files` and `modules` disagree,
        # and silently dropping it would compile a program missing code
        # with nothing to say so.
        stray = sorted(str(path) for path in grouped)
        raise UnitError(f"statements from modules the loader did not list: {stray}")

    entries = [unit for unit in units if unit.is_entry]
    if len(entries) != 1:
        raise UnitError(f"expected exactly one entry unit, got {len(entries)}")
    if not units[-1].is_entry:
        raise UnitError("the entry unit must come last, after everything it imports")
    return tuple(units)


def _entry_path(parser: "Parser") -> "Path | None":
    """The entry module's path.

    `statement_files` deliberately records only statements from *other*
    files, so the entry module is the one absent from it -- which is
    exactly what makes `owners.get(id(stmt), entry_path)` above correct
    rather than a guess.
    """
    path = getattr(parser, "file_path", None)
    if path is not None:
        return path
    modules = getattr(parser, "modules", ())
    return modules[-1].path if modules else None


def scope_to(typed: "TypedProgram", unit: CompilationUnit) -> "TypedProgram":
    """`typed`, narrowed to one unit's statements.

    The side tables are shared, not copied. They are keyed by
    `id(node)` and the nodes are the very same objects, so sharing is
    both correct and the only thing that *is* correct -- rebuilding
    them would mean re-deriving types the checker already worked out.

    **The caller must keep the whole-program `TypedProgram` alive for
    as long as any scoped view is in use.** An id is only meaningful
    while the object it came from is alive; if the original AST were
    collected between units, CPython could hand a new node the same id
    and a lookup would quietly return another statement's type. The
    returned object holds a reference to the original for exactly that
    reason, so the requirement is satisfied by construction.
    """
    from .infer import TypedProgram

    scoped = TypedProgram(
        program=ast.Program(unit.statements),
        expr_types=typed.expr_types,
        ambiguous=typed.ambiguous,
        class_fields=typed.class_fields,
        class_methods=typed.class_methods,
        class_is_ref=typed.class_is_ref,
        class_init=typed.class_init,
        function_types=typed.function_types,
        stmt_types=typed.stmt_types,
        trait_method_types=typed.trait_method_types,
        enum_variants=typed.enum_variants,
    )
    # Pins the original for the lifetime of this view -- see above.
    scoped._whole_program = typed  # type: ignore[attr-defined]
    return scoped


# -- the driver -------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CompiledUnit:
    """One module's object file, and what it needs from the link line."""

    unit: CompilationUnit
    object_bytes: bytes
    #: Library names this module's `extern def`s asked for. Unioned by
    #: the driver over the whole closure, because the entry module
    #: cannot see them (ADR #84).
    libraries: tuple[str, ...]


def compile_separately(
    typed: "TypedProgram",
    parser: "Parser",
    *,
    optimize: bool = True,
    instrument: bool = False,
) -> tuple[CompiledUnit, ...]:
    """Every module of one program, each to its own object file.

    Dependencies first, entry module last -- so by the time a module is
    compiled, the interfaces of everything it imports already exist.
    That is the same single traversal the `__init` order needs, which
    is why there is one order here and not two.

    **`typed` must stay alive for the whole loop**, and it does: each
    scoped view holds it (see `scope_to`). The side tables are keyed by
    `id(node)`, so a collected program could hand a later unit a
    recycled id and a silently wrong type.
    """
    from .interface import interface_from_typed_program
    from .llvm_codegen import compile_module_to_object

    units = partition(typed.program, parser)
    interfaces: list[object] = []
    libraries: list[str] = []
    compiled: list[CompiledUnit] = []

    # Every module's initializer, in the order they were compiled --
    # which is dependency order, which is the order they must run in.
    init_calls = [unit.init_symbol for unit in units if not unit.is_entry]

    for unit in units:
        scoped = scope_to(typed, unit)
        module = compile_module_to_object(
            scoped,
            module_name=unit.prefix or "entry",
            optimize=optimize,
            instrument=instrument,
            unit_role=unit.role,
            imports=tuple(interfaces),
            init_symbol=None if unit.is_entry else unit.init_symbol,
            init_calls=tuple(init_calls) if unit.is_entry else (),
            unit_prefix=unit.prefix,
        )
        interface = interface_from_typed_program(
            scoped, unit.prefix, positions=parser.positions
        )
        interfaces.append(interface)
        libraries.extend(interface.extern_libraries)
        compiled.append(
            CompiledUnit(
                unit=unit,
                object_bytes=module,
                libraries=tuple(interface.extern_libraries),
            )
        )
    return tuple(compiled)


def link_line_libraries(compiled: "tuple[CompiledUnit, ...]") -> tuple[str, ...]:
    """Every `extern` library the program needs, over the full closure.

    Not the entry module's, and not its direct imports': the whole set.
    An `extern def` three modules down is still a `-l` on the one link
    line there is.
    """
    seen: list[str] = []
    for unit in compiled:
        for library in unit.libraries:
            if library not in seen:
                seen.append(library)
    return tuple(seen)
