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

## `types.om`: a *subset* type checker

Ported from `types.py`/`infer.py`, but deliberately not full parity —
see `docs/roadmap.md`'s Phase B section: "full parity with infer.py's
M6b generics is not required for Stage 0/1 to work; the Phase A
interpreter remains the source of truth for anything omnic's own
checker doesn't yet cover." Scoped against what `lexer.om`/`parser.om`
*themselves* actually use (verified by grep before writing a line of
`types.om`) — that's the near-term bar this milestone needs to clear,
not exhaustive parity with every milestone infer.py has ever grown.

**The Type representation uses Omni's own `enum`/`match` (M13)** —
`lexer.om`/`parser.om` predate M13 and use the `Node`-style
`Map<String, Any>` workaround for the *AST*, but there's no equivalent
reason to do that for the *type system's own values*: nothing forces
every kind of `OmniType` to share one shape the way every AST node kind
does (`kind`/`line`/`column`/`fields`). A recursive enum —
`ArrayT(OmniType)`, `MapT(OmniType, OmniType)`, `FunctionT(Array<OmniType>,
OmniType)`, and so on — is a direct, natural port of `types.py`'s
dataclass hierarchy, and a genuine proof that M13 pulls its own weight
for exactly the kind of program a compiler is. Structural equality
(`ArrayT(IntT) == ArrayT(IntT)`) was verified empirically before
committing to this design — `EnumInstance`'s default dataclass equality
in `values.py` recurses correctly through nested payloads with no extra
code needed, so `types.om` never has to write its own `types_equal`.

### Scope cuts

All deliberate, all clearly rejected (not silently mishandled) when a
target program actually hits one:

- **No user-defined generics** (`<T>` on functions/classes) — neither
  `lexer.om` nor `parser.om` declares any.
- **No `enum`/`match`, `weak`/`unowned` fields, sized integers, or
  `extern`** as *target-program* features. Note this is a **second,
  independent gap on top of a pre-existing one**: `parser.om` itself
  (written before M13) doesn't know how to *parse* any of M13–M18's
  syntax at all — `enum Shape { Circle(Float) }` fails inside
  `parser.om`'s own `class_decl`/field-parsing logic ("expected ':'
  after the field name — got LPAREN"), well before `types.om` would ever
  get a chance to reject it for being unsupported. Extending the
  self-hosted *parser* for M13–M18 syntax is out of scope for this
  milestone too — a separate, larger undertaking, not attempted here.
- **No `async`/`await`/`spawn`.**
- **No import splicing** — `parser.om` already defers this (an
  `"Import"` node just records a path, unresolved); `types.om` treats
  one as an inert no-op rather than erroring. The practical consequence:
  only a self-contained file with no `import` statements has been
  verified checking cleanly end-to-end *as its own standalone input* —
  see "Testing" below for how `parser.om` itself (which does `import
  "./lexer.om"`) was still verified despite this.
- **Trait default method bodies are not checked** — matches infer.py's
  own scope cut (see 03-types-and-inference.md).
- **Diagnostics are statement-level**, same granularity infer.py uses,
  but without infer.py's source-line-plus-pointer rendering — just
  `"message (line L, column C)"`.
- **`compute(pure)` purity is not enforced** — the `compute` field on a
  `FunctionDecl` node is never even read.

### A real bug this surfaced: two files, one namespace, one name

Writing `types.om` (which `import`s `parser.om`, which `import`s
`lexer.om`) was the *first* time three `omnic` source files were ever
combined into one flat program — and it immediately failed with `'main'
is already in use — cannot also be used for a function name`. Both
`lexer.om` and `parser.om` independently define a driver function named
`main` (never called from within either file — only `lexer_cli.om`/
`parser_cli.om` call it, and each imports only one of the two) — before
M14's `_define_global_once` collision check landed, this was silently
shadowed (last-one-spliced wins) and never actually mattered, since nothing
ever called the *wrong* one. Splicing both into `types.om`'s namespace
made the latent collision real for the first time. Fixed by renaming
each to something file-specific — `lexer_main`/`parser_main` — updating
`lexer_cli.om`/`parser_cli.om` to match. A concrete, load-bearing
instance of the "one flat global namespace" cost M14's own documentation
already flagged in the abstract.

### Testing

Three layers, in increasing order of realism:

1. **`compiler/omnic/types_self_test.om`** — same `assert`/`panic`
   pattern as `parser_self_test.om`, no Python oracle: 23 inline
   `expect_ok`/`expect_err`/`expect_err_message` cases covering scalars,
   control flow, recursive functions, classes/traits/`self`, `Result`/`?`,
   `Option`/`.?`/`??`, array/map builtins, and every scope cut above
   (each asserted to fail with a specific, clear message rather than
   just "some error"). One interpolation gotcha rediscovered here:
   embedding `${...}` directly in a test-program-source string literal
   makes *this file's own* lexer try to interpolate it for real — same
   workaround as `parser_self_test.om`, building the `${` via string
   concatenation instead of writing it literally.
2. **The real `examples/*.om` sweep**, run through `types_cli.om` under
   Stage 0: every example predating the scope cuts above (`01`–`07`,
   `14`) type-checks cleanly and agrees with `omni check`; every example
   *exercising* a scope cut (`08` async, `09` `map`, `10` generics,
   `15` sized ints) fails with a message naming exactly that cut, not a
   confusing or wrong one. `11`–`13`/`16` fail at the `parser.om` layer,
   for the reason explained above.
3. **`lexer.om` and `parser.om` themselves** — the actual bar for this
   milestone. `types_cli.om` type-checks `lexer.om` directly (no
   `import`s in that file, so nothing is missing) and agrees with `omni
   check`. `parser.om` can't be checked *standalone* the same way (its
   `import "./lexer.om"` is unresolved input, so `Token`/`tokenize`/etc.
   are genuinely undefined from `types.om`'s point of view — not a false
   rejection, an accurate one given the input it was actually handed).
   To confirm this is *only* the import gap and not a real weakness in
   the checker, `lexer.om` and `parser.om` were manually concatenated
   (simulating what real splicing would produce) and re-checked: the
   combined ~1,400-line file — real classes, `Result`/`?`, string
   interpolation, loops, arrays, maps, recursive parsing logic — type-checks
   cleanly under `types.om` and agrees with `omni check` on the same
   file.

## `codegen.om`: Omni -> Python, structured like the interpreter itself

Same subset scope as `types.om` (see its own header) — a program is
type-checked by `types.om` *before* `codegen.om` ever runs, so codegen
itself never derives or consults static types; it's a purely syntactic
transformation, structurally almost identical to `interpreter.py`'s own
`_eval_X`/`_exec_X` tree-walk — the only difference is that codegen
produces a *string of Python source that computes the value*, instead of
computing the value directly. That similarity turned out to be a genuine
design aid: whenever a translation decision was unclear, "what does
`interpreter.py` actually do here" was usually the right question to ask
first, checked empirically rather than assumed — see the two examples
below.

### Two things verified empirically before committing to a design

- **`Int / Int` in the reference interpreter is Python's own true
  division**, not integer division — `println(7 / 2)` prints `3.5`,
  confirmed by actually running it, *despite* `infer.py`'s
  `numeric_result` claiming `Int op Int -> Int` even for `/`. This is a
  real, pre-existing static/dynamic mismatch in the Phase A
  implementation, not something `codegen.om` introduces or should
  silently "fix" — its job is to faithfully reproduce the interpreter's
  actual runtime behavior. Emitting plain Python `/` reproduces this
  exactly, for free, since Python's `/` already IS true division.
- **Structural enum equality survives nested payloads**, confirmed the
  same way before building `types.om`'s `OmniType` representation on top
  of it — see that file's own section above.

### The trickiest translation: `?` as a Python exception, not statement-hoisting

The obvious-looking approach — when an expression contains `expr?`,
hoist `expr`'s evaluation into a preceding temporary-variable statement
so the early-return check can happen before the surrounding expression
finishes — was considered and rejected *after checking real usage
first*: grepping `lexer.om`/`parser.om`/`types.om` shows `?` nested
inside call arguments throughout (`push(statements, p.declaration()?)`,
`Ok(Some(self.type_expr()?))`), not just as a bare `let x = f()?` — so a
narrower "only handle the bare-statement case" shortcut wouldn't have
covered the code this actually needs to compile, and the general case
(a full statement-hoisting/"ANF" pass, threading preceding-statement
lists through every expression kind) is real, nontrivial compiler
engineering.

The simpler alternative: port how `expr?` is *already* implemented at
runtime by `interpreter.py` itself — an internal signal
(`_PropagateErr`) raised on `Err`, caught at the nearest enclosing
function call. `expr?` becomes a plain function call, `omni_try(expr)`,
which either returns the unwrapped value or raises `_OmniPropagateErr` —
a real Python exception, which unwinds through arbitrarily nested
expressions, call arguments, and control flow for free, using Python's
own exception mechanism instead of a bespoke lowering pass. Every
generated function body is wrapped in `try: ... except
_OmniPropagateErr as _pe: return _pe.err_value`, whether or not that
function actually uses `?` (harmless when it doesn't — `?` is only legal
inside a function that could plausibly need it anyway, per the type
checker). This is not a novel idea invented for codegen — it's a direct
transplant of a mechanism already designed, implemented, and tested in
`interpreter.py`, just targeting generated code instead of the tree-walk
loop.

`??`'s right-hand side is lazy in the reference interpreter too (only
evaluated if the left side is `none`) — ported the same
lean-on-Python's-own-semantics way, via a lambda:
`omni_nil_coalesce(left, lambda: right)`, relying on Python only calling
the thunk when it's actually needed.

### Classes as `@dataclass`, traits as plain base classes

A class translates to a Python `@dataclass` specifically because it
generates a correct `__init__` *and* a correct **structural** `__eq__`
for free. This matters for real correctness, not just brevity: raw
Python classes get *identity* equality by default, but
`ClassInstance.__eq__` in `values.py` compares by class name and field
values — `hero == Player { name: "Aria", health: 100 }` must be `True`
in Omni, and would silently be `False` under naive, undecorated Python
classes. `@dataclass` was chosen after confirming this distinction
mattered, not by default.

A trait (method signatures only, no fields — Omni traits never carry
state) translates to a *plain* Python class used as a base class:
`class Person(Greeter):`. Python's own method-resolution order then
implements "a class inherits the trait's default method unless it
overrides it" with zero bespoke dispatch logic in codegen — the same
free ride classes get from `@dataclass`.

### `==`/`!=` are not raw Python `==`/`!=`

`interpreter.py`'s own `_equals` special-cases `Bool` before comparing
anything else — `True == 1` is `True` in raw Python (Python bools are
ints underneath), but must be `False` in Omni — and special-cases
`Option`/`Result` (type-checked before their payloads are compared).
Ported faithfully as an `omni_equals` runtime helper, verified against
exactly these cases directly (`omni_equals(True, 1)` -> `False`,
`omni_equals(SomeValue(5), NONE)` -> `False`) before it was ever wired
into `emit_binary`. Class instances, lists, dicts, and plain scalars
*do* fall through to Python's native `==` inside `omni_equals` — correct
specifically because generated classes are `@dataclass`es (see above).

### Known, accepted narrow gaps

- **Failure-path error *text*** doesn't always match the reference
  interpreter exactly — e.g. an out-of-range Python list index raises
  Python's own `IndexError` rather than Omni's specific message. The
  *happy path* (what a valid, successful run actually computes and
  prints) is what's been verified to match exactly; a few failure-path
  message strings weren't chased down to the letter, since they don't
  affect whether a correct program's output is correct.
- **Identifiers/field names that collide with a Python reserved word**
  (e.g. a variable literally named `lambda`) aren't escaped or renamed —
  none of `lexer.om`/`parser.om`/`types.om` happen to use one, and
  general identifier hygiene wasn't built for v1.
- **`AssignExpr` nested inside a larger expression** (not its own
  statement) only works for a plain-variable target, via Python's
  walrus operator (`x := value`) — `obj.attr := value`/`arr[i] :=
  value` aren't legal Python at all, so those specific cases are a
  clear compile error rather than a silent miscompile. Assignment used
  as an ordinary statement (the overwhelming common case, and the only
  one `lexer.om`/`parser.om`/`types.om` actually use) is unaffected —
  it's emitted directly as a real Python assignment statement, not
  routed through this path at all.

### Testing

Three layers, same shape as `types.om`'s own verification:

1. **`compiler/omnic/codegen_self_test.om`** — 13 `expect_compiles`/
   `expect_compile_error` cases, no Python oracle. Necessarily narrower
   than it could be: Omni has no subprocess/exec builtin, so a
   self-hosted test running under the Phase A interpreter can check
   "does `compile_source` succeed or fail the way it should," but *not*
   "does the generated Python, actually run, produce the right output" —
   that requires actually invoking `python3`, done in the next layer.
2. **Real `examples/*.om`, compiled and *actually executed*.** Every
   example compatible with the scope cuts (`01`–`07`, `14`) was
   transpiled, run with a real `python3` subprocess, and diffed byte-for-
   byte against `omni run`'s own output — including exit code, not just
   stdout. All matched exactly. Every example exercising a scope cut
   (`08` async, `09` `map`, `10` generics, `15` sized ints) fails at the
   type-checking step, before codegen ever runs, with the same message
   `types.om` already gives for it.
3. **`lexer.om`, and the combined `lexer.om`+`parser.om`, actually
   executed via generated Python.** `lexer.om` (with a `lexer_main()`
   call appended, since the file itself deliberately never calls its
   own driver — see the `lexer_main`/`parser_main` note above) was
   compiled and used, as *generated Python*, to tokenize its own
   ~580-line source — 3,051 output lines, byte-for-byte identical to
   `omni run`'s. The same test, one layer up: `lexer.om`+`parser.om`
   manually concatenated (working around the same import-splicing gap
   `types.om`'s verification hit), compiled, and used to *parse*
   `lexer.om` — 79 top-level statements, again identical. (Compiling
   `types.om` or `codegen.om` themselves the same way wasn't possible
   at the time this section was first written, for the reason the next
   section covers and fixes: they used M13's `enum`/`match`, which
   `parser.om` — written before M13 — can't parse at all.)

## `OmniType` without `enum`/`match`: the fix that makes self-hosting real

`types.om` originally represented its own `OmniType` as an `enum`
(`IntT`, `FloatT`, ..., `ArrayT(OmniType)`, ...) and used `match` to
destructure it — a natural fit for M13, and a nice proof M13 pulls its
own weight for exactly the kind of program a compiler is (see the
testing section above, and `types.om`'s own header at the time).

That representation directly blocked true self-hosting. Stage 1 of
`bootstrap.sh` (below) requires the self-hosted `parser.om` to parse
omnic's *own* combined source — but `parser.om` predates M13 and cannot
parse `enum`/`match` syntax at all, in *any* file it's asked to parse,
including `types.om` itself. This was confirmed by grepping every
`compiler/omnic/*.om` file for real (non-comment) `enum`/`match`
declarations: `types.om` had 44; `lexer.om`, `parser.om`, and
`codegen.om` had zero.

Two fixes were considered:

- **Extend the self-hosted lexer/parser for M13-M18 syntax.** More
  "complete," but disproportionate to what `bootstrap.sh` actually
  needs — `lexer.om`'s own keyword table doesn't have `enum`/`match`/
  `case`/`export`/`from`/`weak`/`unowned`/`extern` at all, and doesn't
  tokenize `=>`. This would mean re-doing the syntax half of M13-M18 a
  second time for the self-hosted toolchain, as its own project, before
  `bootstrap.sh` could even start.
- **Rewrite `OmniType` away from `enum`/`match`**, back to the same
  tag-`String`-plus-`fields: Map<String, Any>` convention `parser.om`'s
  own `Node` already uses for the AST — chosen and applied.

`OmniType` is now:

```
class OmniType {
    tag: String                    // "Int", "Float", "Bool", "String",
                                    // "Nil", "Any", "Range", "Array",
                                    // "Map", "Result", "Option", "Class",
                                    // "Function"
    fields: Map<String, Any>       // "elem" (Array); "key"/"value" (Map);
                                    // "ok"/"err" (Result); "some" (Option);
                                    // "name" (Class, a String);
                                    // "params"/"ret" (Function)
}
```

with constructor helpers (`int_t()`, `array_t(elem)`, `func_t(params,
ret)`, ...) replacing bare variant construction, and every former
`match t { case ArrayT(elem) => ... }` rewritten as `if t.tag ==
"Array" { let elem: OmniType = t.fields["elem"]; ... }`. The
type-checking *logic* (assignability rules, `numeric_result`, every
`check_X`/`synth_X` function's behavior) is unchanged — only how a type
value is constructed and inspected changed. `types_self_test.om`'s 23
cases needed no changes and pass unmodified against the new
representation, confirming the behavior really didn't move.

`match`/`case` on `Option` (`match found { case Some(info) => ...; case
none => ... }`) had to go too, for the same reason — `parser.om` can't
parse `match` at all, on anything, not just on `OmniType`. `parser.om`
itself never uses `match`; it destructures `Option` values with
`is_some(x)`/`is_none(x)`/`unwrap(x)` instead (see e.g. its
`optional_type_annotation`/`trait_name` handling), so every remaining
`match` in `types.om` (`env_lookup`, `register_class_signature`,
`synth_identifier`, `synth_binary`'s two `numeric_result` sites,
`synth_assign`, `synth_call`'s builtin dispatch) was converted to the
same `is_some`/`unwrap`/`is_none` style.

One more gotcha, already documented in `parser.om`'s own `binary_node`
comment but easy to re-trip: a map literal's value types must all
unify to *one* type (Omni has no bidirectional literal-checking against
an expected type), so `OmniType { tag: "Function", fields: { "params":
params, "ret": ret } }` — `params: Array<OmniType>`, `ret: OmniType`,
genuinely different types — failed to type-check under the Python
reference checker with "map values must all have the same type." Fixed
the same way `parser.om` already does it: build the map incrementally
(`var f: Map<String, Any> = {}; f["params"] = params; f["ret"] = ret`)
instead of as one literal — an empty map literal synthesizes as
`Map<Any,Any>`, so assigning differently-typed values into it one at a
time, each checked only against `Any`, works fine.

## A real `codegen.om` bug this surfaced: `args` shadowed by a local variable

Running the flattened `lexer.om`+`parser.om`+`types.om`+`codegen.om`
through the self-hosted pipeline for the first time — asking the
*Stage 1* compiled-to-Python `omnic` to compile omnic's own source
again — surfaced a real, previously-latent bug, independent of the
`enum`/`match` rewrite above: `parser.om`'s `type_expr()` declares a
local variable named `args` (`var args: Array<Node> = []`, collecting
generic type arguments like the `Token` in `Array<Token>`).
`codegen.om`'s `emit_expr` special-cased *every* identifier literally
named `"args"` and rewrote it to `omni_args` (the generated program's
CLI-arguments global) — with no scope awareness, since `codegen.om`
has none. So the generated Python for `type_expr()` read
`omni_push(omni_args, ...)` instead of `omni_push(args, ...)`, silently
substituting the CLI-args list for the function's own local
accumulator.

This never showed up in `omni run` (the reference interpreter has real
lexical scoping, so its own `args` correctly resolves to the local),
nor in any prior codegen test — nothing before `parser.om` itself
declared a local variable named `args`. It only surfaced once
`codegen.om` was asked to compile a real, substantial multi-hundred-
line file where that name collision actually occurs, i.e. exactly the
scenario `bootstrap.sh` exists to exercise.

Fixed by removing the special case rather than making it scope-aware:
the prelude's global is now bound to the name `args` itself (`args =
_omni_argv`), not `omni_args`, so a Python module-level `args` sits in
the same lexical position the source's `args` global does — and
`emit_expr`'s Identifier case no longer rewrites `args` to anything;
it's spliced through unchanged, like any other identifier. Python's
own name resolution (LEGB — a name assigned inside a function is local
to that function) then makes a local `args` in a generated function
naturally shadow the module-level `args` global, exactly matching
Omni's own scoping rules, with no scope-tracking needed in `codegen.om`
at all. Re-verified against `codegen_self_test.om`, and against a
direct `args`-builtin check compiled and run with real `python3`
(`println(len(args)); println(args[0])`, invoked with `-- hello
world`), both before and after.

## `compiler/bootstrap.sh`: the fixed-point proof, automated

With `types.om` no longer using `enum`/`match`, and the `args` bug
fixed, `bootstrap.sh` mechanizes the by-hand verification the sections
above describe manually doing:

1. **Flatten.** `lexer.om` + `parser.om` + `types.om` + `codegen.om`
   are concatenated into `compiler/build/omnic.om`, each file's own
   leading `import "./X.om"` line stripped (the same workaround used by
   hand throughout this file's testing sections, now automated — not a
   new problem `bootstrap.sh` introduces, just the existing
   import-splicing gap mechanized), plus a trailing `codegen_main()`
   call.
2. **Stage 0 -> Stage 1.** The trusted Python reference interpreter
   runs `build/omnic.om`; that running Omni program compiles
   `build/omnic.om` (itself) to Python, producing
   `build/omnic_stage1.py`.
3. **Stage 1 -> Stage 2.** `build/omnic_stage1.py` — a standalone
   Python program, no longer touching the Omni interpreter at all — is
   run directly, and compiles `build/omnic.om` again, producing
   `build/omnic_stage2.py`.
4. **Fixed-point diff.** `omnic_stage1.py` and `omnic_stage2.py` are
   diffed; they must be byte-identical. Two genuinely different
   "runners" — Python tree-walking `omnic.om`'s source, versus
   `omnic.om`'s own compiled-to-Python output running natively —
   agreeing exactly on how to compile the same source is the actual
   proof, not just a demo.
5. **Sanity check beyond the diff.** `omnic_stage1.py` also compiles a
   real golden example (`examples/05_classes_and_traits.om`), and that
   *self-compiled compiler's* output is run with real `python3` and
   diffed against `omni run`'s own output for the same file — proof
   the self-compiled compiler doesn't just diff-match itself, it still
   actually produces correct, runnable programs.

Both Python invocations (Stage 0 and Stage 1) raise Python's recursion
limit to 20000 before running. This isn't a workaround for a bug: a
tree-walking interpreter recurses roughly once per AST node *per
interpretation layer* (lexing, parsing, type-checking, and codegen each
separately walk the tree), and `omnic`'s own combined source
(~3,800 lines flattened) is large enough that interpreting it exceeds
Python's default 1000-frame limit well before Stage 0 finishes. Stage 1
(plain compiled Python, much shallower call depth per node) hasn't been
observed to need it, but raises it too for headroom.

Running `bash compiler/bootstrap.sh` end to end: flattens successfully,
both stages compile successfully, the diff is empty, and the sanity
check passes — `omnic` compiles itself, and two independently-arrived-
at compilations of the same source agree exactly. This is the
completion of Phase B's self-hosting goal.
