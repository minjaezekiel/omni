"""The one place that knows how to turn an object file into a program.

On macOS and Linux that is `cc`, as it always was. Windows has no `cc`,
and unlike the other two it has no one-line way to get one, so the
Windows installer carries LLVM's own linker (`ld.lld`) and the
mingw-w64 C runtime in a `linker/` directory beside `std/`. That is
what docs/roadmap.md asks of a released toolchain: `omni build` works
after installing Omni, with nothing installed separately.

A source checkout on Windows gets the same directory from
`python packaging/windows/build.py --stage-linker`, and without it falls
back to whichever mingw-w64 compiler is on PATH.

`omni build`, `omni exec`, `verify.py`, the benchmarks and the tests all
come through here. ADR #63 records what happened when the test harness
decided its own link line: it drifted, and passed for the wrong reason.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence

IS_WINDOWS = sys.platform == "win32"

#: The main thread's stack. macOS and Linux both give 8 MB; Windows
#: gives 1 MB unless the executable asks for more, so a recursion that
#: worked everywhere else would crash there.
_WINDOWS_STACK_BYTES = 8 * 1024 * 1024

#: Tried in order when there is no bundled linker. All three spellings
#: of the same thing: a compiler driver targeting mingw-w64.
_WINDOWS_DRIVERS = ("cc", "gcc", "x86_64-w64-mingw32-gcc")

_NO_LINKER = (
    "error: no system linker ('cc') found — required to link the native binary.\n"
    "  --> macOS:  xcode-select --install\n"
    "  --> Debian/Ubuntu:  sudo apt install build-essential\n"
    "\n"
    "Rust needs a system linker on most targets too. 'omni run', 'omni check'\n"
    "and 'omni lint' work without one."
)
_NO_LINKER_WINDOWS = (
    "error: no linker found — required to link the native binary.\n"
    "  --> easiest:  install Omni with its Windows installer, which includes one\n"
    "  --> in a source checkout:  python packaging/windows/build.py --stage-linker\n"
    "  --> or put a mingw-w64 'gcc' on PATH\n"
    "\n"
    "'omni run', 'omni check' and 'omni lint' work without one."
)


class LinkerNotFound(Exception):
    """No usable linker. `str()` is the message to show the user."""


def executable_path(path: str) -> str:
    """`path` as this platform names a program: `hello` -> `hello.exe`
    on Windows, unchanged elsewhere. A name that already ends in `.exe`
    is left alone, and any other dot is part of the name."""
    if IS_WINDOWS and not path.lower().endswith(".exe"):
        return path + ".exe"
    return path


def _bundled_linker() -> Path | None:
    from .parser import OMNI_HOME

    directory = OMNI_HOME / "linker"
    return directory if (directory / "ld.lld.exe").exists() else None


def _bundled_command(
    directory: Path, object_path: "str | Sequence[str]", out_path: str, flags: list[str]
) -> list[str]:
    """What mingw-w64's compiler driver would pass to the linker, minus
    the C++ and unwinding libraries Omni programs never use.

    The libraries refer to one another in a cycle, which the driver
    solves by listing them twice; `--start-group` says the same thing.
    """
    lib = directory / "lib"
    return [
        str(directory / "ld.lld.exe"),
        "-m", "i386pep",
        "--stack", str(_WINDOWS_STACK_BYTES),
        "-o", out_path,
        str(lib / "crt2.o"),
        str(lib / "crtbegin.o"),
        *([object_path] if isinstance(object_path, str) else list(object_path)),
        # Makes the program's ANSI code page UTF-8, so `args` holds the
        # same bytes there as on every other platform.
        str(lib / "omni-manifest.o"),
        f"-L{lib}",
        *flags,
        "--start-group",
        "-lmingw32", "-lclang_rt.builtins-x86_64", "-lmoldname", "-lmingwex", "-lmsvcrt",
        # `bcrypt` is `BCryptGenRandom`, which is Windows' `getentropy`
        # (see `RuntimeHelpers._windows_getentropy`). It is in the base
        # line and not added per program because `random_bytes` is a
        # builtin: nothing in the source says a program uses it.
        "-lbcrypt",
        "-ladvapi32", "-lshell32", "-luser32", "-lkernel32",
        "--end-group",
        str(lib / "crtend.o"),
    ]  # fmt: skip


def link_command(
    object_path: "str | Sequence[str]", out_path: str, flags: list[str]
) -> list[str]:
    """The command that links `object_path` into the program `out_path`.

    One object or several: a whole-program build passes one, and a
    separately-compiled build passes the program's modules (ADR #84).
    A bare string stays a single object rather than a sequence of
    one-character paths.
    """
    objects = [object_path] if isinstance(object_path, str) else list(object_path)
    if not IS_WINDOWS:
        return ["cc", *objects, "-o", out_path, *flags]
    bundled = _bundled_linker()
    if bundled is not None:
        return _bundled_command(bundled, objects, out_path, flags)
    for name in _WINDOWS_DRIVERS:
        driver = shutil.which(name)
        if driver is not None:
            stack = f"-Wl,--stack,{_WINDOWS_STACK_BYTES}"
            return [driver, *objects, "-o", out_path, stack, *flags]
    raise LinkerNotFound(_NO_LINKER_WINDOWS)


def have_linker() -> bool:
    """Whether `link_command` would name a program that exists."""
    try:
        return shutil.which(link_command("", "", [])[0]) is not None
    except LinkerNotFound:
        return False


def link(
    object_path: "str | Sequence[str]", out_path: str, flags: list[str]
) -> subprocess.CompletedProcess:
    """Run the linker. The caller decides what a failure means."""
    try:
        return subprocess.run(
            link_command(object_path, out_path, flags),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise LinkerNotFound(_NO_LINKER) from exc
