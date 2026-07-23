# 10 — Self-Hosting (`omnic`)

Phase B. Source lives in `../compiler/omnic/`, entirely separate from the
Phase A reference interpreter (`../interpreter/`), which stays on
permanently as a differential-testing oracle (see `../docs/decisions.md`
#1 and `../docs/roadmap.md`'s Phase B section) — it isn't a throwaway
bootstrap stage.

## Strategy

`omnic` is written in Omni itself. Stage 0 is the Phase A Python
interpreter running `omnic.om` (or, once it's split across files, its
entry point) as an ordinary Omni program — no different from running any
other `.om` file. Stage 0's `omnic` then compiles itself: Stage 0 compiles
`omnic`'s own source → Stage 1; Stage 1 recompiles the same source →
Stage 2; Stage 1's output and Stage 2's output must be byte-identical —
that fixed point is the proof self-hosting actually works, not just that
it happens to run once under Python.

Target output for Stage 0/1 is Omni → Python transpilation, reusing the
trusted Python substrate rather than building a new execution engine at
the same time as bootstrapping (`../docs/roadmap.md` explicitly calls out
keeping "self-hosting correctness" and "LLVM codegen correctness" as
separate risks — Phase C's native backend is a later, separate effort).

## `import "./other.om"` — a real prerequisite, not a nice-to-have

Splitting `omnic` across files (`lexer.om`, `parser.om`, ...) needs some
way for one file to reference another's declarations. Omni had no
import/module system *at all* — `../docs/decisions.md`'s open items had
anticipated needing one ("minimal `import './other.om'` textual include
is enough") but it was never implemented, since nothing before Phase B
needed multiple `.om` files to share code.

Implemented exactly as scoped — a new `import` keyword, followed by a
string-literal relative path, resolved **eagerly at parse time**: the
imported file is recursively tokenized and parsed, and its top-level
declarations are spliced directly into the importing program's statement
list in place of the `import` itself (which never appears in the
resulting AST — it's a preprocessing directive, not a runtime construct).
Not a real module/namespace system — no exports list, no qualified names,
no per-module scoping. That's deliberate: it's exactly what a
single-pass, no-separate-compilation-unit compiler needs and no more.

Two things worth being precise about, since both were wrong on the first
pass:

- **Cycles and diamond imports.** `main.om` importing both `a.om` and
  `b.om`, each of which imports `helper.om`, must parse `helper.om`
  exactly once. The first implementation passed an *immutable* `frozenset`
  of already-imported paths down to each recursive sub-parse — which
  correctly stops a parser from re-importing anything on its own ancestor
  chain, but each sibling branch (`a.om`'s sub-parse and `b.om`'s
  sub-parse) started from the same frozen snapshot and had no way to see
  what the *other* branch had already imported, so `helper.om` was
  parsed twice. Fixed by sharing one *mutable* `set`, by reference,
  across every parser spawned from the same root parse — a file is
  marked as imported the moment resolution starts on it (before
  recursing), so every parser sharing that set — ancestors, siblings, all
  of them — sees it immediately.
- **Resolution is relative to the importing file**, not the process's
  working directory — `Parser` needs to know its own file's path to
  resolve `./other.om` against `file_path.parent`, which is why
  `Parser.__init__` grew a `file_path` parameter (defaulting to `None`;
  `import` is a parse error without one — fine, since only file-backed
  parses need it, and every unit test constructing a `Parser` from a bare
  string continues to work unchanged).

## Porting `lexer.py`/`tokens.py` — adaptations, not transliteration

`compiler/omnic/lexer.om` is a complete port of
`../interpreter/omnilang/{tokens,lexer}.py`, verified to produce a
byte-for-byte identical token stream to the Python reference lexer across
every file in `../examples/` (golden examples and the error corpus) and,
tokenizing its own ~500-line source, 3046/3046 tokens matching exactly.
Three deliberate adaptations, not bugs or gaps:

- **`TokenType` (a Python `Enum`) becomes plain `String` constants**
  (`TT_INT = "INT"`, etc.) — Omni has no enum/sum-type construct for this.
- **Exceptions become `Result<T, String>` + `?` propagation** — Omni has
  no exceptions (`../docs/decisions.md` #8). Every scanning method that
  can fail returns a `Result`; errors propagate via `?` through the same
  recursive structure the Python version uses (`scan_string` ↔
  `scan_interpolation_body` ↔ `scan_token`), with `?` only requiring
  the *calling* function's own return type to be `Result`-shaped or
  unannotated (`AnyType`) — see spec/03's `_synth_TryExpr` note.
- **No string slicing** (`source[a:b]` has no Omni equivalent) — every
  token's text is built by concatenation as the scanner consumes
  characters one at a time (single-character `String` indexing, below),
  the same accumulator technique `_scan_string`'s own M11 interpolation
  handling already used in Python (`chars: list[str]`, `"".join` at the
  end).
- **No `<`/`>` string comparison exists** (only numeric) — character
  classification (digit/alpha) uses `Map<String, Bool>` lookup tables
  built once at module load, instead of range checks like
  `ch >= "a" && ch <= "z"`.

## Gaps this surfaced in the Phase A language/interpreter

Writing `lexer.om` — the simplest possible piece of `omnic` — surfaced
six real gaps in six hours of actual use, none caught by ~300 unit tests
across ten milestones. All were fixed rather than worked around (except
the last, which is a language-shape question, not obviously a bug),
since every one would have blocked `parser.om`/`types.om`/`codegen.om`
too:

1. **No file I/O or `args`.** A self-hosted compiler running as an
   ordinary Omni program had no way to read the source file it's
   compiling or write its output. Added `read_file`, `write_file`
   (`Result`-returning), and a plain `args: Array<String>` value
   (command-line arguments after `--`) — see spec/09-standard-library.md.
2. **No spellable `Any`.** Every unannotated binding gets `AnyType`
   implicitly, but a *class field*'s annotation isn't optional (unlike a
   `let`/param), so there was no way to declare "this field can hold any
   type" — needed for `Token.literal`, which holds an `Int`, `Float`,
   `String`, or `Bool` depending on the token kind. `_resolve_type` now
   accepts `"Any"` as a type name, resolving to the same `AnyType` that
   already existed internally.
3. **Strings weren't indexable at all.** `_read_index`/`_synth_IndexExpr`
   only handled `Array`/`Map`. A lexer fundamentally needs character
   access. Added read-only single-character indexing (`s[i]` → a
   length-1 `String`, matching Python's own string-indexing semantics
   since Omni has no separate `Char` type) — deliberately no slicing, no
   `s[i] = "x"` assignment.
4. **Trailing commas were rejected everywhere.** `let KEYWORDS: Map<...> =
   { "def": TT_DEF, ... , }` (a natural, idiomatic way to write a
   multi-line literal) failed to parse — every comma-separated list in
   the grammar (array/map/class literals, function params, call args,
   type param lists, generic type arguments) used a
   `while True: <item>; if not match(COMMA): break` loop that, after
   consuming a trailing comma, unconditionally tried to parse *another*
   item and choked on the closing delimiter instead. Fixed by checking
   for the closing token immediately after matching a comma, in all seven
   call sites.
5. **Class methods couldn't see top-level functions or `let`s.** The
   single most impactful bug found: a method body was type-checked
   against `TypeEnv(self._builtin_env)` — a scope containing only
   `print`/`println`/`none`/`args`, never the file's own top-level
   functions or constants. `helper()` or `SOME_CONSTANT` referenced from
   inside *any* method raised "undefined variable", even though the
   *runtime* had never had this bug (methods already execute with
   `Environment(self.globals)`, seeing everything). Fixed by
   restructuring `check_program`'s pass ordering: class *signatures*
   (fields, method types) still register in an early bulk pass, so
   classes can still forward-reference each other regardless of order,
   but method *bodies* are now checked in a final pass, after every
   top-level statement — by which point `global_env` has accumulated
   every top-level function and `let`/`var`, exactly matching what a
   method can actually see at the point it's ever invoked in practice
   (always after the whole top-level file has run).
6. **No escape for a literal `${` in a string.** `self.emit(TT_INTERP_START,
   "${", ...)` — writing the two-character text `${` as a plain string
   literal — doesn't work, because Omni's *own* lexer treats `${` inside
   any string as the start of interpolation, and there's no escape
   sequence for a literal `$`. Worked around in `lexer.om` itself via
   string concatenation (`"$" + "{"`), not fixed at the language level —
   unlike the other five, this is arguably correct behavior (you're
   describing the character that starts interpolation) more than a bug,
   and a `\$` escape is a plausible but non-blocking future addition, not
   pursued here since a workaround was one line.

None of these were found by writing new test cases speculatively — they
were found by writing one real, complete, non-trivial program and hitting
every one of them in the course of normal use. That's the concrete value
self-hosting was chosen to provide (see the earlier discussion in this
project about self-hosting vs. writing `omnic` in Rust): a language whose
own compiler can't be written in it doesn't get this kind of signal.

## Testing (lexer.om)

`compiler/omnic/lexer.om` has no dedicated Python-side unit tests (it
*is* the artifact under test) — its correctness is established
differentially, by comparing its token stream against
`../interpreter/omnilang/lexer.py`'s (`omni tokens`) across every file in
`../examples/`, run via `omni run compiler/omnic/lexer_cli.om -- <file>`.
Each of the six gaps above does have a regression test in
`../interpreter/tests/` (grep for "Phase B" in `test_types.py`,
`test_parser.py`, `test_interpreter.py`) covering the *language-level*
fix directly, independent of `omnic` itself.

## `parser.om`: representing an AST with no tagged unions

`compiler/omnic/parser.om` ports `../interpreter/omnilang/{ast_nodes,
parser}.py` — the harder of the two "adapt this to a language with no sum
types" problems `omnic` faces (`lexer.py`/`tokens.py` only needed this for
one enum; `ast_nodes.py` has ~34 distinct node shapes).

**Every node is one class, tagged by a string kind:**

```
class Node { kind: String, line: Int, column: Int, fields: Map<String, Any> }
```

`kind` matches `ast_nodes.py`'s class names exactly (`"BinaryExpr"`,
`"IfStmt"`, ...); `fields` holds whatever that kind needs, keyed by the
same names the Python dataclass fields use. An optional field (`LetStmt`'s
`type_annotation`, `IfStmt`'s `else_block`) is simply omitted from the map
when absent — checked with `has(node.fields, "key")`, never assumed
present. Position lives directly on every `Node` (`line`/`column`) rather
than in a side table keyed by identity the way `ast_nodes.py`/`parser.py`
need (frozen dataclasses are structurally-equal and would collide as dict
keys) — a plain class field sidesteps that problem entirely; Omni has no
`id()`-equivalent to replicate the Python approach even if it were wanted.

**The load-bearing discovery: map literals don't unify against an
expected type.** The very first construction attempt —
`node("ForStmt", ..., { "var_name": var_name, "iterable": iterable, "body": body })`,
mixing a `String` and two `Node` values in one literal — failed to
type-check: `map values must all have the same type — found String and
Node`. Array/map literal synthesis (`_synth_MapLiteral`/`_unify_all`) only
ever unifies the literal's own value expressions against *each other*; it
never consults an expected type from context, even when the enclosing
`let`/parameter is explicitly annotated `Map<String, Any>`. Every real
compiler-node constructor needs exactly this (mixed String/Node/Bool/Array
fields in one map), so this wasn't a one-off.

Considered and rejected: making array/map literal synthesis properly
bidirectional (consult an expected-type hint from `_check_LetStmt` etc.
before falling back to unification) — the *correct*, principled fix, but
a real type-checker architecture change with its own risk, mid-Phase-B.
Went with the pragmatic option instead, which needs zero interpreter
changes: an **empty** map literal already synthesizes as `Map<Any, Any>`
(nothing to unify), and assigning into it via `m["key"] = value`
one field at a time only ever checks each value against `Any` — which
always succeeds. So `parser.om` builds every mixed-type node's fields
incrementally:

```
var f: Map<String, Any> = {}
f["op"] = op
f["left"] = left
f["right"] = right
return node("BinaryExpr", line, column, f)
```

More verbose than a single literal, but it's exactly the same shape as
the *already-working* pattern the parser used for optional fields before
this was even an issue — just applied everywhere a node mixes types, not
only where a field is conditionally present. ~15 of the ~30 node
constructors needed this (the ones whose fields are all the same type —
`WhileStmt { condition, body }`, both `Node` — unify fine as plain
literals and didn't need touching).

**`import`'s textual-include semantics bit immediately, a second time.**
`parser.om` imports `lexer.om` for `Token`/`tokenize`/the `TT_*`
constants. `lexer.om` ended with a bare `main()` call (its CLI driver).
Since `import` splices in *everything* at the top level, running
`parser.om`'s own driver also silently ran `lexer.om`'s — both drivers
read the same `args`, so `omni run parser_cli.om -- file.om` printed the
full token stream *and then* the parsed statement list. This is the
textual-include analog of C's `#include`-ing a `.c` file with a `main()`
in it — not a bug in `import` itself, but a real hazard in how a file
meant to be imported is structured. Fixed by convention, not by changing
`import`: every `omnic` source file that's meant to be a dependency
(`lexer.om`, `parser.om`, ...) defines `main()` but never calls it at the
top level; a separate, tiny `*_cli.om` file (`lexer_cli.om`,
`parser_cli.om`) does `import "./x.om"` then calls `main()`, and is what
actually gets run standalone. This is the pattern every future `omnic`
file follows.

**`unwrap()` extended to `Result`, not just `Option`.** Writing a test
driver that needs a `Result`'s `Ok` payload *without* using `?` (because
the enclosing function's return type isn't Result-shaped, or because the
error was already reported and the caller just wants the value) had no
way to do it — `unwrap()` only recognized `Some`/`none`, and there was no
`Result` equivalent at all. Extended `unwrap()` to also accept
`Ok`/`Err`, matching Rust's own convention (`Result::unwrap()` and
`Option::unwrap()` are both just `.unwrap()`, not two different names) —
see spec/09-standard-library.md.

## Testing (parser.om)

Byte-for-byte comparison (the technique used for `lexer.om`) doesn't
transfer cleanly to the parser — the self-hosted `Node` representation and
`ast_nodes.py`'s dataclasses have no comparable string form. Verified two
ways instead: (1) top-level statement *counts* via `omni ast` vs.
`omni run parser_cli.om --`, matching exactly across every file in
`../examples/` (the one deliberate exception being `parser.om` parsing
itself, which differs by exactly the un-resolved `import` — see below);
(2) `compiler/omnic/parser_self_test.om`, a small Omni-language test
driver (using `assert`/`panic`, no Python-side oracle) checking specific
structural properties for the constructs most likely to have parsing bugs
— operator precedence, generic type params and bounds, `.?`/`??`, string
interpolation, trailing commas, `T?` sugar, and specifically a regression
check that `foo()?.bar` still parses as `MemberExpr(TryExpr(...))` and
not optional chaining (see the `.?`-vs-`?.` note above).

`parser.om` parsing its *own* source is a preview of the eventual
bootstrap, same as `lexer.om`'s self-tokenization test — `omni ast
parser.om` reports 94 top-level statements (79 spliced in from `lexer.om`
via eager import resolution, plus parser.om's own 15) where `parser_cli.om`
parsing the same file reports 16 (its own 15, plus a single un-resolved
`Import` node) — the exact, expected difference given `import` is
recognized only syntactically in `omnic`'s own parser (not resolved —
see the `import` section above), not a bug.
