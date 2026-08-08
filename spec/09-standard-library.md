# 09 — Standard Library

Implemented in `../interpreter/omnilang/builtins.py` (pure-Python builtins)
and `../interpreter/omnilang/interpreter.py`'s `_install_builtins`
(`print`/`println`/`Ok`/`Err`/`none`/`args`/`exit`, plus
`map`/`filter`/`reduce`, which need to call back into the interpreter to
invoke a caller-supplied function). Typed in
`../interpreter/omnilang/infer.py` via `TypeChecker._builtin_synth`. M11,
extended in Phase B (`read_file`, `write_file`, `args`, `is_ok`, `is_err`,
`unwrap_err` — see [10-self-hosting.md](./10-self-hosting.md)) and M16
(`exit`).

## Everything here is a free function, not a dot-method

`receiver.method()` syntax (`MemberExpr`) is wired exclusively to
user-defined class fields/methods — see
[05-traits-and-classes.md](./05-traits-and-classes.md). There's no dot-
method dispatch for `Array`/`Map`/`String`, so the whole stdlib surface
below is called the same way `Ok`/`Err`/`print` already are:
`push(arr, x)`, not `arr.push(x)`.

## Scalars

`Int`, `Float`, `Bool`, `String` — see
[03-types-and-inference.md](./03-types-and-inference.md). Strings support
`"${expr}"` interpolation (below).

`/` and `%` on two `Int`s truncate toward zero (C/Rust/Java convention,
matching native codegen's `sdiv`/`srem` exactly) — `-7 / 2 == -3`, not
`-4`; the remainder always has the same sign as the dividend
(`-7 % 2 == -1`), satisfying `a == (a/b)*b + a%b`. Any `Float` operand
(`Int` widens to `Float` when mixed) gets real, non-truncating
division/modulo instead.

## String interpolation

```
let name = "world"
println("hello ${name}, 1+2=${1 + 2}")   // hello world, 1+2=3
```

Any well-typed expression can appear inside `${...}` — the result is
stringified the same way `print`/`println` stringify their arguments
(`_stringify` in interpreter.py). Interpolations can nest arbitrarily
(`"${ "inner ${x}" }"` works) because the lexer's interpolation scanner
recursively re-enters string scanning.

A literal `${` (not an interpolation) is written `\${` — `println("price:
\${5}")` prints `price: ${5}`. `\$` on its own (not followed by `{`) is
also just a literal `$`.

Implemented entirely at the lexer level: a string containing `${` is
tokenized as an `ISTRING_PART` / `INTERP_START` (real tokens for the
embedded expression) / `INTERP_END` / `ISTRING_PART` ... sequence rather
than a single `STRING` token, with brace-depth tracking so a nested map
or class literal's own `{`/`}` isn't mistaken for the interpolation's
closing brace. The parser reassembles this into an
`InterpolatedStringExpr(parts)` AST node (alternating literal segments
and expressions); a plain string with no `${` is completely unaffected
(still a single `STRING` token/`StringLiteral` node).

## `Array<T>`

| Function | Signature | Notes |
|---|---|---|
| `push(arr, x)` | `(Array<T>, T) -> nil` | appends, mutates in place |
| `pop(arr)` | `(Array<T>) -> T` | removes & returns the last element; runtime error if empty |
| `len(x)` | `(Array<T> \| Map<K,V> \| String) -> Int` | one polymorphic builtin, shared with Map/String |
| `map(arr, fn)` | `(Array<T>, (T) -> U) -> Array<U>` | |
| `filter(arr, fn)` | `(Array<T>, (T) -> Bool) -> Array<T>` | |
| `reduce(arr, fn, init)` | `(Array<T>, (U, T) -> U, U) -> U` | |

## `Map<K,V>`

| Function | Signature | Notes |
|---|---|---|
| `keys(m)` | `(Map<K,V>) -> Array<K>` | |
| `values(m)` | `(Map<K,V>) -> Array<V>` | |
| `has(m, k)` | `(Map<K,V>, K) -> Bool` | |
| `remove(m, k)` | `(Map<K,V>, K) -> nil` | mutates; no-op if the key isn't present |

## `in` — membership test operator

`x in collection` (an infix operator, not a function — see
`02-syntax-grammar.md`'s `comparison` rule, same precedence tier as
`<`/`>`/`<=`/`>=`) — always returns `Bool`:

| Right side | Meaning | Left side must be |
|---|---|---|
| `Array<T>` | element membership (uses the same equality `==` uses — `true in [0, 1, 2]` is `false`, not conflated with `1`) | assignable to `T` |
| `Map<K,V>` | key membership — identical to `has(m, k)` | assignable to `K` |
| `String` | substring test | `String` |

Shares its keyword (`in`) with `for x in collection { ... }`, but
they're unrelated grammar productions — the for-loop's `in` is a fixed
separator in the for-statement itself, never parsed as this operator.
See `docs/decisions.md` ADR #17 for the full rationale, including why
`is` (Python's identity operator) was deliberately *not* added
alongside this — Omni has no reference-identity concept for it to mean.

## `Option<T>`

A concrete (non-generic-system) sum type — `Some(v)` or the bare literal
`none` — mirroring how `Result<T,E>` already exists without a general
generics story (see `../docs/decisions.md`'s open items). `none` is
type-compatible with any `Option<T>`, the same way `[]` unifies with any
`Array<T>`.

```
let a: Option<Int> = Some(5)
let b: Option<Int> = none
println(is_some(a))     // true
println(is_none(b))     // true
println(unwrap(a))      // 5 — runtime error if called on `none`
```

`T?`/`.?`/`??` sugar landed in **M6b** — `T?` as annotation sugar for
`Option<T>`, `obj.?field` for optional chaining (note: `.?`, not the more
familiar `?.` — it collides with the existing Result `?` try-operator;
see [03-types-and-inference.md](./03-types-and-inference.md) for why), and
`left ?? right` for nil-coalescing:

```
let found: Int? = Some(5)          // Int? is sugar for Option<Int>
let missing: Int? = none
println(found ?? 0)                // 5
println(missing ?? 0)              // 0

let opt_box: Option<Box<Int>> = Some(Box { value: 7 })
println(opt_box.?value)            // Some(7)
```

Full null-safety (implicit-null elimination checked everywhere a value
could be missing) is a broader, still-open goal — this milestone only
adds the three sugar forms on top of the `Option<T>` that already existed.

## `Result<T,E>`

`Ok`/`Err`/the `?` try-shorthand are unchanged from M7 — see
[07-error-handling.md](./07-error-handling.md). Phase B added direct
inspection, symmetric with `Option<T>`'s `is_some`/`is_none`/`unwrap`
(previously `Result` had *only* `?`-based propagation, with no way for a
caller to check Ok/Err and report an error itself instead of propagating
it further — needed by `omnic`'s own CLI driver):

| Function | Signature |
|---|---|
| `is_ok(r)` | `(Result<T,E>) -> Bool` |
| `is_err(r)` | `(Result<T,E>) -> Bool` |
| `unwrap_err(r)` | `(Result<T,E>) -> E` — runtime error if called on `Ok` |

`unwrap` itself also accepts a `Result` (not just `Option`) as of Phase B
— `unwrap(Ok(5))` is `5`, `unwrap(Err("bad"))` is a runtime error.
Matches Rust's own convention, where `.unwrap()` is shared between
`Option`/`Result` rather than two differently-named functions. `?` is
still the primary way to handle a `Result` inside a function whose own
return type is `Result`-shaped (or unannotated) — `unwrap` is for the
remaining case, extracting the payload when you're not in such a
function (or already know it's `Ok` and just want the value out — see
spec/10-self-hosting.md for why `omnic`'s own driver code needed this).

## `print` / `println` / `assert` / `panic` / `exit`

- `print(...)` / `println(...)` — variadic, any argument types (M3).
- `assert(cond: Bool, msg: String) -> nil` — runtime error (with `msg`)
  if `cond` is `false`. **`msg` is evaluated only when the assertion
  fails.** This is the one builtin that is not an ordinary call: an
  ordinary call evaluates its arguments first, so
  `assert(i < n, "index ${i} of ${n}")` in a loop would build a string
  on every iteration that passes, and an assertion nobody can afford to
  leave in is not an assertion. Both implementations short-circuit it —
  the interpreter in `Interpreter._eval_assert`, the native backend as a
  branch into a block that builds the message — so a `msg` expression
  with side effects runs only on failure. Rust's `assert!`, C's `assert`
  and Java's `assert` all behave the same way. **M31**, ADR #42.
- `panic(msg: String) -> nil` — unconditional, uncatchable runtime error
  (there is no `try`/`catch` in Omni — see
  [07-error-handling.md](./07-error-handling.md)). Statically typed as
  `Any` (never returns normally), so `return panic("...")` type-checks
  against any declared return type.
- `exit(code: Int) -> nil` — a clean, deliberate stop with `code` as the
  real process exit code, no error output. **M16.** Distinct from
  `panic`: not an error, a program ending itself on purpose. Also
  statically typed as `Any` (never returns normally); rejected inside
  `compute(pure)`. See
  [07-error-handling.md](./07-error-handling.md#panics-and-exit--the-other-two-ways-a-program-stops-m16)
  for the full runtime mechanics.

## File I/O and `args`

Not part of the original v1 stdlib scope (which explicitly deferred file
I/O) — added as **prerequisite infrastructure for Phase B**: a
self-hosted compiler running as an ordinary Omni program under the Phase
A interpreter has no other way to read the source file it's compiling or
write its transpiled output. See `../docs/roadmap.md`'s Phase B section.

- `read_file(path: String) -> Result<String, String>` — the file's
  contents, or an OS error message.
- `write_file(path: String, contents: String) -> Result<nil, String>` —
  overwrites the file (creating it if needed).
- `args: Array<String>` — a plain value, not a callable (it's fixed for
  the whole run): command-line arguments passed after `--` on the CLI,
  e.g. `omni run prog.om -- input.om output.py` → `args ==
  ["input.om", "output.py"]` inside `prog.om`.

## Explicitly out of scope for v1

Network I/O, `read_line`.
