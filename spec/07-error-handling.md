# 07 — Error Handling

Implemented in `../interpreter/omnilang/interpreter.py` (runtime) and
`../interpreter/omnilang/infer.py` (type checking), M7 (extended M16:
`exit`). No exceptions anywhere in the language — `Result`/`?` is the
only error-*propagation* mechanism (see "Panics and `exit`" below for
the other two ways a program can stop).

## `Result<T, E>`

A built-in generic type (alongside `Array<T>`/`Map<K,V>`) with two runtime
constructors, `Ok(value)` and `Err(error)`, available everywhere like
`print`/`println`:

```
def safe_div(a: Int, b: Int) -> Result<Float, String> {
    if b == 0 {
        return Err("division by zero")
    }
    return Ok(a / b)
}
```

`Ok`/`Err` are recognized specially by the type checker (`infer.py`'s
`_synth_CallExpr`) rather than being real `FunctionType` bindings: `Ok(v)`
synthesizes `Result<typeof(v), Any>` and `Err(e)` synthesizes
`Result<Any, typeof(e)>` — the side that wasn't constructed is left `Any`
and reconciled against context (a `let` annotation, a `return`'s expected
type) via `assignable`, which now recurses into `Result`/`Array`/`Map` to
treat an unresolved `Any` component as a wildcard rather than requiring
exact equality.

## `?` try-shorthand

A postfix operator, parsed at the same precedence tier as `()` calls, `[]`
indexing, and `.` member access (so `foo()?.bar` and `foo()?[0]` work).
`expr?`:

- If `expr` evaluates to `Ok(v)`, the whole expression evaluates to `v`.
- If `expr` evaluates to `Err(e)`, the **enclosing function returns
  immediately** with that same `Err(e)` value — not a new one, the exact
  `ErrValue` object, so an error built three calls down arrives at the top
  unmodified.
- Using `?` on anything that isn't a `Result` is a runtime error (and,
  where the type is known statically, a compile-time one).

```
def level3() { return Err("deep failure") }
def level2() { let x = level3()?; return Ok(x) }
def level1() { let x = level2()?; return Ok(x) }

print(level1())   // Err("deep failure") — unmodified, three levels up
```

### Runtime mechanics

`expr?` on an `Err` raises an internal `_PropagateErr` signal (same pattern
as `_Return` for `return` and `_Break`/`_Continue` for loops). It's caught
at the nearest enclosing function or method call (`Interpreter._call`),
which returns the carried `ErrValue` as that call's own result — exactly as
if the function had written `return Err(...)` at that point. Using `?` with
no enclosing function call (at module top level) is a runtime error: there's
nothing to catch the signal, so `Interpreter.run` converts it into a clear
`"'?' can only be used inside a function"` message instead of letting it
escape as an internal exception.

### Type checking

The checker tracks "the expected return type of the function currently
being checked" (`TypeChecker._current_expected_return`) so `expr?` can
verify the propagated error type is compatible with what the enclosing
function promises to return:

- If the enclosing function's return type is `Result<_, E>`, the inner
  `Result<_, E2>`'s error type `E2` must be `assignable` to `E` (exact match
  or one side still `Any`) — otherwise it's a checked error naming both
  types, not just a runtime surprise three calls later.
- If the enclosing function's return type isn't a `Result` at all (and
  isn't unannotated/`Any`), using `?` there is rejected outright: there's no
  way to propagate a failure out of a function that doesn't declare it can
  fail.

## No exceptions — rationale

Every failure path is visible in a function's signature (`-> Result<T, E>`)
and at every call site (`?`, explicit `Ok`/`Err`, or — since M13 — a
`match` statement's `case Ok(v) =>`/`case Err(e) =>` arms; see
[03-types-and-inference.md](./03-types-and-inference.md)). There's no
hidden control-flow jump a reader has to trace through a `try`/`catch`
block to find; `?` is the only shortcut, and it's always a local, visible
marker on the exact expression that can fail.

## Panics and `exit` — the other two ways a program stops (M16)

`Result`/`?` is for *expected* failure — something a caller is meant to
handle. Two more mechanisms exist for the cases that aren't that:

- **`panic(msg)`** — a programmer bug or an invariant violation, not a
  value a caller is expected to check for. `panic` is
  **unconditional and, by design, permanently uncatchable** — there is no
  `try`/`catch` in Omni, and there never will be; that's what keeps "no
  exceptions" (above) from being reintroduced through a back door.
  Locking this in explicitly (`docs/decisions.md` ADR #16) is itself the
  M16 deliverable here — no code changed, since `panic` was already
  exactly this from M11 onward. If you want a caller to be able to react
  to a failure, that's what `Result`/`?` is for; `panic` means the
  program's in a state nothing downstream can be trusted to recover
  from.
- **`exit(code: Int)`** — the one genuinely new thing in M16: a clean,
  deliberate stop, distinct from both of the above. `panic` is a
  programmer bug and prints an error; `exit` is a program ending itself
  *on purpose*, with a real process exit code and no error output — the
  gap this closes is that, before M16, there was no way to do that at
  all short of a top-level function actually returning. `exit(0)` for a
  normal deliberate stop, any non-zero code for a scripted failure
  signal (matching Unix convention, useful for shell-scripted `omni run`
  invocations). Statically typed `AnyType` (never returns normally),
  exactly like `panic` — `return exit(1)` type-checks against any
  declared return type. Rejected inside `compute(pure)` (halting the
  whole process is about as observable a side effect as exists).

  Implemented as `ExitSignal`, an internal control-flow exception raised
  by the `exit` builtin (`interpreter.py`) — deliberately *not* caught
  anywhere inside the interpreter (unlike `_Return`, which the nearest
  enclosing function call catches, or `_PropagateErr`, likewise): it has
  to unwind past every function call, loop, and `asyncio.TaskGroup`
  boundary a `spawn`ed task might be running inside, all the way out of
  `Interpreter.run()`/`run_sync()`. `cli.py`'s `cmd_run` catches it
  (directly, or unwrapped from a `BaseExceptionGroup` if it came from
  inside an async task — the same unwrapping `_unwrap_exception_group`
  already did for ordinary runtime errors) and uses `code` as the
  process's real exit code.

### A panic does not unwind (M31)

Normatively: **a panic ends the process without running any pending
release.** The managed values the panicking function — and every caller
above it — was holding are abandoned, not freed.

That is a decision, not an omission, and it follows from `panic` being
uncatchable. Unwinding exists so that a *recoverable* failure can leave
the program in a consistent state; nothing downstream of a panic can be
trusted to recover, so the work would have no observer. Running
destructors on the way out would also mean running user code in a
process whose invariants have just been declared broken — the state
Rust's own `panic = "abort"` and Go's `panic` without `recover` both
choose to leave alone.

The consequence is visible and has to be, because Omni ships a leak
oracle: a panicking program's `alloc - free` is a real count of live
objects, and macOS `leaks` reports the same ones. Neither is a leak. The
instrumented runtime therefore reports its counters from the panic path
too, with `panicked=1`, so the two readings can be told apart — see
`llvm_runtime.py`'s `STAT_NAMES` and ADR #42.

Native `panic` and `assert` write to stderr and exit `1`, matching what
`omni run` prints for the same program byte for byte. Their wording is
built in `ir/lower.py`, from the same `to_str`/`str_concat` string
interpolation uses, so there is one place for it to be written and one
place for it to drift from.
