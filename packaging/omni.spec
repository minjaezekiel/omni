# PyInstaller spec for the self-contained `omni` binary.
#
# **The Rust model: one download, no prerequisites.** `rustc` links LLVM
# into itself and finds its standard library relative to the executable;
# this does the same with a frozen CPython. The result needs no Python,
# no pip, no virtualenv and no LLVM on the machine it runs on.
#
# What it still needs, and what Rust also needs: **a system linker.**
# `omni build` hands the object file to `cc`, exactly as `rustc` hands
# its object files to the platform linker on most targets. Xcode Command
# Line Tools on macOS, `build-essential` on Debian/Ubuntu. That is a
# prerequisite Rust shares, not a gap against it.
#
# Build with:  pyinstaller packaging/omni.spec
# from the repository root, in an environment with `omnilang[native]`.

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(os.getcwd()).resolve()
INTERPRETER = ROOT / "interpreter"

# llvmlite's payload is a single ~117 MB shared library with LLVM 22
# statically linked into it. `collect_all` is what pulls it in — without
# it the bundle builds happily, weighs 8 MB, and fails on the first
# `omni build`.
llvmlite_datas, llvmlite_binaries, llvmlite_hidden = collect_all("llvmlite")

# Windows only: the linker `omni build` needs, staged by
# packaging/windows/build.py. As `datas`, so that PyInstaller copies the
# directory as it is instead of analysing the DLLs in it.
linker_dir = os.environ.get("OMNI_BUNDLE_LINKER")
linker_datas = [(linker_dir, "linker")] if linker_dir else []

a = Analysis(
    [str(ROOT / "packaging" / "omni_entry.py")],
    pathex=[str(INTERPRETER)],
    binaries=llvmlite_binaries,
    # **`std/` travels with the executable.** A frozen build has no
    # source tree, so `import "std/regex.om"` has to resolve against the
    # bundle — see `parser._omni_home`. Placed at the bundle root
    # because that is what `sys._MEIPASS` points at.
    datas=llvmlite_datas + [(str(ROOT / "std"), "std")] + linker_datas,
    hiddenimports=llvmlite_hidden + collect_submodules("omnilang"),
    hookspath=[],
    runtime_hooks=[],
    # Nothing here needs a GUI toolkit, a plotting library or a test
    # framework, and each would cost tens of megabytes in a download
    # whose whole point is being one file.
    excludes=["tkinter", "matplotlib", "numpy", "pytest", "PIL", "IPython"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    # **Not a onefile bundle, and the reason is 42x.** PyInstaller's
    # onefile mode appends the whole archive to the executable and
    # extracts it to a temporary directory *on every invocation*. With
    # LLVM inside, that measured **8.4 seconds per run** against 197 ms
    # for the same code in a virtualenv. For a compiler you invoke
    # constantly it is bad; for the VS Code extension, which runs
    # `omni analyze` on every keystroke, it is unusable.
    #
    # It is also not what Rust does. `rustup` installs a *directory*
    # tree -- `~/.rustup/toolchains/<x>/bin/rustc` beside `lib/` -- and
    # `rustc` finds its sysroot relative to the binary. "One download,
    # no prerequisites" is the property that matters; "one file" was
    # never the property, and chasing it cost two orders of magnitude.
    exclude_binaries=True,
    name="omni",
    debug=False,
    strip=False,
    upx=False,
    console=True,
)

# A directory: the executable, the shared libraries beside it, and
# `std/` within. Extraction happens once, at install time, instead of
# once per run.
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="omni",
)
