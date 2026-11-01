"""What an import path means — the seam a package manager supplies.

Omni has exactly two resolution rules, and they are deliberately not a
search path: `./` or `../` means "next to the file doing the importing",
and anything else means "shipped with Omni". Two rules rather than an
ordered list of directories, so which file an import names never depends
on what happens to sit in the current directory.

Those rules lived as a hardcoded `if/else` inside the parser, against a
module-level `OMNI_HOME` constant computed once at Python import time.
Both were right and neither was reachable: a caller that knows where a
package's sources are — which is the whole job of a package manager —
had nowhere to say so. This module is that seam.

`DefaultResolver()` reproduces the two rules exactly, so a program
without a manifest cannot tell that this file exists. A package manager
constructs one with a `packages` map instead.

**Containment is new, and it is a fix rather than a refactor.** The old
code resolved a non-relative import as `(OMNI_HOME / literal).resolve()`
with no check, which had two holes:

- `import "std/../../../etc/passwd"` walked straight out of the sysroot.
- `import "/etc/passwd"` bypassed the branch entirely, because
  `Path("/sysroot") / "/etc/passwd"` is `/etc/passwd` under pathlib's
  absolute-right-operand rule — so an absolute path took the "shipped
  with Omni" branch and then ignored it.

One `relative_to` on already-resolved paths closes both at once, and is
immune to `..`, to symlinks and to absolute literals in one expression.
It also *produces* the module's identity, so safety and identity are the
same computation and cannot disagree with each other.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path, PurePosixPath
from typing import Protocol

from .parser import _omni_home


class ResolveError(Exception):
    """An import path that cannot be answered.

    Carries no position: the loader knows where the import was written
    and turns this into a positioned `ParseError`. Keeping the two apart
    is what lets a resolver be tested without a parser.

    `fragment` says whether the message is a sentence in its own right
    or a clause the loader should introduce. "no such file: /x/y.om" is
    a clause — the loader prefixes it with `cannot import '...' — `,
    which is the wording this error has always had. Everything else
    already names the path it is complaining about, so prefixing would
    say it twice.
    """

    def __init__(self, message: str, *, fragment: bool = False):
        super().__init__(message)
        self.fragment = fragment


@dataclasses.dataclass(frozen=True)
class ModuleId:
    """Which module this is, independent of who imported it.

    Identity is *where the module sits in the dependency graph* — a
    package name plus its path within that package — and deliberately
    not a content hash. A hash would change the module's identity, and
    so every symbol derived from it, on every edit; it would make `nm`
    output unreadable and a compiler error unintelligible; and two
    checkouts of the same source would produce different binaries.

    It must also not depend on who did the importing, or the same file
    reached by two different routes would be two modules.
    """

    #: The package this module belongs to. Empty for the program's own
    #: sources, which is what keeps a single-file program's symbols
    #: exactly what they are today.
    package: str
    #: The module's path inside its package, without the `.om` suffix:
    #: `("vec",)` for `geo/vec.om`, `("render", "text")` for
    #: `geo/render/text.om`.
    path: tuple[str, ...]

    @property
    def prefix(self) -> str:
        """The symbol prefix for everything this module declares.

        Empty for the root module, which is the compatibility promise:
        a program with no imports emits exactly the symbols it always
        did, and that is checkable by diffing the generated IR.
        """
        from .resolve import SEPARATOR

        parts = ((self.package,) if self.package else ()) + self.path
        return SEPARATOR.join(parts)

    def describe(self) -> str:
        """How to name this module to a human."""
        inner = "/".join(self.path) + ".om" if self.path else "<root>"
        return f"{self.package}/{inner}" if self.package else inner


ROOT_MODULE = ModuleId("", ())


@dataclasses.dataclass(frozen=True)
class SearchRoot:
    """A directory that a package's modules must live inside."""

    package: str
    directory: Path


class ModuleResolver(Protocol):
    """Turns an import as written into a file plus a module identity."""

    def resolve_path(
        self, literal: str, importer: Path, importer_id: ModuleId
    ) -> tuple[Path, ModuleId]:
        """A quoted import path — `"./vec.om"`, `"std/regex.om"`.

        `importer_id` is needed for containment: a `./` import inside a
        package must stay within *that package*, not within whichever
        program happens to be the entry point.
        """
        ...

    def resolve_package(
        self, segments: tuple[str, ...], importer: Path
    ) -> tuple[Path, ModuleId]:
        """A bare package path — `import geo`, `import geo.vec`."""
        ...

    def root_id(self, entry: Path) -> ModuleId:
        """The identity of the program's entry file."""
        ...


class DefaultResolver:
    """Today's two rules, plus containment, and nothing else.

    Constructed with no arguments it behaves exactly as the parser's
    hardcoded branch did, so nothing changes for a program without a
    manifest. `packages` is the only way to reach the third rule, and
    only a package manager passes it.
    """

    def __init__(
        self,
        *,
        entry: Path | None = None,
        sysroot: Path | None = None,
        packages: "dict[str, Path] | None" = None,
    ):
        #: The program's own sources. `./` resolves against the importing
        #: file, but containment is checked against this, so a program
        #: cannot reach outside its own tree by chaining `../`.
        self.local = SearchRoot("", (entry.parent if entry is not None else Path.cwd()).resolve())
        # `_omni_home()` is called rather than read from a constant so
        # that `$OMNI_HOME` is honoured per resolver. It used to be
        # frozen at Python import time, which meant setting the variable
        # after `omnilang.parser` loaded did nothing.
        self.sysroot = (sysroot if sysroot is not None else _omni_home()).resolve()
        self.packages = {
            name: directory.resolve() for name, directory in (packages or {}).items()
        }

    # -- the rules -------------------------------------------------------

    def resolve_path(
        self, literal: str, importer: Path, importer_id: ModuleId = ROOT_MODULE
    ) -> tuple[Path, ModuleId]:
        if PurePosixPath(literal).is_absolute():
            # Refused rather than resolved. An absolute path is not
            # portable, it is not reproducible across machines, and it
            # used to silently escape the sysroot.
            raise ResolveError(
                f"'{literal}' is an absolute path — an import path must be relative to "
                f"the importing file ('./') or to the Omni installation"
            )
        if literal.startswith("./") or literal.startswith("../"):
            # Contained against the *importing module's* package, so a
            # package's internal `./` imports are checked against that
            # package rather than against whichever program is the entry
            # point. Getting this wrong would have let a dependency's
            # relative import reach into the program that depends on it.
            root, base = self.root_of(importer_id), importer.parent
        else:
            # M37 — a path that is not explicitly relative resolves
            # against the Omni installation (`import "std/regex.om"`).
            root, base = self._sysroot_root(literal), self.sysroot
        target = base / literal
        if not target.exists():
            raise ResolveError(f"no such file: {target.resolve()}", fragment=True)
        return target.resolve(), self._contain(target, root, literal)

    def root_of(self, module_id: ModuleId) -> SearchRoot:
        """The directory a module's own relative imports may not escape."""
        if not module_id.package:
            return self.local
        declared = self.packages.get(module_id.package)
        if declared is not None:
            return SearchRoot(module_id.package, declared)
        bundled = self.sysroot / module_id.package
        if bundled.is_dir():
            return SearchRoot(module_id.package, bundled.resolve())
        return SearchRoot(module_id.package, self.sysroot)

    def resolve_package(
        self, segments: tuple[str, ...], importer: Path
    ) -> tuple[Path, ModuleId]:
        name, rest = segments[0], segments[1:]
        directory = self.packages.get(name)
        if directory is None:
            if not self.packages:
                raise ResolveError(
                    f"no package named '{name}' is available — a package import "
                    f"needs an omni.toml declaring it as a dependency. Use a "
                    f'quoted path (import "./{name}.om") for a file in this project'
                )
            raise ResolveError(
                f"no package named '{name}' — this project has: "
                f"{', '.join(sorted(self.packages))}"
            )
        if not directory.is_dir():
            # Declared in the manifest, absent from the disk. The
            # package map carries a name whose directory is missing on
            # purpose -- so this error can say the actionable thing, and
            # only for a package the program actually imports. A project
            # whose dependencies are not installed still type-checks the
            # files that do not need them.
            raise ResolveError(
                f"package '{name}' is declared in omni.toml but not installed "
                f"({directory} does not exist) — run `opm install`"
            )
        spelled = ".".join(segments)
        # `import geo` means the package's root module; `import geo.vec`
        # means one module inside it. Every import binds exactly one
        # name to exactly one module, so there is no namespace tree to
        # walk and no partially-imported package to reason about.
        target = directory / "lib.om" if not rest else directory.joinpath(*rest[:-1], rest[-1] + ".om")
        if not target.exists():
            raise ResolveError(
                f"package '{name}' has no module '{spelled}' — looked for {target}"
            )
        return target.resolve(), self._contain(target, SearchRoot(name, directory), spelled)

    def root_id(self, entry: Path) -> ModuleId:
        return ROOT_MODULE

    # -- containment -----------------------------------------------------

    def _sysroot_root(self, literal: str) -> SearchRoot:
        """A top-level directory of the sysroot is a bundled package.

        `std/regex.om` is package `std`, module `regex` — which is the
        shape a fetched package has too, so the standard library is not
        a special case in the resolver, only a pre-installed one.
        """
        first = PurePosixPath(literal).parts[0] if PurePosixPath(literal).parts else ""
        if first and (self.sysroot / first).is_dir():
            return SearchRoot(first, (self.sysroot / first).resolve())
        return SearchRoot("", self.sysroot)

    @staticmethod
    def _contain(target: Path, root: SearchRoot, literal: str) -> ModuleId:
        resolved = target.resolve()
        if resolved.suffix != ".om":
            raise ResolveError(f"'{literal}' is not an Omni source file (.om)")
        try:
            relative = resolved.relative_to(root.directory)
        except ValueError:
            raise ResolveError(
                f"'{literal}' resolves to {resolved}, which is outside {root.directory} "
                f"— an import may not escape the package it belongs to"
            ) from None
        return ModuleId(root.package, (*relative.parts[:-1], resolved.stem))
