"""The bug that keeps LLVM's optimiser switched off.

`omni build` runs LLVM's pipeline at `speed_level=0`
(`llvm_codegen._PIPELINE_SPEED_LEVEL`). That was chosen for a different
reason — ADR #36: the pipeline exists so `async` coroutines get split —
but it also happens to be load-bearing, because **raising it miscompiles
working programs.**

`interpreter/benchmarks/crosslang` measured what that costs: on a tight
arithmetic loop, turning the optimiser on makes Omni 3.0x faster and
nearly catches `clang -O2`. So this is a correctness bug holding a
measured 3x hostage.

The test below is `xfail(strict=True)` on purpose. It asserts the bug is
*still there*, so the day someone fixes it this file fails and says so,
rather than the fix landing silently with nobody raising the level.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INTERPRETER = REPO / "interpreter"
PROGRAM = INTERPRETER / "stress" / "map_check_then_insert.om"

pytestmark = [
    pytest.mark.skipif(
        __import__("importlib").util.find_spec("llvmlite") is None,
        reason="needs the native backend",
    ),
    pytest.mark.skipif(
        __import__("shutil").which("cc") is None, reason="needs a system linker"
    ),
]


def _exec(speed_level: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "omnilang.cli", "exec", str(PROGRAM)],
        capture_output=True,
        text=True,
        cwd=str(INTERPRETER),
        env=dict(os.environ, OMNI_PIPELINE_SPEED_LEVEL=speed_level),
    )


def _interpreted() -> str:
    completed = subprocess.run(
        [sys.executable, "-m", "omnilang.cli", "run", str(PROGRAM)],
        capture_output=True,
        text=True,
        cwd=str(INTERPRETER),
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_the_shipped_configuration_is_correct():
    """`speed_level=0` — what `omni build` actually does."""
    compiled = _exec("0")
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stdout == _interpreted()


@pytest.mark.parametrize("level", ["1", "2", "3"])
@pytest.mark.xfail(
    strict=True,
    reason="known miscompile: raising LLVM's optimisation level breaks this "
    "program. Fix it, then raise _PIPELINE_SPEED_LEVEL and delete this xfail.",
)
def test_raising_the_optimisation_level_is_still_broken(level):
    """Pins the bug so that fixing it is noticed.

    If this starts passing, the optimiser is no longer miscompiling this
    shape — which is the signal to raise `_PIPELINE_SPEED_LEVEL`, re-run
    `verify.py` over the whole corpus, re-run
    `benchmarks/crosslang/run.py`, and record the result.
    """
    compiled = _exec(level)
    assert compiled.returncode == 0, (
        f"exit {compiled.returncode}; stderr: {compiled.stderr[:300]}"
    )
    assert compiled.stdout == _interpreted()


def test_the_narrowing_is_recorded_in_the_program():
    """The reproducer carries its own diagnosis.

    Everything bisection established — that it needs check-then-insert
    plus array growth, that it is size-dependent, that ASan hides it,
    that the runtime primitives are already correct — is in the
    program's header comment, where whoever picks this up will read it.
    """
    source = PROGRAM.read_text()
    for claim in ("has", "size-dependent", "AddressSanitizer", "reserves before"):
        assert claim in source, claim
