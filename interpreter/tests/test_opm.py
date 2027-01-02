"""`opm` — the package manager, and the manifest the compiler reads.

Two halves, and the split is the design (see `omnilang/manifest.py`):
`manifest.py` reads `omni.toml`/`omni.lock` and answers "where do this
project's packages live"; `opm.py` is the only half that fetches, and
the only half that can. `omni run` reaches the first and never the
second, so compiling a program cannot cause a download.

The git tests use a **local repository over `file://`**, which is a real
git transport and not a stub: `git init`, a commit, and a fetch of that
commit by id. That makes the fetch path testable with no network, and
it exercises the same `fetch_git` the https path uses.
"""

from __future__ import annotations

import hashlib
import io
import subprocess
import tomllib
import tarfile
import zipfile
from pathlib import Path

import pytest

from omnilang import opm
from omnilang.errors import OmniError
from omnilang.manifest import (
    LOCK_NAME,
    MANIFEST_NAME,
    Dep,
    Locked,
    Manifest,
    ManifestError,
    find_manifest,
    load_lock,
    load_manifest,
    package_map,
)


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )
    return done.stdout.strip()


def _package(directory: Path, name: str, version: str = "1.0.0", body: str | None = None) -> Path:
    """A package on disk: a manifest and a `lib.om` with one export."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MANIFEST_NAME).write_text(f'[package]\nname = "{name}"\nversion = "{version}"\n')
    (directory / "lib.om").write_text(
        body
        if body is not None
        else f"export def answer() -> Int {{ return 42 }}\ndef hidden() -> Int {{ return 0 }}\n"
    )
    return directory


def _repo(directory: Path, name: str, version: str = "1.0.0") -> tuple[str, str]:
    r"""`_package`, committed. Returns (file:// URL, commit id).

    `as_uri()`, not `f"file://{directory}"`. The two are byte-identical
    on POSIX and nothing alike on Windows, where the f-string produces
    `file://C:\Users\...` -- which is not a URL, and which the caller
    pastes into a TOML string where `\U` starts an eight-digit unicode
    escape. Seven tests failed on Windows reading `Invalid hex value`
    and naming a line of `omni.toml` that the test itself wrote.
    """
    _package(directory, name, version)
    _git("init", "--quiet", "--initial-branch", "main", cwd=directory)
    _git("add", "-A", cwd=directory)
    _git("commit", "--quiet", "-m", "init", cwd=directory)
    return directory.as_uri(), _git("rev-parse", "HEAD", cwd=directory)


def _project(root: Path, deps: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / MANIFEST_NAME).write_text(
        f'[package]\nname = "app"\nversion = "0.1.0"\n\n[dependencies]\n{deps}'
    )
    return root


def _opm(root: Path, *args: str) -> int:
    return opm.main(["--manifest", str(root / MANIFEST_NAME), *args])


def _run(entry: Path) -> str:
    """`omni run`, through the real CLI, so the package map is discovered."""
    from omnilang.cli import cmd_run

    return cmd_run(str(entry))


# -- the compiler half: a manifest becomes a package map -----------------


def test_a_manifest_is_found_by_walking_up_from_the_entry_file(tmp_path):
    """Never from the current directory — that is spec/14's one rule.

    `omni run app/main.om` and `cd app && omni run main.om` have to find
    the same packages, or an import would mean different things from
    different shells.
    """
    _project(tmp_path / "app")
    (tmp_path / "app" / "src").mkdir()
    deep = tmp_path / "app" / "src" / "main.om"
    deep.write_text("println(1)\n")
    assert find_manifest(deep) == (tmp_path / "app" / MANIFEST_NAME)
    assert find_manifest(tmp_path) is None


def test_a_path_dependency_needs_no_install_step(tmp_path):
    """With no lockfile the manifest's own dependencies still answer.

    A project whose dependencies are all local directories is the first
    thing anyone tries, and making it require a fetch phase that fetches
    nothing would be ceremony.
    """
    _package(tmp_path / "geo", "geo")
    app = _project(tmp_path / "app", 'geo = { path = "../geo" }\n')
    assert package_map(load_manifest(app / MANIFEST_NAME)) == {"geo": tmp_path / "geo"}
    (app / "main.om").write_text("import geo\nprintln(geo.answer())\n")
    assert _run(app / "main.om") == 0


def test_a_program_outside_a_project_resolves_exactly_as_before(tmp_path):
    """The compatibility promise: no manifest, no package map, no change."""
    entry = tmp_path / "main.om"
    entry.write_text("println(1)\n")
    assert package_map.__module__  # the module exists
    assert find_manifest(entry) is None
    assert _run(entry) == 0


def test_a_declared_but_uninstalled_package_says_to_install_it(tmp_path, capsys):
    """The actionable error, and only for a package actually imported.

    The package map deliberately carries names whose directory is
    missing, so this message can exist. A project with uninstalled
    dependencies still type-checks the files that do not need them.
    """
    app = _project(tmp_path / "app", 'json = { git = "https://x/json", rev = "v1" }\n')
    (app / LOCK_NAME).write_text(
        'version = 1\n\n[[package]]\nname = "json"\nsource = "git+https://x/json"\nrev = "v1"\n'
    )
    (app / "main.om").write_text("import json\nprintln(1)\n")
    assert _run(app / "main.om") == 1
    assert "not installed" in capsys.readouterr().err

    (app / "other.om").write_text("println(7)\n")
    assert _run(app / "other.om") == 0, "a file that imports nothing still runs"


def test_a_package_boundary_still_hides_what_it_does_not_export(tmp_path, capsys):
    """The manifest supplies the map; `export` keeps its meaning."""
    _package(tmp_path / "geo", "geo")
    app = _project(tmp_path / "app", 'geo = { path = "../geo" }\n')
    (app / "main.om").write_text("import geo\nprintln(geo.hidden())\n")
    assert _run(app / "main.om") == 1
    assert "hidden" in capsys.readouterr().err


def test_a_broken_manifest_is_an_error_not_a_traceback(tmp_path, capsys):
    from omnilang.cli import main as omni_main

    app = tmp_path / "app"
    app.mkdir()
    (app / MANIFEST_NAME).write_text("[package\nname =\n")
    (app / "main.om").write_text("println(1)\n")
    assert omni_main(["run", str(app / "main.om")]) == 1
    assert "error:" in capsys.readouterr().err


# -- the manifest grammar -------------------------------------------------


def test_a_bare_version_names_the_missing_registry(tmp_path):
    with pytest.raises(ManifestError) as error:
        opm.load_manifest(_write(tmp_path, 'geo = "1.2.3"\n'))
    assert "needs a registry" in str(error.value)
    assert "git =" in str(error.value), "offers the forms that do work"


@pytest.mark.parametrize(
    "line, expected",
    [
        ('geo = { url = "http://x/a.tar.gz" }', "must be https"),
        ('geo = { git = "git://x/a" }', "unauthenticated"),
        ('geo = { git = "http://x/a" }', "unauthenticated"),
        ('geo = { path = "/etc" }', "must be relative"),
        ('geo = { path = "../geo", git = "https://x/a" }', "exactly one of"),
        ('geo = { }', "exactly one of"),
        ('geo = { git = "https://x/a", rev = "v1", sha256 = "ab" }', "pinned by 'rev'"),
        ('geo = { url = "https://x/a.tar.gz", rev = "v1" }', "belongs to a git source"),
        ('geo = { path = "../geo", branch = "main" }', "unknown key"),
        ('geo = { git = "--upload-pack=sh" }', "must start with"),
        ('geo = { git = "https://x/a", rev = "--upload-pack=sh" }', "may not start with"),
    ],
)
def test_a_source_that_cannot_be_fetched_safely_is_refused(tmp_path, line, expected):
    """Transport and shape are checked when the manifest is *read*.

    A manifest naming `http://` is wrong whether or not anybody runs
    `opm install`, and a refusal that only arrives on the machine that
    happens to install is one that gets found late.
    """
    with pytest.raises(ManifestError) as error:
        opm.load_manifest(_write(tmp_path, line + "\n"))
    assert expected in str(error.value)


def _write(root: Path, deps: str) -> Path:
    (root / MANIFEST_NAME).write_text(f'[package]\nname = "app"\n\n[dependencies]\n{deps}')
    return root / MANIFEST_NAME


# -- version checking -----------------------------------------------------


@pytest.mark.parametrize(
    "version, requirement, ok",
    [
        ("1.2.3", "1.2.3", True), ("1.2.4", "1.2.3", False),
        ("1.3.0", "^1.2.0", True), ("2.0.0", "^1.2.0", False), ("1.1.0", "^1.2.0", False),
        ("2.0.0", ">=1.2.0", True), ("1.0.0", ">=1.2.0", False),
        ("1.2.3-rc1", "1.2.3", True),
    ],
)
def test_the_three_requirement_forms(version, requirement, ok):
    assert opm.satisfies(version, requirement) is ok


def test_an_unsupported_requirement_is_refused_rather_than_guessed(tmp_path):
    """A requirement read as looser than it says defeats the lockfile."""
    for requirement in ("~1.2.3", ">1.2", "1.x", "*", "1.2.3 || 2.0.0"):
        with pytest.raises(opm.OpmError):
            opm.satisfies("1.2.3", requirement)


def test_a_version_requirement_is_checked_against_what_was_fetched(tmp_path, capsys):
    _package(tmp_path / "geo", "geo", version="1.0.0")
    app = _project(tmp_path / "app", 'geo = { path = "../geo", version = "^2.0.0" }\n')
    assert _opm(app, "install") == 1
    assert "asked for version ^2.0.0, found 1.0.0" in capsys.readouterr().err


def test_a_requirement_against_a_package_with_no_version_is_an_error(tmp_path, capsys):
    (tmp_path / "geo").mkdir()
    (tmp_path / "geo" / "lib.om").write_text("export def answer() -> Int { return 1 }\n")
    app = _project(tmp_path / "app", 'geo = { path = "../geo", version = "1.0.0" }\n')
    assert _opm(app, "install") == 1
    assert "no omni.toml stating one" in capsys.readouterr().err


# -- resolution -----------------------------------------------------------


def test_the_lockfile_is_byte_identical_across_runs(tmp_path):
    """Sorted by name, so two machines produce the same bytes."""
    _package(tmp_path / "geo", "geo")
    _package(tmp_path / "json", "json", version="2.1.0")
    app = _project(
        tmp_path / "app",
        'json = { path = "../json" }\ngeo = { path = "../geo" }\n',
    )
    assert _opm(app, "install") == 0
    first = (app / LOCK_NAME).read_text()
    assert _opm(app, "install") == 0
    assert (app / LOCK_NAME).read_text() == first
    assert first.index('name = "geo"') < first.index('name = "json"')


def test_a_transitive_dependency_is_resolved_and_locked(tmp_path):
    _package(tmp_path / "core", "core")
    _package(tmp_path / "geo", "geo")
    (tmp_path / "geo" / MANIFEST_NAME).write_text(
        '[package]\nname = "geo"\nversion = "1.0.0"\n\n'
        '[dependencies]\ncore = { path = "../core" }\n'
    )
    app = _project(tmp_path / "app", 'geo = { path = "../geo" }\n')
    assert _opm(app, "install") == 0
    locked = load_lock(app / LOCK_NAME)
    assert set(locked) == {"geo", "core"}
    # Rewritten relative to the *root* manifest: the lockfile is flat.
    assert locked["core"].location == "../core"


def test_two_sources_for_one_name_names_both_askers(tmp_path, capsys):
    """One name is one package, and the refusal is not a search.

    npm nests two copies; Omni cannot, because a module's symbol prefix
    *is* its package name — two `geo`s would mangle to the same symbols.
    """
    _package(tmp_path / "core", "core")
    _package(tmp_path / "core2", "core")
    (tmp_path / "geo").mkdir()
    (tmp_path / "geo" / "lib.om").write_text("export def a() -> Int { return 1 }\n")
    (tmp_path / "geo" / MANIFEST_NAME).write_text(
        '[package]\nname = "geo"\nversion = "1.0.0"\n\n'
        '[dependencies]\ncore = { path = "../core2" }\n'
    )
    app = _project(
        tmp_path / "app",
        'geo = { path = "../geo" }\ncore = { path = "../core" }\n',
    )
    assert _opm(app, "install") == 1
    message = capsys.readouterr().err
    assert "two different sources for package 'core'" in message
    assert "../core" in message and "core2" in message


def test_a_dependencys_path_dependency_may_not_escape_it(tmp_path, capsys):
    """Containment, the same rule the import resolver applies.

    Without it a fetched package could name `../../..` and have the root
    project's `opm install` hand the compiler a directory outside the
    project entirely.
    """
    _package(tmp_path / "outside", "outside")
    url, rev = _repo(tmp_path / "evil", "evil")
    (tmp_path / "evil" / MANIFEST_NAME).write_text(
        '[package]\nname = "evil"\nversion = "1.0.0"\n\n'
        '[dependencies]\noutside = { path = "../../outside" }\n'
    )
    _git("commit", "--quiet", "-am", "escape", cwd=tmp_path / "evil")
    app = _project(tmp_path / "app", f'evil = {{ git = "{url}", rev = "main" }}\n')
    assert _opm(app, "install") == 1
    assert "points outside the package that declares it" in capsys.readouterr().err


def test_a_removed_dependency_is_unlocked_and_deleted(tmp_path):
    _package(tmp_path / "geo", "geo")
    url, _ = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app")
    assert _opm(app, "add", "geo", "--path", "../geo") == 0
    assert _opm(app, "add", "json", "--git", url, "--rev", "main") == 0
    vendored = app / ".omni" / "packages" / "json"
    assert vendored.is_dir()
    assert _opm(app, "remove", "json") == 0
    assert not vendored.exists(), "pruned, or it would still answer `import json`"
    assert set(load_lock(app / LOCK_NAME)) == {"geo"}
    assert "json" not in load_manifest(app / MANIFEST_NAME).deps


def test_add_leaves_the_manifest_untouched_when_the_dependency_fails(tmp_path):
    app = _project(tmp_path / "app")
    before = (app / MANIFEST_NAME).read_text()
    assert _opm(app, "add", "nope", "--path", "../nowhere") == 1
    assert (app / MANIFEST_NAME).read_text() == before


def test_editing_a_dependency_keeps_the_manifests_comments(tmp_path):
    """TOML was chosen so a manifest can carry comments.

    Rewriting the file from the parsed table would delete every one of
    them the first time anyone ran `opm add` — the standard library has
    a TOML reader and no writer, so this is a text edit on purpose.
    """
    text = (
        '[package]\nname = "app"\n\n'
        "# why we depend on geo\n[dependencies]\n"
        'geo = { path = "../geo" }  # the local one\n'
    )
    updated = opm.edit_dependency(text, "json", _dep("json", "../json"))
    assert "# why we depend on geo" in updated
    assert "# the local one" in updated
    assert updated.index('geo = {') < updated.index('json = {')
    assert opm.edit_dependency(updated, "geo", None).count("geo = {") == 0


def _dep(name: str, location: str) -> Dep:
    return Dep(name=name, kind="path", location=location)


# -- the edit is verified, so the whole edge-case family is closed --------


def test_the_edit_is_checked_against_its_own_result(tmp_path):
    """The property, forced: a text edit that loses a dependency raises
    rather than returning a manifest.

    Text-editing TOML has a *family* of edge cases, not one, and finding
    them individually after each has corrupted somebody's manifest is
    not a strategy. So the result is re-parsed and compared with what
    was asked for.
    """
    text = '[package]\nname = "app"\n\n[dependencies]\ngeo = { path = "../geo" }\n'

    def lossy(_text, _name, _line):
        return '[package]\nname = "app"\n\n[dependencies]\n'

    original = opm._edit_text
    try:
        opm._edit_text = lossy
        with pytest.raises(opm.OpmError) as error:
            opm.edit_dependency(text, "json", _dep("json", "../json"))
    finally:
        opm._edit_text = original
    assert "cannot safely edit" in str(error.value)
    assert "would have lost" in str(error.value)


def test_an_edit_that_would_not_parse_is_refused(tmp_path):
    text = '[package]\nname = "app"\n\n[dependencies]\n'

    def broken(_text, _name, _line):
        return "[package\nname = \n"

    original = opm._edit_text
    try:
        opm._edit_text = broken
        with pytest.raises(opm.OpmError) as error:
            opm.edit_dependency(text, "json", _dep("json", "../json"))
    finally:
        opm._edit_text = original
    assert "does not parse" in str(error.value)
    assert "nothing was written" in str(error.value)


@pytest.mark.parametrize(
    "spelling",
    [
        '[dependencies]\ngeo = { path = "../old" }\n',
        '[dependencies]  # ours\ngeo = { path = "../old" }\n',
        '[dependencies]\n"geo" = { path = "../old" }\n',
        '[dependencies.geo]\npath = "../old"\n',
        '[dependencies]\n\n[dependencies.geo]\npath = "../old"\n',
    ],
)
def test_every_legal_spelling_of_a_dependency_can_be_replaced(spelling):
    """Both inline and sub-table forms, quoted keys, trailing comments.

    All four are legal TOML and a human may have written any of them.
    Each has to end up as exactly one `geo`, pointing at the new source
    — two spellings of one name is a duplicate key, and a manifest that
    no longer parses.
    """
    text = f'[package]\nname = "app"\n\n{spelling}'
    updated = opm.edit_dependency(text, "geo", _dep("geo", "../new"))
    deps = opm._dependency_table(updated)
    assert set(deps) == {"geo"}
    assert deps["geo"].location == "../new"


@pytest.mark.parametrize(
    "spelling",
    [
        '[dependencies]\ngeo = { path = "../geo" }\njson = { path = "../json" }\n',
        '[dependencies.geo]\npath = "../geo"\n\n[dependencies.json]\npath = "../json"\n',
    ],
)
def test_removing_one_dependency_keeps_the_others(spelling):
    text = f'[package]\nname = "app"\n\n{spelling}'
    updated = opm.edit_dependency(text, "geo", None)
    assert set(opm._dependency_table(updated)) == {"json"}


def test_the_package_table_may_not_change(tmp_path):
    """A dependency edit that moved `[package]` would be caught too —
    the check compares both tables, not only the one being edited."""
    text = '[package]\nname = "app"\nversion = "2.0.0"\n\n[dependencies]\n'
    updated = opm.edit_dependency(text, "geo", _dep("geo", "../geo"))
    assert opm._package_table(updated) == {"name": "app", "version": "2.0.0"}


def test_the_lockfile_survives_a_round_trip(tmp_path):
    """The reader is in `manifest.py` and the writer in `opm.py`.

    That split is deliberate — the compiler imports the reader on every
    parse and must not be importing code that can write files — and its
    one cost is that the two halves of the lockfile format can drift
    apart. This is what catches that: every field of every source kind,
    written and read back.
    """
    packages = {
        "geo": Locked("geo", "path", "../geo", version="1.2.0"),
        "json": Locked("json", "git", "https://x/json", version="2.0.1", rev="a" * 40),
        "toml": Locked("toml", "url", "https://x/t.tar.gz", version="1.0.0", sha256="b" * 64),
    }
    path = tmp_path / LOCK_NAME
    opm.write_lock(path, packages)
    assert load_lock(path) == packages


def test_the_manifest_and_lockfile_are_written_atomically(tmp_path, monkeypatch):
    """The two files a project cannot recover by rebuilding.

    `write_text` truncates before it writes, so an interrupt between
    those steps leaves an empty manifest. Forced here by failing the
    write: the original must still be there afterwards.
    """
    target = tmp_path / MANIFEST_NAME
    target.write_text("original\n")

    def exploding_replace(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(opm.os, "replace", exploding_replace)
    with pytest.raises(OSError):
        opm.write_atomic(target, "replacement\n")
    assert target.read_text() == "original\n", "the original survived"
    monkeypatch.undo()
    assert not list(tmp_path.glob(".*tmp")), "and the temporary file was cleaned up"

    opm.write_atomic(target, "replacement\n")
    assert target.read_text() == "replacement\n"


def test_a_package_name_must_be_importable(tmp_path):
    app = _project(tmp_path / "app")
    assert _opm(app, "add", "my-pkg", "--path", "../x") == 1


def test_init_refuses_to_overwrite_and_ignores_the_vendor_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert opm.main(["init", "--name", "app"]) == 0
    assert ".omni/" in (tmp_path / ".gitignore").read_text()
    assert opm.main(["init", "--name", "app"]) == 1


# -- git fetching ---------------------------------------------------------


def test_a_branch_is_locked_to_the_commit_it_pointed_at(tmp_path):
    """The whole point of a lockfile: a second checkout gets this code.

    `rev = "main"` in the manifest stays `main`; the *lock* holds the
    40-hex commit, and a later install uses that even though main has
    moved on.
    """
    url, first = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app", f'json = {{ git = "{url}", rev = "main" }}\n')
    assert _opm(app, "install") == 0
    assert load_lock(app / LOCK_NAME)["json"].rev == first

    (tmp_path / "json" / "lib.om").write_text("export def answer() -> Int { return 99 }\n")
    _git("commit", "--quiet", "-am", "second", cwd=tmp_path / "json")
    second = _git("rev-parse", "HEAD", cwd=tmp_path / "json")
    assert second != first

    assert _opm(app, "install") == 0
    assert load_lock(app / LOCK_NAME)["json"].rev == first, "the pin held"
    assert "42" in (app / ".omni" / "packages" / "json" / "lib.om").read_text()

    assert _opm(app, "update") == 0
    assert load_lock(app / LOCK_NAME)["json"].rev == second, "update moves it"
    assert "99" in (app / ".omni" / "packages" / "json" / "lib.om").read_text()


def test_a_commit_id_is_fetched_by_id(tmp_path):
    url, rev = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app", f'json = {{ git = "{url}", rev = "{rev}" }}\n')
    assert _opm(app, "install") == 0
    assert load_lock(app / LOCK_NAME)["json"].rev == rev


def test_a_git_dependency_with_no_rev_says_so(tmp_path, capsys):
    url, _ = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app", f'json = {{ git = "{url}" }}\n')
    assert _opm(app, "install") == 1
    assert "needs a 'rev'" in capsys.readouterr().err


def test_an_uninstalled_dependency_under_offline_fails_instead_of_fetching(tmp_path, capsys):
    url, _ = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app", f'json = {{ git = "{url}", rev = "main" }}\n')
    assert _opm(app, "install", "--offline") == 1
    assert "--offline" in capsys.readouterr().err


def test_a_second_install_does_not_refetch(tmp_path, monkeypatch):
    """A package manager that refetches on every install is one CI skips."""
    url, _ = _repo(tmp_path / "json", "json")
    app = _project(tmp_path / "app", f'json = {{ git = "{url}", rev = "main" }}\n')
    assert _opm(app, "install") == 0
    monkeypatch.setattr(
        opm, "fetch_git", lambda *a, **k: pytest.fail("refetched an unchanged pin")
    )
    assert _opm(app, "install") == 0


# -- archive fetching ----------------------------------------------------


def _tarball(path: Path, root: str, files: dict[str, str]) -> str:
    with tarfile.open(path, "w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{root}/{name}" if root else name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Serve a local file as if it were an https URL.

    `urlopen` is the seam, not the network: everything that matters
    here — the hash check, extraction, containment, the wrapper-
    directory strip — happens after the bytes arrive.
    """
    def serve(archive: Path):
        def urlopen(url, timeout=None):
            assert url.startswith("https://"), url
            return archive.open("rb")

        monkeypatch.setattr(opm.urllib.request, "urlopen", urlopen)
    return serve


def test_an_archive_is_unpacked_and_its_hash_recorded(tmp_path, served):
    digest = _tarball(
        tmp_path / "json.tar.gz",
        "json-1.0.0-abc123",
        {
            MANIFEST_NAME: '[package]\nname = "json"\nversion = "1.0.0"\n',
            "lib.om": "export def answer() -> Int { return 42 }\n",
        },
    )
    served(tmp_path / "json.tar.gz")
    app = _project(tmp_path / "app", 'json = { url = "https://x/json-1.0.0.tar.gz" }\n')
    assert _opm(app, "install") == 0
    assert load_lock(app / LOCK_NAME)["json"].sha256 == digest
    # The forge's wrapper directory is gone, or `lib.om` is not where
    # the import resolver looks.
    assert (app / ".omni" / "packages" / "json" / "lib.om").is_file()
    (app / "main.om").write_text("import json\nprintln(json.answer())\n")
    assert _run(app / "main.om") == 0


def test_a_changed_archive_is_refused_and_nothing_is_unpacked(tmp_path, served, capsys):
    """The pin is the hash; a mismatch is a stop, not a warning."""
    _tarball(tmp_path / "a.tar.gz", "json", {"lib.om": "export def a() -> Int { return 1 }\n"})
    served(tmp_path / "a.tar.gz")
    app = _project(
        tmp_path / "app",
        'json = { url = "https://x/a.tar.gz", sha256 = "' + "0" * 64 + '" }\n',
    )
    assert _opm(app, "install") == 1
    message = capsys.readouterr().err
    assert "sha256 mismatch" in message and "Nothing was unpacked" in message
    assert not (app / ".omni" / "packages" / "json").exists()


def test_a_locked_hash_is_verified_on_a_later_install(tmp_path, served, capsys):
    """Locked without a manifest hash, then the URL's contents change."""
    _tarball(tmp_path / "a.tar.gz", "json", {"lib.om": "export def a() -> Int { return 1 }\n"})
    served(tmp_path / "a.tar.gz")
    app = _project(tmp_path / "app", 'json = { url = "https://x/a.tar.gz" }\n')
    assert _opm(app, "install") == 0
    import shutil as _shutil

    _shutil.rmtree(app / ".omni")
    _tarball(tmp_path / "a.tar.gz", "json", {"lib.om": "export def a() -> Int { return 2 }\n"})
    assert _opm(app, "install") == 1
    assert "sha256 mismatch" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["../escaped.om", "/etc/escaped.om", "a/../../escaped.om"])
def test_an_archive_member_cannot_be_written_outside_the_package(tmp_path, name):
    """zip-slip, in its three spellings, checked on the joined path."""
    archive = tmp_path / "evil.tar.gz"
    _tarball(archive, "", {name: "x"})
    with pytest.raises(opm.OpmError) as error:
        opm._extract(archive, tmp_path / "dest")
    assert "outside the package directory" in str(error.value)
    assert not (tmp_path / "escaped.om").exists()


def test_an_archive_may_not_contain_a_symlink(tmp_path):
    """The other half of zip-slip: a link whose *target* escapes."""
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(opm.OpmError) as error:
        opm._extract(archive, tmp_path / "dest")
    assert "symlink or special file" in str(error.value)


def test_a_zip_archive_is_also_accepted_and_also_contained(tmp_path):
    good = tmp_path / "ok.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("json/lib.om", "export def a() -> Int { return 1 }\n")
    opm._extract(good, tmp_path / "dest")
    assert (tmp_path / "dest" / "json" / "lib.om").is_file()

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escaped.om", "x")
    with pytest.raises(opm.OpmError):
        opm._extract(evil, tmp_path / "dest2")


def test_something_that_is_not_an_archive_says_so(tmp_path):
    plain = tmp_path / "not.tar.gz"
    plain.write_bytes(b"this is not an archive")
    with pytest.raises(opm.OpmError) as error:
        opm._extract(plain, tmp_path / "dest")
    assert "not a .tar.gz" in str(error.value)


# -- no build scripts, structurally ---------------------------------------


def test_nothing_from_a_package_is_ever_executed(tmp_path):
    """`build.rs` is Cargo's largest attack surface; opm has no equivalent.

    Asserted against the source rather than by behaviour, because the
    property is "there is no code path that could", and a test that
    installs a package with a script in it only shows that *this* script
    was not run. `git` is the one subprocess, and it is argv, never a
    shell.
    """
    source = Path(opm.__file__).read_text()
    assert "shell=True" not in source
    assert source.count("subprocess.run") == 1, "git, and nothing else"
    assert "subprocess.run(\n            [\"git\", *args]" in source
    for forbidden in ("os.system", "eval(", "exec(", "importlib", "runpy"):
        assert forbidden not in source, f"{forbidden} in a package manager"


def test_an_unreadable_manifest_reaches_the_compiler_as_an_error(tmp_path, capsys):
    """`omni run` reads the manifest, so every way one can fail to be
    read has to arrive as the CLI's one-line `error:` rather than as a
    traceback out of a compiler."""
    from omnilang.cli import main as omni_main

    app = tmp_path / "app"
    app.mkdir()
    (app / "main.om").write_text("println(1)\n")

    (app / MANIFEST_NAME).write_bytes(b'[package]\nname = "\xff\xfe"\n')
    assert omni_main(["run", str(app / "main.om")]) == 1
    assert "not valid UTF-8" in capsys.readouterr().err

    # A *directory* named omni.toml is not a manifest that failed to
    # read, it is no manifest: discovery requires a file and keeps
    # walking up, so the program compiles with no packages.
    (app / MANIFEST_NAME).unlink()
    (app / MANIFEST_NAME).mkdir()
    assert omni_main(["run", str(app / "main.om")]) == 0


def test_re_adding_a_dependency_that_fails_restores_the_original_source(tmp_path):
    """The rollback puts the original text back, not "delete what we added".

    `add` on a name that is already declared *replaces* its line, so
    deleting the replacement would leave the manifest with no `geo` at
    all — the dependency that used to work, gone because a different one
    did not.
    """
    _package(tmp_path / "geo", "geo")
    app = _project(tmp_path / "app")
    assert _opm(app, "add", "geo", "--path", "../geo") == 0
    before = (app / MANIFEST_NAME).read_text()
    assert _opm(app, "add", "geo", "--path", "../nowhere") == 1
    assert (app / MANIFEST_NAME).read_text() == before
    assert load_manifest(app / MANIFEST_NAME).deps["geo"].location == "../geo"


def test_a_dependencies_header_with_a_comment_is_still_that_header(tmp_path):
    """Without this, `add` appends a second `[dependencies]` and TOML
    refuses the duplicate table — the manifest stops parsing at all."""
    text = '[package]\nname = "app"\n\n[dependencies]  # the ones we need\n'
    updated = opm.edit_dependency(text, "geo", _dep("geo", "../geo"))
    assert updated.count("[dependencies]") == 1
    assert "# the ones we need" in updated


def test_remove_removes_even_when_another_dependency_is_missing(tmp_path, capsys):
    _package(tmp_path / "geo", "geo")
    app = _project(
        tmp_path / "app",
        'geo = { path = "../geo" }\njson = { git = "https://x/json", rev = "v1" }\n',
    )
    (app / ".omni" / "packages" / "geo").mkdir(parents=True)
    assert _opm(app, "remove", "geo") == 1, "json is not installed, and says so"
    assert "not installed" in capsys.readouterr().err
    assert "geo" not in load_manifest(app / MANIFEST_NAME).deps, "removed anyway"
    assert not (app / ".omni" / "packages" / "geo").exists()


def test_a_windows_path_dependency_is_written_with_forward_slashes():
    """A `path` location never carries a native separator into the TOML.

    `_rebase`'s answer is written straight back out as
    `path = "<location>"`, and TOML reads a backslash as an *escape*: a
    Windows `..\\vendor\\geo` reaches the reader as `\\v` and `\\g`
    ("Unescaped '\\' in a string"), and a `build\\x10` under it as
    "Invalid hex value". Both are what the Windows job reported while
    ADR #81's checklist was still unrun.

    `omni.lock` is committed, so a lockfile written on Windows has to
    parse on Linux -- which makes '/' the only correct spelling on
    either. The separator is passed in, so this is the *Windows*
    behaviour being checked, from whatever machine runs the suite.
    """
    assert opm._as_manifest_path(r"..\vendor\geo", sep="\\") == "../vendor/geo"
    assert opm._as_manifest_path(r"build\x10\pkg", sep="\\") == "build/x10/pkg"
    # POSIX is left exactly alone: a backslash is a legal filename byte
    # there, and rewriting it would corrupt the path rather than fix it.
    assert opm._as_manifest_path(r"odd\name", sep="/") == r"odd\name"
    assert opm._as_manifest_path("../vendor/geo", sep="/") == "../vendor/geo"

    # And what that location produces is TOML that reads back unchanged
    # -- the property the Windows failure actually violated.
    dep = Dep(
        name="geo", kind="path", location=opm._as_manifest_path(r"..\vendor\geo", sep="\\")
    )
    parsed = tomllib.loads(f"[dependencies]\n{opm._dep_line(dep)}\n")
    assert parsed["dependencies"]["geo"]["path"] == "../vendor/geo"


def test_a_rebased_path_dependency_keeps_the_manifest_spelling(tmp_path):
    """The rebase path itself still produces a manifest-legal location."""
    base = tmp_path / "app"
    base.mkdir()
    (tmp_path / "vendor" / "geo").mkdir(parents=True)
    manifest = Manifest(
        path=base / MANIFEST_NAME, name="app", version="0.1.0", deps={}
    )
    dep = Dep(name="geo", kind="path", location="../vendor/geo")
    rebased = opm._rebase(
        dep, opm._Request(dep=dep, asked_by="app/omni.toml", base=base), manifest
    )
    parsed = tomllib.loads(f"[dependencies]\n{opm._dep_line(rebased)}\n")
    assert parsed["dependencies"]["geo"]["path"] == rebased.location


def test_a_read_only_file_does_not_survive_removal(tmp_path):
    """Git leaves `.git/objects/pack` read-only, and Windows refuses to
    unlink a read-only file. `rmtree` with errors ignored therefore left
    the tree in place and said nothing, which broke two things one step
    later: the `shutil.move` onto the surviving directory died with
    `WinError 183`, and `opm remove` reported success while leaving the
    package importable.

    The read-only bit is honoured by `os.remove` on POSIX only for the
    *directory's* write permission, so this asserts on a read-only file
    inside a read-only directory -- the shape that actually fails on
    both.
    """
    import stat as stat_module

    tree = tmp_path / "pkg"
    (tree / "objects").mkdir(parents=True)
    locked = tree / "objects" / "pack"
    locked.write_text("not writable")
    locked.chmod(stat_module.S_IREAD)
    (tree / "objects").chmod(stat_module.S_IREAD | stat_module.S_IEXEC)
    try:
        opm._remove_tree(tree)
        assert not tree.exists(), "the tree is gone, read-only files and all"
    finally:
        # If the removal ever stops working, what is left behind is a
        # directory pytest cannot clean either -- it warns about the
        # same path on every later run in the session, and in CI that
        # noise outlives the failure that caused it. So put the modes
        # back from the bottom up before leaving.
        for leftover in sorted(tree.rglob("*"), reverse=True):
            try:
                leftover.chmod(0o700)
            except OSError:
                pass
        if tree.exists():
            tree.chmod(0o700)


def test_removing_something_that_is_not_there_is_not_an_error(tmp_path):
    """Every caller removes a thing it is about to replace, and the
    first install has nothing to replace."""
    opm._remove_tree(tmp_path / "never-existed")
