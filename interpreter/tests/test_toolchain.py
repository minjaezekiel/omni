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
import sys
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


def test_the_installer_refuses_a_download_that_is_not_an_archive():
    """A 404 page is not a toolchain, and a download that fails later is
    far more confusing than one that fails here."""
    text = (PACKAGING / "install.sh").read_text()
    assert "1f8b" in text, "gzip magic"
    assert '-s "$TMP"' in text, "and rejects an empty file"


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


# -- one command from source to a running native program ----------------


def _run_cli(*args: str, cwd=None) -> "subprocess.CompletedProcess":
    import subprocess

    return subprocess.run(
        [sys.executable, "-m", "omnilang.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(cwd or (REPO / "interpreter")),
    )


def test_build_without_o_names_the_binary_after_the_source(tmp_path):
    """`rustc file.rs` produces `./file`. Requiring `-o` meant the
    shortest path from source to a running program was two commands and
    an invented filename."""
    pytest.importorskip("llvmlite")
    program = tmp_path / "greet.om"
    program.write_text('println("hi from greet")\n')
    result = _run_cli("build", str(program))
    assert result.returncode == 0, result.stderr
    binary = tmp_path / ("greet.exe" if sys.platform == "win32" else "greet")
    assert binary.exists() and binary.stat().st_mode & 0o111

    import subprocess

    assert subprocess.run([str(binary)], capture_output=True, text=True).stdout == "hi from greet\n"


def test_exec_compiles_natively_and_runs_in_one_command(tmp_path):
    pytest.importorskip("llvmlite")
    program = tmp_path / "p.om"
    program.write_text('println("one command")\n')
    result = _run_cli("exec", str(program))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "one command\n"
    # And it leaves nothing behind — a command that silently drops an
    # executable beside your source fills the directory with them.
    assert [p.name for p in tmp_path.iterdir()] == ["p.om"]


def test_run_is_the_native_path_and_interpret_is_the_slow_one(tmp_path):
    """`omni run` compiles; `omni run --interpret` tree-walks.

    This used to assert the same thing about `omni exec`, because `run`
    was the tree-walker and flipping it would have pointed the
    differential oracle (ADR #1) at the native backend on both sides.
    The oracle asks for `--interpret` by name now, so the obvious verb
    no longer has to be the slow one.
    """
    pytest.importorskip("llvmlite")
    # A loop the tree-walker is measurably bad at, small enough for a
    # test: the compiled form finishes in the noise, interpreted does
    # not.
    program = tmp_path / "loop.om"
    program.write_text(
        "var total = 0\nvar i = 0\nwhile i < 300000 {\n    total = total + i\n    i = i + 1\n}\nprintln(total)\n"
    )
    import time

    start = time.monotonic()
    native = _run_cli("run", str(program))
    native_seconds = time.monotonic() - start
    assert native.returncode == 0, native.stderr
    assert native.stdout == "44999850000\n"

    start = time.monotonic()
    interpreted = _run_cli("run", "--interpret", str(program))
    interpreted_seconds = time.monotonic() - start
    assert interpreted.stdout == native.stdout, "and they must agree"
    # Compiling and running is faster than interpreting, *including* the
    # compile. Not a tight bound — this runs on CI hardware — but the
    # direction is the claim, and it is the reason the default flipped.
    assert native_seconds < interpreted_seconds, (
        f"run {native_seconds:.2f}s vs run --interpret "
        f"{interpreted_seconds:.2f}s — plain `omni run` must compile"
    )


def test_run_backend_keeps_the_two_runtimes_apart():
    """The oracle is only an oracle while these answer differently.

    If `--interpret` ever resolved to the native backend, `verify.py`
    and `tests/two_runtimes.py` would compare that backend against
    itself: every program would agree, nothing would be checked, and
    the suite would stay green through any codegen bug.
    """
    from omnilang.cli import run_backend

    assert run_backend(False, False, False) == "native"
    assert run_backend(True, False, False) == "interpreter"
    # Both are the tree-walker's own instruments, so either one asks
    # for it even without `--interpret`.
    assert run_backend(False, True, False) == "interpreter"
    assert run_backend(False, False, True) == "interpreter"


def test_exec_forwards_the_programs_exit_status(tmp_path):
    """So it is usable in a shell conditional and a pipeline, not only
    interactively."""
    pytest.importorskip("llvmlite")
    program = tmp_path / "e.om"
    program.write_text("exit(3)\n")
    assert _run_cli("exec", str(program)).returncode == 3


def test_exec_forwards_arguments_to_the_program(tmp_path):
    pytest.importorskip("llvmlite")
    program = tmp_path / "a.om"
    program.write_text("println(len(args))\nfor a in args { println(a) }\n")
    result = _run_cli("exec", str(program), "--", "one", "two")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "2\none\ntwo\n"


def test_build_and_exec_share_one_compile_and_link_path():
    """A second copy would be a second answer free to disagree about
    link flags, which is the class of mistake this project avoids
    everywhere else."""
    source = (REPO / "interpreter" / "omnilang" / "cli.py").read_text()
    assert source.count("def _compile_and_link(") == 1
    assert source.count("link(object_path, ") == 1, "the linker is invoked in one place"
    # The def plus every caller: `build`, `run`'s native path, and
    # `test`, which compiles the file once before running each test
    # in its own process.
    assert source.count("_compile_and_link(") == 4


def test_a_missing_linker_is_explained_rather_than_raised():
    """`omni build` needs a system linker, as `rustc` does on most
    targets. Saying which package provides it is the difference between
    a usable error and a puzzle."""
    source = (REPO / "interpreter" / "omnilang" / "linker.py").read_text(encoding="utf-8")
    assert "xcode-select --install" in source
    assert "build-essential" in source


# -- the distribution is a directory, for a measured reason -------------


def test_the_bundle_is_a_directory_not_a_onefile():
    """45x. A onefile bundle extracts its whole archive to a temporary
    directory on every invocation: 8.4 seconds per run with LLVM inside,
    against 187 ms unpacked. `rustup` ships a directory tree for the
    same reason."""
    spec = (PACKAGING / "omni.spec").read_text()
    assert "COLLECT(" in spec, "must produce a directory distribution"
    assert "exclude_binaries=True" in spec, "or EXE re-embeds everything"


def test_the_installer_unpacks_a_tarball_into_a_rustup_like_layout():
    text = (PACKAGING / "install.sh").read_text()
    assert "tar xzf" in text
    assert "1f8b" in text, "gzip magic — a 404 page is not a toolchain"
    assert "TOOLCHAIN_DIR" in text and "ln -sf" in text
    # Staged and swapped, so an interrupted install cannot leave a
    # half-replaced toolchain that mostly works.
    assert "mktemp -d" in text


def test_the_cli_defers_imports_that_most_commands_do_not_need():
    """`interpreter` pulls in `asyncio` (27 ms of a 187 ms startup) and
    `ffi` pulls in `ctypes.util` (16 ms). `omni analyze` runs on every
    keystroke from the editor, so an unconditional import is paid
    thousands of times a session."""
    source = (REPO / "interpreter" / "omnilang" / "cli.py").read_text()
    header = source.split("def _read_source")[0]
    assert "from .interpreter import" not in header
    assert "from .ffi import" not in header
    assert "from .llvm_codegen import" not in header


# -- two commands, one executable (ADR #69) -------------------------------


def test_opm_is_a_second_entry_point_into_the_same_wheel():
    """A separate command, not a separate download.

    `opm` is separate from `omni` because the compiler must not be the
    binary that can fetch (ADR #69) — but a second PyInstaller bundle
    would duplicate the 117 MB LLVM payload for a tool that never
    compiles anything.
    """
    text = PYPROJECT.read_text()
    assert 'omni = "omnilang.cli:main"' in text
    assert 'opm = "omnilang.opm:main"' in text


def test_the_frozen_bundle_dispatches_on_the_name_it_was_invoked_under():
    entry = (PACKAGING / "omni_entry.py").read_text()
    assert "sys.argv[0]" in entry
    assert "opm_main" in entry


def test_both_installers_put_opm_on_path():
    """Either way in has to produce both commands, or `opm` is a
    documented tool that nobody has."""
    shell = (PACKAGING / "install.sh").read_text()
    assert '"$INSTALL_DIR/opm"' in shell
    pkg = (PACKAGING / "build-pkg.sh").read_text()
    assert "/usr/local/bin/opm" in pkg


def test_the_compiler_cannot_fetch():
    """The property ADR #69 is built on, asserted where it can be.

    `manifest.py` is the half of packages that `omni run` reaches. It
    reads TOML and answers path questions; if it ever grows a network
    import or a subprocess, "compiling a program cannot cause a
    download" stops being structural.

    The whitelist is why this is worth having rather than a blacklist of
    scary module names: it caught `os`, added in good faith so that a
    manifest could be written atomically, and that is what moved
    `write_lock`/`write_atomic` into `opm.py` where they belong — the
    compiler never writes a manifest, so the module it imports on every
    parse should not be able to.
    """
    import ast

    tree = ast.parse((REPO / "interpreter" / "omnilang" / "manifest.py").read_text())
    imported = {
        (node.module or "").split(".")[0]
        if isinstance(node, ast.ImportFrom)
        else alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    for forbidden in ("urllib", "subprocess", "socket", "http", "requests", "ssl", "os"):
        assert forbidden not in imported, f"{forbidden} in the half the compiler reads"
    # Asserted on the parsed imports, not on the text: `https://` occurs
    # all over this file's refusal messages, and a substring search for
    # "http" would pass only by accident.
    assert imported <= {"__future__", "dataclasses", "tomllib", "pathlib"}, imported

    cli = ast.parse((REPO / "interpreter" / "omnilang" / "cli.py").read_text())
    assert not any(
        "opm" in (getattr(node, "module", None) or "")
        or any("opm" in alias.name for alias in getattr(node, "names", []))
        for node in ast.walk(cli)
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ), "the compiler must not import the fetching half"


# -- the standalone macOS installer (ADR #70) -----------------------------


def test_the_pkg_builder_is_posix_sh_and_needs_only_the_command_line_tools():
    """`pkgbuild`/`productbuild` ship with the Xcode Command Line Tools,
    which `omni build` already requires for the system linker — so the
    standalone installer adds no dependency to this project."""
    import subprocess

    script = PACKAGING / "build-pkg.sh"
    assert script.exists()
    syntax = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    text = script.read_text()
    assert text.startswith("#!/bin/sh")
    for bashism in ("[[", "function ", "local ", "$'"):
        assert bashism not in text, bashism
    assert "pkgbuild" in text and "productbuild" in text
    # Commands only: "Homebrew" is named in a comment, as something this
    # deliberately does not need.
    commands = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    for extra in ("brew ", "pip install", "wix", "packagesbuild"):
        assert extra not in commands, f"{extra} would be a new dependency"


def test_the_pkg_builder_checks_its_input_and_its_output():
    """`pkgbuild` succeeds on an empty payload, and a 4 KB installer that
    installs nothing looks exactly like a real one until somebody runs
    it. A bundle with no `std/` installs cleanly and then fails on
    `import "std/regex.om"` — the bug ADR #62 hit when this was first
    packaged by hand."""
    text = (PACKAGING / "build-pkg.sh").read_text()
    assert "pkgutil --payload-files" in text, "inspects what it produced"
    assert "/usr/local/omni/omni" in text
    assert "std" in text, "refuses a bundle with no standard library"
    # An upgrade that merges two bundles leaves shared libraries the new
    # one no longer ships, and the new binary may still load them.
    assert "preinstall" in text and "rm -rf /usr/local/omni" in text
    # An arm64 .pkg must refuse an Intel Mac in Installer's own dialog.
    assert "hostArchitectures" in text


def test_the_unsigned_pkg_says_so_rather_than_surprising_anyone():
    """Gatekeeper blocks a double-click on an unsigned .pkg. The project
    has no Developer ID certificate, so the build says `signed no` on
    every run and names the two commands that follow when it does."""
    text = (PACKAGING / "build-pkg.sh").read_text()
    assert "OMNI_PKG_SIGN_IDENTITY" in text
    assert "signed    no" in text
    assert "notarytool" in text and "stapler" in text


def test_the_release_workflow_builds_and_publishes_the_standalone_installer():
    workflow = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "packaging/build-pkg.sh" in workflow
    assert "Omni-*.pkg" in workflow
    assert "shasum -a 256 omni-*.tar.gz Omni-*.pkg" in workflow, "checksummed too"


def test_a_program_with_no_manifest_does_not_import_a_toml_parser(tmp_path):
    """`loader.splice` asks for a package map on every parse, and
    `tomllib` costs ~10 ms to import — it pulls in `re` and `datetime`.
    `omni analyze` runs on every keystroke from the editor, so a program
    outside a project must not pay for a parser it never reaches."""
    import subprocess

    program = tmp_path / "main.om"
    program.write_text('println("hi")\n')
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n"
        "from omnilang.cli import main\n"
        f"main(['analyze', {str(program)!r}])\n"
        "assert 'tomllib' not in sys.modules, 'imported without a manifest'\n"
    )
    done = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        cwd=str(REPO / "interpreter"),
    )
    assert done.returncode == 0, done.stderr


def test_run_falls_back_to_the_interpreter_without_a_native_backend(tmp_path, monkeypatch, capsys):
    """A plain install has no `llvmlite`, and must still run programs.

    `omni run` compiling by default would otherwise turn the most
    basic command in the language into an error on every install that
    skipped the `[native]` extra. A missing toolchain is a fact about
    the machine; the interpreter answers correctly, and the note says
    why it was slow.

    Deliberately *unlike* a program the native backend cannot compile:
    that is a codegen gap and fails loudly, because a quiet fallback
    there would hide a regression behind nothing but a longer CI job.
    """
    from omnilang import cli

    program = tmp_path / "p.om"
    program.write_text('println("fallback")\n')
    monkeypatch.setattr(cli, "_native_backend_available", lambda: False)
    monkeypatch.setattr(
        cli, "cmd_exec", lambda *a, **k: pytest.fail("compiled without a backend")
    )
    assert cli.main(["run", str(program)]) == 0
    captured = capsys.readouterr()
    assert captured.out == "fallback\n"
    assert "no native backend" in captured.err
    assert "omni[native]" in captured.err
