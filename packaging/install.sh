#!/bin/sh
# Omni installer.
#
#   curl -LsSf https://raw.githubusercontent.com/minjaezekiel/omni/main/packaging/install.sh | sh
#
# Downloads one self-contained `omni` for this platform and puts it on
# your PATH. No Python, no pip, no virtualenv, no LLVM — the binary
# carries all three, the way `rustc` carries LLVM.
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
INSTALL_DIR="${OMNI_INSTALL_DIR:-$HOME/.omni/bin}"
VERSION="${OMNI_VERSION:-latest}"

say() { printf '%s\n' "$*"; }
err() { printf 'error: %s\n' "$*" >&2; exit 1; }

need() {
    command -v "$1" >/dev/null 2>&1 || err "this installer needs '$1' and cannot find it"
}

need uname
need mkdir
need chmod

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
ASSET="omni-$TARGET"

if [ "$VERSION" = "latest" ]; then
    URL="https://github.com/$REPO/releases/latest/download/$ASSET"
else
    URL="https://github.com/$REPO/releases/download/$VERSION/$ASSET"
fi

say "installing omni ($TARGET) into $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"

TMP="$(mktemp)" || err "could not create a temporary file"
# No `trap ... EXIT` with a bare `rm -f` on a variable that may be unset
# under `set -u`; TMP is set by here.
trap 'rm -f "$TMP"' EXIT INT TERM

fetch "$URL" "$TMP" || err "could not download $URL
  If this is a fresh checkout with no release published yet, build it
  yourself: see packaging/README.md"

# A 404 page is not a compiler. Checked before it lands on PATH, because
# a truncated or HTML-filled 'binary' that exits 126 is far more
# confusing than a failed download.
if [ ! -s "$TMP" ]; then
    err "the download was empty — no release asset named '$ASSET'"
fi
case "$(head -c 4 "$TMP" | od -An -tx1 | tr -d ' \n')" in
    7f454c46|cffaedfe|cefaedfe|feedface|feedfacf|cafebabe) ;;
    *) err "the download is not an executable — no release asset named '$ASSET'?" ;;
esac

mv "$TMP" "$INSTALL_DIR/omni"
trap - EXIT INT TERM
chmod +x "$INSTALL_DIR/omni"

say ""
"$INSTALL_DIR/omni" --help >/dev/null 2>&1 \
    || err "installed, but '$INSTALL_DIR/omni --help' did not run"
say "installed: $INSTALL_DIR/omni"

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
