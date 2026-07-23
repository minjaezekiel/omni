# 06 — Concurrency

Implemented in `../interpreter/omnilang/interpreter.py` (runtime) and
`../interpreter/omnilang/infer.py` (static checking). M10.

## `async def` / `await` / `spawn`

`async def` marks a function as running inside its own **task scope**. Two
new keywords work together:

- `spawn <call>` — `<call>` must be a call to an async function. Schedules
  it as a concurrent child task on the *current* task scope (the nearest
  enclosing `async def`) and immediately returns a `Task<T>` handle,
  without waiting for it to finish.
- `await <expr>` — unwraps a `Task<T>` (from `spawn`) to its `T`, blocking
  the current task scope until that child task completes. `await` may
  also be written directly on a call to an async function
  (`await fetch()`), in which case it just runs that call and gives you
  its result — real concurrency only comes from `spawn`.

Both keywords are only valid inside an `async def` body — using either at
module scope, or inside a non-async function, is a compile-time error.

```
async def square(n: Int) -> Int {
    return n * n
}

async def sum_of_squares() -> Int {
    let a = spawn square(2)
    let b = spawn square(3)
    let c = spawn square(4)
    return (await a) + (await b) + (await c)
}
```

## Structured task scopes — child tasks cannot outlive their parent

Every `async def` activation opens its own `asyncio.TaskGroup` for the
duration of that call. Any tasks `spawn`ed inside it — even ones the
function body never explicitly `await`s — are joined (awaited to
completion) before the call returns. This is the structured-concurrency
guarantee from `../docs/decisions.md` #7: a function's children are
always finished by the time it returns, so nothing it started can keep
running after its own scope has exited.

If a spawned child task raises an unhandled error and is never `await`ed
by the time its parent scope exits, that error surfaces at the parent's
call boundary (via Python's `asyncio.TaskGroup`, which wraps it in an
`ExceptionGroup`; `cli.py` unwraps this back down to a plain diagnostic).

## Typing: `Task<T>`

Calling an `async def` function gives back a `Task<T>` value, not a bare
`T` — `T` is only what you get after `await`ing it. This is the *only*
static-checking rule needed to catch "forgot to await": assigning a
`Task<Int>` where an `Int` is expected is rejected the same way any other
type mismatch is, with no special-cased "must await" diagnostic required.

```
async def fetch() -> Int { return 5 }

async def bad() {
    let x: Int = fetch()         // error: 'x' is declared as Int but assigned a Task<Int> value
    let y: Int = await fetch()   // fine
}
```

`Task<T>` can also be written explicitly as a type annotation (mirroring
`Array<T>`/`Map<K,V>`/`Result<T,E>`).

Inside the function body itself, `return` statements are still checked
against the *plain* declared return type (`Int`, not `Task<Int>`) — the
`Task<...>` wrapping only describes what a *caller* sees.

## Phase A backing: `asyncio.TaskGroup`

The reference interpreter converts its whole statement/expression
dispatch (`_exec`/`_eval`/`_call`) to real Python `async def` methods, so
`spawn`ed child tasks genuinely interleave via the asyncio event loop —
this isn't a simulation. The "current task scope" is tracked with a
`contextvars.ContextVar` rather than a plain interpreter-level stack,
because a shared mutable stack would race once sibling tasks are
genuinely running concurrently; `ContextVar` correctly scopes itself per
`asyncio.Task`. `Interpreter.run_sync()` is the one place a whole program
enters the event loop (`asyncio.run(...)`), matching why
`../docs/decisions.md` #2 locked Python 3.11+ as the host floor.

## Phase C: native scheduler (open risk)

Deferred — see `../docs/roadmap.md`'s Phase C outline. LLVM codegen has no
asyncio to lean on; a native structured-concurrency runtime (task
scheduling, cancellation, panic propagation across tasks) is called out
there as the highest-risk component of that phase.
