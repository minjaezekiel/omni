# Shipping Omni

The goal, stated in [docs/roadmap.md](../docs/roadmap.md)'s
toolchain-distribution section: Omni should install without the person
installing it facing developer-level setup. **Rust's model** — `rustup`
downloads a prebuilt toolchain and nobody compiles `rustc` to use Rust.

## What a user does

Two ways in, because they are for two different people.

**A double-clickable installer (macOS)** — download
`Omni-<version>-<arch>.pkg` from the release page and open it.
Installer.app, a welcome page, the licence, one administrator password.
This is python.org's shape, and it assumes nothing about the person
having a terminal open. The toolchain goes to `/usr/local/omni`, and
`omni` and `opm` are symlinked into `/usr/local/bin` — already on PATH
in every macOS shell, which a GUI installer has to rely on because it
cannot edit a shell profile for you. Reasoning: ADR #70.

**A shell one-liner (macOS and Linux)** — for anyone already in a
terminal, and for CI:

```
curl -LsSf https://raw.githubusercontent.com/minjaezekiel/omni/main/packaging/install.sh | sh
```

A self-contained toolchain unpacks into `~/.omni/toolchain` and `omni`
and `opm` land in `~/.omni/bin` — `rustup`'s layout, so one entry goes
on PATH and the toolchain beside it can be replaced wholesale. It
carries a frozen CPython **and LLVM 22**, so it needs no Python, no pip,
no virtualenv and no LLVM on the machine that runs it. A 50 MB download,
149 MB unpacked.

Then one command gets you from source to a running program:

```
omni exec hello.om          # compile natively and run
omni build hello.om         # ...or keep ./hello
```

and `opm` for a project with dependencies:

```
opm init && opm add geo --path ../geo && omni run main.om
```

## Two commands, one executable

`opm` is a separate *command* from `omni` (ADR #69 — the compiler must
not be the binary that can fetch) but not a separate download:
`packaging/omni_entry.py` dispatches on the name it was invoked under,
the installers make a second symlink, and the wheel declares a second
console script. A second PyInstaller bundle would have duplicated the
117 MB LLVM payload for a tool that never compiles anything.

## Why a directory and not one file: 45x

PyInstaller's onefile mode appends the whole archive to the executable
and extracts it to a temporary directory **on every invocation**. With
LLVM inside that measured:

| | `omni --help` | `omni lint` |
|---|---|---|
| onefile | 8407 ms | 7404 ms |
| directory | 187 ms | 151 ms |
| a plain virtualenv | 187 ms | 126 ms |

For a compiler you invoke constantly it is bad; for the VS Code
extension, which runs `omni analyze` on every keystroke, it is
unusable — the packaging would have made the editor worse than no
packaging at all.

It is also not what Rust does. `rustup` installs a directory tree and
`rustc` finds its sysroot relative to the binary. **"One download, no
prerequisites" is the property that matters; "one file" was never the
property**, and chasing it cost two orders of magnitude.

The remaining 126-151 ms is Python interpreter startup plus imports.
`omnilang.interpreter` (which pulls in `asyncio`) and `omnilang.ffi`
(`ctypes.util`) are imported lazily so that `check`, `lint`, `analyze`
and `symbols` do not pay for them — worth ~35 ms. Driving it to zero for
the editor needs a long-running server rather than a faster start, which
is tracked.

## What it still needs, and why that is not a gap against Rust

**A system linker.** `omni build` hands its object file to `cc`, exactly
as `rustc` hands its object files to the platform linker on most
targets. Xcode Command Line Tools on macOS (`xcode-select --install`),
`build-essential` on Debian/Ubuntu. Rust documents the same
prerequisite; `install.sh` says so when `cc` is missing.

`omni run`, `omni check`, `omni lint`, `omni analyze` and `omni symbols`
need no linker at all.

## Building one

```
pip install -e "./interpreter[native]" pyinstaller
pyinstaller --noconfirm packaging/omni.spec
sh packaging/build-pkg.sh                     # macOS: the standalone .pkg
```

`dist/omni` is the artifact and `dist/Omni-<version>-<arch>.pkg` wraps
it. [`.github/workflows/release.yml`](../.github/workflows/release.yml)
does this for four targets on a `v*` tag and attaches them to a GitHub
Release with checksums.

### The standalone .pkg

[`build-pkg.sh`](./build-pkg.sh) uses **`pkgbuild` and `productbuild`
only** — both ship with the Xcode Command Line Tools, which `omni build`
already requires for the system linker, so the standalone installer adds
no dependency to this project at all.

It inspects what it produces, because `pkgbuild` succeeds on an empty
payload and a 4 KB installer that installs nothing looks exactly like a
real one until somebody runs it: the build fails unless
`pkgutil --payload-files` contains `./usr/local/omni/omni`. It checks
its *input* too — a bundle with no `std/` would install cleanly and then
fail on `import "std/regex.om"`, which is the bug this packaging hit the
first time it was done by hand.

### Gatekeeper: the .pkg is unsigned

A double-click gets **"cannot be opened because it is from an
unidentified developer"**. Right-click → Open works, and so does
`installer -pkg Omni-0.1.0-arm64.pkg -target /`.

Fixing it properly needs two things this project does not have: a
Developer ID Installer certificate, and an App Store Connect key for
notarization. The hooks are in place for when it does —

```
OMNI_PKG_SIGN_IDENTITY="Developer ID Installer: ..." sh packaging/build-pkg.sh
xcrun notarytool submit dist/Omni-*.pkg --keychain-profile omni --wait
xcrun stapler staple dist/Omni-*.pkg
```

— and the build prints `signed    no` on every unsigned run so it is
never a surprise.

### No Windows or Linux installer, for two different reasons

**Windows**: the platform is not supported (see the matrix below —
unimplemented, not untested). An installer for a port that does not
exist would install a toolchain that fails on the first `omni build`.

**Linux**: python.org ships no Linux installer either; distributions do.
`install.sh` covers it. A `.deb`/`.rpm` is a packaging-policy commitment
— dependencies, a maintainer, a repository — rather than a build script.

## Two things only a real packaging attempt found

Both are in [`omni.spec`](./omni.spec) with the reasoning, and both are
pinned by tests in `interpreter/tests/test_toolchain.py`.

**LLVM has to be collected explicitly.** llvmlite's payload is a single
~117 MB shared library with LLVM 22 statically linked in. Without
`collect_all("llvmlite")` the bundle builds happily, weighs 8 MB, and
fails on the first `omni build`.

**The standard library has to travel with the executable.** A frozen
build has no source tree, so `OMNI_HOME` derived from `__file__` pointed
inside a temporary extraction directory and `import "std/regex.om"`
looked for `/private/tmp/std/regex.om`. This is the
standard-library-location problem every shipped compiler has, and
`parser._omni_home` now answers it the way every shipped compiler does:
`$OMNI_HOME` if set, else the bundle, else the source tree — the same
discipline as `rustc` locating `../lib/rustlib`.

## Per-platform state

| Target | Prebuilt llvmlite wheel | Built by CI | Verified by hand |
|---|---|---|---|
| macOS arm64 | yes | yes | no |
| macOS x86_64 | **no** — built from Homebrew `llvm@22` | yes | **yes** |
| Linux x86_64 | yes | yes | **yes** — in a container |
| Linux aarch64 | yes | yes | no |
| Windows x86_64 | yes | configured, not yet run | **port: yes** — Windows 11; the M44–M49 merge on top, no |

Linux x86_64 was verified by running CI's jobs in a `python:3.13`
container: install, all five no-LLVM commands, the native extra,
`omni exec` against `omni run` for all 35 programs, the full test suite
(1427 passing), and `verify.py` with LeakSanitizer and
`MALLOC_PERTURB_`. It found three real bugs first — see ADR #63.

## Windows

```
pip install -e "./interpreter[native]" pyinstaller
python packaging/windows/build.py
```

This writes `dist/omni-<version>-windows-x86_64.exe`, an installer in
the style of Python's: per-user, no administrator prompt, with optional
components for PATH, a Start Menu prompt, a right-click "Run with Omni"
and the examples. `/S` installs silently and `/D=C:\path` (last, no
quotes) chooses the folder.

**It carries a linker, which the other platforms do not.** macOS and
Linux have a one-line way to get `cc`; Windows does not. So the bundle
includes LLVM's `ld.lld` and the mingw-w64 C runtime, and
`omnilang/linker.py` uses them. A source checkout falls back to a
mingw-w64 `gcc` on PATH, or gets the same linker with:

```
python packaging/windows/build.py --stage-linker
```

It installs `omni` **and `opm`**, the package manager, which is the same
executable under a second name. Every other platform symlinks it; here
it is a copy, because a symlink on Windows needs administrator rights or
Developer Mode and this installer asks for neither. The copy is only the
PyInstaller bootstrapper — the payload stays in `_internal` and is not
duplicated.

A 61 MB download, about 300 MB installed. Verified on Windows 11 with
nothing but `System32` on PATH: silent install, `omni run`/`exec`/`build`,
reinstall over the top, and uninstall, which puts PATH back exactly as
it was. The wizard was checked only as far as its first page; every
install above was a silent one.

**That verification predates M44–M49.** The port was written against an
older `main`; the merge brought in a native runtime that needed five
shims for C functions Windows does not have, and none of them has run on
Windows. ADR #81 lists them.

**The installer is unsigned**, so SmartScreen warns people who download
it ("More info", then "Run anyway"). Only a code-signing certificate
fixes that.

**No release has been cut yet**, so `install.sh` will report that it
cannot find an asset until the first `v*` tag. Build one locally with
the commands above in the meantime.
