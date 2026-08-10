# 01 — Lexical Grammar

Implemented in `../interpreter/omnilang/lexer.py`. Grown alongside the
grammar in [02-syntax-grammar.md](./02-syntax-grammar.md) — current
coverage: M1–M6b, Phase B.

## Identifiers
`[a-zA-Z_][a-zA-Z0-9_]*`

## Keywords
`def let var if else return class trait true false while for in break
continue compute async await spawn import`

`compute` is reserved even though it reads like an ordinary word — see
[08-compute-modifiers.md](./08-compute-modifiers.md). `async`/`await`/
`spawn` back structured concurrency — see
[06-concurrency.md](./06-concurrency.md). `import` is textual-include
only (Phase B) — see [10-self-hosting.md](./10-self-hosting.md).

## Literals
- Int: digit sequence, e.g. `42`
- Float: digit sequence with a required fractional part, e.g. `3.14`.
  An optional exponent may follow: `e` or `E`, an optional `+`/`-`, then
  a digit sequence — `1.0e300`, `6.02e23`, `1.5E-8`. The fractional part
  stays required, so `1e300` is not a Float literal; `1.0e300` is.
  *(M40 — until then the exponent form does not lex, and there is no
  other way to write a large float literal. See docs/roadmap.md.)*
- String: double-quoted, escapes `\n \t \r \" \\`. May contain `${expr}`
  interpolations (M11) — see [09-standard-library.md](./09-standard-library.md);
  a string with no `${` tokenizes exactly as before (a single `STRING`
  token). One with interpolation instead tokenizes as `ISTRING_PART` /
  `INTERP_START` / (the embedded expression's own tokens) / `INTERP_END`,
  repeated for each `${...}`.
- Bool: `true` / `false` keywords

`push`, `pop`, `len`, `map`, `filter`, `reduce`, `keys`, `values`, `has`,
`remove`, `assert`, `panic`, `Some`, `none`, `is_some`, `is_none`,
`unwrap` are stdlib builtins (M11), not reserved keywords — like
`Ok`/`Err`/`print`, they're ordinary global bindings and can in principle
be shadowed.

## Operators & punctuation
`{ } ( ) [ ] , : ; . .. .? ? ?? + - * / % = += -= *= /= %= == != < > <= >= && || ! ->`

`.?` (optional chaining) and `??` (nil-coalescing) are M6b. `.?` is
deliberately *not* spelled `?.` — see
[03-types-and-inference.md](./03-types-and-inference.md) for the
collision that forced the respelling (it would otherwise be ambiguous
with the existing `?` try-operator followed by ordinary `.` member
access, e.g. `result?.field`, valid since M7). Lexed the same way `..` is
lexed after `.` — a two-character lookahead, not a separate character
class.

## Comments
- Line: `// ...` to end of line
- Block: `/* ... */` (non-nested)

Whitespace (space, tab, `\r`, `\n`) is insignificant — no significant
indentation, no mandatory statement terminator (semicolons are optional,
consumed if present).
