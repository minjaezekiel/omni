#!/bin/sh
# Omni installer.
#
#   curl -LsSf https://raw.githubusercontent.com/minjaezekiel/omni/main/packaging/install.sh | sh
#
# Downloads a self-contained Omni toolchain for this platform and puts
# `omni` on your PATH. No Python, no pip, no virtualenv, no LLVM — the
# toolchain carries all three, the way `rustc` carries LLVM.
#
# **A directory, not a single file, and that is a 45x decision.** A
# one-file bundle has to extract its whole archive to a temporary
# directory on every invocation: measured at 8.4 *seconds* per run with
# LLVM inside, against 187 ms for the same code unpacked. `rustup`
# installs a directory tree for the same reason. The layout mirrors it —
# the toolchain in `~/.omni/toolchain`, one symlink in `~/.omni/bin` —
# so a single entry on PATH is all you add.
#
# POSIX `sh`, deliberately: this is piped into whatever `/bin/sh` is,
# which on Debian is dash and on Alpine is busybox. A bashism here fails
# on the one machine nobody tested.
#
# Environment:
#   OMNI_INSTALL_DIR   where to put the binary (default ~/.omni/bin)
#   OMNI_VERSION       a release tag, or "latest" (default)

set -eu

REPO="minjaezekiel/omni"
OMNI_ROOT="${OMNI_ROOT:-$HOME/.omni}"
INSTALL_DIR="${OMNI_INSTALL_DIR:-$OMNI_ROOT/bin}"
TOOLCHAIN_DIR="$OMNI_ROOT/toolchain"
VERSION="${OMNI_VERSION:-latest}"

say() { printf '%s\n' "$*"; }
err() { printf 'error: %s\n' "$*" >&2; exit 1; }

need() {
    command -v "$1" >/dev/null 2>&1 || err "this installer needs '$1' and cannot find it"
}

need uname
need mkdir
need chmod
need tar

# One of the two is enough; both are on essentially every system.
if command -v curl >/dev/null 2>&1; then
    fetch() { curl -LsSf "$1" -o "$2"; }
elif command -v wget >/dev/null 2>&1; then
    fetch() { wget -qO "$2" "$1"; }
else
    err "this installer needs curl or wget"
fi

target() {
    os="$(uname -s)"
    arch="$(uname -m)"
    case "$os" in
        Darwin) os_part="macos" ;;
        Linux)  os_part="linux" ;;
        *) err "unsupported operating system: $os
  Omni ships prebuilt binaries for macOS and Linux. On anything else,
  install from source: https://github.com/$REPO#quickstart" ;;
    esac
    case "$arch" in
        x86_64|amd64)  arch_part="x86_64" ;;
        arm64|aarch64) arch_part="aarch64" ;;
        *) err "unsupported architecture: $arch" ;;
    esac
    printf '%s-%s' "$os_part" "$arch_part"
}

TARGET="$(target)"
ASSET="omni-$TARGET.tar.gz"

if [ "$VERSION" = "latest" ]; then
    URL="https://github.com/$REPO/releases/latest/download/$ASSET"
else
    URL="https://github.com/$REPO/releases/download/$VERSION/$ASSET"
fi

say "installing the omni toolchain ($TARGET) into $TOOLCHAIN_DIR"
mkdir -p "$INSTALL_DIR" "$TOOLCHAIN_DIR"

TMP="$(mktemp)" || err "could not create a temporary file"
# TMP is set by here, so `set -u` is satisfied inside the trap.
trap 'rm -f "$TMP"' EXIT INT TERM

fetch "$URL" "$TMP" || err "could not download $URL
  If this is a fresh checkout with no release published yet, build it
  yourself: see packaging/README.md"

# **A 404 page is not a compiler.** Checked before anything lands on
# PATH, because a truncated or HTML-filled download that fails later is
# far more confusing than one that fails here.
if [ ! -s "$TMP" ]; then
    err "the download was empty — no release asset named '$ASSET'"
fi
case "$(head -c 2 "$TMP" | od -An -tx1 | tr -d ' \n')" in
    1f8b) ;;  # gzip
    *) err "the download is not a gzip archive — no release asset named '$ASSET'?" ;;
esac

# Unpacked into a fresh directory and swapped in, so an interrupted
# install cannot leave a half-replaced toolchain that mostly works.
STAGING="$(mktemp -d)" || err "could not create a temporary directory"
trap 'rm -rf "$TMP" "$STAGING"' EXIT INT TERM
tar xzf "$TMP" -C "$STAGING" || err "could not unpack $ASSET"
[ -x "$STAGING/omni/omni" ] || err "the archive does not contain omni/omni"

rm -rf "$TOOLCHAIN_DIR.old"
if [ -d "$TOOLCHAIN_DIR/omni" ]; then
    mv "$TOOLCHAIN_DIR" "$TOOLCHAIN_DIR.old"
    mkdir -p "$TOOLCHAIN_DIR"
fi
mv "$STAGING/omni" "$TOOLCHAIN_DIR/omni"
rm -rf "$TOOLCHAIN_DIR.old"
trap - EXIT INT TERM
rm -f "$TMP"
rm -rf "$STAGING"

chmod +x "$TOOLCHAIN_DIR/omni/omni"
# A symlink rather than a copy, so `~/.omni/bin` stays the one thing on
# PATH while the toolchain beside it can be replaced wholesale.
ln -sf "$TOOLCHAIN_DIR/omni/omni" "$INSTALL_DIR/omni"
# `opm`, the package manager, is the same executable under a second
# name: it dispatches on the name it was invoked under (see
# packaging/omni_entry.py). A second bundle would duplicate the 130 MB
# LLVM payload for a tool that never compiles anything.
ln -sf "$TOOLCHAIN_DIR/omni/omni" "$INSTALL_DIR/opm"

say ""
# Installed means runnable. Checked here rather than left for the user
# to discover, because a toolchain that unpacked but cannot start is the
# one failure an installer should never hand over silently.
"$INSTALL_DIR/omni" --help >/dev/null 2>&1 \
    || err "unpacked, but '$INSTALL_DIR/omni --help' did not run"
"$INSTALL_DIR/opm" --help >/dev/null 2>&1 \
    || err "unpacked, but '$INSTALL_DIR/opm --help' did not run"
say "installed: $INSTALL_DIR/omni -> $TOOLCHAIN_DIR/omni/omni"
say "installed: $INSTALL_DIR/opm  -> $TOOLCHAIN_DIR/omni/omni (the package manager)"

# `omni build` shells out to the platform linker, exactly as rustc does
# on most targets. Said as a note rather than a failure, because
# `omni run`, `omni check` and `omni lint` do not need one.
if ! command -v cc >/dev/null 2>&1; then
    say ""
    say "note: no 'cc' found. 'omni build' links with the system linker, so it"
    say "      needs one — Xcode Command Line Tools on macOS ('xcode-select"
    say "      --install'), or build-essential on Debian/Ubuntu. 'omni run',"
    say "      'omni check' and 'omni lint' work without it."
fi

case ":$PATH:" in
    *":$INSTALL_DIR:"*) ;;
    *)
        say ""
        say "add it to your PATH:"
        say "    export PATH=\"$INSTALL_DIR:\$PATH\""
        ;;
esac
say ""
say "try it:  omni run examples/01_hello.om"
