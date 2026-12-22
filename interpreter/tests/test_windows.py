"""The Windows port and its installer.

The first half is plain logic and runs everywhere, so a change made on a
Mac that breaks Windows still fails here. The second half needs Windows.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnilang import __version__, linker
from omnilang.errors import LexError
from omnilang.lexer import read_source
from omnilang.windows_path import with_directory, without_directory

REPO = Path(__file__).resolve().parents[2]
WINDOWS = REPO / "packaging" / "windows"
OMNI = r"C:\Users\a\AppData\Local\Programs\Omni"

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


# -- PATH: somebody else's data, edited -----------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "",
        r"C:\a",
        r"C:\a;%USERPROFILE%\bin",
        r"C:\a;;C:\b",
        ";".join(rf"C:\tools\{i}" for i in range(500)),  # far past 1024 characters
    ],
)
def test_adding_then_removing_restores_path_exactly(path):
    added = with_directory(path, OMNI)
    assert OMNI in added.split(";")
    assert with_directory(added, OMNI) == added, "a second install changes nothing"
    assert without_directory(added, OMNI) == path


def test_an_existing_entry_is_recognised_however_it_is_spelled():
    existing = OMNI.upper() + "\\"
    assert with_directory(existing, OMNI) == existing
    assert without_directory(rf"C:\a;{existing};C:\b", OMNI) == r"C:\a;C:\b"


# -- source files, as Windows editors save them ---------------------------


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_source_reads_the_same_from_every_common_encoding(tmp_path, encoding):
    program = tmp_path / "p.om"
    program.write_bytes('println("caf\u00e9")\r\nprintln(1)\r\n'.encode(encoding))
    assert read_source(program) == 'println("caf\u00e9")\nprintln(1)\n'


def test_source_in_a_legacy_code_page_is_explained(tmp_path):
    program = tmp_path / "p.om"
    program.write_bytes('println(1)\nprintln("caf\u00e9")\n'.encode("cp1252"))
    with pytest.raises(LexError, match="not UTF-8") as caught:
        read_source(program)
    assert caught.value.line == 2


# -- choosing a linker ----------------------------------------------------


def test_macos_and_linux_link_exactly_as_before(monkeypatch):
    monkeypatch.setattr(linker, "IS_WINDOWS", False)
    assert linker.link_command("a.o", "a", ["-lm"]) == ["cc", "a.o", "-o", "a", "-lm"]
    assert linker.executable_path("a") == "a"


def test_windows_prefers_the_bundled_linker(monkeypatch, tmp_path):
    from omnilang import parser

    (tmp_path / "linker").mkdir()
    (tmp_path / "linker" / "ld.lld.exe").touch()
    monkeypatch.setattr(linker, "IS_WINDOWS", True)
    monkeypatch.setattr(parser, "OMNI_HOME", tmp_path)
    command = linker.link_command("a.o", "a.exe", [])
    assert command[0] == str(tmp_path / "linker" / "ld.lld.exe")


def test_windows_without_any_linker_says_what_to_do(monkeypatch, tmp_path):
    from omnilang import parser

    monkeypatch.setattr(linker, "IS_WINDOWS", True)
    monkeypatch.setattr(parser, "OMNI_HOME", tmp_path)
    monkeypatch.setattr(linker.shutil, "which", lambda name: None)
    with pytest.raises(linker.LinkerNotFound, match="Windows installer"):
        linker.link_command("a.o", "a.exe", [])


def test_a_dot_in_a_name_is_not_an_extension(monkeypatch):
    monkeypatch.setattr(linker, "IS_WINDOWS", True)
    assert linker.executable_path("my.app") == "my.app.exe"
    assert linker.executable_path("app.EXE") == "app.EXE"


# -- the installer --------------------------------------------------------


def test_the_build_ships_every_file_the_link_line_names():
    build = (WINDOWS / "build.py").read_text(encoding="utf-8")
    command = linker._bundled_command(Path("linker"), "a.o", "a.exe", [])
    objects = [Path(a).name for a in command if Path(a).name.startswith(("crt", "omni-"))]
    libraries = [f"lib{a[2:]}.a" for a in command if a.startswith("-l")]
    assert objects and libraries
    for name in objects + libraries:
        assert name in build, name


def test_the_uninstaller_never_deletes_the_install_folder_recursively():
    """It may hold files that are not Omni's."""
    script = (WINDOWS / "omni.nsi").read_text(encoding="utf-8")
    assert 'RMDir /r "$INSTDIR"' not in script
    assert 'RMDir /r "$INSTDIR\\examples"' not in script


def test_the_installer_ships_opm_too(monkeypatch):
    """`opm` is the same executable under a second name, and every other
    platform's installer makes it. Windows forgot, so a Windows user had
    the compiler and no package manager."""
    script = (WINDOWS / "omni.nsi").read_text(encoding="utf-8")
    assert "opm.exe" in script
    # A copy, not a symlink: a symlink needs administrator rights, which
    # this installer does not ask for.
    assert "CreateShortcut" not in script.split("opm.exe")[0].rsplit("Section", 1)[-1]
    assert 'Delete "$INSTDIR\\opm.exe"' in script, "and the uninstaller removes it"


def test_the_version_is_stated_once():
    pyproject = (REPO / "interpreter" / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{__version__}"' in pyproject


# -- on Windows itself ----------------------------------------------------


def _omni(*args: str) -> subprocess.CompletedProcess:
    # Without PYTHONUTF8, which would hide exactly what this checks.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONPATH"] = str(REPO / "interpreter")
    return subprocess.run([sys.executable, "-m", "omnilang.cli", *args], capture_output=True, env=env)


@on_windows
@pytest.mark.parametrize("command", ["run", "exec"])
def test_output_is_utf8_with_bare_newlines(tmp_path, command):
    if command == "exec" and not linker.have_linker():
        pytest.skip("no linker")
    program = tmp_path / "p.om"
    program.write_text('println("caf\u00e9 \u2713")\n', encoding="utf-8")
    result = _omni(command, str(program))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "caf\u00e9 \u2713\n".encode()


@on_windows
def test_file_io_agrees_in_both_runtimes(tmp_path):
    if not linker.have_linker():
        pytest.skip("no linker")
    target = (tmp_path / "caf\u00e9.txt").as_posix()
    program = tmp_path / "p.om"
    program.write_text(
        f'println(write_file("{target}", "a\\nb\\n"))\n'
        f'println(read_file("{target}"))\n'
        'println(read_file("no-such-file"))\n',
        encoding="utf-8",
    )
    interpreted, compiled = _omni("run", str(program)), _omni("exec", str(program))
    assert compiled.returncode == 0, compiled.stderr
    assert interpreted.stdout == compiled.stdout
    assert Path(target).read_bytes() == b"a\nb\n"


@on_windows
def test_arguments_and_file_names_are_utf8_natively(tmp_path):
    """The manifest the bundled linker adds is what makes this true."""
    if linker._bundled_linker() is None:
        pytest.skip("needs the bundled linker")
    program = tmp_path / "caf\u00e9 app.om"
    program.write_text("for a in args { println(a) }\n", encoding="utf-8")
    result = _omni("exec", str(program), "--", "two words", "\u00e9\u2713")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "two words\n\u00e9\u2713\n".encode()


@on_windows
def test_a_compiled_program_has_an_8_mb_stack(tmp_path):
    """Windows' default 1 MB overflows here; macOS and Linux do not."""
    if not linker.have_linker():
        pytest.skip("no linker")
    program = tmp_path / "deep.om"
    program.write_text(
        "def f(n: Int) -> Int {\n    if n == 0 { return 0 }\n    return 1 + f(n - 1)\n}\n"
        "println(f(60000))\n"
    )
    result = _omni("exec", str(program))
    assert (result.returncode, result.stdout) == (0, b"60000\n"), result.stderr


@on_windows
def test_libc_names_resolve_in_omni_run(tmp_path):
    """`getpid` is exported only as `_getpid`, and there is no `libc`."""
    program = tmp_path / "p.om"
    program.write_text('extern def getpid() -> Int32 from "libc"\nprintln(getpid() > 0)\n')
    result = _omni("run", str(program))
    assert (result.returncode, result.stdout) == (0, b"true\n"), result.stderr


# -- found by the first real Windows runs ---------------------------------


def test_none_inside_a_variant_is_displayed_in_both_runtimes(tmp_path):
    """A compiled program printed `Ok(false)`: the unit value is stored
    as an `i1` and the variant renderer went by its storage type. Every
    platform had it.

    ADR #80 fixed the same mistake in `_emit_to_str` and `_emit_print`,
    which is why `println(v)` below already agreed. A payload rendered
    *inside* its variant is the third path, and the one `write_file`
    returns, so it is the one a program meets first.
    """
    pytest.importorskip("llvmlite")
    if not linker.have_linker():
        pytest.skip("no linker")
    target = (tmp_path / "t.txt").as_posix()
    program = tmp_path / "p.om"
    program.write_text(
        f'let r = write_file("{target}", "x")\n'
        'println(r)\nprintln("${r}")\nprintln([r])\n'
        "match r {\n    case Ok(v) => println(v)\n    case Err(e) => println(e)\n}\n"
    )
    interpreted, compiled = _omni("run", str(program)), _omni("exec", str(program))
    assert interpreted.stdout.split() == [b"Ok(None)", b"Ok(None)", b"[Ok(None)]", b"None"]
    assert compiled.stdout == interpreted.stdout, compiled.stderr


def test_a_linker_that_dies_silently_is_still_reported(monkeypatch, tmp_path, capsys):
    """Windows gives a missing DLL no message at all, only an exit code,
    so the user saw `error: linking failed:` and nothing else."""
    pytest.importorskip("llvmlite")
    from omnilang.cli import cmd_build

    program = tmp_path / "p.om"
    program.write_text("println(1)\n")
    died = subprocess.CompletedProcess([], 0xC0000135, stdout="", stderr="")
    monkeypatch.setattr(linker, "link", lambda *args: died)
    assert cmd_build(str(program)) == 1
    assert "0xc0000135" in capsys.readouterr().err


def test_the_build_ships_the_dlls_the_linker_loads():
    build = (WINDOWS / "build.py").read_text(encoding="utf-8")
    for name in ("libLLVM-*.dll", "libc++.dll", "libunwind.dll"):
        assert name in build, name


# -- the C runtime Windows does not have ----------------------------------
#
# Every symbol below is one the native backend names on macOS and Linux
# and Windows does not export at all, so the program would fail to
# *link* rather than misbehave. The shims are emitted only under
# `IS_WINDOWS`, which means nothing on this machine ever builds them —
# so these force the builders to run and read the IR back. A typo in
# code no platform here compiles is otherwise found by a Windows user.


def _windows_module(monkeypatch):
    """A module whose runtime helpers believe they are targeting Windows."""
    pytest.importorskip("llvmlite")
    from omnilang import llvm_runtime
    from omnilang.llvm_codegen import LLVMCodegen

    monkeypatch.setattr(llvm_runtime, "IS_WINDOWS", True)
    return LLVMCodegen()


@pytest.mark.parametrize(
    "helper, absent, present",
    [
        ("_getentropy", "getentropy", ("BCryptGenRandom", "_set_errno")),
        ("_setenv_raw", "setenv", ("_putenv_s",)),
        ("_unsetenv_raw", "unsetenv", ("_putenv_s",)),
        ("_nanosleep", "nanosleep", ("Sleep",)),
        ("_read", "read", ("_read",)),
        # The three the first Windows CI run found, after the four
        # above were already written. Every one was a link error, and
        # `malloc_usable_size` alone was most of a 259-failure run:
        # every String append reads it.
        ("_malloc_usable_size", "malloc_usable_size", ("_msize",)),
        (
            "_clock_gettime",
            "clock_gettime",
            ("QueryPerformanceCounter", "GetSystemTimePreciseAsFileTime"),
        ),
    ],
)
def test_a_symbol_windows_lacks_is_never_declared(monkeypatch, helper, absent, present):
    codegen = _windows_module(monkeypatch)
    getattr(codegen.runtime, helper)()
    declared = {f.name for f in codegen.module.functions if f.is_declaration}
    assert absent not in declared, f"{absent} does not exist in Windows' C runtime"
    for name in present:
        assert name in declared, name


def test_the_windows_shims_build_valid_llvm_ir(monkeypatch):
    """llvmlite only rejects malformed IR when it is parsed, and nothing
    on this machine parses a Windows module. So parse one here."""
    from llvmlite import binding as llvm_binding

    codegen = _windows_module(monkeypatch)
    runtime = codegen.runtime
    for helper in (
        "_getentropy",
        "_setenv_raw",
        "_unsetenv_raw",
        "_nanosleep",
        "_read",
        "_clock_gettime",
        "_malloc_usable_size",
    ):
        getattr(runtime, helper)()
    runtime._mkdir_raw()
    llvm_binding.parse_assembly(str(codegen.module)).verify()


def test_setenv_honours_the_overwrite_flag(monkeypatch):
    """POSIX `setenv(name, value, 0)` leaves an existing value alone,
    and `_putenv_s` has no such argument. The only call site passes 1,
    so nothing else would notice a shim that dropped the flag — and the
    next call site would get silently wrong behaviour."""
    codegen = _windows_module(monkeypatch)
    shim = codegen.runtime._setenv_raw()
    assert len(shim.args) == 3, "POSIX' signature, so the call sites do not change"
    body = str(shim)
    assert "getenv" in body, "the flag is read, not ignored"
    # Two returns: one that wrote and one that did not.
    assert body.count("ret i32") >= 2


def test_sleep_rounds_up_to_the_millisecond_windows_counts_in(monkeypatch):
    """`Sleep` takes milliseconds. Rounding `sleep_ns(1)` down makes it
    a no-op a loop can spin on, so the shim adds 999_999 first."""
    codegen = _windows_module(monkeypatch)
    codegen.runtime._nanosleep()
    assert "999999" in str(codegen.module)


def test_every_library_the_shims_need_is_in_the_link_line():
    """A shim that names a symbol no linked library exports turns a
    working program into an undefined reference at `omni build` — and
    only on Windows, where nothing here can run it."""
    command = linker._bundled_command(Path("linker"), "a.o", "a.exe", [])
    # BCryptGenRandom, the `getentropy` the native backend calls there.
    assert "-lbcrypt" in command
    # Sleep and SetConsoleOutputCP.
    assert "-lkernel32" in command


def test_environ_is_reached_through_the_call_windows_exports(monkeypatch):
    """`environ` is a linkable symbol on Darwin and glibc and not on
    Windows, where `__p__environ()` answers the same `char **`."""
    codegen = _windows_module(monkeypatch)
    codegen.runtime.env_all()
    declared = {f.name for f in codegen.module.functions if f.is_declaration}
    assert "__p__environ" in declared
    assert "environ" not in codegen.module.globals


def test_the_monotonic_clock_scales_without_overflowing(monkeypatch):
    """`counter * 1_000_000_000` overflows a signed 64-bit integer about
    9 seconds after boot on a 10 MHz timer, so the shim divides first
    and scales the remainder."""
    codegen = _windows_module(monkeypatch)
    codegen.runtime._clock_gettime()
    text = str(codegen.module)
    assert "srem" in text, "the remainder is scaled separately"
    assert "QueryPerformanceFrequency" in text


def test_the_dirent_name_offset_is_the_one_this_platform_uses():
    """mingw-w64's `struct dirent` is neither POSIX layout: `d_ino` is a
    32-bit `long` and there is no `d_type`, so the name starts at 8.
    Taking the glibc 19 would have read from the middle of a name."""
    from omnilang.llvm_runtime import RuntimeHelpers

    expected = {"darwin": 21, "win32": 8, "linux": 19}
    assert RuntimeHelpers._dirent_name_offset() == expected.get(sys.platform, 19)
