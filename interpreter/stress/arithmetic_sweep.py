"""Exhaustive differential sweep over Int arithmetic at its boundaries.

    cd interpreter && python3 stress/arithmetic_sweep.py

Every `(left, op, right)` triple over the boundary operand pool, run
through both runtimes and compared on stdout, stderr *and* exit status.
The suite carries a 24-case sample of this
(`test_arithmetic_boundaries_agree_across_both_runtimes`); the whole
thing is ~1500 compiles, which is a deliberate out-of-band run rather
than something every `pytest` pays for.

This is the harness M39 was verified with, and it is the shape that
found the M34 divergences before it: the two runtimes are independent
implementations of one specification, so any input where they disagree
is a bug in at least one of them, and neither has to be trusted to find
it.

Why these operands and not random ones: a uniformly random pair of
64-bit integers essentially never overflows an addition, so a random
sweep would confirm only that `sdiv` works. The pool is the boundaries
themselves — `INT_MIN`, `INT_MAX`, +-1 either side of both, zero, -1
(the divisor that overflows `/` and used to overflow `%`), and
+-3037000499, which is ceil(sqrt(INT_MAX)) and therefore exactly where
multiplication starts to leave range.
"""

from __future__ import annotations

import itertools
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INT_MIN, INT_MAX = -(2**63), 2**63 - 1

OPERANDS = [
    0, 1, -1, 2, -2,
    3037000499, -3037000499, 3037000500, -3037000500,
    4611686018427387904, -4611686018427387904,
    INT_MAX, INT_MAX - 1, INT_MIN, INT_MIN + 1,
    1000000007, -1000000007,
]
OPERATORS = ["+", "-", "*", "/", "%"]


def spell(value: int) -> str:
    """`-9223372036854775808` is only writable with a unary `-` in front
    of a literal — the lexer never produces a negative literal — so
    INT_MIN is built from a value that fits and the rest are spelled."""
    if value == INT_MIN:
        return "mn"
    if value == INT_MIN + 1:
        return "mn + 1"
    return str(value)


def program(left: int, op: str, right: int) -> str:
    return (
        "let mn = -9223372036854775807 - 1\n"
        f"let l = {spell(left)}\n"
        f"let r = {spell(right)}\n"
        f"println(l {op} r)\n"
    )


def streams(argv: list[str]) -> tuple[str, str, int]:
    done = subprocess.run(argv, capture_output=True, text=True, cwd=REPO)
    return done.stdout, done.stderr, done.returncode


def main() -> int:
    cases = list(itertools.product(OPERANDS, OPERATORS, OPERANDS))
    print(f"{len(cases)} cases over {len(OPERANDS)} operands and {len(OPERATORS)} operators")
    failures = []
    overflowed = 0

    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "case.om"
        binary = Path(work) / "case"
        for index, (left, op, right) in enumerate(cases, 1):
            source.write_text(program(left, op, right))
            built = subprocess.run(
                [sys.executable, "-m", "omnilang.cli", "build", str(source), "-o", str(binary)],
                capture_output=True, text=True, cwd=REPO,
            )
            if built.returncode != 0:
                failures.append((left, op, right, "compile failed", built.stderr.strip()))
                continue

            native = streams([str(binary)])
            interpreted = streams(
                # `--interpret`: compared against `native` above, so it has to
                # be the other backend.
                [sys.executable, "-m", "omnilang.cli", "run", "--interpret", str(source)]
            )
            if native != interpreted:
                failures.append((left, op, right, native, interpreted))
            elif native[2] != 0:
                overflowed += 1

            if index % 100 == 0:
                print(f"  {index}/{len(cases)} ... {len(failures)} disagreements")

    print(f"\n{len(cases)} cases, {overflowed} of them refused by both runtimes")
    if failures:
        print(f"{len(failures)} DISAGREEMENTS:")
        for left, op, right, native, interpreted in failures[:40]:
            print(f"  {left} {op} {right}")
            print(f"    native      {native!r}")
            print(f"    omni run    {interpreted!r}")
        return 1
    print("both runtimes agree on every case")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
