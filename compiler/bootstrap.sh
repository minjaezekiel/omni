#!/usr/bin/env bash
# compiler/bootstrap.sh — Phase B's self-hosting fixed-point proof.
#
# omnic (compiler/omnic/{lexer,parser,types,codegen}.om) is written in
# Omni itself. This script is the actual proof that it can compile
# itself correctly, by orchestrating three stages and comparing the
# result of two of them:
#
#   Stage 0 -> Stage 1: the trusted Python reference interpreter runs
#     omnic's own (flattened) source; that running Omni program then
#     compiles omnic's own source to Python — producing omnic_stage1.py.
#   Stage 1 -> Stage 2: omnic_stage1.py — a standalone Python program
#     that no longer touches the Omni interpreter at all — compiles
#     omnic's own source *again*, producing omnic_stage2.py.
#   Fixed-point diff: omnic_stage1.py and omnic_stage2.py must be
#     byte-identical. Two genuinely different "runners" (Python
#     interpreting omnic.om vs. omnic.om's own compiled-to-Python output
#     running natively) agreeing exactly on how to compile the same
#     source is what makes this a proof and not just a demo.
#
# -- flattening --
# omnic's own source is spread across four files, each `import`-ing the
# previous, but the self-hosted parser doesn't splice imports at all
# (see spec/10-self-hosting.md) — so before any stage can compile
# omnic's own source, the four files are concatenated into one
# self-contained build/omnic.om, with each file's own leading
# `import "./X.om"` line stripped.
#
# -- the recursion limit --
# Not a workaround for a bug: a tree-walking interpreter (Stage 0)
# recurses roughly once per AST node per interpretation layer (lexing,
# parsing, type-checking, codegen each walk the tree separately), and
# omnic's combined source is large enough that interpreting it exceeds
# Python's default 1000-frame limit. Both Python invocations below raise
# it well past what's been observed to be needed.
#
# Usage: bash compiler/bootstrap.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OMNIC_DIR="$SCRIPT_DIR/omnic"
BUILD_DIR="$SCRIPT_DIR/build"
INTERP_DIR="$SCRIPT_DIR/../interpreter"
EXAMPLES_DIR="$SCRIPT_DIR/../examples"

FLAT_OM="$BUILD_DIR/omnic.om"
STAGE1_PY="$BUILD_DIR/omnic_stage1.py"
STAGE2_PY="$BUILD_DIR/omnic_stage2.py"

mkdir -p "$BUILD_DIR"

echo "== flatten: lexer.om + parser.om + types.om + codegen.om -> build/omnic.om =="
: > "$FLAT_OM"
for f in lexer.om parser.om types.om codegen.om; do
    if [ ! -f "$OMNIC_DIR/$f" ]; then
        echo "bootstrap: missing $OMNIC_DIR/$f" >&2
        exit 1
    fi
    grep -v '^import "\./' "$OMNIC_DIR/$f" >> "$FLAT_OM"
done
printf '\ncodegen_main()\n' >> "$FLAT_OM"
echo "wrote $FLAT_OM ($(wc -l < "$FLAT_OM" | tr -d ' ') lines)"

echo "== stage 0 -> stage 1: interpreting omnic.om compiles omnic.om =="
FLAT_OM="$FLAT_OM" STAGE1_PY="$STAGE1_PY" INTERP_DIR="$INTERP_DIR" python3 - <<'PYEOF'
import os
import sys

sys.setrecursionlimit(20000)
sys.path.insert(0, os.environ["INTERP_DIR"])

flat_om = os.environ["FLAT_OM"]
stage1_py = os.environ["STAGE1_PY"]
sys.argv = ["omni", "run", flat_om, "--", flat_om, stage1_py]

from omnilang.cli import main

main()
PYEOF
if [ ! -f "$STAGE1_PY" ]; then
    echo "bootstrap: stage 0 did not produce $STAGE1_PY" >&2
    exit 1
fi
echo "wrote $STAGE1_PY ($(wc -l < "$STAGE1_PY" | tr -d ' ') lines)"

echo "== stage 1 -> stage 2: running omnic_stage1.py compiles omnic.om again =="
STAGE1_PY="$STAGE1_PY" FLAT_OM="$FLAT_OM" STAGE2_PY="$STAGE2_PY" python3 - <<'PYEOF'
import os
import sys

sys.setrecursionlimit(20000)

stage1_py = os.environ["STAGE1_PY"]
flat_om = os.environ["FLAT_OM"]
stage2_py = os.environ["STAGE2_PY"]
sys.argv = [stage1_py, "--", flat_om, stage2_py]

with open(stage1_py) as f:
    source = f.read()
exec(compile(source, stage1_py, "exec"), {"__name__": "__main__"})
PYEOF
if [ ! -f "$STAGE2_PY" ]; then
    echo "bootstrap: stage 1 did not produce $STAGE2_PY" >&2
    exit 1
fi
echo "wrote $STAGE2_PY ($(wc -l < "$STAGE2_PY" | tr -d ' ') lines)"

echo "== fixed-point diff: omnic_stage1.py vs omnic_stage2.py =="
if diff -u "$STAGE1_PY" "$STAGE2_PY"; then
    echo "PASS: stage 1 and stage 2 output are byte-identical — omnic self-hosts."
else
    echo "FAIL: stage 1 and stage 2 output differ — see diff above." >&2
    exit 1
fi

echo "== sanity check: the self-compiled compiler on a real example =="
SANITY_EXAMPLE="$EXAMPLES_DIR/05_classes_and_traits.om"
SANITY_OUT_PY="$BUILD_DIR/sanity_example.py"
STAGE1_PY="$STAGE1_PY" SANITY_EXAMPLE="$SANITY_EXAMPLE" SANITY_OUT_PY="$SANITY_OUT_PY" python3 - <<'PYEOF'
import os
import sys

sys.setrecursionlimit(20000)

stage1_py = os.environ["STAGE1_PY"]
example = os.environ["SANITY_EXAMPLE"]
out_py = os.environ["SANITY_OUT_PY"]
sys.argv = [stage1_py, "--", example, out_py]

with open(stage1_py) as f:
    source = f.read()
exec(compile(source, stage1_py, "exec"), {"__name__": "__main__"})
PYEOF

REFERENCE_OUT="$(cd "$INTERP_DIR" && python3 -m omnilang.cli run "$SANITY_EXAMPLE")"
SELF_COMPILED_OUT="$(python3 "$SANITY_OUT_PY")"
if [ "$REFERENCE_OUT" = "$SELF_COMPILED_OUT" ]; then
    echo "PASS: self-compiled compiler's output for $(basename "$SANITY_EXAMPLE") matches the reference interpreter."
else
    echo "FAIL: self-compiled compiler's output for $(basename "$SANITY_EXAMPLE") does not match the reference interpreter." >&2
    echo "--- reference ---" >&2
    echo "$REFERENCE_OUT" >&2
    echo "--- self-compiled ---" >&2
    echo "$SELF_COMPILED_OUT" >&2
    exit 1
fi

echo "== bootstrap complete: omnic self-hosts (Stage 0/1/2 fixed point verified) =="
