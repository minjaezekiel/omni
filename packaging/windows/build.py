"""Build the Windows installer: dist/omni-VERSION-windows-x86_64.exe

    pip install -e "./interpreter[native]" pyinstaller
    python packaging/windows/build.py

Run on 64-bit Windows. Two tools are downloaded to `build/windows`, each
pinned to a version and checked against its SHA-256: llvm-mingw, for the
linker and C runtime that ship inside Omni, and NSIS, which makes the
installer. Neither is installed on this machine.

`--no-linker` leaves the linker out: quicker, and everything works
except `omni build` and `omni exec`. Not for release.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WORK = REPO / "build" / "windows"
sys.path.insert(0, str(REPO / "interpreter"))

LLVM_MINGW = (
    "https://github.com/mstorsjo/llvm-mingw/releases/download/20261215/"
    "llvm-mingw-20261215-ucrt-x86_64.zip",
    "3a8a99a53ba23f48e8f9c41214e3170a97aeb1b0b7d9dd2eb4e2c514669a2797",
)
NSIS = (
    "https://downloads.sourceforge.net/project/nsis/NSIS%203/3.13/nsis-3.13.zip",
    "ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8",
)

#: `ld.lld` and the libraries it loads.
LINKER_PROGRAMS = ("ld.lld.exe", "libLLVM-*.dll", "libc++.dll", "libunwind.dll")
#: The C runtime `omnilang/linker.py` names, plus the Windows libraries
#: an `extern def ... from` is most likely to want.
LINKER_LIBRARIES = (
    "crt2.o", "crtbegin.o", "crtend.o",
    "libmingw32.a", "libmingwex.a", "libmoldname.a", "libmsvcrt.a", "libucrt.a", "libm.a",
    "libkernel32.a", "libuser32.a", "libadvapi32.a", "libshell32.a", "libgdi32.a",
    "libole32.a", "libws2_32.a", "libwinmm.a", "libbcrypt.a",
)  # fmt: skip


def download(url: str, sha256: str) -> Path:
    """Fetch and unpack a pinned zip once, returning its top directory."""
    archive = WORK / url.rsplit("/", 1)[1]
    if not archive.exists():
        WORK.mkdir(parents=True, exist_ok=True)
        print(f"downloading {archive.name}", flush=True)
        partial = archive.with_suffix(".part")
        with urllib.request.urlopen(url) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out)
        partial.replace(archive)
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if actual != sha256:
        raise SystemExit(f"{archive} has SHA-256 {actual}, expected {sha256}")
    unpacked = WORK / archive.stem
    if not unpacked.exists():
        partial = unpacked.with_suffix(".unpacking")
        shutil.rmtree(partial, ignore_errors=True)
        with zipfile.ZipFile(archive) as z:
            z.extractall(partial)
        partial.replace(unpacked)
    (top,) = unpacked.iterdir()
    return top


def copy(source: Path, pattern: str, destination: Path) -> None:
    (match,) = source.glob(pattern)
    shutil.copy2(match, destination)


def stage_linker() -> Path:
    """`linker/`, laid out the way `omnilang/linker.py` expects."""
    mingw = download(*LLVM_MINGW)
    stage = WORK / "linker"
    shutil.rmtree(stage, ignore_errors=True)
    lib = stage / "lib"
    lib.mkdir(parents=True)
    for name in LINKER_PROGRAMS:
        copy(mingw / "bin", name, stage)
    for name in LINKER_LIBRARIES:
        copy(mingw / "x86_64-w64-mingw32" / "lib", name, lib)
    copy(mingw, "lib/clang/*/lib/windows/libclang_rt.builtins-x86_64.a", lib)
    copy(mingw, "LICENSE.TXT", stage)
    subprocess.run(
        [
            str(mingw / "bin" / "x86_64-w64-mingw32-windres.exe"),
            "app.rc", "-O", "coff", "-o", str(lib / "omni-manifest.o"),
        ],
        cwd=HERE,
        check=True,
    )  # fmt: skip
    # A missing DLL makes a program exit without a word, so start the
    # copy that ships, with nothing on PATH that could supply one.
    system32 = str(Path(os.environ["SystemRoot"]) / "System32")
    subprocess.run(
        [str(stage / "ld.lld.exe"), "--version"], env={**os.environ, "PATH": system32}, check=True
    )
    return stage


def bundle(linker: Path | None) -> Path:
    env = dict(os.environ)
    env.pop("OMNI_BUNDLE_LINKER", None)
    if linker is not None:
        env["OMNI_BUNDLE_LINKER"] = str(linker)
    env["PYTHONPATH"] = str(REPO / "interpreter")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "packaging/omni.spec"],
        cwd=REPO,
        env=env,
        check=True,
    )
    return REPO / "dist" / "omni"


def examples_removal() -> Path:
    """The uninstaller's list of exactly the examples it installed."""
    examples = REPO / "examples"
    files = sorted(examples.glob("*.om")) + [
        p for p in sorted((examples / "helpers").rglob("*")) if p.is_file()
    ]
    folders = {p.relative_to(examples).parent for p in files}
    lines = [f'Delete "$INSTDIR\\examples\\{p.relative_to(examples)}"' for p in files]
    # Deepest first; RMDir without /r only removes an empty folder.
    for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
        lines.append(f'RMDir "$INSTDIR\\examples\\{folder}"'.replace("\\.\"", '"'))
    script = WORK / "examples-remove.nsh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script


def installer(bundle_dir: Path, suffix: str) -> Path:
    from omnilang import __version__

    output = REPO / "dist" / f"omni-{__version__}-windows-x86_64{suffix}.exe"
    subprocess.run(
        [
            str(download(*NSIS) / "makensis.exe"), "/V2", "/WX", "/INPUTCHARSET", "UTF8",
            f"/DVERSION={__version__}",
            f"/DBUNDLE={bundle_dir}",
            f"/DREPO={REPO}",
            f"/DEXAMPLES_REMOVE={examples_removal()}",
            f"/DOUTPUT={output}",
            str(HERE / "omni.nsi"),
        ],
        check=True,
    )  # fmt: skip
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the Omni installer for Windows.")
    parser.add_argument("--no-linker", action="store_true", help="omit the bundled linker")
    parser.add_argument(
        "--stage-linker",
        action="store_true",
        help="only put the linker in this checkout, so `omni build` works from source",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        raise SystemExit("the Windows installer has to be built on Windows")
    if args.stage_linker:
        shutil.copytree(stage_linker(), REPO / "linker", dirs_exist_ok=True)
        print(f"wrote {REPO / 'linker'}")
        return 0
    linker = None if args.no_linker else stage_linker()
    output = installer(bundle(linker), "-no-linker" if args.no_linker else "")
    print(f"wrote {output} ({output.stat().st_size / 1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
