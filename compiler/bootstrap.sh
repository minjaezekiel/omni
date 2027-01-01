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
# omnic's own source is spread across four files that import each other,
# but the self-hosted parser doesn't splice imports at all (see
# spec/10-self-hosting.md) — so before any stage can compile omnic's own
# source, the whole program has to become one self-contained
# build/omnic.om.
#
# `omni flatten` does that. This script used to do it itself, by
# concatenating the four files in a hand-written order and stripping
# their imports with `grep -v '^import "\./'`. That was a second,
# independent answer to two questions the compiler already answers —
# what an import is, and what order modules come in — and it had
# drifted: the pattern matched `import "./x.om"` but not
# `from "./x.om" import a`, so a from-import would have survived into
# the flattened file and reached a parser that cannot splice it. The
# order was a literal list here, which is a dependency graph maintained
# by hand.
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

echo "== flatten: omni flatten codegen.om -> build/omnic.om =="
if [ ! -f "$OMNIC_DIR/codegen.om" ]; then
    echo "bootstrap: missing $OMNIC_DIR/codegen.om" >&2
    exit 1
fi
# codegen.om is the root of omnic's import graph, so flattening it emits
# every module it needs, dependencies first.
(cd "$INTERP_DIR" && python3 -m omnilang.cli flatten "$OMNIC_DIR/codegen.om") > "$FLAT_OM"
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
# `--interpret`: stage 0 is *defined* as the reference interpreter
# compiling the compiler. Plain `omni run` compiles now, which would
# make stage 0 depend on the native backend being correct -- the thing
# the bootstrap exists to check independently.
sys.argv = ["omni", "run", "--interpret", flat_om, "--", flat_om, stage1_py]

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

# Compiles $1 (an .om file) with the self-compiled Stage 1 compiler,
# runs the result with real python3, and diffs it byte-for-byte against
# `omni run`'s own output for the same file — proof the self-compiled
# compiler doesn't just diff-match itself (the fixed point above), it
# still produces correct, runnable programs. $2 is a label for output.
compile_and_compare() {
    local target_om="$1"
    local label="$2"
    local out_py="$BUILD_DIR/$(basename "$target_om" .om)_out.py"

    STAGE1_PY="$STAGE1_PY" TARGET_OM="$target_om" OUT_PY="$out_py" python3 - <<'PYEOF'
import os
import sys

sys.setrecursionlimit(20000)

stage1_py = os.environ["STAGE1_PY"]
target_om = os.environ["TARGET_OM"]
out_py = os.environ["OUT_PY"]
sys.argv = [stage1_py, "--", target_om, out_py]

with open(stage1_py) as f:
    source = f.read()
exec(compile(source, stage1_py, "exec"), {"__name__": "__main__"})
PYEOF

    local reference_out self_compiled_out
    # `--interpret` is what makes this a *reference*: `omni run` now
    # compiles, so without the flag this would compare the self-hosted
    # compiler's output against the native backend rather than against
    # the tree-walker that defines Omni's semantics.
    reference_out="$(cd "$INTERP_DIR" && python3 -m omnilang.cli run --interpret "$target_om")"
    self_compiled_out="$(python3 "$out_py")"
    if [ "$reference_out" = "$self_compiled_out" ]; then
        echo "PASS: $label matches the reference interpreter."
    else
        echo "FAIL: $label does not match the reference interpreter." >&2
        echo "--- reference ---" >&2
        echo "$reference_out" >&2
        echo "--- self-compiled ---" >&2
        echo "$self_compiled_out" >&2
        exit 1
    fi
}

echo "== example sweep: every golden example compatible with the self-hosted subset =="
# 01-07 use only what types.om/codegen.om actually support (see their
# own header comments for the exact scope-cut list). The rest are
# skipped, each for a specific documented reason — not a silent gap:
#   08 async/await          - async isn't a supported target-program feature
#   09 stdlib_breadth        - uses map/filter/reduce, explicitly rejected
#   10 generics_and_option_sugar - user-defined generics aren't supported
#   11 enums_and_pattern_matching - enum/match aren't supported as a
#                              *target*-program feature (independent of
#                              types.om's own internal representation)
#   12 modules_export_import - import splicing isn't implemented
#   13 weak_and_unowned_references - weak/unowned fields aren't supported
#   14 exit_and_panic_model  - uses async (see 08)
#   15 sized_integers        - sized integers aren't supported
#   16 ffi_extern_declarations - extern isn't supported
for n in 01 02 03 04 05 06 07; do
    example="$(ls "$EXAMPLES_DIR/${n}"_*.om)"
    compile_and_compare "$example" "$(basename "$example")"
done

echo "== synthetic stress: a generated file larger than omnic compiling itself =="
# omnic.om (flattened) is ~3,800 lines - the biggest input the pipeline
# has organically exercised so far. This generates a larger, valid Omni
# program (functions, classes/traits, loops, Result/Option/?, string
# building - not random garbage, that's test_fuzz.py's job) to push
# past that size and look for more scale-dependent bugs, the same way
# the `args` collision (spec/10-self-hosting.md) was only found by
# compiling a real, large file.
STRESS_OM="$BUILD_DIR/stress_synthetic.om"
STRESS_OM="$STRESS_OM" N_FUNCS=600 N_CLASSES=120 python3 - <<'PYEOF'
import os

out_path = os.environ["STRESS_OM"]
n_funcs = int(os.environ["N_FUNCS"])
n_classes = int(os.environ["N_CLASSES"])

lines = [
    "// Generated by compiler/bootstrap.sh's synthetic-stress step.",
    "// Not hand-written, but valid, meaningful Omni source (arithmetic,",
    "// control flow, classes/traits, Result/?) at a scale bigger than",
    "// omnic compiling itself - see the stress-testing plan in",
    "// spec/10-self-hosting.md for why.",
    "",
]

for i in range(n_funcs):
    lines.append(f"def compute_{i}(n: Int) -> Int {{")
    lines.append("    var acc = n")
    lines.append("    for i in 0..5 {")
    lines.append("        acc = acc + i * 2 - 1")
    lines.append("    }")
    lines.append("    if acc % 2 == 0 {")
    lines.append("        acc = acc + 1")
    lines.append("    } else {")
    lines.append("        acc = acc - 1")
    lines.append("    }")
    lines.append("    return acc")
    lines.append("}")

for i in range(n_funcs):
    lines.append(f"def safe_div_{i}(a: Int, b: Int) -> Result<Int, String> {{")
    lines.append("    if b == 0 {")
    lines.append('        return Err("division by zero")')
    lines.append("    }")
    lines.append("    return Ok(a / b)")
    lines.append("}")

for i in range(n_classes):
    lines.append(f"trait Named_{i} {{")
    lines.append('    def label() -> String { return "unnamed" }')
    lines.append("}")
    lines.append(f"class Widget_{i}: Named_{i} {{")
    lines.append("    value: Int")
    lines.append('    def label() -> String { return "widget-${self.value}" }')
    lines.append("}")

lines.append("")
# **The accumulator is kept in range, and that is not cosmetic.**
# `total = total + compute_i(total)` *doubles* `total` on every step,
# and there are 86 of them -- so the generated program overflowed an
# Int. That was harmless while Int arithmetic wrapped; **M39 made
# overflow stop the program** (ADR #45), so from M39 onward this stage
# aborted with "overflow in '+'" and `bootstrap.sh` could not complete.
#
# The chained data dependency is the point of the stage -- each call
# consuming the previous result is what makes this a real program rather
# than a list of calls whose results are discarded -- so it is kept, and
# bounded with a modulus instead of being broken up. A prime keeps the
# values mixed rather than collapsing onto a few residues.
lines.append("var total = 0")
for i in range(0, n_funcs, 7):
    lines.append(f"total = (total + compute_{i}(total)) % 1000003")
lines.append("println(total)")

lines.append("var ok_count = 0")
lines.append("var err_count = 0")
for i in range(0, n_funcs, 11):
    lines.append(f"let r_{i} = safe_div_{i}(total, {(i % 5)})")
    lines.append(f"if is_ok(r_{i}) {{ ok_count = ok_count + 1 }} else {{ err_count = err_count + 1 }}")
lines.append("println(ok_count)")
lines.append("println(err_count)")

for i in range(0, n_classes, 5):
    lines.append(f"let w_{i} = Widget_{i} {{ value: {i} }}")
    lines.append(f"println(w_{i}.label())")

with open(out_path, "w") as f:
    f.write("\n".join(lines) + "\n")

print(f"wrote {out_path} ({len(lines)} lines)")
PYEOF
compile_and_compare "$STRESS_OM" "the generated synthetic stress file"

echo "== bootstrap complete: omnic self-hosts (Stage 0/1/2 fixed point verified) =="
