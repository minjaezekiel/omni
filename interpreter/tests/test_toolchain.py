"""The toolchain this compiler was verified against.

Omni's native backend is written against *observed* LLVM behaviour, not
against a specification. ADR #37 records that `llvm.coro.end` returns
`void` in LLVM 22 where the documentation and every tutorial show `i1`,
and that the coroutine passes happen to sit in the O0 pipeline — both
established by building and running a binary. Neither is guaranteed to
survive an LLVM bump.

So for a compiler, an unpinned toolchain dependency is a **correctness**
risk and not merely an install risk, and `docs/roadmap.md` already says
the policy is a pinned version per release (Rust's model). These tests
are what stop that pin drifting silently: a bump should fail here
loudly, be looked at, and be re-verified against the five oracles — not
arrive because a resolver preferred a newer wheel.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PYPROJECT = REPO / "interpreter" / "pyproject.toml"

#: The LLVM every measurement in docs/decisions.md was taken against.
PINNED_LLVM_MAJOR = 22


def test_the_llvmlite_dependency_is_pinned_to_one_minor_version():
    """An open upper bound broke a clean install.

    `llvmlite>=0.48.0` resolved to 0.50.0, which has no prebuilt wheel
    for every supported platform, so pip fell back to a source build and
    `pip install -e interpreter/` — the first command in the README —
    failed outright.
    """
    text = PYPROJECT.read_text()
    requirement = re.search(r'native = \["(llvmlite[^"]*)"\]', text)
    assert requirement, "llvmlite must stay declared, as the `native` extra"
    spec = requirement.group(1)
    assert "<" in spec, (
        f"llvmlite is unbounded above ({spec!r}). A resolver will take the newest "
        "release, which chooses an LLVM this backend was never verified against — "
        "and may have no wheel for a supported platform."
    )


def test_llvmlite_is_an_extra_so_the_interpreter_installs_anywhere():
    """`cmd_build`'s own docstring says llvmlite is imported lazily "so
    run/check/tokens/ast keep working even on a setup that never
    installed the native toolchain" — and a hard dependency made that
    impossible, because pip fails before any of those can run.

    It matters because upstream ships no macOS x86_64 wheel for 0.48.0,
    so on an Intel Mac `pip install -e .` took the interpreter, the type
    checker and the linter down with it — none of which need LLVM.
    """
    text = PYPROJECT.read_text()
    assert "dependencies = []" in text, "the interpreter must be pure Python"
    assert "[project.optional-dependencies]" in text
    assert "native = [" in text


def test_omni_build_without_the_extra_names_the_fix():
    """A plain-English error, because this one is reachable: a perfectly
    good install can lack the extra, and the person who hits it wants
    the command to run, not a traceback through a third-party package."""
    source = (REPO / "interpreter" / "omnilang" / "cli.py").read_text()
    assert "omnilang[native]" in source
    # And it must be a caught ImportError, not a crash.
    assert "except ImportError" in source


def test_the_installed_llvm_is_the_one_the_backend_was_verified_against():
    llvm_binding = pytest.importorskip("llvmlite.binding")
    major = llvm_binding.llvm_version_info[0]
    assert major == PINNED_LLVM_MAJOR, (
        f"LLVM {major} is installed; this backend was verified against "
        f"{PINNED_LLVM_MAJOR}. Bumping is a deliberate act: raise the pin in "
        "pyproject.toml, run the full suite, and re-run the five oracles "
        "(output vs `omni run`, alloc == free, leaks, ASan, the scribbling "
        "allocator). See ADR #37 for two LLVM 22 behaviours this depends on."
    )


def test_the_readme_install_command_matches_what_is_packaged():
    """The README's quickstart is the first thing anyone runs, so what it
    says has to be what works."""
    readme = (REPO / "README.md").read_text()
    assert "pip install -e ." in readme or "pip install -e interpreter" in readme
    # And the thing it installs must declare an entry point, or `omni`
    # will not exist afterwards.
    assert '[project.scripts]' in PYPROJECT.read_text()
    assert 'omni = "omnilang.cli:main"' in PYPROJECT.read_text()


# -- the sysroot: where Omni finds its own standard library --------------


def test_the_sysroot_prefers_an_explicit_override(monkeypatch, tmp_path):
    """`$OMNI_HOME`, so a user can point at a checkout without
    reinstalling. Rust has the same escape hatch for the same reason."""
    from omnilang import parser

    monkeypatch.setenv("OMNI_HOME", str(tmp_path))
    assert parser._omni_home() == tmp_path.resolve()


def test_the_sysroot_comes_from_the_bundle_when_frozen(monkeypatch, tmp_path):
    """The bug a real packaging attempt found.

    A frozen build has no source tree: `__file__` points inside a
    temporary extraction directory, so deriving the sysroot from it
    looked for `/private/tmp/std/regex.om` and `import "std/regex.om"`
    failed on the very first bundled program. Every shipped compiler
    answers this the same way — the standard library travels with the
    executable — and `rustc` locates `../lib/rustlib` exactly so.
    """
    import sys as _sys

    from omnilang import parser

    monkeypatch.delenv("OMNI_HOME", raising=False)
    monkeypatch.setattr(_sys, "_MEIPASS", str(tmp_path), raising=False)
    assert parser._omni_home() == tmp_path.resolve()


def test_the_sysroot_falls_back_to_the_source_tree(monkeypatch):
    import sys as _sys

    from omnilang import parser

    monkeypatch.delenv("OMNI_HOME", raising=False)
    monkeypatch.delattr(_sys, "_MEIPASS", raising=False)
    home = parser._omni_home()
    assert (home / "std" / "regex.om").exists(), home
    assert (home / "examples").is_dir()


def test_a_non_relative_import_resolves_against_the_sysroot_not_the_cwd():
    """"`./` means next to me, anything else means shipped with Omni" —
    so which file an import names never depends on what happens to sit
    in the current directory."""
    from omnilang.parser import OMNI_HOME

    source = (REPO / "examples" / "21_regex.om").read_text()
    assert 'import "std/regex.om"' in source
    assert (OMNI_HOME / "std" / "regex.om").exists()


# -- the packaging surface -----------------------------------------------


PACKAGING = REPO / "packaging"


def test_the_installer_is_posix_sh_and_handles_both_platforms():
    """It is piped into whatever `/bin/sh` is — dash on Debian, busybox
    on Alpine — so a bashism here fails on the one machine nobody
    tested."""
    import subprocess

    script = PACKAGING / "install.sh"
    assert script.exists()
    syntax = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    text = script.read_text()
    assert text.startswith("#!/bin/sh")
    # No bash-only constructs.
    for bashism in ("[[", "function ", "local ", "$'"):
        assert bashism not in text, bashism
    # Both platforms it claims to support, and both architectures.
    for token in ("Darwin", "Linux", "x86_64", "aarch64"):
        assert token in text, token


def test_the_installer_refuses_a_download_that_is_not_an_executable():
    """A 404 page is not a compiler. A truncated or HTML-filled "binary"
    that exits 126 is far more confusing than a failed download."""
    text = (PACKAGING / "install.sh").read_text()
    # ELF, and the Mach-O / universal magics.
    for magic in ("7f454c46", "cffaedfe", "feedfacf", "cafebabe"):
        assert magic in text, magic
    assert "-s \"$TMP\"" in text  # and rejects an empty file


def test_the_bundler_spec_collects_llvm_and_ships_the_standard_library():
    """Both were found by building a bundle and running it.

    Without `collect_all("llvmlite")` the bundle builds happily, weighs
    8 MB, and fails on the first `omni build`. Without `std/` in
    `datas`, `import "std/regex.om"` fails in a frozen build.
    """
    spec = (PACKAGING / "omni.spec").read_text()
    assert 'collect_all("llvmlite")' in spec
    assert 'collect_submodules("omnilang")' in spec
    assert '"std"' in spec and "ROOT / \"std\"" in spec
    assert (PACKAGING / "omni_entry.py").exists()


def test_the_release_workflow_tests_the_artifact_before_publishing_it():
    """A release nobody ran is a release that does not work — and the one
    thing that broke the first time this was built by hand was the
    bundled standard library, so the smoke test compiles a program that
    imports it."""
    workflow = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "21_regex.om" in workflow, "the smoke test must exercise a std/ import"
    assert "diff -u" in workflow, "and compare against the expected output"
    assert "if-no-files-found: error" in workflow
    assert "SHA256SUMS" in workflow


def test_ci_runs_the_same_entry_points_a_developer_runs():
    """Nothing is reimplemented in YAML, so "it passes on my machine" and
    "it passes in CI" mean the same thing."""
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    for entry_point in (
        "verify.py",
        "benchmarks/run.py --compare",
        "benchmarks/run.py --check",
        "bootstrap.sh",
        "stress/regex_sweep.py",
        "omni lint",
    ):
        assert entry_point in workflow, entry_point
    # And both platforms, because Linux being untested was the point of
    # adding it.
    assert "ubuntu-latest" in workflow and "macos-latest" in workflow


def test_the_oracle_runner_covers_both_platforms_leak_detectors():
    """`leaks --atExit` on macOS, LeakSanitizer on Linux — the roadmap's
    D11 item asks for the second by name, because Apple's bundled ASan
    runtime refuses `detect_leaks=1` on x86_64 macOS. And the scribbling
    allocator is `MallocPreScribble` there, glibc's `MALLOC_PERTURB_`
    here."""
    runner = (REPO / "interpreter" / "verify.py").read_text()
    assert "MallocPreScribble" in runner and "MALLOC_PERTURB_" in runner
    assert "MallocNanoZone" in runner, "the nano zone ignores the scribble flags"
    assert "leaks" in runner and "detect_leaks=1" in runner
