"""Tests for `resolver.py` — what an import path is allowed to mean.

Two of these are a **security fix**, not a refactor. The parser used to
resolve a non-relative import as `(OMNI_HOME / literal).resolve()` with
no check at all, which left two holes:

- `import "std/../../../etc/passwd"` walked straight out of the sysroot.
- `import "/etc/passwd"` bypassed the rule entirely, because
  `Path("/sysroot") / "/etc/passwd"` is `/etc/passwd` under pathlib's
  absolute-right-operand rule — so an absolute path took the "shipped
  with Omni" branch and then ignored it.

Neither mattered while every import in existence was written by the
person compiling the program. Both matter the moment a dependency can
be fetched from somewhere else, which is the point of having a resolver
at all. ADR #15 names "running untrusted code" as the condition for
revisiting Omni's security model; downloading packages is that
condition.

The rest pin the two rules the resolver must *not* change: `./` means
"next to me", anything else means "shipped with Omni", and never the
current directory.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.resolver import (
    ROOT_MODULE,
    DefaultResolver,
    ModuleId,
    ResolveError,
)

REPO = Path(__file__).resolve().parents[2]


# -- containment ----------------------------------------------------------


def test_an_absolute_import_path_is_refused():
    """It used to silently escape the sysroot."""
    resolver = DefaultResolver()
    with pytest.raises(ResolveError) as excinfo:
        resolver.resolve_path("/etc/passwd", REPO / "entry.om")
    assert "absolute path" in str(excinfo.value)


def test_a_dotdot_chain_cannot_escape_a_package(tmp_path):
    """`..` is not a loophole, and the file really exists.

    Checked against a file that is genuinely there, so this proves
    containment fires rather than the existence check getting there
    first — which is what happens for a path that escapes to nowhere.
    """
    resolver = DefaultResolver()
    escaping = "std/../examples/01_hello.om"
    assert (REPO / "examples" / "01_hello.om").exists()
    with pytest.raises(ResolveError) as excinfo:
        resolver.resolve_path(escaping, REPO / "entry.om")
    assert "may not escape the package" in str(excinfo.value)


def test_a_relative_import_is_contained_by_its_own_package_not_the_entry(tmp_path):
    """A dependency's `./` import is checked against *its* root.

    Getting this wrong is subtle and would be bad: contain a package's
    relative imports against the entry program's directory and a
    dependency could reach sideways into the program that depends on it,
    or be unable to import its own sibling modules. The importing
    module's identity is what decides.
    """
    program = tmp_path / "app"
    package = tmp_path / "pkg"
    (program / "src").mkdir(parents=True)
    (package / "inner").mkdir(parents=True)
    (program / "src" / "main.om").write_text("")
    (package / "lib.om").write_text("")
    (package / "inner" / "deep.om").write_text("")
    (tmp_path / "outside.om").write_text("")

    resolver = DefaultResolver(
        entry=program / "src" / "main.om", packages={"pkg": package}
    )
    inside = ModuleId("pkg", ("lib",))

    # The package reaching its own module: fine.
    path, module_id = resolver.resolve_path("./inner/deep.om", package / "lib.om", inside)
    assert path == (package / "inner" / "deep.om").resolve()
    assert module_id == ModuleId("pkg", ("inner", "deep"))

    # The same package reaching out of itself: refused.
    with pytest.raises(ResolveError) as excinfo:
        resolver.resolve_path("../outside.om", package / "lib.om", inside)
    assert "may not escape the package" in str(excinfo.value)


def test_a_non_om_file_is_not_an_omni_module(tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    (tmp_path / "entry.om").write_text("")
    resolver = DefaultResolver(entry=tmp_path / "entry.om")
    with pytest.raises(ResolveError) as excinfo:
        resolver.resolve_path("./notes.txt", tmp_path / "entry.om", ROOT_MODULE)
    assert "not an Omni source file" in str(excinfo.value)


# -- the two rules, unchanged --------------------------------------------


def test_a_non_relative_path_resolves_against_the_sysroot():
    """`import "std/regex.om"` — shipped with Omni, not next to me."""
    resolver = DefaultResolver()
    path, module_id = resolver.resolve_path("std/regex.om", REPO / "anywhere.om")
    assert path == (REPO / "std" / "regex.om").resolve()
    assert module_id == ModuleId("std", ("regex",))


def test_a_sysroot_directory_is_a_package():
    """The standard library is pre-installed, not special-cased.

    `std/regex.om` resolves to package `std`, module `regex` — the same
    shape a fetched package has, so the resolver has one notion of what
    a package is rather than one for `std` and one for everything else.
    """
    resolver = DefaultResolver()
    _, module_id = resolver.resolve_path("std/regex.om", REPO / "anywhere.om")
    assert module_id.prefix == "std::regex"
    assert module_id.describe() == "std/regex.om"


def test_a_relative_path_resolves_against_the_importing_file(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "sibling.om").write_text("")
    (tmp_path / "entry.om").write_text("")
    resolver = DefaultResolver(entry=tmp_path / "entry.om")
    path, _ = resolver.resolve_path(
        "./sibling.om", tmp_path / "sub" / "importer.om", ROOT_MODULE
    )
    assert path == (tmp_path / "sub" / "sibling.om").resolve()


def test_resolution_never_consults_the_current_directory(tmp_path, monkeypatch):
    """The reason there are two rules instead of a search path.

    A file called `std/regex.om` sitting in the working directory must
    not shadow the real standard library — which is exactly what a
    search path with precedence would allow.
    """
    decoy = tmp_path / "std"
    decoy.mkdir()
    (decoy / "regex.om").write_text("def regex() -> Int { return 0 }\n")
    monkeypatch.chdir(tmp_path)

    resolver = DefaultResolver()
    path, _ = resolver.resolve_path("std/regex.om", tmp_path / "entry.om")
    assert path == (REPO / "std" / "regex.om").resolve()
    assert path != (decoy / "regex.om").resolve()


# -- module identity ------------------------------------------------------


def test_the_root_module_has_an_empty_prefix():
    """The compatibility promise, in one assertion.

    A program with no imports has exactly one module, and prefixing it
    would change every symbol every existing program emits. Empty means
    the generated IR for such a program is unchanged — which is a thing
    a test can diff, rather than a thing to hope about.
    """
    assert ROOT_MODULE.prefix == ""
    assert ModuleId("", ()).prefix == ""


def test_a_module_prefix_is_its_place_in_the_graph():
    assert ModuleId("geo", ("vec",)).prefix == "geo::vec"
    assert ModuleId("geo", ("render", "text")).prefix == "geo::render::text"
    assert ModuleId("", ("util",)).prefix == "util"


def test_the_separator_cannot_be_written_as_an_omni_identifier():
    """What makes a mangled symbol unambiguous to split back apart.

    Omni identifiers start with a letter or `_` and continue with
    alphanumerics or `_` (`lexer.py`), so no source spelling can contain
    `::`. `:` on its own *is* a token — type annotations use it — so the
    claim is not that this fails to tokenize, but that it can never
    tokenize as a single identifier.
    """
    from omnilang.lexer import tokenize

    lexemes = [t.lexeme for t in tokenize("a::b")]
    assert "a::b" not in lexemes, lexemes
    assert "a" in lexemes and "b" in lexemes


# -- the resolver a package manager supplies ------------------------------


def test_a_package_import_resolves_to_its_root_module(tmp_path):
    package = tmp_path / "geo"
    package.mkdir()
    (package / "lib.om").write_text("export def area() -> Int { return 1 }\n")
    (package / "vec.om").write_text("export def add() -> Int { return 2 }\n")
    (tmp_path / "main.om").write_text("")

    resolver = DefaultResolver(entry=tmp_path / "main.om", packages={"geo": package})
    assert resolver.resolve_package(("geo",), tmp_path / "main.om") == (
        (package / "lib.om").resolve(),
        ModuleId("geo", ("lib",)),
    )
    assert resolver.resolve_package(("geo", "vec"), tmp_path / "main.om") == (
        (package / "vec.om").resolve(),
        ModuleId("geo", ("vec",)),
    )


def test_an_unknown_package_says_what_is_known(tmp_path):
    (tmp_path / "main.om").write_text("")
    package = tmp_path / "geo"
    package.mkdir()
    (package / "lib.om").write_text("")
    resolver = DefaultResolver(entry=tmp_path / "main.om", packages={"geo": package})
    with pytest.raises(ResolveError) as excinfo:
        resolver.resolve_package(("http",), tmp_path / "main.om")
    message = str(excinfo.value)
    assert "no package named 'http'" in message
    assert "geo" in message


def test_the_sysroot_honours_the_environment_per_resolver(tmp_path, monkeypatch):
    """`$OMNI_HOME` used to be frozen at Python import time.

    `parser.OMNI_HOME` was a module-level constant, so setting the
    variable after `omnilang.parser` had loaded did nothing at all. A
    resolver reads it when it is constructed.
    """
    monkeypatch.setenv("OMNI_HOME", str(tmp_path))
    assert DefaultResolver().sysroot == tmp_path.resolve()
