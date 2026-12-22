#!/bin/sh
# Build the standalone macOS installer — `Omni-<version>-<arch>.pkg`.
#
# **The shape python.org ships.** A double-clickable installer that opens
# Installer.app, shows a welcome page, the licence and a summary, asks
# for an administrator password once, and puts the toolchain somewhere
# already on PATH. No terminal, no `curl | sh`, nothing to read first.
# `packaging/install.sh` stays for people who are already in a shell and
# for CI; this is for everyone else.
#
#   pip install -e "./interpreter[native]" pyinstaller
#   pyinstaller --noconfirm packaging/omni.spec
#   sh packaging/build-pkg.sh                  # -> dist/Omni-0.1.0-arm64.pkg
#
# What gets installed:
#
#   /usr/local/omni/              the toolchain (frozen CPython + LLVM 22 + std/)
#   /usr/local/bin/omni           symlink
#   /usr/local/bin/opm            symlink — the package manager (ADR #69)
#
# `/usr/local/bin` rather than `~/.omni/bin`, and that is the one real
# difference from `install.sh`. A GUI installer cannot ask the user to
# edit a shell profile and cannot reliably edit one for them: there are
# four candidate files, the answer differs per shell, and getting it
# wrong is a toolchain that installed and then "is not found". Python's
# installer has the same problem and solves it the same way — it writes
# into a directory that every macOS shell already has on PATH.
#
# **`pkgbuild` and `productbuild` only.** Both ship with the Xcode
# Command Line Tools, which `omni build` already requires for the system
# linker, so this adds no dependency to the project at all. No
# Packages.app, no WiX-equivalent, no Homebrew formula to maintain.
#
# Environment:
#   OMNI_PKG_SIGN_IDENTITY   a "Developer ID Installer: ..." identity.
#                            Unsigned is the default and it builds; see
#                            "Gatekeeper" in packaging/README.md for
#                            what that costs the person installing it.
#   OMNI_VERSION             overrides the version read from pyproject.toml

set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOLCHAIN="${1:-$ROOT/dist/omni}"
OUT_DIR="$ROOT/dist"
IDENTIFIER="org.omni-lang.omni"
ARCH="$(uname -m)"

err() { printf 'error: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

[ "$(uname -s)" = "Darwin" ] || err "a .pkg can only be built on macOS — this is $(uname -s)"
command -v pkgbuild >/dev/null 2>&1 || err "pkgbuild not found — run: xcode-select --install"
command -v productbuild >/dev/null 2>&1 || err "productbuild not found — run: xcode-select --install"

# **The payload is checked before it is wrapped.** A .pkg built from a
# missing or half-built bundle installs cleanly and then does not run,
# which is the one failure an installer must not be able to produce.
[ -d "$TOOLCHAIN" ] || err "no toolchain at $TOOLCHAIN
  Build one first:  pyinstaller --noconfirm packaging/omni.spec"
[ -x "$TOOLCHAIN/omni" ] || err "$TOOLCHAIN/omni is missing or not executable"
[ -d "$TOOLCHAIN/_internal/std" ] || [ -d "$TOOLCHAIN/std" ] \
    || err "$TOOLCHAIN carries no std/ — the bundle was built without it, so
  import \"std/regex.om\" would fail on the installed toolchain"

if [ -n "${OMNI_VERSION:-}" ]; then
    VERSION="$OMNI_VERSION"
else
    VERSION="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$ROOT/interpreter/pyproject.toml" | head -1)"
fi
[ -n "$VERSION" ] || err "could not determine the version"

BUILD="$(mktemp -d)" || err "could not create a temporary directory"
trap 'rm -rf "$BUILD"' EXIT INT TERM

# -- the payload ----------------------------------------------------------

mkdir -p "$BUILD/root/usr/local/omni" "$BUILD/scripts" "$BUILD/resources" "$BUILD/pkgs"
# `cp -R` of the contents, not the directory, so the tree lands at
# /usr/local/omni rather than /usr/local/omni/omni.
(cd "$TOOLCHAIN" && tar cf - .) | (cd "$BUILD/root/usr/local/omni" && tar xf -)

cat > "$BUILD/scripts/preinstall" <<'PRE'
#!/bin/sh
# Remove the previous toolchain wholesale rather than unpacking over it.
# An upgrade that merges two bundles leaves whichever files the new one
# no longer ships — stale shared libraries that the new binary may still
# find and load. `install.sh` swaps the directory for the same reason.
set -eu
rm -rf /usr/local/omni
exit 0
PRE

cat > "$BUILD/scripts/postinstall" <<'POST'
#!/bin/sh
# Two symlinks, into a directory every macOS shell already has on PATH.
set -eu
mkdir -p /usr/local/bin
ln -sf /usr/local/omni/omni /usr/local/bin/omni
# `opm`, the package manager, is the same executable under a second
# name — it dispatches on the name it was invoked under (see
# packaging/omni_entry.py). A second copy would duplicate 130 MB of LLVM
# for a tool that never compiles anything.
ln -sf /usr/local/omni/omni /usr/local/bin/opm
exit 0
POST
chmod +x "$BUILD/scripts/preinstall" "$BUILD/scripts/postinstall"

pkgbuild \
    --root "$BUILD/root" \
    --scripts "$BUILD/scripts" \
    --identifier "$IDENTIFIER" \
    --version "$VERSION" \
    --install-location / \
    "$BUILD/pkgs/omni-core.pkg" >/dev/null

# -- what the installer window says ---------------------------------------

cp "$ROOT/LICENSE" "$BUILD/resources/LICENSE.txt"

cat > "$BUILD/resources/welcome.html" <<HTML
<html><body style="font:13px -apple-system">
<p>This installs the <b>Omni toolchain $VERSION</b> ($ARCH).</p>
<p>It is self-contained: a frozen CPython and LLVM 22 travel with it, so
nothing else needs to be installed first &mdash; no Python, no pip, no
virtualenv, no LLVM.</p>
<ul>
<li><code>omni</code> &mdash; the compiler: <code>omni run</code>,
<code>omni build</code>, <code>omni exec</code>, <code>omni check</code>,
<code>omni lint</code></li>
<li><code>opm</code> &mdash; the package manager: <code>opm init</code>,
<code>opm add</code>, <code>opm install</code></li>
</ul>
<p>Both go into <code>/usr/local/bin</code>, which is already on your
PATH. The toolchain itself goes into <code>/usr/local/omni</code>.</p>
<p><b>One thing it does not carry:</b> a linker. <code>omni build</code>
hands its object file to <code>cc</code>, exactly as <code>rustc</code>
does on most targets. If you have the Xcode Command Line Tools you
already have one; if not, run <code>xcode-select --install</code>.
Everything except <code>omni build</code> and <code>omni exec</code>
works without it.</p>
</body></html>
HTML

cat > "$BUILD/resources/conclusion.html" <<'HTML'
<html><body style="font:13px -apple-system">
<p>Installed. Open a terminal and try:</p>
<pre>echo 'println("hello")' &gt; hello.om
omni exec hello.om</pre>
<p>Then a project with dependencies:</p>
<pre>opm init
opm add geo --path ../geo
omni run main.om</pre>
<p>To remove Omni completely:</p>
<pre>sudo rm -rf /usr/local/omni /usr/local/bin/omni /usr/local/bin/opm</pre>
</body></html>
HTML

# `hostArchitectures` is what makes an arm64 .pkg refuse to install on
# an Intel Mac, in Installer's own dialog rather than as a crash the
# first time `omni` is run.
cat > "$BUILD/distribution.xml" <<XML
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="2">
    <title>Omni $VERSION</title>
    <organization>org.omni-lang</organization>
    <options customize="never" require-scripts="false" hostArchitectures="$ARCH"/>
    <welcome file="welcome.html" mime-type="text/html"/>
    <license file="LICENSE.txt"/>
    <conclusion file="conclusion.html" mime-type="text/html"/>
    <domains enable_localSystem="true"/>
    <pkg-ref id="$IDENTIFIER"/>
    <choices-outline>
        <line choice="default"><line choice="$IDENTIFIER"/></line>
    </choices-outline>
    <choice id="default"/>
    <choice id="$IDENTIFIER" visible="false">
        <pkg-ref id="$IDENTIFIER"/>
    </choice>
    <pkg-ref id="$IDENTIFIER" version="$VERSION" onConclusion="none">omni-core.pkg</pkg-ref>
</installer-gui-script>
XML

# -- wrap it --------------------------------------------------------------

mkdir -p "$OUT_DIR"
PKG="$OUT_DIR/Omni-$VERSION-$ARCH.pkg"
set -- --distribution "$BUILD/distribution.xml" \
       --package-path "$BUILD/pkgs" \
       --resources "$BUILD/resources"
if [ -n "${OMNI_PKG_SIGN_IDENTITY:-}" ]; then
    set -- "$@" --sign "$OMNI_PKG_SIGN_IDENTITY"
fi
productbuild "$@" "$PKG" >/dev/null

# **The artifact is inspected before it is handed over.** `pkgbuild`
# succeeds on an empty payload, and a 4 KB installer that installs
# nothing is indistinguishable from a real one until somebody runs it.
FILES="$(pkgutil --payload-files "$PKG" 2>/dev/null | wc -l | tr -d ' ')"
[ "$FILES" -gt 10 ] || err "the built package contains $FILES files — the payload did not make it in"
pkgutil --payload-files "$PKG" | grep -qx "./usr/local/omni/omni" \
    || err "the built package does not contain /usr/local/omni/omni"

say "built $PKG"
say "  version   $VERSION ($ARCH)"
say "  payload   $FILES files, $(du -sh "$PKG" | cut -f1)"
if [ -n "${OMNI_PKG_SIGN_IDENTITY:-}" ]; then
    say "  signed    $OMNI_PKG_SIGN_IDENTITY"
    say ""
    say "Next: notarize it, or Gatekeeper still blocks a double-click."
    say "  xcrun notarytool submit \"$PKG\" --keychain-profile omni --wait"
    say "  xcrun stapler staple \"$PKG\""
else
    say "  signed    no"
    say ""
    say "Unsigned: a double-click gets \"cannot be opened because it is from an"
    say "unidentified developer\". Right-click -> Open works, and so does"
    say "'installer -pkg \"$PKG\" -target /'. For a release, set"
    say "OMNI_PKG_SIGN_IDENTITY and notarize — see packaging/README.md."
fi
