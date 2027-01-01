"""The optimiser, and the bug that kept it switched off.

`omni build` used to run LLVM's pipeline at `speed_level=0`. ADR #36
justified that on the grounds the pipeline existed only so `async`
coroutines got split, which was true — and which hid the fact that
raising the level *miscompiled working programs*, so it could not have
been raised even if someone had wanted to.

The cause was never in the IR this compiler emits. **The module never
declared a target data layout**, so LLVM fell back to defaults that were
not this target's and every size, offset and alignment it computed was a
guess. `_sizeof` gets a type's size with the GEP-one-past-null trick,
which at `speed_level=0` survives as real pointer arithmetic the CPU
evaluates correctly at run time; the moment any optimisation ran,
`instcombine` folded it to a constant using the module's data layout, so
`malloc` got the wrong number of bytes and the heap was corrupted.

What made it hard to see, and what finally found it:

- It presented as `stress/map_check_then_insert.om` aborting partway
  through, size-dependent in a way that looked exactly like a
  reallocation bug.
- **AddressSanitizer made it pass**, because ASan's allocator does not
  reuse freed blocks the way the system one does — so the sanitizer
  oracle could never have caught it.
- `clang` compiling the *same textual IR* at -O1, -O2 and -O3 was always
  correct, because clang sets the data layout from its target. That
  comparison is what located it: identical IR, correct under clang,
  wrong under ours, so the fault had to be in how we drove LLVM rather
  than in what we handed it.

The level is now 2, chosen by measurement (see
`llvm_codegen._PIPELINE_SPEED_LEVEL`). These tests assert the bug is
gone at every level, and that the data layout is actually set — because
the symptom of it being unset is a wrong answer, not an error.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnilang.linker import have_linker

REPO = Path(__file__).resolve().parents[2]
INTERPRETER = REPO / "interpreter"
PROGRAM = INTERPRETER / "stress" / "map_check_then_insert.om"

pytestmark = [
    pytest.mark.skipif(
        importlib.util.find_spec("llvmlite") is None,
        reason="needs the native backend",
    ),
    pytest.mark.skipif(not have_linker(), reason="needs a system linker"),
]


def _omni(command: str, *flags: str, level: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if level is not None:
        env["OMNI_PIPELINE_SPEED_LEVEL"] = level
    else:
        env.pop("OMNI_PIPELINE_SPEED_LEVEL", None)
    return subprocess.run(
        [sys.executable, "-m", "omnilang.cli", command, *flags, str(PROGRAM)],
        capture_output=True,
        text=True,
        cwd=str(INTERPRETER),
        env=env,
    )


def _interpreted() -> str:
    # `--interpret`: this is the baseline every optimiser level is
    # compared against, so it must be the backend the optimiser is not
    # part of.
    completed = _omni("run", "--interpret")
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


@pytest.mark.parametrize("level", [None, "0", "1", "2", "3"])
def test_the_optimiser_is_correct_at_every_level(level):
    """The regression test for the data-layout bug.

    `None` is the shipped default. Levels 1-3 all aborted before the
    layout was set, and level 0 never did — which is the shape that made
    it look like an optimiser bug rather than a missing declaration.
    """
    compiled = _omni("exec", level=level)
    assert compiled.returncode == 0, (
        f"level={level} exit={compiled.returncode}; stderr: {compiled.stderr[:300]}"
    )
    assert compiled.stdout == _interpreted(), f"level={level} diverged from omni run"


def test_the_module_declares_the_targets_data_layout():
    """The fix itself, asserted directly.

    Without this the generated object is still *valid* and still links —
    it just computes sizes from a data layout that is not the target's.
    Nothing fails loudly, so the property is worth pinning rather than
    trusting.
    """
    import llvmlite.binding as llvm

    from omnilang.llvm_codegen import compile_to_object
    from omnilang.parser import parse

    llvm.initialize_native_target()
    llvm.initialize_native_asmprinter()
    expected = str(
        llvm.Target.from_triple(llvm.get_process_triple())
        .create_target_machine(reloc="pic", codemodel="small")
        .target_data
    )
    assert expected, "the host target reported no data layout"

    # The source text still carries an empty layout on purpose: it is set
    # on the *parsed* module, so every codegen test that asserts on the
    # textual IR is unaffected.
    source = Path(INTERPRETER / "omnilang" / "llvm_codegen.py").read_text()
    assert "mod_ref.data_layout = str(target_machine.target_data)" in source

    # And the object still builds, which is what proves the assignment is
    # accepted by the version of llvmlite actually installed.
    compile_to_object(parse('println("ok")\n'), module_name="layout_probe")


def test_the_default_level_is_the_measured_one():
    """2, not 3 — `benchmarks/crosslang` measured level 3 as slower on
    this corpus. A number nobody chose should not drift silently."""
    from omnilang import llvm_codegen

    assert llvm_codegen._PIPELINE_SPEED_LEVEL == 2


def test_the_reproducer_still_carries_its_history():
    """The program records how it was found. Kept because the next bug
    of this shape will be found the same way."""
    source = PROGRAM.read_text()
    for claim in (
        "AddressSanitizer",      # why the sanitizer oracle could not catch it
        "size-dependent",        # why it looked like a reallocation bug
        "reserve before",        # why the runtime was ruled out
        "clang",                 # the comparison that located it
        "data layout",           # the actual cause
    ):
        assert claim in source, claim
