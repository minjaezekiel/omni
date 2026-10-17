#!/usr/bin/env python3
"""Which declarations need `ref class` before `class` can flip?

The readiness check for the last step of docs/value-types.md. Rather than
reason about which of the corpus's classes want reference semantics, this
*asks the compiler*: it rewrites every `class` in every program to a
value type -- exactly what the flip will do -- and type-checks the
result. Every error is a declaration that needs `ref`, a method that
needs `mutating`, or a binding that needs `var`, named and located.

    python3 tools/value_type_audit.py            # the whole corpus
    python3 tools/value_type_audit.py --verbose  # with every message

This is the empirical form of the plan's "migration budget", which was
counted by hand from field-assignment sites. Counting by hand finds the
*mutations*; this finds everything the rules reject, including the ones
no human would predict -- M5's containment cycles, M6's weak fields, and
M2's immutable receivers three call frames from the declaration.

Run it again after each `ref class` annotation: the list should shrink
monotonically, and when it is empty the flip is a one-line change that
breaks nothing.
"""

from __future__ import annotations

import argparse
import dataclasses
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
INTERPRETER = HERE.parent
REPO = INTERPRETER.parent
sys.path.insert(0, str(INTERPRETER))


def programs() -> "list[Path]":
    from ir_snapshot import programs as corpus  # type: ignore[import-not-found]

    return corpus()


def audit(path: Path) -> "tuple[str, str] | None":
    """`(kind, message)` if flipping this program's classes breaks it."""
    from omnilang import ast_nodes as ast
    from omnilang.cli import _load
    from omnilang.infer import TypeChecker

    if "errors/" in path.as_posix():
        # `examples/errors/` holds programs that are *supposed* to be
        # rejected. Their messages would swamp the report and none of
        # them is work this audit is for.
        return None

    source = path.read_text()
    try:
        program, parser = _load(source, path)
    except Exception as exc:
        return ("PARSE", _one_line(exc))

    # A program the checker already rejects before the flip is not this
    # audit's business either -- there is nothing to attribute to value
    # types.
    try:
        TypeChecker().check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except Exception:
        return None

    # **Only the declarations that are still plain `class`.** One that
    # already says `ref class` has opted out and needs nothing from this
    # audit, and flipping it anyway reports work that is already done --
    # which is how `stress/ref_class.om`, a file whose entire point is
    # the `ref` keyword, ended up in the first run's output.
    #
    # The set is built from **every** file in the corpus, not from this
    # program's own text, because an import splices the target's
    # declarations into this program (ADR #12): `codegen.om`'s statements
    # include `types.om`'s `TypeEnv`, whose `ref` keyword is in a file
    # this one never quotes. Scanning only the importing file reported
    # five modules as needing an annotation that the declaration already
    # had.
    #
    # Compared on the last `::` segment, since the resolver qualifies an
    # imported name (`types::TypeEnv`) and the declaration spells it
    # bare. Read off source text rather than the AST because `is_ref`
    # does not record whether it was written or defaulted -- a
    # development tool can afford that; the compiler could not.
    explicit = _annotated_everywhere()
    flipped = dataclasses.replace(
        program,
        statements=tuple(
            dataclasses.replace(stmt, is_ref=False)
            if isinstance(stmt, ast.ClassDecl)
            and stmt.name.rsplit("::", 1)[-1] not in explicit
            else stmt
            for stmt in program.statements
        ),
    )
    try:
        TypeChecker().check_program(
            flipped, parser.positions, source, owners=parser.statement_files
        )
    except Exception as exc:
        return (_classify(exc), _one_line(exc))
    return None


#: `ref class Name` / `value class Name`, however spaced, and including
#: an `export` in front of it.
_ANNOTATED = re.compile(r"\b(?:ref|value)\s+class\s+([A-Za-z_][A-Za-z0-9_]*)")


_ANNOTATED_CACHE: "set[str] | None" = None


def _annotated_everywhere() -> "set[str]":
    """Every class name written `ref class` or `value class` anywhere in
    the corpus. Computed once: the corpus is 111 files and the audit
    visits each of them."""
    global _ANNOTATED_CACHE
    if _ANNOTATED_CACHE is None:
        names: set[str] = set()
        for path in programs():
            names.update(_ANNOTATED.findall(path.read_text()))
        _ANNOTATED_CACHE = names
    return _ANNOTATED_CACHE


#: The rule each message comes from, so the output groups by *kind of
#: work* rather than by file. Matched on the wording the checker uses,
#: which is a coupling worth accepting for a development tool.
_RULES = (
    ("M1 mutating", "not declared 'mutating'"),
    ("M1 trait body", "inherits that body"),
    ("M2 receiver", "mutable receiver"),
    ("M3/M4 field store", "value type, so the write needs"),
    ("M5 containment", "contains itself by value"),
    ("M6 weak/unowned", "weak"),
    ("trait signature", "cannot mutate more"),
)


def _classify(exc: BaseException) -> str:
    message = str(exc)
    for name, needle in _RULES:
        if needle in message:
            return name
    return "other"


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--verbose", action="store_true", help="print every message")
    args = parser.parse_args()

    found: list[tuple[Path, str, str]] = []
    checked = 0
    for path in programs():
        result = audit(path)
        checked += 1
        if result is not None:
            found.append((path, *result))

    print(f"{checked} programs checked with every `class` flipped to a value type")
    if not found:
        print("\nnothing to do: the flip is already a no-op for this corpus")
        return 0

    by_rule = Counter(kind for _, kind, _ in found)
    print(f"{len(found)} programs would not compile:\n")
    for kind, count in by_rule.most_common():
        print(f"  {count:3d}  {kind}")
    print()
    for path, kind, message in found:
        rel = path.relative_to(REPO)
        print(f"  {rel}")
        print(f"      [{kind}] {message if args.verbose else message[:140]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
