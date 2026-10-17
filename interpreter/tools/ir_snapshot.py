#!/usr/bin/env python3
"""Snapshot the generated IR for every Omni program in the repository.

The gate for a change that is supposed to be a no-op. The test suite is
not strong enough on its own: it asserts on chosen properties, and a
refactor that moves plumbing can pass every test while changing what the
backend emits. This diffs what the backend *actually produces* — both
OmniIR and LLVM IR — for the whole corpus.

    python3 tools/ir_snapshot.py --out before.txt    # on HEAD
    ...make the change...
    python3 tools/ir_snapshot.py --out after.txt
    diff before.txt after.txt                        # must be empty

The value-types work (docs/value-types.md) puts its first six steps
behind this, which is the technique ADR #64's module system used to move
most of a risky diff under a provable no-op.

Programs that do not compile are recorded with their error, so a change
that turns a working program into a failing one shows up as a diff rather
than as a silently missing line.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
INTERPRETER = HERE.parent
REPO = INTERPRETER.parent
sys.path.insert(0, str(INTERPRETER))

#: Every directory holding real Omni source. `examples/errors/` is
#: included on purpose: those programs are *supposed* to fail, and the
#: error text is as much a part of the output as the IR is.
ROOTS = [
    REPO / "examples",
    REPO / "std",
    INTERPRETER / "stress",
    INTERPRETER / "benchmarks" / "programs",
    INTERPRETER / "benchmarks" / "crosslang" / "programs",
    REPO / "compiler" / "omnic",
]


def programs() -> "list[Path]":
    found: list[Path] = []
    for root in ROOTS:
        if root.is_dir():
            # `._*` are macOS AppleDouble files; a tar round-trip leaves
            # them behind and a `*.om` glob picks them up as programs.
            found += [p for p in root.rglob("*.om") if not p.name.startswith("._")]
    return sorted(found, key=lambda p: str(p.relative_to(REPO)))


def snapshot(path: Path) -> str:
    """One line per program: the OmniIR and LLVM IR digests, or the error.

    Digests rather than the full text, so the snapshot is reviewable and
    a diff points at a program rather than scrolling past a thousand
    lines of IR. `--verbose` emits the text when a digest moves.
    """
    from omnilang.cli import _load
    from omnilang.infer import TypeChecker
    from omnilang.ir.printer import format_module
    from omnilang.ir.lower import lower_program
    from omnilang.llvm_from_ir import compile_typed_program

    rel = path.relative_to(REPO)
    try:
        source = path.read_text()
        program, parser = _load(source, path)
        typed = TypeChecker().check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except Exception as exc:  # a deliberate error fixture, or a real break
        return f"{rel}\tFRONTEND\t{type(exc).__name__}: {_one_line(exc)}"
    try:
        omni_ir = format_module(lower_program(typed, path.stem))
    except Exception as exc:
        return f"{rel}\tLOWER\t{type(exc).__name__}: {_one_line(exc)}"
    try:
        llvm_ir = str(compile_typed_program(typed, path.stem, optimize=True))
    except Exception as exc:
        return (
            f"{rel}\tomniir={_digest(omni_ir)}\tLLVM\t"
            f"{type(exc).__name__}: {_one_line(exc)}"
        )
    return f"{rel}\tomniir={_digest(omni_ir)}\tllvm={_digest(llvm_ir)}"


def _digest(text: str) -> str:
    return f"{hashlib.sha256(text.encode()).hexdigest()[:16]}/{len(text.splitlines())}"


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:160]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", help="write here instead of stdout")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print tracebacks for programs that fail unexpectedly",
    )
    args = parser.parse_args()

    lines = []
    for path in programs():
        try:
            lines.append(snapshot(path))
        except Exception:  # pragma: no cover - the snapshot itself broke
            if args.verbose:
                traceback.print_exc()
            lines.append(f"{path.relative_to(REPO)}\tSNAPSHOT-FAILED")
    report = "\n".join(lines) + f"\n--- {len(lines)} programs ---\n"
    if args.out:
        Path(args.out).write_text(report)
        compiled = sum(1 for line in lines if "llvm=" in line)
        print(f"wrote {args.out}: {len(lines)} programs, {compiled} compiled")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
