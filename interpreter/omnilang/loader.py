"""Resolving and splicing a program's imports — the module graph.

Omni's `import` is a textual include (ADR #12): the target file's
top-level declarations are spliced into the importing program and the
import statement never becomes an AST node. That has not changed. What
changed is *where* it happens.

It used to happen inside the parser, which followed each import by
spawning a nested `Parser` and threading two mutable sets through it — a
dedup set so a diamond spliced once, and an in-progress set so a
circular `from ... import` raised instead of recursing forever. That
worked, and it had three costs worth paying off:

1. **A file was parsed once per import edge.** `_parse_target` re-read
   and re-tokenized the target every time, and `from ... import`
   deliberately re-parsed a file it had already spliced in order to
   validate names against it. Harmless while an import was only a
   textual include. Not harmless once a module has an *identity*,
   because parsing it twice would give it two.
2. **Nobody held the graph.** Dedup and cycle detection were encoded in
   two sets passed by reference, so no single object knew the shape of
   the program. A cycle error could name the two ends it tripped over,
   never the cycle.
3. **A question about the program was being answered by a thing that
   sees one file.** Which file a path names, whether it has been taken
   already, and what order modules initialize in are all properties of
   the whole program.

So the parser now records an `ImportRequest` and stops, and this module
owns the walk: one `ParsedModule` per file, cached by resolved path, and
one explicit recursion stack. The result is byte-for-byte the statement
list the old parser produced — that equivalence is the point of this
step and is pinned by a test over every Omni source in the repository.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from .ast_nodes import Program, Stmt
from .errors import ParseError
from .parser import (
    ImportRecord,
    ImportRequest,
    ParsedModule,
    Parser,
    _decl_name,
    _top_level_names,
)
from .resolve import ModulePath, active_prefix, module_symbols, resolve_module
from .resolver import ROOT_MODULE, DefaultResolver, ModuleId, ModuleResolver, ResolveError


@dataclasses.dataclass(frozen=True)
class Brought:
    """What one import contributes to the file that wrote it.

    Three separate things, because they are no longer the same thing.
    A second import of an already-spliced module contributes no
    *statements* but still contributes *bindings*; and an aliased import
    contributes neither bindings nor statements under any name the file
    can use directly — it contributes one module, reached through a
    prefix.
    """

    statements: "list[Stmt]"
    #: Names bound unqualified in the importing file.
    bindings: "dict[str, str]"
    #: `(alias, how-to-name-it, that module's symbols)` for an
    #: `import "..." as geo`, or None.
    alias: "tuple[str, str, dict[str, str]] | None" = None
    #: M49 — the modules the target itself re-exports with
    #: `export import "..." as name`, as `name -> (described, symbols)`.
    #: These become *nested* members of this alias, so a file importing
    #: `std/os.om` as `os` reaches `os.path.join`.
    #:
    #: Carried from the target rather than discovered by the importer,
    #: which is the whole safety property: `os.path` resolves because
    #: `os` says it does, not because something else in the program
    #: happened to import `std/os/path.om` first.
    nested: "dict[str, tuple[str, dict[str, str]]]" = dataclasses.field(
        default_factory=dict
    )


class Loader:
    """One program's module graph.

    Short-lived: constructed per `parse_program`, discarded after. The
    cache is therefore per-parse, which is exactly today's lifetime — a
    cache that outlived a parse would have to answer when a file on disk
    changed underneath it, and nothing yet needs that.
    """

    def __init__(self, root: ParsedModule, resolver: ModuleResolver):
        self._resolver = resolver
        self._cache: dict[Path, ParsedModule] = {}
        #: Each module's own statements after name resolution, keyed the
        #: same way. A module is resolved exactly once: resolving it
        #: twice would be harmless today and would give it two sets of
        #: symbols once prefixes are real.
        self._resolved: dict[Path, tuple[Stmt, ...]] = {}
        #: Each module's own top-level names mapped to their symbols —
        #: what an import of it binds into the importing file.
        self._symbols: dict[tuple[Path, bool], dict[str, str]] = {}
        #: What each file has already bound, name to symbol, so that
        #: "this import brings in nothing" can be *computed* rather
        #: than guessed from whether the module was seen before.
        self._bound_by: dict[Path, dict[str, str]] = {}
        #: Which aliases each file has already bound.
        self._aliased_by: dict[Path, set[str]] = {}
        #: Every module, dependencies before the modules that import
        #: them — which is both the initialization order and the only
        #: order the whole program can be concatenated in.
        self.order: list[ParsedModule] = []
        #: Each module's `ModuleId`, by path. The walk knows this
        #: already — it is what every symbol gets prefixed with — but
        #: `order` holds `ParsedModule`s, which carry a path and no
        #: identity. Separate compilation needs the pair: the path says
        #: which file to recompile, the id says which symbols are that
        #: file's own (ADR #84).
        self.module_ids: dict[Path, ModuleId] = {}
        #: Modules already spliced somewhere in this program. A second
        #: import of one contributes nothing, which is what dedupes a
        #: diamond and what used to break a cycle.
        self._spliced: set[Path] = set()
        #: Every `ImportRecord` this program produced, in the order the
        #: old parser produced them: an import's own record comes after
        #: the records of everything it pulled in.
        self.records: list[ImportRecord] = []
        #: Statement positions, merged across every module.
        self.positions: dict[int, tuple[int, int]] = {}
        #: Every `alias.name` that resolution decided was a module path,
        #: with the file and span it was written at. Collected for
        #: `omni flatten`, which has to rewrite each one to its bare
        #: name; empty for a program that aliases nothing, which is
        #: every program `compiler/bootstrap.sh` flattens.
        self.module_paths: list[ModulePath] = []
        #: Which file each statement came from, by `id`. Keyed the same
        #: way as `positions` and for the same reason: AST nodes are
        #: structurally-equal frozen dataclasses, so two `return 1`
        #: statements would collide as dict keys.
        self.owners: dict[int, Path] = {}
        if root.path is not None:
            self._cache[root.path] = root
            self._spliced.add(root.path)

    # -- the walk --------------------------------------------------------

    def splice(
        self, module: ParsedModule, module_id: ModuleId, loading: tuple[Path, ...]
    ) -> list[Stmt]:
        """`module`'s statements with each import replaced by its target's.

        `ImportRequest.index` is how many of this file's own statements
        precede the import, so the output interleaves own statements and
        spliced ones in source order. Two adjacent imports share an
        index and the slice between them is empty.
        """
        self.positions.update(module.positions)
        # **Imports are taken before this file is resolved**, because
        # what they bind is part of this file's namespace. That ordering
        # is the whole of file scoping: a name is in scope here because
        # *this* file imported it, not because some other file in the
        # program happened to.
        taken: list[tuple[int, list[Stmt]]] = []
        imported: dict[str, str] = {}
        aliases: dict[str, tuple[str, dict[str, str], dict[str, tuple[str, dict[str, str]]]]] = {}
        for request in module.imports:
            if request.exported and self._exported_aliases(
                self._parse(self._resolve(request, module, module_id)[0]),
                self._resolve(request, module, module_id)[1],
            ):
                # One level only. `a.b.c.d` has no spelling, so letting
                # a re-exported module re-export a third would declare
                # something unreachable.
                raise self._error(
                    request,
                    module,
                    f"'{request.path}' itself re-exports a module, and a "
                    f"qualified reference reaches at most two names past the "
                    f"alias — so it cannot be re-exported again from here",
                )
            brought = self._take(request, module, module_id, loading)
            taken.append((request.index, brought.statements))
            imported.update(brought.bindings)
            if brought.alias is not None:
                name, described, symbols = brought.alias
                aliases[name] = (described, symbols, brought.nested)
        own = self._resolve_names(module, module_id, imported, aliases)
        if all(seen.path != module.path for seen in self.order):
            # After its imports, so dependencies come first.
            self.order.append(module)
        if module.path is not None:
            self.module_ids[module.path] = module_id
        out: list[Stmt] = []
        cursor = 0
        for index, statements in taken:
            out.extend(own[cursor:index])
            cursor = index
            out.extend(statements)
        out.extend(own[cursor:])
        return out

    def _resolve_names(
        self,
        module: ParsedModule,
        module_id: ModuleId,
        imported: dict[str, str],
        aliases: "dict[str, tuple[str, dict[str, str]]]",
    ) -> "tuple[Stmt, ...]":
        """This module's own statements, module-qualified, computed once.

        Only the module's *own* statements: whatever an import
        contributes was already resolved as part of the module that
        declared it, which is the whole reason resolution is per-module
        rather than over the spliced program.
        """
        if module.path is None:
            return resolve_module(
                module.statements,
                module_id,
                self.positions,
                imported,
                aliases,
                module.source,
                member_starts=module.member_starts,
                module_paths=self.module_paths,
            )
        cached = self._resolved.get(module.path)
        if cached is None:
            # Claim every statement this module recorded a position for,
            # not only its top-level ones: a type error is reported at
            # the statement that caused it, which is usually a `return`
            # or an assignment deep inside a function body.
            for key in module.positions:
                self.owners[key] = module.path
            cached = resolve_module(
                module.statements,
                module_id,
                self.positions,
                imported,
                aliases,
                module.source,
                self.owners,
                module.path,
                member_starts=module.member_starts,
                module_paths=self.module_paths,
            )
            self._resolved[module.path] = cached
        return cached

    def own_statements(self, module: ParsedModule) -> "tuple[Stmt, ...]":
        """`module`'s own resolved statements, without anything spliced.

        Taken from the resolution cache, which already holds exactly
        this per module.
        """
        if module.path is None:
            return module.statements
        return self._resolved.get(module.path, module.statements)

    def exports_of(
        self, module: ParsedModule, module_id: ModuleId, *, exported_only: bool = False
    ) -> dict[str, str]:
        """What importing `module` makes available, mapped to symbols.

        Computed from the module's *own* declarations, so an import is
        not transitive: importing `a.om` does not hand you whatever
        `a.om` itself imported. That is the change that broke
        `compiler/omnic/codegen.om`, which reached `Node` and
        `parse_source` through `types.om` without importing the file
        that declares them — and it is an improvement, because that
        dependency was real and invisible.

        `exported_only` is the difference between the two kinds of
        import. A quoted path is a file in this project, so it offers
        everything it declares — that is the compatibility hinge, and it
        is why no existing program changed meaning. A **package** is
        somebody else's code reached by name, so it offers only what it
        `export`s: across a package boundary `export` is a real
        boundary, which is the first time in Omni's history that it has
        been one.
        """
        key = (module.path, exported_only)
        if module.path is not None and key in self._symbols:
            return self._symbols[key]
        symbols = module_symbols(
            module.statements, active_prefix(module_id), exported_only=exported_only
        )
        if module.path is not None:
            self._symbols[key] = symbols
        return symbols

    def _take(
        self,
        request: ImportRequest,
        importer: ParsedModule,
        importer_id: ModuleId,
        loading: tuple[Path, ...],
    ) -> Brought:
        """The statements this import splices, and the names it binds.

        The two are separate because they are no longer the same thing.
        A second import of an already-spliced module contributes no
        statements — but it still has to bind that module's names into
        *this* file, or two files importing one helper would leave the
        second unable to see it.
        """
        target, target_id = self._resolve(request, importer, importer_id)
        if request.names is None:
            return self._take_whole_file(request, importer, target, target_id, loading)
        return self._take_named(request, importer, target, target_id, loading)

    def _take_whole_file(
        self,
        request: ImportRequest,
        importer: ParsedModule,
        target: Path,
        target_id: ModuleId,
        loading: tuple[Path, ...],
    ) -> Brought:
        importer_key = self._key(importer)
        already_spliced = target in self._spliced
        if not already_spliced:
            # Marked before recursing, so a cycle through plain imports
            # terminates the way it always did.
            self._spliced.add(target)
            spliced = self.splice(self._parse(target), target_id, loading + (target,))
        else:
            spliced = []
        bindings = self.exports_of(
            self._parse(target), target_id, exported_only=request.package is not None
        )
        # `contributed` is what this import brought into *this* file, so
        # a second import of an already-spliced module is no longer
        # recorded as contributing nothing: it contributes the same
        # names, it just does not duplicate the declarations.
        self.records.append(
            self._record(
                request,
                bindings=bindings,
                duplicate=self._brings_nothing(
                    importer_key, request, spliced, bindings
                ),
            )
        )
        self._remember(importer_key, request, {} if request.alias else bindings)
        if request.alias is not None:
            # An aliased import binds *one* name — the module — and none
            # of the target's names directly. `geo.circle_area` is a
            # static path, resolved in `resolve.py`; `geo` on its own is
            # not a value.
            return Brought(
                spliced,
                {},
                (request.alias, request.path, bindings),
                self._exported_aliases(self._parse(target), target_id),
            )
        return Brought(spliced, bindings)

    def _exported_aliases(
        self, module: ParsedModule, module_id: ModuleId
    ) -> "dict[str, tuple[str, dict[str, str]]]":
        """The modules `module` re-exports, as `name -> (described, symbols)`.

        One level, deliberately. `export import` makes a submodule a
        member of its parent, so `os.path.join` works — but `path` may
        not re-export a third, because `a.b.c.d` has no spelling and
        allowing the declaration without the reference would be a
        promise the language cannot keep. Refused in `splice` rather
        than silently ignored.
        """
        found: dict[str, tuple[str, dict[str, str]]] = {}
        for request in module.imports:
            if not request.exported or request.alias is None:
                continue
            nested_target, nested_id = self._resolve(request, module, module_id)
            found[request.alias] = (
                request.path,
                self.exports_of(
                    self._parse(nested_target),
                    nested_id,
                    exported_only=request.package is not None,
                ),
            )
        return found

    def _take_named(
        self,
        request: ImportRequest,
        importer: ParsedModule,
        target: Path,
        target_id: ModuleId,
        loading: tuple[Path, ...],
    ) -> Brought:
        if target in loading:
            raise self._error(
                request,
                importer,
                f"circular 'from' import involving '{request.path}' — cannot resolve its "
                f"exports while still parsing it",
            )
        importer_key = self._key(importer)
        already_spliced = target in self._spliced
        if not already_spliced:
            self._spliced.add(target)
        # Spliced either way, even when it contributes nothing: the names
        # below have to be validated against the target's declarations
        # regardless. Its own nested imports see the same `_spliced` set,
        # so this can never double-splice.
        statements = self.splice(self._parse(target), target_id, loading + (target,))
        exported = self.exports_of(
            self._parse(target), target_id, exported_only=request.package is not None
        )
        self._check_names(request, importer, target)
        # Only the names actually listed. This is where `export` finally
        # has teeth: `from "./x.om" import a` binds `a` and nothing
        # else, so `x.om`'s private helpers stop being callable here —
        # which is what the feature always claimed to do.
        bindings = {name: exported[name] for name in request.names or ()}
        contributed = [] if already_spliced else statements
        self.records.append(
            self._record(
                request,
                bindings=bindings,
                duplicate=self._brings_nothing(
                    importer_key, request, contributed, bindings
                ),
            )
        )
        self._remember(importer_key, request, bindings)
        return Brought(contributed, bindings)

    def _check_names(
        self, request: ImportRequest, importer: ParsedModule, target: Path
    ) -> None:
        """Every name a `from ... import` lists must be exported there.

        Checked against the target's **own** declarations rather than
        against the spliced program, so a name is importable from the
        file that declares it and not from a file that merely imports
        it. The old check looked at the spliced result, which meant
        naming a transitively-imported symbol quietly worked.
        """
        statements = self._parse(target).statements
        exported = {_decl_name(s) for s in statements if getattr(s, "exported", False)}
        declared = {_decl_name(s) for s in statements if _decl_name(s) is not None}
        for name in request.names or ():
            if name in exported:
                continue
            if name in declared:
                raise self._error(
                    request,
                    importer,
                    f"'{name}' is not exported from '{request.path}' — add 'export' before its declaration",
                )
            raise self._error(
                request, importer, f"'{name}' is not declared in '{request.path}'"
            )

    # -- resolution ------------------------------------------------------

    def _resolve(
        self, request: ImportRequest, importer: ParsedModule, importer_id: ModuleId
    ) -> tuple[Path, ModuleId]:
        """What this import names, asked of the resolver.

        The two rules used to be a hardcoded branch right here. They are
        now `DefaultResolver`'s, so a package manager can supply a third
        without the loader knowing one exists.
        """
        assert importer.path is not None  # the parser refuses an import without one
        try:
            if request.package is not None:
                return self._resolver.resolve_package(request.package, importer.path)
            return self._resolver.resolve_path(request.path, importer.path, importer_id)
        except ResolveError as exc:
            verb = "import from" if request.names is not None else "import"
            message = (
                f"cannot {verb} '{request.path}' — {exc}" if exc.fragment else str(exc)
            )
            raise self._error(request, importer, message) from None

    def _brings_nothing(
        self,
        importer_key: Path,
        request: ImportRequest,
        statements: "list[Stmt]",
        bindings: dict[str, str],
    ) -> bool:
        """Whether this import adds anything to the importing file.

        **Computed, not guessed.** The warning says "brings in nothing",
        so that is what it should mean. The old test was "was this
        module already imported anywhere in the program", which was
        wrong twice over: it fired on a legitimate diamond, and it fired
        on importing one file both by name and under an alias — where
        the second line binds a module that was not bound before.

        An import adds nothing when it splices no statements, binds no
        name that was not already bound to the same symbol, and
        introduces no new alias.
        """
        already = self._bound_by.setdefault(importer_key, {})
        aliased = self._aliased_by.setdefault(importer_key, set())
        if statements:
            return False
        if request.alias is not None:
            return request.alias in aliased
        if not bindings:
            # Nothing to bind and nothing spliced: a file with no
            # declarations and no top-level code, imported twice.
            return bool(already) or bool(aliased)
        return all(already.get(name) == symbol for name, symbol in bindings.items())

    def _remember(
        self, importer_key: Path, request: ImportRequest, bindings: dict[str, str]
    ) -> None:
        self._bound_by.setdefault(importer_key, {}).update(bindings)
        if request.alias is not None:
            self._aliased_by.setdefault(importer_key, set()).add(request.alias)

    @staticmethod
    def _key(module: ParsedModule) -> Path:
        """A module's identity as a dict key.

        Never None where it is used: the parser refuses an import from a
        source with no file path, so a module that imports has one.
        """
        assert module.path is not None
        return module.path

    def _parse(self, target: Path) -> ParsedModule:
        """`target`, parsed exactly once per program."""
        cached = self._cache.get(target)
        if cached is not None:
            return cached
        from .lexer import read_source, tokenize

        source = read_source(target)
        module = Parser(tokenize(source), source, file_path=target).parse_module()
        self._cache[target] = module
        return module

    # -- plumbing --------------------------------------------------------

    def _record(
        self,
        request: ImportRequest,
        *,
        bindings: dict[str, str],
        duplicate: bool = False,
    ) -> ImportRecord:
        return ImportRecord(
            path=request.path,
            line=request.line,
            column=request.column,
            names=request.names,
            contributed=tuple(bindings),
            duplicate=duplicate,
            symbols=tuple(bindings.values()),
        )

    @staticmethod
    def _error(request: ImportRequest, importer: ParsedModule, message: str) -> ParseError:
        lines = importer.source.splitlines()
        return ParseError(
            message,
            request.line,
            request.column,
            lines[request.line - 1] if request.line - 1 < len(lines) else "",
        )


def source_without_imports(module: ParsedModule) -> str:
    """`module`'s source with its import statements removed.

    Removes exactly the lines the parser consumed for each import,
    because the parser recorded them — not lines matching a pattern.
    `compiler/bootstrap.sh` used to do this with a `grep -v` over the
    text, a second and independent answer to what an
    import is, and it had already drifted: it did not match a
    `from "./x.om" import a` line at all, and would have left it in the
    flattened file for a parser that cannot splice it.
    """
    if not module.imports:
        return module.source
    dropped: set[int] = set()
    for request in module.imports:
        dropped.update(range(request.line, max(request.end_line, request.line) + 1))
    return "\n".join(
        text
        for number, text in enumerate(module.source.splitlines(), start=1)
        if number not in dropped
    )


def splice(
    parser: Parser, root: ParsedModule, resolver: "ModuleResolver | None" = None
) -> Program:
    """`root` with its whole import graph spliced in, as one flat `Program`.

    Writes back into `parser.positions` and `parser.imports` because those
    are the side tables the linter, the type checker and the editor
    commands already read — an import leaves no trace in the AST, so a
    side table is the only place the fact that one was written can live.
    """
    if resolver is None:
        # **The package map, discovered rather than passed.** Every
        # caller of `splice` -- `omni run`, `check`, `lint`, `build`,
        # `analyze`, the LSP commands -- becomes package-aware here, in
        # one place, instead of each growing a manifest flag it would
        # have to remember to pass. Discovery is from the entry *file*
        # upward (see `manifest.find_manifest`), never from the current
        # directory, so it cannot change what an import means depending
        # on where the shell is. With no manifest the map is empty and
        # this is exactly `DefaultResolver()` again.
        from .manifest import project_packages

        resolver = DefaultResolver(entry=root.path, packages=project_packages(root.path))
    loader = Loader(root, resolver)
    start = (root.path,) if root.path is not None else ()
    root_id = resolver.root_id(root.path) if root.path is not None else ROOT_MODULE
    statements = loader.splice(root, root_id, start)
    parser.positions.update(loader.positions)
    parser.imports.extend(loader.records)
    parser.own_statements = loader.own_statements(root)
    # Only statements from *other* files. The entry file's own errors are
    # the ordinary case and already report correctly, with a real source
    # line; recording them here would only invite a needless comparison.
    parser.modules = list(loader.order)
    parser.module_ids = dict(loader.module_ids)
    parser.module_paths = list(loader.module_paths)
    parser.statement_files.update(
        {
            key: owner
            for key, owner in loader.owners.items()
            if owner != root.path
        }
    )
    return Program(tuple(statements))
