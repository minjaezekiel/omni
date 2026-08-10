from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
from typing import Any

from . import ast_nodes as ast
from .arc import ArcSimulator
from .builtins import BUILTINS, _INT_MAX, _INT_MIN, _map_has, float_remainder
from .errors import OmniRuntimeError
from .values import (
    BoundMethod,
    Environment,
    EnumInstance,
    ErrValue,
    ImmutableAssignment,
    NativeFunction,
    NoneValue,
    OkValue,
    OmniFunction,
    ClassInstance,
    SomeValue,
    TaskValue,
    UndefinedVariable,
    as_bytes,
    equals,
    from_bytes,
    repr_value,
    stringify,
)

#: Bound once at import so `_eval`'s per-expression pre-filter is a bare
#: set lookup rather than an attribute chain. See `ArcSimulator.MAYBE_HEAP`.
_MAYBE_HEAP = ArcSimulator.MAYBE_HEAP

# A placeholder CallExpr for map/filter/reduce's internal callback
# invocations — _call only uses `expr.callee.name` to name the callee in
# its "not callable" error, which can't trigger for an already-typed
# callback value.
_CALLBACK_CALL_EXPR = ast.CallExpr(ast.Identifier("<callback>"), ())

_COMPARISON_OPS = {
    "<": lambda a, b: a < b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    ">=": lambda a, b: a >= b,
}

# The task scope currently in effect, if any. A ContextVar (not a plain
# interpreter-instance stack) because asyncio.Task copies the context at
# creation time and further .set() calls only affect that task's own
# branch — a shared mutable stack would race across genuinely concurrent
# sibling tasks. See spec/06-concurrency.md.
_current_task_group: "contextvars.ContextVar[asyncio.TaskGroup | None]" = contextvars.ContextVar(
    "_current_task_group", default=None
)


def _write_raw_line(line: str) -> None:
    """`print(line)` for a line Python's text layer cannot encode.

    Only reachable for a String holding bytes that are not valid UTF-8,
    which `chars`/`substring`/`s[i]` can produce because an Omni String
    is a byte array. Goes through the underlying binary buffer when
    there is one, flushing either side so it cannot arrive out of order
    with ordinary `print`s; a captured stream without a `.buffer` (a
    test harness, mainly) gets the replacement-character rendering,
    which is what such a stream can represent.
    """
    import sys

    stream = sys.stdout
    raw = getattr(stream, "buffer", None)
    if raw is None:
        stream.write(line.encode("utf-8", "surrogateescape").decode("utf-8", "replace") + "\n")
        return
    stream.flush()
    raw.write(line.encode("utf-8", "surrogateescape") + b"\n")
    raw.flush()


class _Return(Exception):
    def __init__(self, value: Any):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _PropagateErr(Exception):
    """Raised by `expr?` on Err(e) — unwound at the nearest enclosing
    function call, which returns the ErrValue as its own result."""

    def __init__(self, err_value: ErrValue):
        self.err_value = err_value


class ExitSignal(Exception):
    """Raised by the `exit(code)` builtin (M16) — deliberately *not*
    caught anywhere in this file, unlike `_Return`/`_Break`/`_Continue`
    (each bounded to its nearest loop/function) — it needs to unwind past
    every function call, loop, and `asyncio.TaskGroup` boundary, all the
    way out of `run()`/`run_sync()`, to `cli.py`'s `cmd_run`, which uses
    `code` as the process's real exit code. Distinct from a panic:
    `panic()` is an unconditional, *uncatchable* runtime error (there is
    no `try`/`catch` in Omni, deliberately — see
    spec/07-error-handling.md); `exit()` is a *clean*, deliberate stop,
    with no error output, that a program reaches for on purpose."""

    def __init__(self, code: int):
        self.code = code


class Interpreter:
    def __init__(
        self, track_arc: bool = False, trace_arc: bool = False, program_args: list[str] | None = None
    ) -> None:
        self.globals = Environment()
        self.classes: dict[str, ast.ClassDecl] = {}
        self.traits: dict[str, ast.TraitDecl] = {}
        self.enums: dict[str, ast.EnumDecl] = {}
        # M15 — always on: `weak`/`unowned` fields need real refcount
        # bookkeeping to auto-nil / detect a dangling access, not just
        # `--trace-arc`'s debug printing, so ARC can no longer be fully
        # opt-in the way M8 originally shipped it. `trace_arc` still
        # controls only whether events are printed. See
        # spec/04-memory-model-arc.md.
        #
        # `track_arc` no longer gates the accounting either, but it does
        # ask for the human-readable `events` log, which is otherwise off
        # because building it is pure overhead on every retain and
        # release — and since temporaries joined the model, that is every
        # expression in the program.
        self.arc = ArcSimulator(trace=trace_arc, record=track_arc)
        self._install_builtins(program_args or [])
        # Snapshotted after the builtins and before the program runs, so
        # `_release_program_globals` can tell the program's own top-level
        # bindings (which ARC retained) from `args`/`print`/… (which it
        # never did).
        self._builtin_names = frozenset(self.globals.values)

    # -- builtins ---------------------------------------------------------
    # print/println/Ok/Err/none/args plus the pure-Python builtins.BUILTINS
    # table (push/pop/len/keys/values/has/remove/assert/panic/Some/
    # is_some/is_none/unwrap/read_file/write_file). map/filter/reduce live
    # here rather than in builtins.py because they need to call back into
    # the interpreter to invoke the caller-supplied function value.

    def _install_builtins(self, program_args: list[str]) -> None:
        def _print(*args: Any) -> None:
            line = " ".join(stringify(a) for a in args)
            try:
                print(line)
            except UnicodeEncodeError:
                # A String holding bytes that are not valid UTF-8.
                # Omni strings are byte arrays (spec/09), so `chars` and
                # `substring` can legitimately cut a multi-byte character
                # in half — the native backend does exactly that and
                # writes the halves — and `values.as_bytes` carries them
                # as surrogate escapes, which Python's text layer refuses
                # to encode. Written as raw bytes instead, so `omni run`
                # and a compiled binary put the same bytes on stdout.
                # Flushed on both sides so the two layers stay ordered.
                _write_raw_line(line)

        self.globals.define("print", NativeFunction("print", -1, _print), mutable=False)
        self.globals.define("println", NativeFunction("println", -1, _print), mutable=False)
        self.globals.define("Ok", NativeFunction("Ok", 1, lambda v: OkValue(v)), mutable=False)
        self.globals.define("Err", NativeFunction("Err", 1, lambda e: ErrValue(e)), mutable=False)
        self.globals.define("none", NoneValue(), mutable=False)
        # Command-line arguments passed after the program's own file path
        # (`omni run prog.om -- a b c` -> args == ["a", "b", "c"]) — a
        # plain Array<String> value, not a callable, since it's fixed for
        # the whole run. Needed so a self-hosted compiler (Phase B) can
        # receive its input/output file paths. See spec/09.
        self.globals.define("args", list(program_args), mutable=False)

        def _exit(code: Any) -> Any:
            # M16 — a clean, deliberate stop; distinct from `panic`, which
            # is unconditional and uncatchable but *not* how a program
            # ends itself on purpose with a real process exit code. See
            # ExitSignal's docstring for why this raises rather than
            # returning.
            if not isinstance(code, int) or isinstance(code, bool):
                raise OmniRuntimeError(f"'exit' expects an Int exit code, got {_type_name(code)}")
            raise ExitSignal(code)

        self.globals.define("exit", NativeFunction("exit", 1, _exit), mutable=False)

        for name, (arity, fn) in BUILTINS.items():
            self.globals.define(name, NativeFunction(name, arity, fn), mutable=False)

        async def _map(arr: Any, fn: Any) -> Any:
            if not isinstance(arr, list):
                raise OmniRuntimeError(f"'map' expects an Array, got {_type_name(arr)}")
            return [await self._call(fn, [item], _CALLBACK_CALL_EXPR) for item in arr]

        async def _filter(arr: Any, fn: Any) -> Any:
            if not isinstance(arr, list):
                raise OmniRuntimeError(f"'filter' expects an Array, got {_type_name(arr)}")
            result = []
            for item in arr:
                keep = await self._call(fn, [item], _CALLBACK_CALL_EXPR)
                if not isinstance(keep, bool):
                    raise OmniRuntimeError(f"'filter' callback must return a Bool, got {_type_name(keep)}")
                if keep:
                    result.append(item)
            return result

        async def _reduce(arr: Any, fn: Any, initial: Any) -> Any:
            if not isinstance(arr, list):
                raise OmniRuntimeError(f"'reduce' expects an Array, got {_type_name(arr)}")
            acc = initial
            for item in arr:
                acc = await self._call(fn, [acc, item], _CALLBACK_CALL_EXPR)
            return acc

        self.globals.define("map", NativeFunction("map", 2, _map), mutable=False)
        self.globals.define("filter", NativeFunction("filter", 2, _filter), mutable=False)
        self.globals.define("reduce", NativeFunction("reduce", 3, _reduce), mutable=False)

    # -- entry point --------------------------------------------------------

    def run_sync(self, program: ast.Program) -> None:
        """Sync bridge for callers (the CLI) that aren't already inside an
        event loop — the whole program runs inside a single `asyncio.run`."""
        asyncio.run(self.run(program))

    async def run(self, program: ast.Program) -> None:
        # Hoist top-level traits/classes/functions so declaration order at
        # module scope doesn't matter (a class may reference a trait, or a
        # function may call another function, declared later in the file).
        for stmt in program.statements:
            if isinstance(stmt, ast.TraitDecl):
                await self._exec_TraitDecl(stmt, self.globals)
        for stmt in program.statements:
            if isinstance(stmt, ast.EnumDecl):
                await self._exec(stmt, self.globals)
        for stmt in program.statements:
            if isinstance(stmt, (ast.ClassDecl, ast.FunctionDecl, ast.ExternFunctionDecl)):
                await self._exec(stmt, self.globals)

        try:
            for stmt in program.statements:
                await self._exec(stmt, self.globals)
        except _PropagateErr:
            raise OmniRuntimeError("'?' can only be used inside a function")
        finally:
            self._release_program_globals()

    def _release_program_globals(self) -> None:
        """Give back what the program's own top-level bindings hold, so
        that anything still alive afterwards is a genuine leak.

        Without this every program ends holding one live object per
        managed global and the leak report would need a per-program fudge
        factor — the same reason `main` tears its globals down in the
        native backend. Only the program's bindings: the builtins
        installed before it ran were never retained, and releasing them
        would count down something that was never counted up."""
        self.arc.snapshot()
        for name, value in list(self.globals.values.items()):
            if name not in self._builtin_names:
                self.arc.release(value, f"program exit, global '{name}'")

    # -- statements -----------------------------------------------------

    async def _exec(self, stmt: ast.Stmt, env: Environment) -> None:
        method = getattr(self, f"_exec_{type(stmt).__name__}", None)
        if method is None:
            raise OmniRuntimeError(f"cannot execute {type(stmt).__name__} yet")
        # A statement owns the temporaries it produces (spec/04). The
        # `finally` is the whole point: `return`, `break` and `continue`
        # are exceptions here, so every exit path unwinds through it and
        # the coverage invariant holds by construction rather than by
        # each construct remembering to release. The native backend has
        # no such mechanism and had to grow one — see ADR #33.
        self.arc.push_frame()
        try:
            await method(stmt, env)
        finally:
            self.arc.pop_frame()

    async def _exec_LetStmt(self, stmt: ast.LetStmt, env: Environment) -> None:
        value = _coerce_int_to_declared_float(await self._eval(stmt.value, env), stmt.type_annotation)
        if self.arc:
            self.arc.retain(value, f"bind let '{stmt.name}'")
        env.define(stmt.name, value, mutable=False)

    async def _exec_VarStmt(self, stmt: ast.VarStmt, env: Environment) -> None:
        value = _coerce_int_to_declared_float(await self._eval(stmt.value, env), stmt.type_annotation)
        if self.arc:
            self.arc.retain(value, f"bind var '{stmt.name}'")
        env.define(stmt.name, value, mutable=True)

    async def _exec_ExprStmt(self, stmt: ast.ExprStmt, env: Environment) -> None:
        await self._eval(stmt.expr, env)

    async def _exec_Block(self, stmt: ast.Block, env: Environment) -> None:
        # A value that escapes via `return` is released here like anything
        # else, then re-retained fresh wherever the caller binds it — see
        # spec/04-memory-model-arc.md for why that's correct (not a leak or
        # a premature free) despite the transient dip to zero it can show
        # in a --trace-arc log.
        block_env = Environment(env)
        try:
            for inner in stmt.statements:
                await self._exec(inner, block_env)
        finally:
            if self.arc:
                self.arc.release_many(block_env.values.values(), reason="block scope exit")

    async def _exec_IfStmt(self, stmt: ast.IfStmt, env: Environment) -> None:
        if _truthy(await self._eval(stmt.condition, env)):
            await self._exec(stmt.then_block, env)
        elif stmt.else_block is not None:
            await self._exec(stmt.else_block, env)

    async def _exec_ReturnStmt(self, stmt: ast.ReturnStmt, env: Environment) -> None:
        value = await self._eval(stmt.value, env) if stmt.value is not None else None
        # **+1 returned, no release.** Taken here, before the exception
        # unwinds anything, which is what makes `return Node { ... }`
        # correct: the fresh instance is this statement's temporary and
        # its frame is about to release it. The extra reference is the
        # one the caller receives. Exactly the backend's `_as_owned`
        # followed by an unwind that keeps the returned value (ADR #33).
        self.arc.retain(value, "return value handed to caller")
        raise _Return(value)

    async def _exec_WhileStmt(self, stmt: ast.WhileStmt, env: Environment) -> None:
        while _truthy(await self._eval(stmt.condition, env)):
            try:
                await self._exec(stmt.body, env)
            except _Break:
                break
            except _Continue:
                continue

    async def _exec_ForStmt(self, stmt: ast.ForStmt, env: Environment) -> None:
        iterable = await self._eval(stmt.iterable, env)
        for item in _iterate(iterable):
            loop_env = Environment(env)
            loop_env.define(stmt.var_name, item, mutable=True)
            if self.arc:
                self.arc.retain(item, f"bind loop var '{stmt.var_name}'")
            try:
                await self._exec(stmt.body, loop_env)
            except _Break:
                if self.arc:
                    self.arc.release(item, "loop iteration exit (break)")
                break
            except _Continue:
                if self.arc:
                    self.arc.release(item, "loop iteration exit (continue)")
                continue
            if self.arc:
                self.arc.release(item, "loop iteration exit")

    async def _exec_BreakStmt(self, stmt: ast.BreakStmt, env: Environment) -> None:
        raise _Break()

    async def _exec_ContinueStmt(self, stmt: ast.ContinueStmt, env: Environment) -> None:
        raise _Continue()

    async def _exec_FunctionDecl(self, stmt: ast.FunctionDecl, env: Environment) -> None:
        env.define(stmt.name, OmniFunction(stmt, env), mutable=False)

    async def _exec_ClassDecl(self, stmt: ast.ClassDecl, env: Environment) -> None:
        if stmt.trait_name is not None and stmt.trait_name not in self.traits:
            raise OmniRuntimeError(
                f"class '{stmt.name}' declares conformance to unknown trait '{stmt.trait_name}'"
            )
        self.classes[stmt.name] = stmt
        for f in stmt.fields:  # M15
            if f.weak or f.unowned:
                self.arc.mark_non_owning(stmt.name, f.name)

    async def _exec_ExternFunctionDecl(self, stmt: ast.ExternFunctionDecl, env: Environment) -> None:
        """M18 — registers the name so calls resolve (and get a clear,
        deliberate runtime error) rather than "undefined variable". There
        is no Omni body to run in its place — unlike `compute(gpu)`,
        which still executes as ordinary Omni code, an extern declaration
        genuinely cannot do anything at all until Phase C's native
        codegen exists to link against the real library."""

        def _unavailable(*args: Any) -> Any:
            raise OmniRuntimeError(
                f"'{stmt.name}' is an extern function (from \"{stmt.lib}\") — FFI calls aren't "
                f"linkable yet; Phase A/B have no native codegen to link against (see Phase C)"
            )

        env.define(stmt.name, NativeFunction(stmt.name, len(stmt.params), _unavailable), mutable=False)

    def _field_kind(self, class_name: str, field_name: str) -> str | None:
        """"weak"/"unowned"/None for a class field — M15. Consulted at
        both construction and assignment time to decide whether to retain
        normally, weakly (no refcount, auto-nil on target dealloc), or
        not at all (no refcount, dangling-read checked instead)."""
        class_def = self.classes.get(class_name)
        if class_def is None:
            return None
        for f in class_def.fields:
            if f.name == field_name:
                if f.weak:
                    return "weak"
                if f.unowned:
                    return "unowned"
                return None
        return None

    def _field_type_annotation(self, class_name: str, field_name: str) -> ast.TypeExpr | None:
        """A field's declared type — consulted at both construction
        (`_eval_ClassLiteral`) and assignment (`_eval_AssignExpr`'s
        MemberExpr branch) so `self.x = 5` on a declared-`Float` field
        gets the same Int-to-Float runtime widening `let`/`var`/params/
        returns already get (see `_coerce_int_to_declared_float`)."""
        class_def = self.classes.get(class_name)
        if class_def is None:
            return None
        for f in class_def.fields:
            if f.name == field_name:
                return f.type_annotation
        return None

    async def _exec_TraitDecl(self, stmt: ast.TraitDecl, env: Environment) -> None:
        self.traits[stmt.name] = stmt

    async def _exec_EnumDecl(self, stmt: ast.EnumDecl, env: Environment) -> None:
        """Registers each variant as a global name — a payload-carrying
        variant becomes a small NativeFunction constructor (arity = its
        field count); a payload-less variant is bound directly as a
        singleton EnumInstance value, the same way `none` is. M13."""
        self.enums[stmt.name] = stmt
        for v in stmt.variants:
            if v.fields:
                env.define(
                    v.name,
                    NativeFunction(v.name, len(v.fields), _enum_constructor(stmt.name, v.name)),
                    mutable=False,
                )
            else:
                env.define(v.name, EnumInstance(stmt.name, v.name, ()), mutable=False)

    async def _exec_MatchStmt(self, stmt: ast.MatchStmt, env: Environment) -> None:
        subject = await self._eval(stmt.subject, env)
        for arm in stmt.arms:
            bindings = _match_pattern(arm.pattern, subject)
            if bindings is None:
                continue
            arm_env = Environment(env)
            for name, value in bindings.items():
                arm_env.define(name, value, mutable=True)
                if self.arc:
                    self.arc.retain(value, f"bind match pattern '{name}'")
            try:
                await self._exec(arm.body, arm_env)
            finally:
                if self.arc:
                    self.arc.release_many(arm_env.values.values(), reason="match arm scope exit")
            return
        # Unreachable when the type checker's exhaustiveness check ran
        # (every 'match' either covers all variants or has an 'else'
        # arm) — only reachable if the subject's type was AnyType, which
        # bypasses that check. See spec/03-types-and-inference.md.
        raise OmniRuntimeError("no 'match' arm matched this value, and no 'else' arm was provided")

    # -- expressions ------------------------------------------------------

    async def _eval(self, expr: ast.Expr, env: Environment) -> Any:
        method = getattr(self, f"_eval_{type(expr).__name__}", None)
        if method is None:
            raise OmniRuntimeError(f"cannot evaluate {type(expr).__name__} yet")
        value = await method(expr, env)
        if type(value) in _MAYBE_HEAP:
            self.arc.account_fresh(value)
        return value

    async def _eval_IntLiteral(self, expr: ast.IntLiteral, env: Environment) -> Any:
        return expr.value

    async def _eval_FloatLiteral(self, expr: ast.FloatLiteral, env: Environment) -> Any:
        return expr.value

    async def _eval_StringLiteral(self, expr: ast.StringLiteral, env: Environment) -> Any:
        return expr.value

    async def _eval_InterpolatedStringExpr(self, expr: ast.InterpolatedStringExpr, env: Environment) -> Any:
        pieces: list[str] = []
        for part in expr.parts:
            value = await self._eval(part, env)
            pieces.append(value if isinstance(part, ast.StringLiteral) else stringify(value))
        return "".join(pieces)

    async def _eval_BoolLiteral(self, expr: ast.BoolLiteral, env: Environment) -> Any:
        return expr.value

    async def _eval_Identifier(self, expr: ast.Identifier, env: Environment) -> Any:
        try:
            return env.get(expr.name)
        except UndefinedVariable:
            raise OmniRuntimeError(f"undefined variable '{expr.name}'")

    async def _eval_AssignExpr(self, expr: ast.AssignExpr, env: Environment) -> Any:
        value = await self._eval(expr.value, env)

        if isinstance(expr.target, ast.Identifier):
            name = expr.target.name
            try:
                old_value = env.get(name)
                env.assign(name, value)
            except UndefinedVariable:
                raise OmniRuntimeError(f"undefined variable '{name}'")
            except ImmutableAssignment:
                raise OmniRuntimeError(
                    f"cannot assign to '{name}' — it was declared with 'let' "
                    f"(use 'var' instead if it needs to change)"
                )
            if self.arc:
                self.arc.release(old_value, f"reassign '{name}'")
                self.arc.retain(value, f"reassign '{name}'")
            return value

        if isinstance(expr.target, ast.IndexExpr):
            container = await self._eval(expr.target.object, env)
            index = await self._eval(expr.target.index, env)
            _assign_index(container, index, value)
            return value

        if isinstance(expr.target, ast.MemberExpr):
            receiver = await self._eval(expr.target.object, env)
            if not isinstance(receiver, ClassInstance):
                raise OmniRuntimeError(f"cannot assign a field on a {_type_name(receiver)} value")
            field_name = expr.target.name
            if field_name not in receiver.fields:
                raise OmniRuntimeError(f"'{receiver.class_name}' has no field '{field_name}'")
            value = _coerce_int_to_declared_float(
                value, self._field_type_annotation(receiver.class_name, field_name)
            )
            old_value = receiver.fields[field_name]
            kind = self._field_kind(receiver.class_name, field_name)
            if kind == "weak":
                self.arc.release_weak(receiver, field_name, old_value, f"overwrite field '{field_name}'")
                self.arc.retain_weak(receiver, field_name, value, f"store into field '{field_name}'")
            elif kind == "unowned":
                pass  # non-owning — no retain/release either way
            else:
                self.arc.release(old_value, f"overwrite field '{field_name}'")
                self.arc.retain(value, f"store into field '{field_name}'")
            receiver.fields[field_name] = value
            return value

        raise OmniRuntimeError("invalid assignment target")  # pragma: no cover - parser guards this

    async def _eval_ArrayLiteral(self, expr: ast.ArrayLiteral, env: Environment) -> Any:
        return [await self._eval(elem, env) for elem in expr.elements]

    async def _eval_MapLiteral(self, expr: ast.MapLiteral, env: Environment) -> Any:
        result: dict[Any, Any] = {}
        for key_expr, value_expr in expr.pairs:
            key = await self._eval(key_expr, env)
            value = await self._eval(value_expr, env)
            _map_insert(result, key, value)
        return result

    async def _eval_IndexExpr(self, expr: ast.IndexExpr, env: Environment) -> Any:
        container = await self._eval(expr.object, env)
        index = await self._eval(expr.index, env)
        return _read_index(container, index)

    async def _eval_RangeExpr(self, expr: ast.RangeExpr, env: Environment) -> Any:
        start = await self._eval(expr.start, env)
        end = await self._eval(expr.end, env)
        if not isinstance(start, int) or isinstance(start, bool):
            raise OmniRuntimeError(f"range start must be an Int, got {_type_name(start)}")
        if not isinstance(end, int) or isinstance(end, bool):
            raise OmniRuntimeError(f"range end must be an Int, got {_type_name(end)}")
        return range(start, end)

    async def _eval_ClassLiteral(self, expr: ast.ClassLiteral, env: Environment) -> Any:
        class_def = self.classes.get(expr.class_name)
        if class_def is None:
            raise OmniRuntimeError(f"unknown class '{expr.class_name}'")

        provided: dict[str, Any] = {}
        for field_name, value_expr in expr.fields:
            value = await self._eval(value_expr, env)
            provided[field_name] = _coerce_int_to_declared_float(
                value, self._field_type_annotation(expr.class_name, field_name)
            )

        expected_names = {f.name for f in class_def.fields}
        provided_names = set(provided.keys())

        missing = expected_names - provided_names
        if missing:
            raise OmniRuntimeError(
                f"missing field(s) {', '.join(sorted(missing))} in class literal for '{expr.class_name}'"
            )
        extra = provided_names - expected_names
        if extra:
            raise OmniRuntimeError(
                f"unknown field(s) {', '.join(sorted(extra))} for class '{expr.class_name}'"
            )

        instance = ClassInstance(expr.class_name, provided)
        for field_name, field_value in provided.items():
            kind = self._field_kind(expr.class_name, field_name)
            reason = f"store into {expr.class_name}.{field_name}"
            if kind == "weak":
                self.arc.retain_weak(instance, field_name, field_value, reason)
            elif kind == "unowned":
                pass  # non-owning — no retain; checked for aliveness at read time
            else:
                self.arc.retain(field_value, reason)
        return instance

    async def _eval_TryExpr(self, expr: ast.TryExpr, env: Environment) -> Any:
        inner = await self._eval(expr.expr, env)
        if isinstance(inner, ErrValue):
            raise _PropagateErr(inner)
        if isinstance(inner, OkValue):
            return inner.value
        raise OmniRuntimeError(f"'?' can only be used on a Result value, got {_type_name(inner)}")

    async def _eval_AwaitExpr(self, expr: ast.AwaitExpr, env: Environment) -> Any:
        value = await self._eval(expr.expr, env)
        if isinstance(value, TaskValue):
            return await value.task
        # A direct (un-spawned) call to an async function already ran to
        # completion as part of evaluating expr.expr above — the
        # tree-walker has no mid-expression suspension, so `await` is a
        # no-op pass-through here (real concurrency only comes from
        # `spawn`). See spec/06-concurrency.md.
        return value

    async def _eval_SpawnExpr(self, expr: ast.SpawnExpr, env: Environment) -> Any:
        tg = _current_task_group.get()
        if tg is None:
            raise OmniRuntimeError("'spawn' can only be used inside an async function")
        call = expr.expr
        if not isinstance(call, ast.CallExpr):
            raise OmniRuntimeError("'spawn' can only be used directly on a function call")

        # **The callee and its arguments are evaluated here, in the
        # spawning task — not inside the child.**
        #
        # `create_task(self._eval(call, env))` looks equivalent and is
        # not: `_eval` is itself a coroutine, so handing it over unawaited
        # defers *everything* it would do, arguments included, until the
        # child first runs. `spawn f(i)` inside a loop then read `i`
        # after the loop had finished, and every task saw the same final
        # value — the classic late-binding capture, giving 9 where 3 was
        # meant.
        #
        # Evaluating at the spawn is also what every language with this
        # construct specifies: Go says the function value and parameters
        # "are evaluated as usual in the calling goroutine", and Python's
        # own `create_task(f(i))` has already bound `i` by the time the
        # coroutine object exists. The native backend does it this way
        # too — `spawn` lowers to a call whose arguments are evaluated at
        # the call site — which is how the divergence was found.
        if isinstance(call.callee, ast.Identifier) and call.callee.name in self.classes:
            raise OmniRuntimeError("'spawn' can only be used on a call to an async function")
        callee = await self._eval(call.callee, env)
        args = [await self._eval(arg, env) for arg in call.args]
        task = tg.create_task(self._call(callee, args, call))
        return TaskValue(task)

    async def _eval_MemberExpr(self, expr: ast.MemberExpr, env: Environment) -> Any:
        receiver = await self._eval(expr.object, env)
        if not isinstance(receiver, ClassInstance):
            raise OmniRuntimeError(f"cannot access '.{expr.name}' on a {_type_name(receiver)} value")
        return self._lookup_member(receiver, expr.name)

    async def _eval_OptionalChainExpr(self, expr: ast.OptionalChainExpr, env: Environment) -> Any:
        receiver = await self._eval(expr.object, env)
        if isinstance(receiver, NoneValue):
            return receiver
        if isinstance(receiver, SomeValue):
            inner = receiver.value
            if not isinstance(inner, ClassInstance):
                raise OmniRuntimeError(f"cannot access '.{expr.name}' on a {_type_name(inner)} value")
            return SomeValue(self._lookup_member(inner, expr.name))
        raise OmniRuntimeError(f"'.?' can only be used on an Option value, got {_type_name(receiver)}")

    async def _eval_NilCoalesceExpr(self, expr: ast.NilCoalesceExpr, env: Environment) -> Any:
        left = await self._eval(expr.left, env)
        if isinstance(left, SomeValue):
            return left.value
        if isinstance(left, NoneValue):
            return await self._eval(expr.right, env)
        raise OmniRuntimeError(f"'??' left side must be an Option value, got {_type_name(left)}")

    def _lookup_member(self, receiver: ClassInstance, name: str) -> Any:
        if name in receiver.fields:
            value = receiver.fields[name]
            # M15 — `unowned` has no auto-nil safety net (unlike `weak`,
            # which proactively sets itself to `none` at the target's
            # dealloc): reading it after that point is a runtime error,
            # checked here, lazily, at access time.
            if self._field_kind(receiver.class_name, name) == "unowned" and not self.arc.is_alive(value):
                raise OmniRuntimeError(
                    f"accessed 'unowned' field '{name}' after its target was already deallocated"
                )
            return value
        method = self._resolve_method(receiver.class_name, name)
        if method is not None:
            return BoundMethod(receiver, method)
        raise OmniRuntimeError(f"'{receiver.class_name}' has no field or method '{name}'")

    def _resolve_method(self, class_name: str, method_name: str) -> ast.FunctionDecl | None:
        class_def = self.classes.get(class_name)
        if class_def is None:
            return None
        for method in class_def.methods:
            if method.name == method_name:
                return method
        if class_def.trait_name is not None:
            trait_def = self.traits.get(class_def.trait_name)
            if trait_def is not None:
                for method in trait_def.methods:
                    if method.name == method_name:
                        return method
        return None

    async def _eval_UnaryExpr(self, expr: ast.UnaryExpr, env: Environment) -> Any:
        operand = await self._eval(expr.operand, env)
        if expr.op == "-":
            _check_number(operand, "-")
            # `-INT_MIN` is the overflow `abs(INT_MIN)` already refuses,
            # spelled differently — and the backend lowers unary `-` as
            # `0 - x`, so the wording matches. M39.
            return _fit_int(-operand, 0, operand, "-")
        if expr.op == "!":
            return not _truthy(operand)
        raise OmniRuntimeError(f"unknown unary operator '{expr.op}'")

    async def _eval_BinaryExpr(self, expr: ast.BinaryExpr, env: Environment) -> Any:
        op = expr.op

        if op == "&&":
            left = await self._eval(expr.left, env)
            return await self._eval(expr.right, env) if _truthy(left) else False
        if op == "||":
            left = await self._eval(expr.left, env)
            return True if _truthy(left) else _truthy(await self._eval(expr.right, env))

        left = await self._eval(expr.left, env)
        right = await self._eval(expr.right, env)

        if op == "+":
            return _add(left, right)
        if op in ("-", "*", "/", "%"):
            _check_numbers(left, right, op)
            if op == "-":
                return _fit_int(left - right, left, right, op)
            if op == "*":
                return _fit_int(left * right, left, right, op)
            if isinstance(left, int) and isinstance(right, int):
                # Int/Int: truncating division/modulo (C/Rust/Java
                # convention, and LLVM's own `sdiv`/`srem`), not
                # Python's `/` (real/float) or `%` (floors) — see
                # _truncating_divmod's docstring.
                if right == 0:
                    raise OmniRuntimeError(f"division by zero in '{op}'")
                if left == _INT_MIN and right == -1 and op == "/":
                    # The one integer *division* with no representable
                    # answer: the quotient is 2**63, which no Omni `Int`
                    # can hold, and the hardware traps computing it.
                    #
                    # `%` is deliberately not here. `INT_MIN % -1` is 0,
                    # which is perfectly representable — only the
                    # quotient overflows, and x86 traps solely because
                    # `idiv` produces both at once. Java and Go both
                    # specify 0. See spec/09 and ADR #45.
                    raise OmniRuntimeError(f"overflow in '{op}': {left} {op} -1 is not an Int")
                quotient, remainder = _truncating_divmod(left, right)
                return quotient if op == "/" else remainder
            # Any Float operand: **IEEE 754**, so dividing by zero gives
            # an infinity or a `nan` rather than raising. Every language
            # with IEEE floats does this; Python is the outlier, and this
            # interpreter followed Python while compiled programs already
            # followed the standard. M34, spec/09.
            # `%` is C's `fmod`, which truncates — the remainder takes
            # the sign of the *dividend* (`-7.0 % 2.0` is `-1.0`), the
            # rule Int `%` already documents. Python's `%` floors and
            # answers `1.0`, so it is not used. See `float_remainder`.
            if op == "%":
                return float_remainder(float(left), float(right))
            if right == 0:
                if left == 0 or left != left:
                    return float("nan")
                # `copysign`, not `right < 0`: the divisor may be `-0.0`,
                # which compares equal to zero but gives `1.0 / -0.0`
                # its `-inf`.
                negative = (left < 0) != (math.copysign(1.0, right) < 0)
                return float("-inf") if negative else float("inf")
            return left / right
        if op == "==":
            return _equals(left, right)
        if op == "!=":
            return not _equals(left, right)
        if op == "in":
            return _contains(left, right)
        if op in _COMPARISON_OPS:
            if isinstance(left, str) and isinstance(right, str):
                # Lexicographic, by code point — Python's own string
                # ordering, which is what `strcmp` gives the native
                # backend for the same comparison.
                return _COMPARISON_OPS[op](left, right)
            _check_numbers(left, right, op)
            return _COMPARISON_OPS[op](left, right)
        raise OmniRuntimeError(f"unknown binary operator '{op}'")

    async def _eval_CallExpr(self, expr: ast.CallExpr, env: Environment) -> Any:
        # M22 — `Player(args)` construction syntax. A bare class name is
        # never a bound value in any Environment (same as the type
        # checker's own reasoning in infer.py's _synth_CallExpr) — this
        # must be intercepted before the ordinary `self._eval(expr.callee,
        # env)` below, which would otherwise fail with "undefined
        # variable".
        if isinstance(expr.callee, ast.Identifier) and expr.callee.name in self.classes:
            return await self._construct_instance(expr, env)

        callee = await self._eval(expr.callee, env)
        if isinstance(callee, NativeFunction) and callee.name == "assert":
            return await self._eval_assert(expr, env)
        args = [await self._eval(arg, env) for arg in expr.args]
        return await self._call(callee, args, expr)

    async def _eval_assert(self, expr: ast.CallExpr, env: Environment) -> Any:
        """`assert(cond, msg)` evaluates `msg` **only when the assertion
        fails** (M31, ADR #42).

        The one builtin that is not an ordinary call in either
        implementation. `assert(i < n, "index ${i} out of ${n}")` in a
        loop would otherwise build a string on every iteration that
        passes, which makes the check too expensive to leave in — the
        opposite of what an assertion is for. Rust's `assert!`, C's
        `assert` and Java's `assert` are all lazy in the message for the
        same reason.

        Matched by `ir/lower.py`'s `_lower_assert`, which evaluates the
        message inside the failing block. Reached only when `assert` is
        the builtin: a user-defined `assert` shadows it and is called
        normally, because the check above is on the resolved callee, not
        on the name.
        """
        if len(expr.args) != 2:
            raise OmniRuntimeError(f"'assert' expects 2 argument(s), got {len(expr.args)}")
        condition = await self._eval(expr.args[0], env)
        if not isinstance(condition, bool):
            raise OmniRuntimeError(
                f"'assert' expects a Bool condition, got {_type_name(condition)}"
            )
        if not condition:
            raise OmniRuntimeError(
                f"assertion failed: {stringify(await self._eval(expr.args[1], env))}"
            )
        return None

    async def _construct_instance(self, expr: ast.CallExpr, env: Environment) -> Any:
        """`Player(args)` -> runs `__init__`, mirroring exactly how an
        ordinary method call already works (`_invoke_function_body`, the
        same helper the BoundMethod path below uses) — so ARC retain/
        release around 'self' and the returned value follow the same
        already-correct rules, nothing new needed there. M22."""
        class_name = expr.callee.name  # type: ignore[union-attr]
        class_def = self.classes[class_name]
        init_method = self._resolve_init(class_name)
        if init_method is None:
            raise OmniRuntimeError(
                f"'{class_name}' has no constructor — use '{class_name} {{ field: value, ... }}' instead"
            )
        if len(expr.args) != len(init_method.params):
            raise OmniRuntimeError(
                f"'{class_name}' constructor expects {len(init_method.params)} argument(s), got {len(expr.args)}"
            )
        args = [await self._eval(arg, env) for arg in expr.args]

        # Every declared field gets a placeholder key up front — never
        # itself observable, since infer.py's definite-assignment check
        # already guarantees `__init__` overwrites every one of these
        # with a real value before it returns (see
        # _check_init_definite_assignment). Needed because ordinary
        # field assignment (`self.field = value`, reused here as-is —
        # no new assignment machinery) requires the key to already
        # exist on the receiver.
        instance = ClassInstance(class_name, {f.name: None for f in class_def.fields})

        call_env = Environment(self.globals)
        call_env.define("self", instance, mutable=False)
        if self.arc:
            self.arc.retain(instance, f"bind 'self' in {class_name}.__init__")
        for param, arg in zip(init_method.params, args):
            arg = _coerce_int_to_declared_float(arg, param.type_annotation)
            call_env.define(param.name, arg, mutable=True)
            if self.arc:
                self.arc.retain(arg, f"bind param '{param.name}'")
        await self._invoke_function_body(init_method, call_env, "constructor scope exit")
        return instance

    def _resolve_init(self, class_name: str) -> ast.FunctionDecl | None:
        class_def = self.classes.get(class_name)
        if class_def is None:
            return None
        for method in class_def.methods:
            if method.name == "__init__":
                return method
        return None

    async def _call(self, callee: Any, args: list[Any], expr: ast.CallExpr) -> Any:
        if isinstance(callee, NativeFunction):
            if callee.arity != -1 and len(args) != callee.arity:
                raise OmniRuntimeError(
                    f"'{callee.name}' expects {callee.arity} argument(s), got {len(args)}"
                )
            result = callee.fn(*args)
            if inspect.isawaitable(result):
                # map/filter/reduce are async closures (they call back
                # into self._call, which is itself async); everything
                # else (push, len, Ok, print, ...) returns a plain value.
                result = await result
            return result

        if isinstance(callee, OmniFunction):
            if len(args) != callee.arity:
                raise OmniRuntimeError(
                    f"'{callee.name}' expects {callee.arity} argument(s), got {len(args)}"
                )
            call_env = Environment(callee.closure)
            for param, arg in zip(callee.decl.params, args):
                arg = _coerce_int_to_declared_float(arg, param.type_annotation)
                call_env.define(param.name, arg, mutable=True)
                if self.arc:
                    self.arc.retain(arg, f"bind param '{param.name}'")
            return await self._invoke_function_body(callee.decl, call_env, "function scope exit")

        if isinstance(callee, BoundMethod):
            if len(args) != callee.arity:
                raise OmniRuntimeError(
                    f"'{callee.name}' expects {callee.arity} argument(s), got {len(args)}"
                )
            call_env = Environment(self.globals)
            call_env.define("self", callee.receiver, mutable=False)
            if self.arc:
                self.arc.retain(callee.receiver, "bind 'self'")
            for param, arg in zip(callee.decl.params, args):
                arg = _coerce_int_to_declared_float(arg, param.type_annotation)
                call_env.define(param.name, arg, mutable=True)
                if self.arc:
                    self.arc.retain(arg, f"bind param '{param.name}'")
            return await self._invoke_function_body(callee.decl, call_env, "method scope exit")

        callee_name = getattr(expr.callee, "name", None) or "<expression>"
        raise OmniRuntimeError(f"'{callee_name}' is not callable")

    async def _invoke_function_body(self, decl: ast.FunctionDecl, call_env: Environment, arc_reason: str) -> Any:
        """Shared by the OmniFunction/BoundMethod call paths. For `async
        def` bodies, runs inside its own asyncio.TaskGroup so any `spawn`ed
        children are guaranteed to be joined before this call returns —
        that's the "child tasks cannot outlive their parent scope"
        guarantee from decisions.md #7. _Return/_PropagateErr are caught
        *inside* the task-group scope so it always exits normally (letting
        it await pending children) rather than treating our own internal
        control-flow signals as real errors to cancel over."""
        result: Any = None
        propagate: _PropagateErr | None = None

        async def run_body() -> None:
            nonlocal result, propagate
            try:
                await self._exec(decl.body, call_env)
            except _Return as ret:
                result = ret.value
            except _PropagateErr as prop:
                propagate = prop

        try:
            if decl.is_async:
                async with asyncio.TaskGroup() as tg:
                    token = _current_task_group.set(tg)
                    try:
                        await run_body()
                    finally:
                        _current_task_group.reset(token)
            else:
                await run_body()
        finally:
            if self.arc:
                self.arc.release_many(call_env.values.values(), reason=arc_reason)
                # The +1 `_exec_ReturnStmt` took now belongs to whichever
                # statement made this call — the innermost frame, which is
                # the caller's, since the callee's own frames have all
                # been popped by the unwind above. That replaces the
                # documented "release then re-retain" simplification,
                # whose cost was not only a spurious "deallocated" line
                # in a --trace-arc log but a model the backend could not
                # be compared against.
                self.arc.own_temporary(result)

        if propagate is not None:
            return propagate.err_value
        return _coerce_int_to_declared_float(result, decl.return_type)


def _enum_constructor(enum_name: str, variant_name: str) -> Any:
    def _construct(*args: Any) -> EnumInstance:
        return EnumInstance(enum_name, variant_name, args)

    return _construct


def _match_pattern(pattern: ast.Pattern, subject: Any) -> dict[str, Any] | None:
    """None means "doesn't match, try the next arm"; an (possibly empty)
    dict means "matches, bind these names in the arm's scope." Structural
    only — the type checker has already validated binding counts against
    each variant's real arity, so this doesn't re-check them."""
    if isinstance(pattern, ast.ElsePattern):
        return {}
    if isinstance(subject, EnumInstance):
        if subject.variant_name != pattern.variant_name:
            return None
        return dict(zip(pattern.bindings, subject.values))
    if isinstance(subject, SomeValue) and pattern.variant_name == "Some":
        return dict(zip(pattern.bindings, [subject.value]))
    if isinstance(subject, NoneValue) and pattern.variant_name == "none":
        return {}
    if isinstance(subject, OkValue) and pattern.variant_name == "Ok":
        return dict(zip(pattern.bindings, [subject.value]))
    if isinstance(subject, ErrValue) and pattern.variant_name == "Err":
        return dict(zip(pattern.bindings, [subject.error]))
    return None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise OmniRuntimeError(f"expected a Bool here, got {_type_name(value)}")


_equals = equals  # local alias — see values.equals for the real implementation


def _contains(left: Any, right: Any) -> bool:
    """`x in collection` — Array/Map/String membership. Array uses
    `_equals` (not raw Python `in`, which would use `==` directly and
    reintroduce the `True == 1`-style mismatch `_equals` exists to
    avoid). Map delegates to `_map_has`, which now also uses `_equals`
    internally (fixed — see values.equals), so `in` and `has()` agree
    exactly. String uses Python's own substring `in`, which is correct
    as-is — substring matching isn't an element-wise-equality
    operation."""
    if isinstance(right, list):
        return any(_equals(left, item) for item in right)
    if isinstance(right, dict):
        return _map_has(right, left)
    if isinstance(right, str):
        if not isinstance(left, str):
            raise OmniRuntimeError(
                f"'in' expects a String on the left when testing membership in a String, got {_type_name(left)}"
            )
        return left in right
    raise OmniRuntimeError(f"'in' expects an Array, Map, or String on the right, got {_type_name(right)}")


def _add(left: Any, right: Any) -> Any:
    if isinstance(left, str) or isinstance(right, str):
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        raise OmniRuntimeError(
            f"cannot add {_type_name(left)} and {_type_name(right)} — convert one side to String first"
        )
    _check_numbers(left, right, "+")
    return _fit_int(left + right, left, right, "+")


def _fit_int(result: Any, left: Any, right: Any, op: str) -> Any:
    """Hold an `Int` result to 64 bits, the way the hardware does.

    The reference interpreter's `Int` is a Python `int`, which has no
    range at all — so `9223372036854775807 + 1` printed
    `9223372036854775808` here and `-9223372036854775808` in a compiled
    binary, and neither is the answer Omni promises. This is the check
    that gives a Python `int` an Omni-sized boundary; the backend gets
    the same rule from `llvm.sadd.with.overflow`. M39, ADR #45.

    Float results are returned untouched: IEEE 754 already says what
    happens when a Float leaves its range, and the answer is `inf`.
    """
    if isinstance(result, int) and not _INT_MIN <= result <= _INT_MAX:
        raise OmniRuntimeError(
            f"overflow in '{op}': {left} {op} {right} does not fit in an Int"
        )
    return result


def _check_number(value: Any, op: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OmniRuntimeError(f"operator '{op}' expects a number, got {_type_name(value)}")


def _check_numbers(left: Any, right: Any, op: str) -> None:
    _check_number(left, op)
    _check_number(right, op)


def _truncating_divmod(a: int, b: int) -> tuple[int, int]:
    """C/Rust/Java-style Int division/modulo — truncates toward zero
    (`-7 / 2 == -3`, not Python `//`'s `-4`), satisfying `a == (a/b)*b +
    a%b` with a remainder that always has the same sign as `a`. Done via
    pure integer arithmetic (not `int(a / b)`) since Omni's `Int` is
    unsized/arbitrary-precision, matching Python's own `int` — a float
    round-trip would silently lose precision for values beyond a
    double's exact-integer range. Matches LLVM's `sdiv`/`srem` exactly,
    which is what makes native codegen for `/`/`%` sound (see ADR #19)."""
    quotient = abs(a) // abs(b)
    if (a < 0) != (b < 0):
        quotient = -quotient
    remainder = a - quotient * b
    return quotient, remainder


def _coerce_int_to_declared_float(value: Any, type_expr: ast.TypeExpr | ast.FunctionTypeExpr | None) -> Any:
    """A declared `Float` slot (a `let`/`var` annotation, a function
    parameter, a function's return type, a class field) statically
    accepts an `Int` value via widening (`assignable()` in types.py) —
    but until this fix, nothing ever performed the actual runtime
    conversion: `let x: Float = 5` held the Python `int` 5, not `5.0`,
    printing `5` instead of `5.0`. Found while resuming M23 (native
    codegen now correctly performs `sitofp` widening for Float
    parameters/returns — see llvm_codegen.py's `_coerce_to` — which
    surfaced this exact divergence: the two backends disagreed for the
    very first Float-parameter checkpoint program tried). Same bug
    class as S4's Int/Int division (a static type promise not honored
    at runtime).

    Recurses into `Array<T>`/`Map<K, V>` so `let xs: Array<Float> =
    [1, 2, 3]` and `let m: Map<String, Float> = {"a": 1}` also convert
    their elements/values (and, for Map, keys) — this is what actually
    closes the broader gap named when this function was first added
    (Array<Float> elements and class Float fields didn't get this
    conversion): rather than threading an `expected` type through every
    array/map-literal evaluation site the way `infer.py` does for
    static checking (a distinct, larger piece of work), generalizing
    this one shared helper to walk into declared container types
    reaches every existing call site (let/var, params, returns, class
    fields) for free, with no new call sites needed.

    A declared type isn't always a plain `TypeExpr` — a function-typed
    slot (`f: (Int) -> Int`, or a function *returning* a function, e.g.
    `-> () -> Int`) is a `FunctionTypeExpr` instead, which has no
    `.name` at all (`params`/`ret` instead — see ast_nodes.py). Found
    by stress-testing (a closure-returning function crashed with a raw
    `AttributeError` instead of just passing the function value
    through unchanged, exactly as `type_expr is None` already does) —
    a function value is never itself something to Float-widen, so this
    is always a safe no-op, not a case needing real handling."""
    if type_expr is None or not isinstance(type_expr, ast.TypeExpr):
        return value
    if type_expr.name == "Float" and not type_expr.args:
        if isinstance(value, int) and not isinstance(value, bool):
            return float(value)
        return value
    if type_expr.name == "Array" and len(type_expr.args) == 1 and isinstance(value, list):
        element_type = type_expr.args[0]
        return [_coerce_int_to_declared_float(v, element_type) for v in value]
    if type_expr.name == "Map" and len(type_expr.args) == 2 and isinstance(value, dict):
        key_type, value_type = type_expr.args
        return {
            _coerce_int_to_declared_float(k, key_type): _coerce_int_to_declared_float(v, value_type)
            for k, v in value.items()
        }
    return value


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, int):
        return "Int"
    if isinstance(value, float):
        return "Float"
    if isinstance(value, str):
        return "String"
    if isinstance(value, list):
        return "Array"
    if isinstance(value, dict):
        return "Map"
    if isinstance(value, range):
        return "Range"
    if isinstance(value, ClassInstance):
        return value.class_name
    if isinstance(value, EnumInstance):
        return value.enum_name
    if isinstance(value, (OkValue, ErrValue)):
        return "Result"
    if isinstance(value, (SomeValue, NoneValue)):
        return "Option"
    if isinstance(value, TaskValue):
        return "Task"
    if value is None:
        return "nil"
    return type(value).__name__


def _iterate(value: Any):
    if isinstance(value, (list, range)):
        return value
    if isinstance(value, dict):
        return list(value.keys())
    raise OmniRuntimeError(f"cannot iterate over {_type_name(value)}")


def _read_index(container: Any, index: Any) -> Any:
    if isinstance(container, list):
        if not isinstance(index, int) or isinstance(index, bool):
            raise OmniRuntimeError(f"Array index must be an Int, got {_type_name(index)}")
        if index < 0 or index >= len(container):
            raise OmniRuntimeError(f"index {index} out of range for Array of length {len(container)}")
        return container[index]
    if isinstance(container, dict):
        for k, v in container.items():
            if equals(index, k):
                return v
        raise OmniRuntimeError(f"key {repr_value(index)} not found in Map")
    if isinstance(container, str):
        # Byte access only (read-only, no s[i] = "x", no slicing) — a
        # length-1 String, since Omni has no separate Char type. Added
        # as Phase B prerequisite infrastructure: a lexer needs this.
        #
        # **Bytes**, not code points, because that is what spec/09 says a
        # String is and what the native backend has always done. See
        # `values.as_bytes`.
        if not isinstance(index, int) or isinstance(index, bool):
            raise OmniRuntimeError(f"String index must be an Int, got {_type_name(index)}")
        raw = as_bytes(container)
        if index < 0 or index >= len(raw):
            raise OmniRuntimeError(f"index {index} out of range for String of length {len(raw)}")
        return from_bytes(raw[index : index + 1])
    raise OmniRuntimeError(f"{_type_name(container)} is not indexable")


def _map_insert(m: dict[Any, Any], key: Any, value: Any) -> None:
    """Insert/overwrite `key -> value` in a Map's backing dict. A raw
    `m[key] = value` would let an unhashable key (Array, ClassInstance,
    EnumInstance — none of these define `__hash__`) crash with a raw
    Python `TypeError` instead of a clean Omni error — the same bug
    class (an internal Python exception leaking straight through)
    already found and fixed elsewhere this session for RecursionError.
    Checks for an existing equals()-match first (consistent with
    `_map_has`/`_read_index`) so overwriting an existing key updates
    it in place rather than depending on raw dict identity."""
    for k in m:
        if equals(key, k):
            m[k] = value
            return
    try:
        m[key] = value
    except TypeError:
        raise OmniRuntimeError(f"Map keys must be Int, Float, String, or Bool — got {_type_name(key)}") from None


def _assign_index(container: Any, index: Any, value: Any) -> None:
    if isinstance(container, list):
        if not isinstance(index, int) or isinstance(index, bool):
            raise OmniRuntimeError(f"Array index must be an Int, got {_type_name(index)}")
        if index < 0 or index >= len(container):
            raise OmniRuntimeError(f"index {index} out of range for Array of length {len(container)}")
        container[index] = value
        return
    if isinstance(container, dict):
        _map_insert(container, index, value)
        return
    raise OmniRuntimeError(f"{_type_name(container)} is not indexable")
