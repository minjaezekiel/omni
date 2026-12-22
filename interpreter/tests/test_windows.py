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


def test_none_is_displayed_as_nil_in_both_runtimes(tmp_path):
    """A compiled program printed `Ok(false)`: `None` is stored as an
    `i1` and was rendered by its storage type. Every platform had it."""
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
    assert interpreted.stdout.split() == [b"Ok(nil)", b"Ok(nil)", b"[Ok(nil)]", b"nil"]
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
