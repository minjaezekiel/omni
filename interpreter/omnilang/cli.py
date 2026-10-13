from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import ast_nodes as ast
from .ast_nodes import Program
from .errors import OmniError, OmniRuntimeError
from .ffi import link_flags
from .infer import TypeChecker
from .interpreter import ExitSignal, Interpreter
from .lexer import tokenize
from .parser import Parser


def _read_source(path: str) -> str:
    return Path(path).read_text()


def _parse(source: str, file_path: Path | None = None) -> tuple[Program, dict[int, tuple[int, int]]]:
    parser = Parser(tokenize(source), source, file_path=file_path)
    program = parser.parse_program()
    return program, parser.positions


def _unwrap_exception_group(exc: BaseException) -> BaseException:
    """`asyncio.TaskGroup` wraps exceptions escaping an async function's
    task scope in a BaseExceptionGroup — unwrap down to the real error for
    a clean top-level message (see interpreter.py's _invoke_function_body)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


_RECURSION_ERROR_MESSAGE = (
    "error: this program recursed too deeply to continue "
    "(Python's own recursion limit was exceeded) — check for unbounded "
    "or runaway recursion"
)

# Found by stress-testing real recursive programs (a plain, unremarkable
# ~2000-deep recursive function — nothing pathological) after a raw
# Python RecursionError leaked straight through as an unhandled
# traceback instead of a clean, typed error. The same class of bug
# already found and fixed twice elsewhere (the parser's deep-nesting
# case, ARC's find_cycles) — this is the tree-walking interpreter's own
# turn: rewriting the whole evaluator to be non-recursive would be a
# disproportionate rearchitecture for this fix, so the same precedent
# applies here as the parser fix — raise the ceiling so ordinary deep
# recursion succeeds, and catch what's still too deep to report
# cleanly rather than crash. Scoped to this CLI entry point (not inside
# Interpreter itself), matching bootstrap.sh's own precedent for the
# exact same reason: `sys.setrecursionlimit` is global, process-wide
# state, reasonable to flex around a one-shot CLI invocation but not to
# bake into a reusable library class.


def cmd_run(
    path: str,
    trace_arc: bool = False,
    check_leaks: bool = False,
    program_args: list[str] | None = None,
) -> int:
    source = _read_source(path)
    old_limit = sys.getrecursionlimit()
    # 50000, not a smaller round number: measured empirically (not
    # guessed) that an ordinary ~2000-deep *Omni-level* recursive call
    # already needs ~40000 real Python stack frames (this tree-walking
    # interpreter passes through many nested Python calls —
    # _eval/_exec/_call/_invoke_function_body/... — per single Omni
    # recursive step). Also checked in a subprocess that 200000 still
    # raises a clean, catchable RecursionError rather than segfaulting
    # the process on this machine — 50000 leaves real headroom below
    # that without approaching it.
    sys.setrecursionlimit(max(old_limit, 50000))
    try:
        program, positions = _parse(source, Path(path))
        typed = TypeChecker().check_program(program, positions, source)
        interpreter = Interpreter(
            track_arc=trace_arc, trace_arc=trace_arc, program_args=program_args, typed=typed
        )
        interpreter.run_sync(program)
    except ExitSignal as exit_signal:
        return exit_signal.code
    except (OmniError, OmniRuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except RecursionError:
        print(_RECURSION_ERROR_MESSAGE, file=sys.stderr)
        return 1
    except BaseExceptionGroup as eg:
        leaf = _unwrap_exception_group(eg)
        if isinstance(leaf, ExitSignal):
            return leaf.code
        if isinstance(leaf, (OmniError, OmniRuntimeError)):
            print(str(leaf), file=sys.stderr)
            return 1
        if isinstance(leaf, RecursionError):
            print(_RECURSION_ERROR_MESSAGE, file=sys.stderr)
            return 1
        raise
    finally:
        sys.setrecursionlimit(old_limit)
    if check_leaks:
        return _report_leaks(interpreter)
    return 0


def _report_leaks(interpreter: Interpreter) -> int:
    """Print what survived the program, and fail if anything did.

    The interpreter's half of the leak story, and the portable half:
    macOS `leaks` is macOS-only and Apple's ASan refuses `detect_leaks=1`
    (see docs/references.md §6.4), so before this the project had no way
    to check memory on Linux or Windows at all. The native backend's
    `alloc - free` counter answers the same question for a compiled
    binary; this answers it for `omni run`, everywhere, with no tooling.

    A leaked *cycle* is reported separately and does not fail: pure
    reference counting cannot reclaim one, spec/04 says so, and
    `weak`/`unowned` are the answer until M26c lands a collector.
    Lumping the two together would hide a real accounting bug behind a
    known limitation.
    """
    leaked, cycles = interpreter.arc.leak_report()
    for labels in cycles:
        print(f"cycle (not collected until M26c): {' -> '.join(labels)}", file=sys.stderr)
    if not leaked:
        return 0
    print(f"error: {len(leaked)} object(s) still alive when the program ended", file=sys.stderr)
    for label, count in leaked:
        print(f"  {label} (refcount {count})", file=sys.stderr)
    return 1


def cmd_check(path: str) -> int:
    source = _read_source(path)
    try:
        program, positions = _parse(source, Path(path))
        TypeChecker().check_program(program, positions, source)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{path}: OK")
    return 0


def cmd_lint(path: str) -> int:
    """`omni lint file.om` — warnings for legal Omni that is probably a
    mistake. See `lint.py` for what is checked and what deliberately is
    not.

    **Deliberately does not type-check first.** A linter is most useful
    on code that is mid-edit, and refusing to say anything until the
    types resolve would withhold it exactly when it is wanted. Parsing
    has to succeed — there is no AST to walk otherwise — so a parse
    error is reported and nothing else is attempted.

    **Exits 1 when it finds something**, so a CI job can gate on it.
    That is not the same as a warning being an error: `omni run` and
    `omni build` are unaffected and still compile the program, which is
    the whole distinction between this and `omni check`.
    """
    from .lint import lint_program

    source = _read_source(path)
    try:
        parser = Parser(tokenize(source), source, file_path=Path(path))
        program = parser.parse_program()
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    diagnostics = lint_program(
        program, source, parser.positions, parser.imports, filename=path
    )
    for diagnostic in diagnostics:
        print(diagnostic.render())
        print()
    if not diagnostics:
        print(f"{path}: no warnings")
        return 0
    counts: dict[str, int] = {}
    for diagnostic in diagnostics:
        counts[diagnostic.code] = counts.get(diagnostic.code, 0) + 1
    summary = ", ".join(f"{count} {code}" for code, count in sorted(counts.items()))
    plural = "" if len(diagnostics) == 1 else "s"
    print(f"{path}: {len(diagnostics)} warning{plural} ({summary})")
    return 1


def cmd_tokens(path: str) -> int:
    source = _read_source(path)
    try:
        for tok in tokenize(source):
            print(tok)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def cmd_build(path: str, out_path: str) -> int:
    """Phase C, M19: type-check, then compile to a real native binary
    via the LLVM backend (`llvm_codegen.py`) — `llvmlite` is imported
    lazily here, not at module load, so `run`/`check`/`tokens`/`ast`
    keep working even on a setup that never installed the native
    toolchain (see interpreter/pyproject.toml's llvmlite comment)."""
    source = _read_source(path)
    try:
        program, positions = _parse(source, Path(path))
        TypeChecker().check_program(program, positions, source)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    from .llvm_codegen import LLVMCodegenError, compile_to_object

    try:
        object_bytes = compile_to_object(program, module_name=Path(path).stem)
    except LLVMCodegenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(object_bytes)
        object_path = f.name
    try:
        # M38 — one `-l` per library named by an `extern def`. `"libm"`
        # is the source spelling and `-lm` is the linker's, which is the
        # same transformation `ctypes.util.find_library` performs for
        # `omni run` (omnilang/ffi.py) — both runtimes resolve the same
        # library from the same declaration.
        link_libs = link_flags(program)
        result = subprocess.run(
            ["cc", object_path, "-o", out_path, *link_libs],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        print("error: no system linker ('cc') found — required to link the native binary", file=sys.stderr)
        return 1
    finally:
        Path(object_path).unlink(missing_ok=True)

    if result.returncode != 0:
        print("error: linking failed:", file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        return 1

    print(f"wrote {out_path}")
    return 0


def cmd_ast(path: str) -> int:
    source = _read_source(path)
    try:
        program, _ = _parse(source, Path(path))
        for stmt in program.statements:
            print(stmt)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="omni")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="type-check, then run an Omni program")
    run_p.add_argument("file")
    run_p.add_argument(
        "--trace-arc", action="store_true", help="print simulated ARC retain/release/dealloc events"
    )
    run_p.add_argument(
        "--check-leaks",
        action="store_true",
        help="report any object still alive when the program ends (exit code 1 if any)",
    )
    run_p.add_argument(
        "program_args", nargs=argparse.REMAINDER, help="arguments passed to the Omni program, available via `args`"
    )

    check_p = sub.add_parser("check", help="type-check an Omni program without running it")
    check_p.add_argument("file")

    lint_p = sub.add_parser(
        "lint",
        help="report legal-but-probably-wrong code (unused bindings, unreachable code, shadowing)",
    )
    lint_p.add_argument("file")

    build_p = sub.add_parser(
        "build", help="type-check, then compile to a native binary (Phase C, M19 — a minimal subset only)"
    )
    build_p.add_argument("file")
    build_p.add_argument("-o", dest="out", required=True, help="output binary path")

    tokens_p = sub.add_parser("tokens", help="print the token stream for a file (debug)")
    tokens_p.add_argument("file")

    ast_p = sub.add_parser("ast", help="print the parsed AST for a file (debug)")
    ast_p.add_argument("file")

    args = parser.parse_args(argv)
    if args.command == "run":
        program_args = args.program_args
        if program_args and program_args[0] == "--":
            program_args = program_args[1:]
        return cmd_run(
            args.file,
            trace_arc=args.trace_arc,
            check_leaks=args.check_leaks,
            program_args=program_args,
        )
    if args.command == "check":
        return cmd_check(args.file)
    if args.command == "lint":
        return cmd_lint(args.file)
    if args.command == "build":
        return cmd_build(args.file, args.out)
    if args.command == "tokens":
        return cmd_tokens(args.file)
    if args.command == "ast":
        return cmd_ast(args.file)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
