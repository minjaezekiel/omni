from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from . import ast_nodes as ast
from .ast_nodes import Program
from .errors import OmniError, OmniRuntimeError
from .infer import TypeChecker
from .lexer import read_source, tokenize
from .manifest import ManifestError
from .parser import Parser
from .tokens import TokenType

# **`interpreter` and `ffi` are imported where they are used, not here.**
# `interpreter` pulls in `asyncio` (27 ms of a 187 ms startup) and `ffi`
# pulls in `ctypes.util` (16 ms), and neither is touched by `check`,
# `lint`, `analyze`, `symbols`, `tokens` or `ast`. `llvm_codegen` was
# already lazy for the same reason; this extends that to everything a
# command does not need.
#
# It matters because of how these are called. `omni analyze` runs on
# **every keystroke** from the VS Code extension, so a module imported
# unconditionally is imported thousands of times a session. The real fix
# for that path is a long-running server rather than a faster start —
# see spec/13 and the roadmap — but not paying for `asyncio` in a linter
# is free.


def _read_source(path: str) -> str:
    try:
        return read_source(Path(path))
    except OSError as exc:
        raise SystemExit(f"error: cannot read '{path}': {exc.strerror}") from exc
    except OmniError as exc:
        raise SystemExit(str(exc)) from exc


def _load(source: str, file_path: Path | None = None) -> tuple[Program, Parser]:
    """Parse and splice, keeping the parser.

    The parser carries the side tables an import leaves behind — which
    names it bound, and which file each statement came from — and the
    last of those is what lets a type error inside a dependency be
    reported against the dependency instead of against whichever line of
    the entry file shares its number.
    """
    parser = Parser(tokenize(source), source, file_path=file_path)
    return parser.parse_program(), parser


def _parse(source: str, file_path: Path | None = None) -> tuple[Program, dict[int, tuple[int, int]]]:
    program, parser = _load(source, file_path)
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


# 512 MiB of C stack for the thread the program runs on.
# `sys.setrecursionlimit` below raises Python's *own* frame counter, but
# the real ceiling is the C stack that each `_eval`/`_exec`/`_call` frame
# sits on, and those are different numbers. Linux's default 8 MiB main
# stack runs out well before 50000 Python frames do, and running out of
# C stack is `Fatal Python error: Segmentation fault` — not a catchable
# `RecursionError`, so the handler below never gets to run and the
# process dies without a diagnostic. That is what CI saw on
# ubuntu/py3.11 while macOS, with a larger default stack, stayed clean:
# the limit was validated on one machine and was never a limit on the
# other. Raising both together is what makes 50000 an actual bound.
#
# A thread is the only portable way to ask for a bigger stack —
# `resource.setrlimit(RLIMIT_STACK)` cannot grow the stack of a thread
# that is already running, which the main thread always is.
_INTERPRETER_STACK_BYTES = 512 * 1024 * 1024


def _call_with_deep_stack(fn):
    """Run `fn()` on a thread with a stack sized for the recursion limit.

    Whatever `fn` raised is re-raised in the calling thread, so every
    `except` clause around the call site keeps working unchanged.
    """
    import threading

    box: dict[str, object] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["exc"] = exc

    previous = threading.stack_size()
    size = _INTERPRETER_STACK_BYTES
    while size >= 8 * 1024 * 1024:
        try:
            threading.stack_size(size)
            break
        except (ValueError, RuntimeError):
            # Not a multiple of the page size, or over this platform's
            # cap: halve and retry rather than give up on the first no.
            size //= 2
    else:
        # No larger stack available. Run inline, exactly as before.
        return fn()

    try:
        # daemon: on Ctrl-C the KeyboardInterrupt lands in *this* thread
        # and `join()` gives up, so a non-daemon worker would keep the
        # process alive until the program it is running finished on its
        # own — which is exactly what Ctrl-C was asking it not to do.
        worker = threading.Thread(target=target, name="omni-run", daemon=True)
        worker.start()
        worker.join()
    finally:
        try:
            threading.stack_size(previous)
        except (ValueError, RuntimeError):
            pass

    if "exc" in box:
        raise box["exc"]  # type: ignore[misc]
    return box.get("value")


def _native_backend_available() -> bool:
    """Whether this install can compile at all.

    `llvmlite` is an optional extra (`pip install omni[native]`), so a
    plain install has no native backend. `omni run` compiling by
    default must not turn that install's most basic command into an
    error: a missing *toolchain* is a fact about the machine, not a
    defect in the program, and the interpreter answers the question
    correctly -- just slower.

    This is not the same as a program the native backend cannot
    compile. That is a codegen gap, it gets a loud failure rather than
    a quiet fallback, and `--interpret` is the documented way past it.
    Falling back there would let a codegen regression ride in CI with
    nothing to show for it but a slower job.
    """
    from importlib.util import find_spec

    try:
        return find_spec("llvmlite") is not None
    except (ImportError, ValueError):
        return False


def run_backend(interpret: bool, trace_arc: bool, check_leaks: bool) -> str:
    """Which backend `omni run` will use, as a word.

    Split out and tested directly (`tests/test_toolchain.py`) because
    the whole correctness story of this repository rests on the two
    runtimes being *different*. If this ever answered "native" for the
    interpreted side, `verify.py` and `tests/two_runtimes.py` would
    compare the native backend against itself, pass every program, and
    detect nothing -- silently, and for as long as nobody looked.

    `--trace-arc` and `--check-leaks` are the tree-walker's own
    instruments (simulated ARC events, and its `alloc - free` ledger),
    so asking for either is asking for the interpreter.
    """
    return "interpreter" if (interpret or trace_arc or check_leaks) else "native"


def cmd_run(
    path: str,
    trace_arc: bool = False,
    check_leaks: bool = False,
    program_args: list[str] | None = None,
) -> int:
    # Deferred: `interpreter` pulls in `asyncio`, which `lint`, `check`
    # and `analyze` have no use for. See the note at the top of this
    # module.
    from .interpreter import ExitSignal, Interpreter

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
        program, parser = _load(source, Path(path))
        positions = parser.positions
        typed = TypeChecker().check_program(
            program, positions, source, owners=parser.statement_files
        )
        interpreter = Interpreter(
            track_arc=trace_arc, trace_arc=trace_arc, program_args=program_args, typed=typed
        )
        _call_with_deep_stack(lambda: interpreter.run_sync(program))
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


def _report_leaks(interpreter: "Interpreter") -> int:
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


def cmd_check(path: str, as_json: bool = False) -> int:
    source = _read_source(path)
    if as_json:
        # **Every error, not the first.** `collect_errors` is for
        # exactly this: a tool showing one squiggle at a time, and only
        # revealing the second once the first is fixed and saved, is the
        # difference between a language that feels supported and one
        # that does not. The human-readable path below is unchanged and
        # still stops at the first, because a compiler should.
        import json

        from .diagnostics import analyze, to_json

        diagnostics = analyze(source, Path(path), lint=False)
        print(json.dumps(to_json(diagnostics, Path(path))))
        return 1 if diagnostics else 0
    try:
        program, parser = _load(source, Path(path))
        TypeChecker().check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{path}: OK")
    return 0


def _compile_and_link(path: str, program: "Program", out_path: str) -> int:
    """Type-checked AST -> object file -> linked native binary.

    Shared by `omni build` and `omni exec`, which differ only in where
    the binary goes and whether it is then run. A second copy of this
    would be a second answer free to disagree with the first about
    link flags, which is the class of mistake this project avoids
    everywhere else.
    """
    import subprocess
    import tempfile

    try:
        from .llvm_codegen import LLVMCodegenError, compile_to_object
    except ImportError as exc:
        if "llvmlite" not in str(exc):
            raise
        print(
            "error: compiling to a native binary needs the native backend, which is an\n"
            "optional extra.\n"
            "  --> install it with:  pip install 'omnilang[native]'\n"
            "\n"
            "'omni run', 'omni check', 'omni lint' and 'omni analyze' do not need it.\n"
            "If pip cannot find a wheel for your platform (there is none for macOS\n"
            "x86_64), see interpreter/pyproject.toml for building llvmlite against a\n"
            "local LLVM 22.",
            file=sys.stderr,
        )
        return 1

    try:
        object_bytes = compile_to_object(program, module_name=Path(path).stem)
    except LLVMCodegenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(object_bytes)
        object_path = f.name
    try:
        # M38 — one `-l` per library named by an `extern def`. `"libm"`
        # is the source spelling and `-lm` is the linker's, which is the
        # same transformation `ctypes.util.find_library` performs for
        # `omni run` (omnilang/ffi.py) — both runtimes resolve the same
        # library from the same declaration.
        from .ffi import link_flags
        from .linker import LinkerNotFound, link

        result = link(object_path, out_path, link_flags(program))
    except LinkerNotFound as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        Path(object_path).unlink(missing_ok=True)

    if result.returncode != 0:
        print("error: linking failed:", file=sys.stderr)
        # Windows reports a linker that could not even start (a missing
        # DLL, say) only through its exit code.
        detail = result.stderr.strip() or f"the linker exited with code {result.returncode:#x}"
        print(detail, file=sys.stderr)
        return 1
    return 0


def cmd_exec(path: str, program_args: list[str] | None = None) -> int:
    """Compile natively, then run it — what plain `omni run` now does.

    This was `omni exec`, a second verb that existed because flipping
    `omni run` would have pointed the differential oracle (ADR #1) at
    the native backend on both sides, where it would have passed
    everything and caught nothing. The fix for that is one explicit
    flag, not a second verb: `omni run --interpret` is the tree-walker,
    and it is what `verify.py` and `tests/two_runtimes.py` ask for by
    name.

    Two verbs for "execute this" cost more than the duplication. The
    choice between them is a *performance* choice the programmer cannot
    see and has no way to make correctly -- and measured on this
    machine, `examples/21_regex.om` takes 10.8s interpreted against
    2.9s compiled-and-run from cold, with no cache. The obvious verb
    was also the slow one, by almost 4x, with nothing gained.

    The binary goes to a temporary directory and is removed afterwards,
    because a command that silently drops an executable beside your
    source is a command that fills a directory with them. Use
    `omni build` when you want to keep it.

    **The program's exit status is this command's exit status**, and its
    arguments are forwarded, so `omni exec` is usable in a pipeline and
    in a shell conditional rather than only interactively.
    """
    import subprocess
    import tempfile

    source = _read_source(path)
    try:
        program, parser = _load(source, Path(path))
        TypeChecker().check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    from .linker import executable_path

    # Windows refuses to delete a program that something still has open,
    # and a virus scanner often does for a moment after it exits. Leaving
    # one temporary file behind is better than turning a program that
    # ran correctly into a traceback.
    with tempfile.TemporaryDirectory(prefix="omni-exec-", ignore_cleanup_errors=True) as workspace:
        binary = executable_path(str(Path(workspace) / Path(path).stem))
        status = _compile_and_link(path, program, binary)
        if status != 0:
            return status
        # `check=False` and the child's own status returned: a program
        # that exits 3 must make this exit 3, and one that is killed by
        # a signal must not look like a clean exit. Python reports a
        # signal as a negative returncode, which shells render as
        # 128 + N.
        completed = subprocess.run([binary, *(program_args or [])], check=False)
        if completed.returncode < 0:
            return 128 - completed.returncode
        return completed.returncode


def _om_files(target: str) -> "list[Path] | None":
    """The `.om` files a command was pointed at, file or directory.

    None, having said why, when the path does not exist -- a typo'd
    directory would otherwise look like a tree with no tests in it,
    and report success.
    """
    candidate = Path(target)
    if candidate.is_dir():
        return sorted(candidate.rglob("*.om"))
    if not candidate.exists():
        print(f"error: no such file or directory: {target}", file=sys.stderr)
        return None
    return [candidate]


def _tests_in(source: str, path: Path) -> "list[tuple[str, str]]":
    """Every `test "..." { }` block in one file, as (function, name).

    Parsed with `parse_module`, deliberately **not** with the spliced
    `Program` the driver is built from. Splicing rebuilds statements
    to scope them to their module, so the `FunctionDecl` in the
    spliced program is a different object and `test_names`, which is
    keyed by identity, no longer finds it -- `omni test` reported "no
    tests found" for any file with an `import` in it.

    Matching up by *name* across the two parses is exact: the
    synthesized `<test N>` is numbered per file, and only statements
    from *imported* modules get a module prefix. So this finds the
    tests belonging to the file it was pointed at, and not the ones
    belonging to that file's dependencies -- which is right, since a
    directory walk covers those on their own terms.
    """
    parser = Parser(tokenize(source), source, file_path=path)
    module = parser.parse_module()
    return [
        (stmt.name, parser.test_names[id(stmt)])
        for stmt in module.statements
        if isinstance(stmt, ast.FunctionDecl) and id(stmt) in parser.test_names
    ]


def _test_dispatcher(tests: "list[tuple[str, str]]") -> "list[ast.Stmt]":
    """`if args[0] == "0" { <test 0>() } ...`, built as AST.

    One binary that can run any single test, selected by argument, so
    the file is compiled **once** and then run once per test. Per-test
    isolation is not a luxury here: a failed `assert` ends the process
    in both runtimes, so a single run could only ever report the first
    failure, and "one test failed, the rest unknown" is the least
    useful thing a test runner can say.
    """
    selector = ast.IndexExpr(ast.Identifier("args"), ast.IntLiteral(0))
    out: list[ast.Stmt] = []
    for index, (function_name, _) in enumerate(tests):
        out.append(
            ast.IfStmt(
                ast.BinaryExpr("==", selector, ast.StringLiteral(str(index))),
                ast.Block((ast.ExprStmt(ast.CallExpr(ast.Identifier(function_name), ())),)),
                None,
            )
        )
    return out


def cmd_test(target: str, interpret: bool = False) -> int:
    """`omni test file.om` / `omni test dir/` — run every `test` block.

    A separate verb from `omni run` on purpose. `run`, `exec` and
    `build` all answered "execute this program" and differed only in
    how fast, which is a choice a programmer cannot see and should
    never have been asked to make -- they are one verb now. "What is
    broken in this tree?" is a different question, and answering it
    because a file happens to contain a `test` block would be guessing
    at intent rather than resolving it. A file may legitimately have
    both.
    """
    import subprocess
    import tempfile

    paths = _om_files(target)
    if paths is None:
        return 1

    total_failed = 0
    total_ran = 0
    for path in paths:
        source = _read_source(str(path))
        try:
            program, parser = _load(source, path)
            TypeChecker().check_program(
                program, parser.positions, source, owners=parser.statement_files
            )
        except OmniError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        tests = _tests_in(source, path)
        if not tests:
            continue
        print(f"{path}: {len(tests)} test(s)")
        total_ran += len(tests)

        driver = ast.Program(tuple(program.statements) + tuple(_test_dispatcher(tests)))
        if interpret or not _native_backend_available():
            failed = _run_tests_interpreted(driver, tests)
        else:
            with tempfile.TemporaryDirectory(
                prefix="omni-test-", ignore_cleanup_errors=True
            ) as workspace:
                from .linker import executable_path

                binary = executable_path(str(Path(workspace) / path.stem))
                if _compile_and_link(str(path), driver, binary) != 0:
                    return 1
                failed = _run_tests_native(binary, tests, subprocess)
        total_failed += failed

    if total_ran == 0:
        print("no tests found", file=sys.stderr)
        return 0
    print(f"\n{total_ran - total_failed} passed, {total_failed} failed")
    return 1 if total_failed else 0


def _report(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok and detail:
        for line in detail.strip().splitlines():
            print(f"        {line}")


def _run_tests_native(binary: str, tests, subprocess) -> int:
    """One process per test, so every failure is reported, not just the
    first. The compile happened once, so this costs a process spawn."""
    failed = 0
    for index, (_, name) in enumerate(tests):
        done = subprocess.run(
            [binary, str(index)], capture_output=True, text=True, input=""
        )
        ok = done.returncode == 0
        failed += not ok
        _report(name, ok, done.stderr or done.stdout)
    return failed


def _run_tests_interpreted(driver: "Program", tests) -> int:
    """The same, in process: the tree-walker raises on a failed
    assertion rather than ending the process, so each one is caught
    here instead of costing a subprocess."""
    from .interpreter import ExitSignal, Interpreter

    failed = 0
    for index, (_, name) in enumerate(tests):
        try:
            interpreter = Interpreter(program_args=[str(index)])
            _call_with_deep_stack(lambda: interpreter.run_sync(driver))
            ok, detail = True, ""
        except (OmniError, OmniRuntimeError) as exc:
            ok, detail = False, str(exc)
        except ExitSignal as exit_signal:
            ok = exit_signal.code == 0
            detail = f"exited with code {exit_signal.code}"
        except BaseExceptionGroup as group:
            leaf = _unwrap_exception_group(group)
            ok, detail = False, str(leaf)
        failed += not ok
        _report(name, ok, detail)
    return failed


def cmd_lsp() -> int:
    """`omni lsp` — the language server, on stdin/stdout.

    Every answer it gives comes from a module the CLI already uses, so
    an editor cannot disagree with `omni check` or `omni fmt`. See
    `omnilang/lsp.py`.
    """
    from .lsp import serve

    return serve()


def cmd_analyze(path: str) -> int:
    """`omni analyze file.om` — every diagnostic, as LSP JSON.

    The command an editor runs. Errors *and* warnings in one pass, so a
    save costs one process rather than two, and shaped as an LSP
    `PublishDiagnosticsParams` so the payload is already right for any
    editor and cannot drift from what `omni lsp` would send.

    Always exits 0, even on a file full of errors: the analysis
    succeeded, and the diagnostics are the *result*. A tool that had to
    distinguish "the file has errors" from "omni failed to run" by exit
    code could not, which is why the JSON carries it instead.
    """
    import json

    from .diagnostics import analyze, to_json

    source = _read_source(path)
    diagnostics = analyze(source, Path(path))
    print(json.dumps(to_json(diagnostics, Path(path), source), indent=None))
    return 0


def cmd_symbols(path: str) -> int:
    """`omni symbols file.om` — the file's top-level declarations, as
    JSON, for an editor's outline and go-to-symbol.

    Built from the real parser rather than from a regex over the text,
    so it agrees with the language by construction: a `def` inside a
    string literal is not a symbol, and a method is nested under its
    class because the AST says so.

    **Parsed, not loaded.** An outline is about the open document, so
    this uses `parse_module`, which records imports without following
    them. A three-line file that imported `std/regex.om` used to return
    57 symbols — the library's 56 declarations and one of yours — each
    positioned against a line number in a different file, so an editor
    rendered 56 entries pointing at nothing. It also means this reads
    one file instead of a dependency graph, on a command an editor runs
    on every keystroke.
    """
    import json

    from .symbols import document_symbols

    source = _read_source(path)
    try:
        parser = Parser(tokenize(source), source, file_path=Path(path))
        module = parser.parse_module()
    except OmniError:
        # An editor asks for symbols on every keystroke, including the
        # ones mid-token. An empty outline is the right answer for a
        # file that does not parse — the diagnostics say why.
        print(json.dumps([]))
        return 0
    print(
        json.dumps(
            document_symbols(Program(module.statements), parser.positions)
        )
    )
    return 0


def cmd_fmt(paths: list[str], *, check: bool = False, to_stdout: bool = False) -> int:
    """`omni fmt file.om ...` — one way to write an Omni program.

    Rewrites each file in place. `--check` writes nothing and exits 1 if
    anything would change, which is the form a CI job gates on;
    `--stdout` prints the result instead, for an editor's format-on-save
    that wants the text rather than a file write.

    A directory argument is walked for `.om` files, so `omni fmt .` is
    the whole project.

    **A file that does not parse is left alone** and reported. There is
    no AST to print otherwise, and guessing at a half-written file is
    how a formatter loses someone's work.
    """
    from .fmt import format_source

    targets: list[Path] = []
    for raw in paths:
        found = _om_files(raw)
        if found is None:
            return 1
        targets.extend(found)

    changed, failed = [], []
    for target in targets:
        try:
            source = _read_source(str(target))
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            failed.append(target)
            continue
        try:
            formatted = format_source(source, target)
        except (OmniError, OmniRuntimeError) as exc:
            print(f"{target}: not formatted — it does not parse", file=sys.stderr)
            print(str(exc), file=sys.stderr)
            failed.append(target)
            continue
        if to_stdout:
            sys.stdout.write(formatted)
            continue
        if formatted != source:
            changed.append(target)
            if not check:
                target.write_text(formatted, encoding="utf-8")

    # Report before returning, even when something failed to parse: a
    # run that hid the rest of its findings because one file was
    # unparseable would make `omni fmt --check .` useless on a tree
    # that contains a deliberate error fixture.
    if not to_stdout:
        verb = "would reformat" if check else "reformatted"
        for target in changed:
            print(f"{verb} {target}")
        if check and changed:
            print(f"{len(changed)} file(s) would be reformatted", file=sys.stderr)
    if failed:
        print(f"{len(failed)} file(s) could not be parsed", file=sys.stderr)
        return 1
    return 1 if (check and changed) else 0


def cmd_lint(
    path: str, as_json: bool = False, audit_shared_containers: bool = False
) -> int:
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

    `--audit-shared-containers` turns on one extra rule that is **off by
    default on purpose**, and the reason is the gate above. A value type
    holding an `Array` or `Map` shares that container with every copy of
    itself (ADR #66), which is real and surprising — but whether a given
    copy is a *bug* depends on whether anything later writes through the
    container, which needs aliasing analysis a linter does not have.
    Measured on this repository: 47 copy sites, essentially all of them
    benign table-building. A rule that fires 47 times on working code
    cannot gate CI and would simply be switched off, so it is an audit
    you ask for rather than a warning you receive.
    """
    import json

    from .diagnostics import to_json
    from .lint import class_info_from, lint_program

    source = _read_source(path)
    try:
        parser = Parser(tokenize(source), source, file_path=Path(path))
        program = parser.parse_program()
    except OmniError as exc:
        if as_json:
            from .diagnostics import analyze

            print(json.dumps(to_json(analyze(source, Path(path), lint=False), Path(path))))
            return 1
        print(str(exc), file=sys.stderr)
        return 1

    # This file's own statements. Linting the spliced program reported a
    # warning about an imported module at *this* file's name and line
    # number — and with its source line, which for a short file is often
    # blank because the line does not exist. `omni lint` is also how CI
    # gates the corpus file by file, so a warning has to belong to the
    # file it names.
    # **A type check is attempted, not required.** The docstring above
    # promises this works on code mid-edit, and it still does: one rule
    # (`shared-container-in-value-type`) cannot be answered without
    # knowing an expression's type, so the check is tried and that rule
    # runs only if it succeeded. Every other rule reports either way,
    # which is the behaviour the docstring is about.
    checker = None
    try:
        from .infer import TypeChecker

        checker = TypeChecker()
        checker.check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except Exception:
        checker = None

    diagnostics = lint_program(
        Program(parser.own_statements),
        source,
        parser.positions,
        parser.imports,
        filename=path,
        class_info=class_info_from(checker) if audit_shared_containers else None,
    )
    if as_json:
        print(json.dumps(to_json(diagnostics, Path(path))))
        return 1 if diagnostics else 0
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


def cmd_flatten(path: str) -> int:
    """`omni flatten file.om` — the whole program as one source file.

    Every module's source, dependencies first, with the import
    statements removed. Exists because something else was already doing
    this: `compiler/bootstrap.sh` concatenated omnic's four files in a
    hand-maintained order and stripped their imports with a `grep -v`
    over the text, because the self-hosted parser does not splice
    imports at all (spec/10-self-hosting.md).

    That was a second, independent answer to two questions the compiler
    already answers — what an import is, and what order modules come in
    — and it had drifted: the pattern matched `import "./x.om"` and not
    `from "./x.om" import a`, so a from-import would have survived into
    a file handed to a parser that cannot splice it. The order was a
    literal list in the shell script, which is a dependency graph
    maintained by hand.

    Here, both answers come from the loader: the order is the one the
    import graph produces, and the lines removed are exactly the ones
    the parser consumed for each import.
    """
    from .loader import source_without_imports

    source = _read_source(path)
    try:
        _program, parser = _load(source, Path(path))
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # **A module-qualified reference has to become the bare name.**
    # `import geo` and `import "./x.om" as g` bind one name, and the
    # code that follows says `geo.area(...)`. Flattening removes the
    # import, so the prefix has nothing left to refer to; printing it
    # unchanged produced a program that does not compile, silently, with
    # a name error further down.
    #
    # Which `g.x` is a module path and which is a field access on a
    # local `g` is a scope question, and `resolve.py` is the one
    # implementation of it in this compiler. So the rewrite is driven by
    # what resolution *recorded* (`parser.module_paths`) rather than by
    # a second pass over the tokens — see `Resolver._record_module_path`.
    try:
        modules = _rewrite_module_paths(parser)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    chunks = [source_without_imports(module) for module in modules]
    flattened = "\n".join(chunks)
    # A flattened file that still contains an import would be handed to a
    # parser that cannot resolve one. Cheap to check, and the failure it
    # prevents is a confusing parse error in generated code.
    for number, line in enumerate(flattened.splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith(("import ", "from \"")):
            print(
                f"error: flattening left an import at line {number}: {stripped}",
                file=sys.stderr,
            )
            return 1
    # **A rewritten program is verified; a copied one needs no proof.**
    # With no module paths the output is the input files concatenated,
    # and they already parsed and resolved as a program — there is
    # nothing a check could find. With rewrites, the whole claim is that
    # the edited text means what the original did, so it is type-checked
    # before it is printed. That turns "silently broken output" into a
    # loud failure, which is the property the old code did not have.
    if parser.module_paths:
        try:
            checked, checked_parser = _load(flattened, None)
            TypeChecker().check_program(checked, checked_parser.positions, flattened)
        except OmniError as exc:
            print(
                f"error: flattening produced a program that does not compile. "
                f"This is a bug in `omni flatten`, not in your program — the "
                f"original compiles.\n{exc}",
                file=sys.stderr,
            )
            return 1
    print(flattened)
    return 0


def _rewrite_module_paths(parser: Parser) -> list:
    """Every module, with `alias.name` rewritten to `name` in its source.

    Returns `parser.modules` unchanged when the program has no module
    paths, which is every program `compiler/bootstrap.sh` flattens — so
    the proven path stays byte-identical and pays nothing.
    """
    import dataclasses

    if not parser.module_paths:
        return list(parser.modules)
    _refuse_collisions(parser)
    edits: dict[object, list] = {}
    for path in parser.module_paths:
        edits.setdefault(path.owner, []).append(path)
    return [
        dataclasses.replace(module, source=_rewrite_source(module, edits[module.path]))
        if module.path in edits
        else module
        for module in parser.modules
    ]


def _refuse_collisions(parser: Parser) -> None:
    """Refuse when two modules declare the same name.

    Qualification is exactly what lets two packages each declare
    `parse`: they become different symbols (spec/14). One flat file
    cannot hold both, and renaming one would mean printing the program
    from the AST rather than from its source — which is `omni fmt`, a
    separate tool that does not exist yet.

    Refused with both modules named, rather than left for the
    type-check below to report as a duplicate declaration, because this
    message can say which import caused it.
    """
    from .resolve import module_symbols

    declared: dict[str, object] = {}
    for module in parser.modules:
        for name in module_symbols(module.statements, ""):
            first = declared.setdefault(name, module.path)
            if first is not module.path:
                raise OmniError(
                    f"cannot flatten: '{name}' is declared in both "
                    f"{_describe(first)} and {_describe(module.path)}. Qualified "
                    f"imports let both exist in one program; one flat file cannot "
                    f"hold two declarations of one name. Rename one of them.",
                    0,
                    1,
                )


def _describe(path: object) -> str:
    return "the entry file" if path is None else str(path)


def _rewrite_source(module, paths: list) -> str:
    """`module.source` with each recorded `alias.name` cut down to `name`.

    The span is found in the **token stream**, not by matching text: a
    recorded position identifies the `alias` token, and the two tokens
    after it are the `.` and the name. So a `g.area` inside a string or
    a comment cannot be touched, and `g . area` across whitespace or a
    line break is the same edit as `g.area`.

    Edits are applied last-first so that an earlier one cannot move a
    later one's position.
    """
    lines = module.source.splitlines()
    tokens = tokenize(module.source)
    starts = {(tok.line, tok.column): index for index, tok in enumerate(tokens)}
    spans = []
    for path in paths:
        index = starts.get((path.line, path.column))
        # Each of these would mean the recorded position does not
        # describe the token stream, which can only happen if the parser
        # and this function disagree about what a member chain is.
        assert index is not None, f"no token at {path.line}:{path.column}"
        # Three tokens for `g.area`, five for `os.path.join` — M49's
        # re-exported submodule. The recorded position is the first
        # token either way, and the replacement is the final name, so
        # the only difference is how far the span reaches.
        if path.extra is None:
            alias, dot, name = tokens[index : index + 3]
            middle_ok = True
        else:
            alias, dot, middle, dot2, name = tokens[index : index + 5]
            middle_ok = (
                middle.lexeme == path.extra and dot2.type is TokenType.DOT
            )
        assert alias.lexeme == path.alias, (alias.lexeme, path.alias)
        assert dot.type is TokenType.DOT, dot.type
        assert middle_ok, path.extra
        assert name.lexeme == path.name, (name.lexeme, path.name)
        spans.append(
            (
                (alias.line, alias.column),
                (name.line, name.column + len(name.lexeme)),
                path.name,
            )
        )
    for (start_line, start_col), (end_line, end_col), replacement in sorted(
        spans, reverse=True
    ):
        head = lines[start_line - 1][: start_col - 1]
        tail = lines[end_line - 1][end_col - 1 :]
        lines[start_line - 1 : end_line] = [head + replacement + tail]
    return "\n".join(lines)


def cmd_tokens(path: str) -> int:
    source = _read_source(path)
    try:
        for tok in tokenize(source):
            print(tok)
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _default_output(path: str) -> str:
    """Where `omni build file.om` puts its binary when not told.

    The source's stem, beside the source — `rustc file.rs` producing
    `./file`. Making `-o` mandatory meant the shortest path from source
    to a running program was two commands and an invented filename;
    this is the one-command version, and `omni exec` below is the
    no-filename version.

    A `.om` file whose stem would collide with itself cannot happen
    (the extension is always stripped), but a file *named* `omni` would
    produce a binary named `omni`, which is fine and is what every
    other compiler does.
    """
    from .linker import executable_path

    source = Path(path)
    return executable_path(str(source.with_suffix("")))


def cmd_build(path: str, out_path: str | None = None) -> int:
    """Phase C, M19: type-check, then compile to a real native binary
    via the LLVM backend (`llvm_codegen.py`) — `llvmlite` is imported
    lazily here, not at module load, so `run`/`check`/`tokens`/`ast`
    keep working even on a setup that never installed the native
    toolchain (see interpreter/pyproject.toml's llvmlite comment)."""
    out_path = out_path or _default_output(path)
    source = _read_source(path)
    try:
        program, parser = _load(source, Path(path))
        TypeChecker().check_program(
            program, parser.positions, source, owners=parser.statement_files
        )
    except OmniError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    status = _compile_and_link(path, program, out_path)
    if status != 0:
        return status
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


def _use_portable_output() -> None:
    """Write UTF-8 with bare newlines on Windows, as everywhere else.

    Python's defaults there are the machine's legacy code page whenever
    output is piped — which cannot represent most of Unicode — and
    `\\r\\n`. A compiled program writes the String's own bytes, and the
    two runtimes have to agree byte for byte.
    """
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors=stream.errors, newline="\n")


def main(argv: list[str] | None = None) -> int:
    _use_portable_output()
    parser = argparse.ArgumentParser(prog="omni")
    parser.add_argument("--version", action="version", version=f"omni {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser(
        "run", help="type-check, compile, and run an Omni program"
    )
    run_p.add_argument("file")
    run_p.add_argument(
        "--interpret",
        action="store_true",
        help="run on the reference tree-walking interpreter instead of compiling"
        " (slower; the other half of the differential oracle)",
    )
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

    check_p.add_argument(
        "--json", action="store_true", help="emit every error as LSP JSON (for editors and CI)"
    )

    fmt_p = sub.add_parser(
        "fmt", help="rewrite Omni source in the standard style (in place)"
    )
    fmt_p.add_argument("file", nargs="+", help="files, or directories to walk for .om")
    fmt_p.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 if any file would change (for CI)",
    )
    fmt_p.add_argument(
        "--stdout",
        action="store_true",
        help="print the formatted source instead of rewriting the file",
    )

    lint_p = sub.add_parser(
        "lint",
        help="report legal-but-probably-wrong code (unused bindings, unreachable code, shadowing)",
    )
    lint_p.add_argument("file")
    lint_p.add_argument(
        "--json", action="store_true", help="emit findings as LSP JSON (for editors and CI)"
    )
    lint_p.add_argument(
        "--audit-shared-containers",
        action="store_true",
        help=(
            "also report every copy of a value type that shares an Array or "
            "Map field with the original (off by default: correct, but only a "
            "human can tell a hazard from an intended cache)"
        ),
    )

    exec_p = sub.add_parser(
        "exec",
        help="deprecated alias for `run` — it is what `run` does now",
    )
    exec_p.add_argument("file")
    exec_p.add_argument(
        "program_args",
        nargs=argparse.REMAINDER,
        help="arguments passed to the Omni program, available via `args`",
    )

    test_p = sub.add_parser(
        "test", help="run every `test` block in a file or directory"
    )
    test_p.add_argument("file")
    test_p.add_argument(
        "--interpret",
        action="store_true",
        help="run the tests on the reference tree-walking interpreter",
    )

    sub.add_parser(
        "lsp",
        help="run the language server on stdin/stdout (what an editor starts)",
    )

    analyze_p = sub.add_parser(
        "analyze",
        help="every error and warning as LSP JSON, in one pass — the command an editor runs",
    )
    analyze_p.add_argument("file")

    symbols_p = sub.add_parser(
        "symbols", help="the file's declarations as JSON, for an editor's outline"
    )
    symbols_p.add_argument("file")

    build_p = sub.add_parser(
        "build",
        help="type-check, then compile to a native binary without running it",
    )
    build_p.add_argument("file")
    build_p.add_argument(
        "-o",
        dest="out",
        help="output binary path (default: the source's name without '.om', beside it)",
    )

    flatten_p = sub.add_parser(
        "flatten",
        help="print the whole program as one source file, with imports resolved away",
    )
    flatten_p.add_argument("file")
    tokens_p = sub.add_parser("tokens", help="print the token stream for a file (debug)")
    tokens_p.add_argument("file")

    ast_p = sub.add_parser("ast", help="print the parsed AST for a file (debug)")
    ast_p.add_argument("file")

    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except ManifestError as error:
        # A broken `omni.toml` is not a program error and has no line in
        # any `.om` file, so it is caught once here rather than added to
        # each command's `except OmniError`. Every command reads the
        # manifest, because that is where the package map comes from.
        print(f"error: {error}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "run":
        program_args = args.program_args
        if program_args and program_args[0] == "--":
            program_args = program_args[1:]
        backend = run_backend(args.interpret, args.trace_arc, args.check_leaks)
        if backend == "native" and not _native_backend_available():
            print(
                "note: no native backend in this install — running on the interpreter."
                '\n      `pip install "omni[native]"` to compile.',
                file=sys.stderr,
            )
            backend = "interpreter"
        if backend == "native":
            return cmd_exec(args.file, program_args)
        return cmd_run(
            args.file,
            trace_arc=args.trace_arc,
            check_leaks=args.check_leaks,
            program_args=program_args,
        )
    if args.command == "check":
        return cmd_check(args.file, as_json=args.json)
    if args.command == "fmt":
        return cmd_fmt(args.file, check=args.check, to_stdout=args.stdout)
    if args.command == "lint":
        return cmd_lint(
            args.file,
            as_json=args.json,
            audit_shared_containers=args.audit_shared_containers,
        )
    if args.command == "test":
        return cmd_test(args.file, interpret=args.interpret)
    if args.command == "lsp":
        return cmd_lsp()
    if args.command == "analyze":
        return cmd_analyze(args.file)
    if args.command == "symbols":
        return cmd_symbols(args.file)
    if args.command == "build":
        return cmd_build(args.file, args.out)
    if args.command == "exec":
        print(
            "note: `omni exec` is now what `omni run` does; this alias will be removed",
            file=sys.stderr,
        )
        forwarded = args.program_args
        if forwarded and forwarded[0] == "--":
            forwarded = forwarded[1:]
        return cmd_exec(args.file, forwarded)
    if args.command == "flatten":
        return cmd_flatten(args.file)
    if args.command == "tokens":
        return cmd_tokens(args.file)
    if args.command == "ast":
        return cmd_ast(args.file)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
