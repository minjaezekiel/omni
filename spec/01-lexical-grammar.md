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

### Contextual keywords

`as`, `ref`, `value` and `mutating` are **not** in the list above. Each
is special in exactly one grammar position — `as` after an import path,
`ref` and `value` immediately before `class`, `mutating` immediately
before a method's `def` — and is an ordinary identifier everywhere else,
so `let as = 1`, `let ref = 1`, `let value = 1` and a field named
`mutating` are all legal. `value` makes the case on its own: it is one of
the most common field names there is, and appears 183 times in this
repository's own Omni source. Reserving a word
takes a name away from every program ever written in the language, which
is a cost worth paying only when the grammar genuinely cannot be
disambiguated without it. Rust reserved `ref` and then had to add raw
identifiers (`r#ref`) to hand it back.

`private` *is* reserved, which is an inconsistency worth naming rather
than hiding: it predates this rule, and un-reserving it is a separate
change with its own compatibility question.

See [14-modules-and-packages.md](./14-modules-and-packages.md) for `as`
and [05-traits-and-classes.md](./05-traits-and-classes.md) for `ref` and
`mutating`.

## Literals
- Int: digit sequence, e.g. `42`. Also **hex** (`0xFF`, `0XdeadBEEF`),
  **binary** (`0b1010_0110`) and **octal** (`0o755`) — the base is
  notation, not a type, so `0xFF == 255` and there is no second integer
  family to convert between. A radix prefix with no digits after it
  (`0x`, `0b2`) is a lexical error.
- `_` may separate digits in any numeric literal — `1_000_000`,
  `0xFF_FF`, `1_0.5` — and means nothing beyond readability.
- Float: digit sequence with a required fractional part, e.g. `3.14`.
  An optional exponent may follow: `e` or `E`, an optional `+`/`-`, then
  a digit sequence — `1.0e300`, `6.02e23`, `1.5E-8`. The fractional part
  stays required, so `1e300` is not a Float literal; `1.0e300` is —
  C, Rust, Go and Python all accept the bare form and Omni deliberately
  does not, because `Int` and `Float` never implicitly narrow into each
  other and a literal that is a Float has to look like one. `1e9` is
  refused with a message naming the fix rather than lexed as `1`
  followed by the name `e9`.

  A literal too large to hold — `1.0e400`, which is `inf` as an IEEE
  double — is refused at compile time, the same way an out-of-range Int
  literal is (ADR #45).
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
