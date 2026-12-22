"""`omni.toml` and `omni.lock` — what fills in the resolver's package map.

`resolver.py` opened a seam: a caller that knows where a package's
sources are can say so, and nothing else in the compiler knows that
packages exist. Nothing filled it in, so `import geo` could only ever
answer "no package named 'geo' is available". This module is the filler,
and `opm.py` is the tool that produces what it reads.

**Discovery walks up from the entry file, never from the current
directory.** That is the one rule the rest of the import system is built
on (see spec/14): which file an import names must not depend on where
the shell happens to be. `omni run app/main.om` and `cd app && omni run
main.om` find the same manifest and therefore the same packages.

**Reading is deliberately split from writing and fetching.** This module
parses and answers questions. It never touches the network, never runs
`git`, never executes anything — and it does not write files either:
`write_lock` and `write_atomic` live in `opm.py`, because the compiler
never writes a manifest and a module the compiler imports should not be
able to. `omni run` reaches only this half, so a program cannot cause a
download by being compiled, and an `omni.toml` cannot cause anything to
be executed at all, which is the `build.rs` hole Omni does not have.

`interpreter/tests/test_toolchain.py` holds that line mechanically: it
parses this file's imports and requires them to be a subset of
`{__future__, dataclasses, tomllib, pathlib}`. Adding `os` here to write
a file atomically is what first broke it, which is the test doing its
job.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

MANIFEST_NAME = "omni.toml"
LOCK_NAME = "omni.lock"

#: Where fetched packages land, relative to the manifest. Inside the
#: project rather than in a global cache: a project's dependency tree is
#: inspectable with `ls`, removable with `rm -rf`, and cannot be shared
#: -- and therefore cannot be poisoned -- across projects.
VENDOR = Path(".omni") / "packages"

#: Written into a fetched package so a second `opm install` can tell
#: "already here, and here is what it is" from "here is something else".
STAMP = ".opm-stamp"

LOCK_VERSION = 1


class ManifestError(Exception):
    """A manifest or lockfile that cannot be believed.

    Carries no position: TOML parse errors already name a line, and
    everything else here is about a key, not a byte offset.
    """


@dataclasses.dataclass(frozen=True)
class Dep:
    """One dependency, as the manifest spells it.

    `kind` is the source, and there are exactly three. There is no
    fourth "registry" kind, because there is no registry: a bare
    `geo = "1.2"` is a refusal with a sentence saying so, not a silent
    lookup against a host that does not exist yet.
    """

    name: str
    #: "path", "git" or "url".
    kind: str
    #: The path, the repository URL, or the archive URL.
    location: str
    #: git only: a branch, tag or commit, as written. The *lock* holds
    #: the resolved 40-hex commit; this may be "main".
    rev: str | None = None
    #: url only: the expected hash of the archive, if the manifest
    #: chooses to state it. The lock always holds one.
    sha256: str | None = None
    #: A semver requirement checked against the fetched package's own
    #: `[package] version`. Checked, not solved -- see `opm.py`.
    version: str | None = None

    @property
    def source(self) -> str:
        """The lockfile's one-line spelling of where this came from."""
        return f"{self.kind}+{self.location}"


@dataclasses.dataclass(frozen=True)
class Manifest:
    path: Path
    name: str
    version: str
    deps: dict[str, Dep]

    @property
    def root(self) -> Path:
        return self.path.parent

    @property
    def vendor(self) -> Path:
        return self.root / VENDOR


@dataclasses.dataclass(frozen=True)
class Locked:
    """One resolved package: a name, where it came from, and its pin."""

    name: str
    kind: str
    location: str
    version: str | None = None
    rev: str | None = None
    sha256: str | None = None

    @property
    def source(self) -> str:
        return f"{self.kind}+{self.location}"

    @property
    def stamp(self) -> str:
        """What gets written into the package directory.

        The pin is part of it, so bumping a `rev` in `omni.toml`
        invalidates the checkout even though the URL is unchanged.
        """
        return f"{self.source}#{self.rev or self.sha256 or ''}\n"

    def directory(self, manifest: Manifest) -> Path:
        """Where this package's sources are.

        A `path` dependency is used where it lies -- it is the user's
        own tree, and copying it into the vendor directory would make
        editing a local package require a re-install. Everything else
        lives under the vendor directory, one directory per name, which
        is what makes the package map flat.
        """
        if self.kind == "path":
            return (manifest.root / self.location).resolve()
        return (manifest.vendor / self.name).resolve()


# -- reading --------------------------------------------------------------


def find_manifest(start: Path) -> Path | None:
    """The nearest `omni.toml` at or above `start`, or None.

    `start` is a file or a directory. Walking up stops at the filesystem
    root; it does not stop at a `.git` boundary, because a package
    checked out inside another project's vendor directory legitimately
    has its manifest above it.
    """
    directory = start if start.is_dir() else start.parent
    for candidate in [directory.resolve(), *directory.resolve().parents]:
        manifest = candidate / MANIFEST_NAME
        if manifest.is_file():
            return manifest
    return None


def _table(raw: object, where: str) -> dict:
    if not isinstance(raw, dict):
        raise ManifestError(f"{where} must be a table")
    return raw


def _string(table: dict, key: str, where: str) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ManifestError(f"{where}: '{key}' must be a string")
    if '"' in value or "\n" in value:
        # Everything written back out is quoted TOML, and a quote or a
        # newline inside a value would produce a lockfile that no longer
        # parses as what was meant. Refused at the door rather than
        # escaped, because no legitimate name, URL or path needs one.
        raise ManifestError(f"{where}: '{key}' may not contain a quote or a newline")
    return value


def parse_dep(name: str, raw: object) -> Dep:
    where = f"[dependencies] {name}"
    if isinstance(raw, str):
        raise ManifestError(
            f"{where}: a bare version ('{raw}') needs a registry, and Omni has "
            f"none yet. Name the source instead: "
            f'{name} = {{ git = "https://...", rev = "v{raw.lstrip("^~=<>")}" }}, '
            f'{{ url = "https://...tar.gz" }} or {{ path = "../{name}" }}'
        )
    table = _table(raw, where)
    kinds = [kind for kind in ("path", "git", "url") if kind in table]
    if len(kinds) != 1:
        raise ManifestError(
            f"{where}: name exactly one of path, git or url"
            + (f" — found {', '.join(kinds)}" if kinds else "")
        )
    kind = kinds[0]
    location = _string(table, kind, where)
    assert location is not None
    unknown = set(table) - {"path", "git", "url", "rev", "sha256", "version"}
    if unknown:
        raise ManifestError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
    dep = Dep(
        name=name,
        kind=kind,
        location=location,
        rev=_string(table, "rev", where),
        sha256=_string(table, "sha256", where),
        version=_string(table, "version", where),
    )
    _check_source(dep, where)
    return dep


def _check_source(dep: Dep, where: str) -> None:
    """Refuse a source that cannot be fetched safely.

    **Transport is checked here, in the parser, not at fetch time.** A
    manifest that names `http://` is wrong whether or not anyone ever
    runs `opm install`, and a refusal that arrives only on the machine
    that happens to install is a refusal that gets discovered late.
    """
    if dep.kind == "url":
        if not dep.location.startswith("https://"):
            raise ManifestError(
                f"{where}: an archive URL must be https — '{dep.location}' is not. "
                f"A plain-http download is unauthenticated even with a sha256, "
                f"because the hash travels over the same channel"
            )
        if dep.rev is not None:
            raise ManifestError(f"{where}: 'rev' belongs to a git source, not a url")
    if dep.kind == "git":
        # `file://` is allowed and is not a hole: it is a local
        # repository, which is the same trust level as a `path`
        # dependency, and it is what a mirror on an air-gapped machine
        # looks like. `git://` and `http://` are refused because they
        # are *network* transports with no authentication — a
        # man-in-the-middle picks the commit you get.
        allowed = ("https://", "ssh://", "git@", "file://")
        if not dep.location.startswith(allowed):
            raise ManifestError(
                f"{where}: a git URL must start with https://, ssh://, git@ or "
                f"file:// — '{dep.location}' does not. The git:// and http:// "
                f"transports are unauthenticated"
            )
        if dep.sha256 is not None:
            raise ManifestError(
                f"{where}: a git source is pinned by 'rev', not 'sha256' — a "
                f"commit id is already a content hash of the whole tree"
            )
    if dep.kind == "path" and Path(dep.location).is_absolute():
        raise ManifestError(
            f"{where}: a path dependency must be relative to omni.toml — an "
            f"absolute path is not portable to another machine"
        )
    for value in (dep.location, dep.rev or ""):
        if value.startswith("-"):
            # These reach `git` as argv. A leading dash would be read as
            # an option rather than an operand.
            raise ManifestError(f"{where}: '{value}' may not start with '-'")


def _read(path: Path) -> dict:
    """Read and parse a TOML file, with every failure as a ManifestError.

    `omni run` reaches this, so a manifest that is missing, unreadable,
    a directory, or not valid UTF-8 has to arrive as the CLI's one-line
    `error:` and not as a traceback out of a compiler.
    """
    # **Imported here, not at the top.** `loader.splice` imports this
    # module on every parse to ask whether there is a manifest, and
    # `tomllib` costs ~10 ms to import -- it pulls in `re` and
    # `datetime`. `omni analyze` runs on every keystroke from the
    # editor (see the note in `cli.py`), so a program with no
    # `omni.toml` must not pay for a TOML parser it never reaches.
    import tomllib

    try:
        text = path.read_text()
    except OSError as error:
        raise ManifestError(f"{path}: {error.strerror or error}") from None
    except UnicodeDecodeError:
        raise ManifestError(f"{path}: not valid UTF-8") from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ManifestError(f"{path}: {error}") from None


def load_manifest(path: Path) -> Manifest:
    raw = _read(path)
    package = _table(raw.get("package", {}), "[package]")
    name = _string(package, "name", "[package]")
    if not name:
        raise ManifestError(f"{path}: [package] needs a 'name'")
    deps_table = _table(raw.get("dependencies", {}), "[dependencies]")
    return Manifest(
        path=path.resolve(),
        name=name,
        version=_string(package, "version", "[package]") or "0.0.0",
        deps={key: parse_dep(key, value) for key, value in deps_table.items()},
    )


def load_lock(path: Path) -> dict[str, Locked]:
    raw = _read(path)
    version = raw.get("version")
    if version != LOCK_VERSION:
        raise ManifestError(
            f"{path}: lockfile version {version!r}, this toolchain writes "
            f"{LOCK_VERSION}. Delete it and run `opm install`"
        )
    locked: dict[str, Locked] = {}
    for entry in raw.get("package", []):
        table = _table(entry, "[[package]]")
        name = _string(table, "name", "[[package]]")
        source = _string(table, "source", "[[package]]")
        if not name or not source or "+" not in source:
            raise ManifestError(f"{path}: [[package]] needs a 'name' and a 'source'")
        kind, _, location = source.partition("+")
        locked[name] = Locked(
            name=name,
            kind=kind,
            location=location,
            version=_string(table, "version", "[[package]]"),
            rev=_string(table, "rev", "[[package]]"),
            sha256=_string(table, "sha256", "[[package]]"),
        )
    return locked


# -- what the compiler asks for -------------------------------------------


def package_map(manifest: Manifest) -> dict[str, Path]:
    """Every package name this project can import, and where it lives.

    The lockfile is preferred because it is the complete graph —
    transitive dependencies included, and a package can only be imported
    by name if it is in it. Without one, the manifest's own direct
    dependencies still answer, so a project whose dependencies are all
    `path` dependencies works with no install step at all.

    A name is included even when its directory is missing. That is
    deliberate: the resolver turns a missing directory into "declared in
    omni.toml but not installed — run `opm install`", which is the
    actionable error, and it only fires for a package that is actually
    imported.
    """
    lock = manifest.root / LOCK_NAME
    if lock.is_file():
        resolved = load_lock(lock)
    else:
        resolved = {
            dep.name: Locked(dep.name, dep.kind, dep.location, dep.version, dep.rev, dep.sha256)
            for dep in manifest.deps.values()
        }
    return {name: package.directory(manifest) for name, package in resolved.items()}


def project_packages(entry: Path | None) -> dict[str, Path]:
    """The package map for whichever project `entry` belongs to.

    Returns an empty map when there is no manifest, which is the
    compatibility promise: a program outside a project resolves exactly
    as it did before this file existed.
    """
    if entry is None:
        return {}
    manifest = find_manifest(entry)
    if manifest is None:
        return {}
    return package_map(load_manifest(manifest))
