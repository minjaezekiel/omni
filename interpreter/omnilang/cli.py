from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .ast_nodes import Program
from .errors import OmniError, OmniRuntimeError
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


def cmd_run(path: str, trace_arc: bool = False, program_args: list[str] | None = None) -> int:
    source = _read_source(path)
    try:
        program, positions = _parse(source, Path(path))
        TypeChecker().check_program(program, positions, source)
        Interpreter(track_arc=trace_arc, trace_arc=trace_arc, program_args=program_args).run_sync(program)
    except ExitSignal as exit_signal:
        return exit_signal.code
    except (OmniError, OmniRuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except BaseExceptionGroup as eg:
        leaf = _unwrap_exception_group(eg)
        if isinstance(leaf, ExitSignal):
            return leaf.code
        if isinstance(leaf, (OmniError, OmniRuntimeError)):
            print(str(leaf), file=sys.stderr)
            return 1
        raise
    return 0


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


def cmd_tokens(path: str) -> int:
    source = _read_source(path)
    try:
        for tok in tokenize(source):
            print(tok)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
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
        "--trace-arc", action="store_true", help="print simulated ARC retain/release/dealloc events (class instances only)"
    )
    run_p.add_argument(
        "program_args", nargs=argparse.REMAINDER, help="arguments passed to the Omni program, available via `args`"
    )

    check_p = sub.add_parser("check", help="type-check an Omni program without running it")
    check_p.add_argument("file")

    tokens_p = sub.add_parser("tokens", help="print the token stream for a file (debug)")
    tokens_p.add_argument("file")

    ast_p = sub.add_parser("ast", help="print the parsed AST for a file (debug)")
    ast_p.add_argument("file")

    args = parser.parse_args(argv)
    if args.command == "run":
        program_args = args.program_args
        if program_args and program_args[0] == "--":
            program_args = program_args[1:]
        return cmd_run(args.file, trace_arc=args.trace_arc, program_args=program_args)
    if args.command == "check":
        return cmd_check(args.file)
    if args.command == "tokens":
        return cmd_tokens(args.file)
    if args.command == "ast":
        return cmd_ast(args.file)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
