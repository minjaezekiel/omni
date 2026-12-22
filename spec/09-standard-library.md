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

**Not everything in the standard library is a builtin.** As of M37 it
also contains Omni source, shipped at `../std/` and reached with an
ordinary `import` — see [Regular expressions](#regular-expressions-m37)
below. That is the preferred shape for anything new: a module both
runtimes execute *as Omni* cannot drift between them, and needs no
entry in `builtins.py`, `infer.py`, `ir/lower.py` and `llvm_from_ir.py`
apiece.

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
| `push(arr, x)` | `(Array<T>, T) -> None` | appends, mutates in place |
| `pop(arr)` | `(Array<T>) -> T` | removes & returns the last element; runtime error if empty |
| `len(x)` | `(Array<T> \| Map<K,V> \| String) -> Int` | one polymorphic builtin, shared with Map/String |
| `map(arr, fn)` | `(Array<T>, (T) -> U) -> Array<U>` | |
| `filter(arr, fn)` | `(Array<T>, (T) -> Bool) -> Array<T>` | |
| `reduce(arr, fn, init)` | `(Array<T>, (U, T) -> U, U) -> U` | |
| `sort(arr)` | `(Array<Int \| Float \| String>) -> None` | **in place**, ascending, unstable. **M34** |
| `sort_with(arr, less)` | `(Array<T>, (T, T) -> Bool) -> None` | **in place**, **stable**, any element type |
| `reverse(arr)` | `(Array<T>) -> None` | **in place**, any element type. **M34** |

`sort` and `reverse` mutate, like `push` and `remove`, and return `None`.
Sorting by an arbitrary comparator waits for **M35** (function values);
until then `sort` uses the built-in ordering of the element type.

**`sort` is a real O(n log n) sort** — introsort, quicksort with a
heapsort fallback once recursion passes `2·log₂ n`, which is what
libstdc++ and Rust's `sort_unstable` ship. It has no worst case a user
can trigger by choosing an input, which a plain quicksort does.

### `sort_with` — any ordering, and any element type

`sort(arr)` handles the three types that have a built-in ordering.
Anything else — descending, by a field, by a computed key — is
`sort_with(arr, less)`, where `less` answers **"does this element come
strictly before that one"**:

```
sort_with(people, def (a: P, b: P) -> Bool { return a.age > b.age })
sort_with(words, def (a: String, b: String) -> Bool { return len(a) < len(b) })
```

**One primitive, not three.** A strictly-less predicate is what every
other shape is written in terms of: descending is the arguments
swapped, by-field is a field read in the body, and a key function is a
closure over the key. A three-way `Int` comparison would be a second
convention for the same thing, and a key function would need an
ordering on the key *type*, which needs trait bounds Omni does not have.

**`sort_with` is stable; `sort` is not.** This is the split Rust ships
(`sort` beside `sort_unstable`) and it is not a free choice. With a
built-in ordering two equal elements are indistinguishable, so
instability is unobservable. With a comparator, two elements can compare
equal while *differing* — two people the same age — and then which comes
first is observable, and the reference interpreter and the native
backend have to agree about it. Any two stable sorts with the same
comparator produce the same permutation, so stability makes that
agreement structural. The cost is `O(n)` scratch memory, which is what
Rust and Python both pay for the same guarantee.

Equal elements therefore keep the order they were already in.

**A comparator that is not a consistent ordering gives a wrong order and
nothing worse.** `sort_with`'s bounds are index arithmetic computed
before any comparison, so a comparator that always answers `true`
leaves the array scrambled but intact — every element still present,
exactly once. That is Rust's guarantee rather than C++'s, where a
comparator that is not a strict weak ordering runs `std::sort` past the
end of the array.

**On `Float`, `sort` uses IEEE 754 totalOrder**, not `<`, with one
deliberate departure. The two agree everywhere `<` gives an answer;
totalOrder additionally decides the cases `<` cannot, placing `-0.0`
before `0.0`. This is Rust's `f64::total_cmp`, and it is what makes a
sorted array a *function of its input*: with `<` alone, an array
containing `nan` has no correct order, so two implementations could
disagree while both being right.

**Every `nan` sorts last, and they are all equal to each other** —
including negative ones, which totalOrder would place *first*. IEEE 754
leaves the sign of a `nan` produced by an invalid operation
**unspecified**, and it really does vary: `0.0 / 0.0` is a negative
`nan` when x86 computes it and a positive one when LLVM's constant
folder does, so ordering by that bit made the same backend sort the same
array two ways depending on whether the expression got folded. Sorting
must not depend on a bit the standard does not pin down.

Sorting is the only place `nan` and `-0.0` are ordered at all; `<` and
`==` are unchanged, and `nan == nan` is still `false`.

`sort` on an `Array` of classes, enums or `Bool` is a compile error —
there is no built-in ordering to use, and M35 is what will let one be
supplied.

## `String` (M33)

Strings are **immutable**. Every function here returns a fresh String
(or Array of them) and never modifies its argument, which is what makes
each result a candidate for D3's reference-count elision and D4's stack
allocation. There is deliberately no `StringBuilder`: `s += piece` in a
loop plus those two passes is the answer, not a second string type with
a second lifetime story (`docs/decisions.md` ADR #41).

| Function | Signature | Notes |
|---|---|---|
| `split(s, sep)` | `(String, String) -> Array<String>` | every piece, including empty ones: `split("a,,b", ",") == ["a", "", "b"]`. `split("", sep) == [""]`. An **empty `sep` panics** |
| `join(parts, sep)` | `(Array<String>, String) -> String` | `join([], sep) == ""` |
| `trim(s)` | `(String) -> String` | removes ASCII whitespace from both ends |
| `trim_start(s)` | `(String) -> String` | leading only |
| `trim_end(s)` | `(String) -> String` | trailing only |
| `upper(s)` | `(String) -> String` | **ASCII only** — see below |
| `lower(s)` | `(String) -> String` | **ASCII only** |
| `replace(s, from, to)` | `(String, String, String) -> String` | every occurrence, left to right, non-overlapping. An **empty `from` panics** |
| `repeat(s, n)` | `(String, Int) -> String` | `n == 0` gives `""`; a **negative `n` panics** |
| `find(s, needle)` | `(String, String) -> Int?` | byte index of the first occurrence, or `none`. `find(s, "") == Some(0)` |
| `starts_with(s, prefix)` | `(String, String) -> Bool` | `starts_with(s, "")` is `true` |
| `ends_with(s, suffix)` | `(String, String) -> Bool` | |
| `substring(s, start, end)` | `(String, Int, Int) -> String` | half-open: `start` inclusive, `end` exclusive. **Panics** unless `0 <= start <= end <= len(s)` |
| `chars(s)` | `(String) -> Array<String>` | length-1 Strings; `chars("") == []` |
| `to_int(s)` | `(String) -> Int?` | strict; `none` on anything else |
| `to_float(s)` | `(String) -> Float?` | strict; `none` on anything else |
| `to_string(x)` | `(Any) -> String` | any value's display form — identical to `"${x}"` |

**Whitespace** means the six ASCII characters ` `, `\t`, `\n`, `\r`,
`\v`, `\f` — a fixed set, so the two runtimes cannot disagree about it.

**`upper`/`lower` are ASCII-only**, and that is a commitment, not an
oversight. Unicode case mapping is locale-dependent (Turkish dotless
ı), not one-to-one (`ß` uppercases to two characters) and table-driven,
so committing to it here means shipping a table and a locale model.
Full Unicode case mapping is its own milestone; bytes outside
`a`–`z`/`A`–`Z` pass through unchanged.

**`find` and `to_int` return `Option`, never a sentinel.** `-1` for "not
found" is a value that indexes a string when a caller forgets to check
it, and Omni already has the type that says "there may be nothing here".
A language whose north star is safety does not ship the sentinel
(ADR #41).

**`to_int`/`to_float` are strict.** `to_int` accepts an optional `+`
or `-` and then one or more ASCII digits, and **nothing else** — no
surrounding whitespace, no underscores, no `0x`, and a value outside
`Int`'s range gives `none` rather than wrapping. `to_float` accepts an
optional sign, digits with at most one `.`, and an optional `e`/`E`
exponent with an optional sign — so `"inf"`, `"nan"` and `"0x1p3"` are
all `none`, even though a C `strtod` would accept them. Rust's
`str::parse` is strict for the same reason: a parse that silently
accepts more than it documents is a parse two implementations will
disagree about.

### Strings are byte-indexed (stated, not implied)

`len(s)` counts **bytes**, `s[i]` indexes **bytes**, `find` returns a
**byte** offset, and `substring`/`chars` cut on byte boundaries. Source
files are UTF-8, so a multi-byte character occupies more than one index
and `chars` will split it into its individual bytes.

This is written down rather than quietly changed because programs index
strings: a Unicode-correct `len` is a separate milestone with a real
cost (either O(n) length or a second representation), and moving to it
later would silently change what every existing program means. Go makes
the same choice and documents it the same way. Until that milestone, a
program that needs character counts should not use `len`.

## Numbers (M34)

| Function | Signature | Notes |
|---|---|---|
| `abs(x)` | `(Int) -> Int` / `(Float) -> Float` | **panics** on `abs(INT_MIN)`, which has no positive counterpart |
| `min(a, b)` | `(Int, Int) -> Int` / `(Float, Float) -> Float` | `nan` propagates; `-0.0` is below `0.0` — see below |
| `max(a, b)` | `(Int, Int) -> Int` / `(Float, Float) -> Float` | likewise |
| `sqrt(x)` | `(Float) -> Float` | `sqrt` of a negative is `nan`, not an error |
| `pow(x, y)` | `(Float, Float) -> Float` | |
| `floor(x)` | `(Float) -> Int` | **panics** if the result is not representable as an `Int` |
| `ceil(x)` | `(Float) -> Int` | |
| `round(x)` | `(Float) -> Int` | ties away from zero: `round(2.5) == 3`, `round(-2.5) == -3` |

`min`/`max` mix `Int` and `Float` the same way `+` does — the `Int`
widens, and the result is `Float`.

**On `Int`, `min` and `max` are `a < b ? a : b` and `a > b ? a : b`** —
one compare and one select, branchless, which is what makes them worth
being builtins rather than Omni source.

**On `Float` they are IEEE 754-2019 `minimum` and `maximum`**, which the
compare-and-select form is not, in two cases where `<` decides nothing:

- **`nan` propagates.** `min(nan, 1.0)`, `min(1.0, nan)`, `max(nan,
  1.0)` and `max(1.0, nan)` are all `nan`. The naive form is asymmetric
  here — no comparison against `nan` is true, so the *second* operand
  wins by default and the answer depends on argument order. It also made
  `min(nan, 1.0)` and `max(nan, 1.0)` both `1.0`. Propagating is what
  every other operation in Omni does with a `nan` (`nan + 1.0` is
  `nan`), and it matches Java's `Math.min` and Go's `math.Min`. C's
  `fmin` and Rust's `f64::min` instead return the non-`nan` operand
  (754-2008 `minNum`); 754-2019 replaced that operation because it
  discards the evidence that the data was bad.
- **`-0.0` is below `0.0`.** `min(-0.0, 0.0)` is `-0.0` and
  `max(-0.0, 0.0)` is `0.0`, in either argument order. They compare
  equal, so the naive form again returns whichever came second. This is
  the same total order `sort` uses (below), so `min(a, b)` is always the
  one `sort` would put first.

The cheaper intrinsic (`llvm.minnum`) leaves the signed-zero case
**unspecified** — either operand may be returned — and an unspecified
answer is one two implementations may differ on. Every input pair here
has exactly one correct result.

**`round` breaks ties away from zero**, matching C's `round`, Rust's
`f64::round` and LLVM's `llvm.round` — *not* Python's `round`, which
breaks ties to even (`round(2.5) == 2` there).

**`floor`/`ceil`/`round` return `Int`**, not `Float`. `Float` never
narrows to `Int` implicitly in Omni
([03-types-and-inference.md](./03-types-and-inference.md)) and there is
no conversion function, so returning a `Float` would leave the result
unusable as an index — the reason to call `floor` in the first place.
Rust returns `f64` because Rust has `as i64`; Omni does not. A value
that does not fit in an `Int` — including `nan` and `inf` — panics
rather than producing the poison `fptosi` would.

## Arithmetic edge cases

Written down because two implementations have to agree about them, and
because "whatever the hardware does" is the answer this language exists
to improve on.

- **`Int` arithmetic that leaves the range panics**, in both runtimes.
  `+`, `-`, `*` and unary `-` are checked: `9223372036854775807 + 1`
  stops the program rather than producing `-9223372036854775808`. C, Go,
  Java and release-mode Rust all wrap here, and wrapping is the one
  outcome that is *silently* wrong — the program keeps running with a
  number that is not the answer. Omni already refused every other
  integer overflow it could produce (`INT_MIN / -1`, `abs(INT_MIN)`, a
  `floor` result too large to narrow), so this is the completion of an
  existing rule rather than a new one. The cost is a flag test and a
  branch that a correct program never takes.
- **An integer literal too large to be an `Int` is a compile-time
  error**, not a runtime one, as in Rust and Go. `-9223372036854775808`
  is legal: a literal directly under a unary `-` may be one larger,
  since the smallest `Int` has no other spelling.
- **`Int` division or modulo by zero panics**, in both runtimes. There is
  no integer `nan` for it to produce, and the C answer — a hardware trap
  with no diagnostic — is not one. `INT_MIN / -1` panics too: its result
  is not representable.
- **`INT_MIN % -1` is `0`**, and does *not* panic. Only the quotient
  overflows; the remainder is exact, since -1 divides every integer.
  x86's `idiv` traps because it computes both at once, but that is a
  fact about the instruction rather than about the arithmetic — Java and
  Go both specify `0` here.
- **Sized integers (`Int8`..`UInt64`) are checked at their own width**
  (M40), in both runtimes: `+`/`-`/`*`/`/`/`%` and unary `-` panic on
  overflow the same way plain `Int` does, `MIN / -1` and division by zero
  panic, and `MIN % -1` is `0`. An **unsigned** sized value prints and
  compares unsigned (a `UInt64` above `2**63-1` is positive, `byte > 0`
  on a `UInt8` 200 is true). After M40 **no** Omni integer arithmetic is
  unchecked. See 03-types-and-inference.md and decisions.md ADR #49.
- **`Float` division by zero follows IEEE 754**: `1.0/0.0` is `inf`,
  `-1.0/0.0` is `-inf`, `0.0/0.0` is `nan`. No panic. Every language
  with IEEE floats does this (C, C++, Rust, Java, Go); Python is the
  outlier, and the reference interpreter used to follow Python here
  while compiled programs already followed IEEE.
- `nan` and infinities print as `nan`, `inf` and `-inf`.
- `nan` compares `false` against everything, including itself, so
  `nan == nan` is `false`. `sort` is the one place that needs a total
  order and gets one — see below.

## `Map<K,V>`

| Function | Signature | Notes |
|---|---|---|
| `keys(m)` | `(Map<K,V>) -> Array<K>` | |
| `values(m)` | `(Map<K,V>) -> Array<V>` | |
| `has(m, k)` | `(Map<K,V>, K) -> Bool` | |
| `remove(m, k)` | `(Map<K,V>, K) -> None` | mutates; no-op if the key isn't present |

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
- `assert(cond: Bool, msg: String) -> None` — runtime error (with `msg`)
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
- `panic(msg: String) -> None` — unconditional, uncatchable runtime error
  (there is no `try`/`catch` in Omni — see
  [07-error-handling.md](./07-error-handling.md)). Statically typed as
  `Any` (never returns normally), so `return panic("...")` type-checks
  against any declared return type.
- `exit(code: Int) -> None` — a clean, deliberate stop with `code` as the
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
- `write_file(path: String, contents: String) -> Result<None, String>` —
  overwrites the file (creating it if needed).
- `args: Array<String>` — a plain value, not a callable (it's fixed for
  the whole run): command-line arguments passed after `--` on the CLI,
  e.g. `omni run prog.om -- input.om output.py` → `args ==
  ["input.om", "output.py"]` inside `prog.om`. In a compiled binary it
  is `argv[1:]` — the program's own name is never included, in either
  runtime.

## Standard input

- `read_line() -> Option<String>` — the next line, or `none` at end of
  input. **The line terminator is not part of the line**: a trailing
  `\n`, and a `\r` immediately before it, are removed.
- `read_all() -> String` — every remaining byte of standard input. The
  empty String at end of input.

```
while true {
    match read_line() {
        case Some(line) => println("> " + line)
        else => break
    }
}
```

**An `Option`, not a `Result`.** End of input is the ordinary way
reading stops, not a failure, so `none` means "no more input" and
nothing else. A genuine read error, and a NUL byte in the input (which
an Omni String cannot hold — see "What a String is"), both **panic**
with the wording `read_file` uses for the same cause. That keeps `none`
unambiguous; `read_file` can report those as `Err` because it already
returns a `Result`.

**The terminator is stripped**, which is Go's `bufio.Scanner` rather
than Python's or Rust's. The common case is "read a line and use it",
and a terminator that survives into a comparison fails for an invisible
reason — particularly a `\r` from a CRLF file read on a Unix host.
`read_all` keeps every byte, so nothing is unreachable.

A final line with no terminator is still a line. Only "end of input with
nothing read" is `none`.

### Time (M46)

Three builtins, and `std/time.om` on top of them.

| Call | Type | Notes |
|---|---|---|
| `now_ns()` | `() -> Int` | nanoseconds since the Unix epoch, UTC |
| `monotonic_ns()` | `() -> Int` | nanoseconds from an arbitrary origin, never decreasing |
| `sleep_ns(n)` | `(Int) -> None` | a non-positive `n` returns at once |

**Nanoseconds as an `Int`, not seconds as a `Float`.** A `Float` has 53
bits of mantissa and epoch nanoseconds need 61, so a `Float` timestamp
loses precision now and loses more every year. `std/time.om` offers
`as_seconds()` where a caller wants to give that away.

**Two clocks, and they are not interchangeable.** `now_ns` is the wall
clock: it is what a timestamp means and it is adjustable, so a duration
computed from two readings can be negative. `monotonic_ns` only moves
forward and its origin is arbitrary, so only the *difference* between
two readings means anything, and only within one process.

`std/time.om` adds durations (`seconds`, `millis`, `micros`,
`as_seconds`, `elapsed`), the civil calendar (`utc`, `timestamp`,
`weekday`, `day_of_year`, `is_leap_year`, `days_in_month`) and RFC 3339
(`iso8601`, `format`, `parse_iso8601`). **UTC only**: local time needs
the IANA time-zone database, which changes several times a year by
political decision, and a stale embedded copy is worse than none.

### The process and its environment (M47)

| Call | Type | Notes |
|---|---|---|
| `getenv(name)` | `(String) -> Option<String>` | `none` is *unset*; `Some("")` is set-and-empty |
| `setenv(name, value)` | `(String, String) -> Result<Bool, String>` | an empty name, or one containing `=`, is refused |
| `unsetenv(name)` | `(String) -> Result<Bool, String>` | removing what is not there is success |
| `environ()` | `() -> Map<String, String>` | a snapshot, split at each entry's **first** `=` |
| `cwd()` | `() -> Result<String, String>` | fails if the directory was deleted underneath |
| `chdir(path)` | `(String) -> Result<Bool, String>` | |
| `remove_file(path)` | `(String) -> Result<Bool, String>` | `unlink(2)`; refuses a directory |
| `rmdir(path)` | `(String) -> Result<Bool, String>` | one **empty** directory, never a tree |
| `rename(from, to)` | `(String, String) -> Result<Bool, String>` | atomic within a filesystem |
| `pid()` | `() -> Int` | cannot fail |

**`getenv` is an `Option` because unset and empty are different
states.** `PAGER=""` means "no pager", not "no preference", and
returning `""` for both makes that unsayable.

**`rmdir` is not recursive.** `rm -rf` behind a short name is an
unbounded delete, and the usual mistake destroys everything reachable.
`std/os.om`'s `remove_tree` is the recursive form, with the recursion
written out and `""` and `/` refused.

`std/os.om` adds `walk`, `remove_tree`, `copy_file`, `write_under`,
`home`, `temp_dir`, `env_or` and `is_file`. It deliberately does **not**
re-export the builtins above: a second name for one thing is how two
names drift apart.

`std/os/path.om` is lexical path manipulation — `join`, `join_all`,
`basename`, `dirname`, `extension`, `stem`, `is_absolute`, `components`,
`normalize` — matching POSIX exactly as CPython's `posixpath` defines
it. Nothing in it touches the disk, so `normalize` cannot fail and
cannot be raced; it also does not follow symlinks, and so may name a
different file than resolving the path would.

**Reachable either way.** `std/os.om` re-exports it with
`export import` ([spec/14](./14-modules-and-packages.md)), so
`os.path.join(...)` works after importing `std/os.om` alone; importing
`std/os/path.om` directly `as path` gives `path.join(...)`. The second
form is what Python's `os.path` actually is — a separate module exposed
under a name — and it is also how to get at `path` without `os`.

### Randomness and cryptography (M48)

| Call | Type | Notes |
|---|---|---|
| `random_bytes(n)` | `(Int) -> Result<Array<Int>, String>` | CSPRNG bytes, values 0..255 |

**`Array<Int>`, not `String`.** Random bytes include `0x00`, and an Omni
String is NUL-terminated *and* length-cached, so it cannot hold one —
the same invariant behind `from_byte(0)`'s refusal.

One builtin, because a CSPRNG needs the operating system: anything else
is predictable and so is not randomness. `std/crypto.om` builds the rest
in Omni — `sha256`, `sha256_bytes`, `hmac_sha256`, `hex_encode`,
`hex_decode`, `base64_encode`, `base64_decode`, `constant_time_equal`,
`random_hex`, `random_token`.

**`base64_decode` is strict** — length a multiple of 4, padding only as
a trailing run, no characters outside the alphabet. A lenient decoder
lets two different inputs decode to the same bytes, which is one of the
ways a signature check gets bypassed.

**There is no password hashing function.** A password needs a
deliberately slow, memory-hard function; SHA-256 is the opposite by
design, so the function that would invite the mistake is absent rather
than present with a warning.

### The rest of the filesystem (M44)

| Call | Type | Notes |
|---|---|---|
| `exists(path)` | `(String) -> Bool` | the name is there, whatever it is |
| `is_dir(path)` | `(String) -> Bool` | false for a file, false for nothing |
| `file_size(path)` | `(String) -> Result<Int, String>` | bytes |
| `mkdir(path)` | `(String) -> Result<Bool, String>` | parents too; an existing directory is success |
| `append_file(path, s)` | `(String, String) -> Result<Bool, String>` | creates the file if absent |
| `list_dir(path)` | `(String) -> Result<Array<String>, String>` | names, **sorted**, without `.` and `..` |

**`exists` and `is_dir` are `Bool`, not `Result`.** "It is not there" is
the answer to both questions, not a failure to answer them; wrapping it
would make every caller unwrap an `Err` that only ever means what the
`false` already means.

**`mkdir` is `mkdir -p`.** It creates parents, and an existing directory
is success. Both are what the caller wanted anyway: creating one level
at a time is a loop every caller would write, and treating an existing
directory as failure makes every caller write
`if !exists(p) { mkdir(p) }` — which is a race as well as noise. An
existing *file* at that path is still an error.

**`list_dir` is sorted, and that is not a convenience.** `readdir(3)`
returns entries in whatever order the filesystem keeps them, which is
not the order the reference interpreter's `os.listdir` returns — so an
unsorted answer would make the two runtimes print different things for
the same directory. Sorting makes the result a function of the
directory's contents. Names only, not paths: joining is the caller's
business and it already knows the directory it asked about.

`mkdir` and `append_file` carry `Result<Bool, String>` rather than the
`Result<None, String>` that `write_file` answers, and the `true` carries
nothing. The original reason — that `None` could not be written down —
is gone as of M49, which made it spellable as both a type and a value.
These two keep the `Bool` so that no program that already matches on
them changes meaning; the inconsistency between the three is real, is
cosmetic, and is a deliberate hold rather than an oversight. New
functions should answer `Result<None, String>`.

**The error message is `strerror(errno)`** — "No such file or
directory", "Permission denied" — and nothing else. M38 gave the native
backend real file I/O on POSIX descriptors, and Python's
`[Errno 2] No such file or directory: 'x'` rendering is not something a
C program can reproduce; `OSError.strerror` *is* `strerror(errno)`, so
both runtimes report an I/O failure with the same words. The path is
already something the calling program knows, and can add.

All three compile natively as of **M38** (ADR #51). A partial `write` is
retried until the buffer is drained: `write(2)` is allowed to stop
short, and treating one short write as success is the classic way a file
ends up silently truncated.

## What a String is

A **NUL-terminated UTF-8 byte sequence containing no NUL byte.**
`len(s)`, `s[i]` and `substring` all count bytes, not characters, which
is why `len("héllo")` is 6.

**`len(s)` is O(1)** (M42). It was `strlen` until then, which made
`while i < len(s)` quadratic — the bound rescanned the string every
iteration, and so did `s[i]`'s bounds check. A String allocation now
carries its byte length in a word ahead of its ARC header, measured on
first ask and remembered; a literal's length is written in at compile
time. The value is still one pointer wide and still an ordinary C
string. See ADR #56.

The "no NUL byte" half is a real restriction and a deliberate one. A
compiled Omni String is a bare NUL-terminated `i8*`, so `len` is
`strlen`; before this was enforced, a file read with an embedded NUL
made `omni run` answer 3 where a compiled binary answered 1 on the same
input. `read_file` now returns `Err` for such a file — it reads *text*,
and a NUL byte means it is not text. Binary data belongs in
`Array<UInt8>`.

Rust draws the same line, with two types (`String` allows NUL, `CString`
does not). Omni has one string type and takes `CString`'s rule, because
that is what lets a String cross the FFI boundary as a `const char*`
with no copy and no conversion — see [11-ffi.md](./11-ffi.md) and ADR
#55.

## Modular arithmetic (M41)

```
wrapping_add(a, b)    wrapping_sub(a, b)    wrapping_mul(a, b)
```

Both arguments the same integer type, result that type, wrapping at its
width. Omni's `+`/`-`/`*` panic on overflow (ADR #45/#49) because a
wrapped sum is a number that is not the answer — but for a hash, a PRNG
or a checksum, arithmetic mod 2^n *is* the definition. FNV-1a is not a
computation that overflowed.

Named functions rather than operators on purpose: wrapping is rare and
load-bearing, and it should read as itself. See
[03-types-and-inference.md](./03-types-and-inference.md) for the bitwise
operators these accompany.

## Regular expressions (M37)

`std/regex.om` — **the standard library's first module, and it is
written in Omni.** Not a builtin in either runtime: the tree-walker and
a compiled binary execute the same source, so there is no second
implementation free to disagree with the first. Reached with an ordinary
import:

```
import "std/regex.om"
```

An `import` path that is not explicitly relative (`./` or `../`)
resolves against the Omni installation rather than against the importing
file, so a program in any directory reaches the same module.

### The surface

```
regex(pattern: String) -> Result<Regex, String>
regex_span(re: Regex, s: String) -> Array<Int>        // [start, end], or []
regex_match(re: Regex, s: String) -> Bool
regex_find(re: Regex, s: String) -> Option<String>
regex_find_all(re: Regex, s: String) -> Array<String>
regex_replace(re: Regex, s: String, to: String) -> String
regex_split(re: Regex, s: String) -> Array<String>
```

**A pattern is compiled once**, by `regex(...)`, and an invalid one is
an `Err`, never a panic — patterns are often data, and a program that
reads one from a config file should be able to report the problem rather
than die. Every other function takes the compiled `Regex`. There is
deliberately no convenience form that takes a pattern String and caches
on it: the compile is the expensive step, and a cache keyed on the
pattern string would be a global the program can neither see nor bound.

Patterns are Strings. There is no `/pattern/` literal, so the lexer is
unchanged and the escaping rules are the ones you already know.

### Supported syntax

| | |
|---|---|
| literals | any character, and `\.` `\*` `\\` … to escape one |
| `.` | any character except a newline |
| `*` `+` `?` | greedy repetition, stackable (`a*?` is `(a*)?`) |
| `\|` | alternation |
| `( )` | grouping, for precedence only — v1 has no capture groups |
| `[abc]` `[^abc]` `[a-z]` | character classes, negation, ranges |
| `\d \w \s \D \W \S` | ASCII shorthands |
| `\n \t \r` | the characters they name |
| `^` `$` | start and end of the subject |

`]` first in a class is a literal `]`; `-` first or last is a literal
`-`. Both as POSIX and every other engine have them.

### Semantics

**Leftmost-first**, the semantics Perl, Python, Go and Rust all give:
the earliest start wins, and among matches starting there the pattern's
own alternation order decides. `a|ab` finds `a` in "ab"; `ab|a` finds
`ab`. This is *not* POSIX leftmost-longest.

An empty match advances the cursor by one, so `regex_find_all` of `a*`
over `"b"` is two empty matches — before and after the `b` — for the
same reason Python's `re.findall` gives two. `regex_split` is the one
deliberate divergence from Python: it **skips** empty matches as
separators, because splitting on a pattern that can match nothing would
otherwise return one empty string per character, which is never what was
meant.

### What is deliberately not here, and why

**No backreferences and no lookaround.** Neither is expressible in a
finite automaton, and admitting either is exactly what forces an engine
back into backtracking.

The engine is a Thompson NFA simulated by a Pike VM: it visits each
program counter at most once per input position, so the work is
O(len(pattern) × len(input)) on **every** input — including the ones
that make a Perl-style engine take exponential time. `(a+)+b` against
2000 `a`s returns immediately here; Python's own `re` needs roughly a
third of a second for 22 characters. ReDoS is a security bug rather than
a performance quirk, and Go's `regexp` and Rust's `regex` refuse
backtracking for the same reason. See ../docs/decisions.md ADR #53.

Also not here, and tracked rather than forgotten: capture groups
(the VM already carries slot zero per thread; widening it to a slot
array is the whole change), non-greedy quantifiers, and Unicode-aware
`\w`/`\d`/`\s` — ASCII today, because doing it properly needs
character property tables and faking it would be worse than not having
it.

## Bytes and numbers — `byte_at` / `from_byte`

| Call | Type | Notes |
|---|---|---|
| `byte_at(s, i)` | `(String, Int) -> Int` | the byte's value, 1..255; bounds-checked like `s[i]` |
| `from_byte(v)` | `(Int) -> String` | a length-1 String holding byte `v` |

An Omni String **is** a byte array, and until these there was no
conversion between a byte and a number in either direction: `s[i]` gives
a length-1 String and `to_int` only parses digits. So UTF-8 encoding,
hex, base64 and any hash function were not writable in Omni at all —
which is how `std/json.om` found the gap, needing `\uXXXX` to become
bytes. Omni's own escape set is `\n \t \r \" \\ \$`, so there is no
literal for byte `0x80`.

`from_byte` **allocates nothing**: the 256 one-byte Strings were already
interned for `s[i]` (ADR #68), and this reaches the same table from the
other side.

**`from_byte(0)` is refused.** An Omni String is NUL-terminated and
cannot hold a NUL (see "What a String is"), so a String made from byte 0
would be one whose `len` disagreed between the two runtimes. `byte_at`
and `from_byte` are otherwise exact inverses over 1..255.

## JSON — `std/json.om`

```
import "std/json.om" as json

match json.parse(text) {
    case Ok(doc) => {
        match json.get(doc, "name") {
            case Some(field) => println(json.as_string(field) ?? "?")
            else => println("no name")
        }
    }
    case Err(message) => println("bad JSON: " + message)
}
```

- `parse(text) -> Result<Json, String>`, `render(value) -> String`
- `get(value, key)`, `at(value, index)` — `Option<Json>`
- `as_string`, `as_int`, `as_float`, `as_bool` — `Option<T>`; `is_null`
- `quote(s) -> String` — a String as a JSON string literal

**A document is a recursive `enum`, not a `Map<String, Any>`.** An `Any`
holds a scalar and deliberately cannot hold a container
([03-types-and-inference.md](./03-types-and-inference.md), ADR #52), so
the obvious shape cannot represent `{"a":{"b":1}}` at all. An enum can,
it is exhaustively matchable, and taking a value out is a `match` the
compiler checks rather than a cast that panics at runtime.
`serde_json::Value` and Swift's `JSONValue` are the same shape for the
same reason.

**Written in Omni**, like `std/regex.om`, so both runtimes execute the
same parser and there is no second implementation free to disagree about
an escape or a number.

**Object keys render sorted**, which JSON does not require. A `Map`'s
iteration order is not part of its meaning, so without this the same
value could render two ways and neither would be wrong — and
`render(parse(x))` would not be testable.

**Nesting is capped at `MAX_DEPTH` (256).** Recursive descent on
`[[[[…]]]]` recurses once per bracket, so enough brackets is a stack
overflow an attacker chooses rather than a bug a user hits. serde_json
caps at 128. Same argument that makes the regex engine a Thompson NFA.

**Stricter than Python in exactly one place: a lone surrogate.**
`"\ud800"` is accepted by Python's `json`, whose `str` can hold an
unpaired surrogate; an Omni String is bytes, and a lone surrogate has no
UTF-8 encoding to produce. RFC 8259 agrees. Everything else matches
Python's `json` case for case — `tests/test_json.py` checks that
against it directly, through both runtimes.

## Explicitly out of scope for v1

Network I/O.

`read_line` was on this list and is no longer: it is the difference
between a language that compiles programs and one that writes tools, and
nothing about it needed the network story settled. See "Standard input"
above.
