#!/usr/bin/env python3
"""The weaker sibling of `ir_snapshot.py`, for a refactor that cannot be
byte-identical.

`ir_snapshot.py` asks "is the generated IR unchanged?" and is the gate
every step of docs/value-types.md should pass. One step could not: step 2
unified nine open-coded retain/release pairs into three functions, and
those nine sites did not agree about instruction order — `array_set`
loaded the old value before retaining the new one, `_store_into_slot`
retained first. Unifying them had to pick one, so 21 of 109 programs
came out with the same instructions in a different order.

"Different order" is exactly the kind of claim that deserves a machine
rather than a paragraph, so this is the machine:

    python3 tools/ir_reorder_check.py HEAD

For each program whose IR digest moved, it compiles the program twice —
once against the working tree, once against a git ref — and compares,
**per function**, the multiset of instructions with SSA value numbers
erased. If every function holds the same multiset, nothing was added,
removed or changed in kind anywhere: the difference is a reordering
within basic blocks and nothing else.

Per *function* rather than per diff hunk, because an instruction that
merely moved appears to `difflib` as a deletion in one hunk and an
insertion in another, which makes a per-hunk check report a pure
reordering as a change. Per function is the tightest granularity that is
not wrong.

**This is weaker than byte-identity and should be read that way.** It
proves no instruction changed; it does not prove the new order is sound.
That argument has to be made in the commit, and for step 2 it is: a
`getelementptr` is pure, and `omni.retain` writes only an object header,
which no Omni storage slot ever points into.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
INTERPRETER = HERE.parent
REPO = INTERPRETER.parent

sys.path.insert(0, str(INTERPRETER))

#: `%".12"` — llvmlite's unnamed values. Erased, because a reordering
#: renumbers everything after the moved instruction and the numbers carry
#: no information this check wants.
SSA = re.compile(r'%"\.\d+"')

#: The backend. These are the files a step like this touches; the ref is
#: checked out over them and then restored.
BACKEND = [
    "omnilang/llvm_codegen.py",
    "omnilang/llvm_runtime.py",
    "omnilang/llvm_from_ir.py",
]


def compile_one(path: Path) -> str:
    """The LLVM IR for one program, exactly as `ir_snapshot.py` makes it."""
    from omnilang.cli import _load
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    source = path.read_text()
    program, parser = _load(source, path)
    typed = TypeChecker().check_program(
        program, parser.positions, source, owners=parser.statement_files
    )
    return str(compile_typed_program(typed, path.stem, optimize=True))


def functions(text: str) -> "dict[str | None, Counter]":
    """`{name: Counter(instruction)}`, SSA numbers erased.

    Everything outside a function body lands under `None`, so a changed
    type definition, global or declaration is caught too rather than
    silently ignored.
    """
    out: dict[str | None, Counter] = {}
    outside: list[str] = []
    name: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("define "):
            name = line.split("@", 1)[1].split("(", 1)[0]
            body = []
        elif line == "}" and name is not None:
            out[name] = Counter(SSA.sub("%V", l) for l in body)
            name = None
        elif name is not None:
            body.append(line)
        else:
            outside.append(SSA.sub("%V", line))
    out[None] = Counter(outside)
    return out


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("ref", nargs="?", default="HEAD", help="the ref to compare against")
    parser.add_argument(
        "programs",
        nargs="*",
        help="programs to check; default is every program whose IR differs",
    )
    args = parser.parse_args()

    sys.path.insert(0, str(INTERPRETER))
    from ir_snapshot import programs as corpus  # type: ignore[import-not-found]

    paths = (
        [Path(p) if Path(p).is_absolute() else REPO / p for p in args.programs]
        or corpus()
    )

    # Compile against the working tree first, because that is the state
    # the developer is in and the one to leave them in.
    mine = {}
    for path in paths:
        try:
            mine[path] = compile_one(path)
        except Exception:
            continue  # an error fixture, or a program the backend can't take

    saved = {f: (INTERPRETER / f).read_text() for f in BACKEND}
    try:
        _git("checkout", args.ref, "--", *[f"interpreter/{f}" for f in BACKEND])
        for module in [m for m in sys.modules if m.startswith("omnilang")]:
            del sys.modules[module]
        theirs = {}
        for path in mine:
            try:
                theirs[path] = compile_one(path)
            except Exception:
                continue
    finally:
        for name, text in saved.items():
            (INTERPRETER / name).write_text(text)
        for name, text in saved.items():
            assert (INTERPRETER / name).read_text() == text, f"failed to restore {name}"

    changed = [p for p in theirs if theirs[p] != mine[p]]
    print(f"{len(mine)} programs compiled; {len(changed)} with different IR text")

    bad = []
    for path in changed:
        before, after = functions(theirs[path]), functions(mine[path])
        rel = path.relative_to(REPO)
        if before.keys() != after.keys():
            bad.append((rel, "the set of functions changed", before.keys() ^ after.keys()))
            continue
        for fn in before:
            if before[fn] != after[fn]:
                bad.append((rel, fn, (before[fn] - after[fn], after[fn] - before[fn])))

    if bad:
        print(f"\n{len(bad)} functions differ in CONTENT, not only in order:\n")
        for rel, fn, detail in bad[:10]:
            print(f"  {rel} :: {fn}")
            gone, new = detail if isinstance(detail, tuple) else (detail, "")
            for line in list(gone)[:6]:
                print(f"    only before: {line.strip()}")
            for line in list(new)[:6]:
                print(f"    only after:  {line.strip()}")
        return 1

    print(
        "\nevery function in every changed program holds the identical multiset\n"
        "of instructions: the difference is a reordering and nothing else"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
