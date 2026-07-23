# Omni — Roadmap (living document)

See [decisions.md](./decisions.md) for the locked design decisions this
roadmap builds on.

## Phase A — Python-hosted reference interpreter

- [x] M0 — Scaffolding & spec skeleton
- [x] M1 — Lexer
- [x] M2 — Parser (AST for minimal subset)
- [x] M3 — Tree-walking evaluator + CLI ★ first checkpoint: `omni run examples/01_hello.om` ★
- [x] M4 — Loops & collections
- [x] M5 — Classes & traits (composition model)
- [x] M6 — Static type system (bidirectional inference, plain-English diagnostics)
  — scoped cut: no user-defined generics yet (landed as M6b, below);
  `Option<T>` itself landed concretely in M11, sugar (`.?`/`??`) in M6b
- [x] M7 — Result/error handling + `?` operator
- [x] M8 — ARC simulation (retain/release tracing, cycle detection)
- [x] M9 — `compute(...)` modifiers (parse + validate; `pure` enforced)
- [x] M10 — Structured async/await (`asyncio.TaskGroup`-backed)
- [x] M11 — Standard library breadth pass
- [x] M12 — v0.1 polish / release checkpoint

**Phase A is complete as of M12 — tagged v0.1 (reference interpreter).**

Each milestone MN has a matching `examples/0N_*.om` + `examples/expected/0N_*.expected`
golden-file pair, run via `interpreter/tests/test_examples.py`.

## M6b — Generics & Option sugar (gated Phase B — now complete)

- [x] User-defined generic functions/classes (`def f<T>(...)`, `class
  Box<T>`), bounds via `<T: Trait>` (single optional bound per param;
  inference-only, no explicit call-site instantiation — see
  spec/03-types-and-inference.md for why)
- [x] `T?` sugar for `Option<T>`, `.?` optional chaining (**not** `?.` —
  see spec/03 for the collision with the existing `?` try-operator that
  forced the respelling), `??` nil-coalescing

Landed as pure type-checker work — type erasure means the interpreter
needed zero changes for generics themselves. Phase B is now unblocked.

## Phase A2 — Language completeness pass (gates resuming Phase B)

Added after an audit of what Omni still needs to be "complete and ready
... stable with long term support" (full discussion + keyword rationale
in `docs/decisions.md` ADR #11–#16). These six items change what `omnic`
itself needs to parse and typecheck, so they land **before** Phase B
resumes past `lexer.om`/`parser.om` — otherwise `types.om`/`codegen.om`
get written once now and rewritten again once these features exist.
Non-gating items from the same audit (package manager, testing framework,
formatter, doc generator, governance, LICENSE, security model, IDE
auto-import) are tracked separately below, under "Ecosystem & Process" —
none of those block this phase.

- [x] M13 — Enums + pattern matching. `enum Shape { Circle(Float),
  Square(Float) }` (payload-carrying variants). `match value { case
  Circle(r) => ...  case Square(s) => ...  else => ... }` — reuses the
  existing `else` keyword as the wildcard/default arm instead of adding
  new wildcard punctuation. New tokens: `ENUM`, `MATCH`, `CASE`,
  `FATARROW` (`=>`). `Option`/`Result` stay hardcoded built-ins (per
  decisions.md's existing precedent for built-in generics) but gain
  `case Some(x) =>`/`case none =>`/`case Ok(x) =>`/`case Err(e) =>`
  match-arm support. Exhaustiveness checking (a `match` missing a variant
  with no `else` is a compile error) landed as in-scope, not a stretch
  goal. Scope cuts found necessary while implementing: enums are
  non-generic, payloads are positional only (no named/struct-style
  fields), `match` is a statement not an expression, and — a real design
  consequence, not originally anticipated — variant constructors share
  one flat global namespace with top-level function names (no module
  system yet to qualify `Shape.Circle`), so a name collision between them
  is a new checked error. See spec/03-types-and-inference.md and
  spec/CHANGELOG.md for the full writeup, `examples/11_enums_and_pattern_matching.om`
  for a worked example.
- [x] M14 — Real module system. `export` modifier keyword before
  `def`/`class`/`trait`/`let`/`var`/`enum` at top level. Selective
  import: `from "./math.om" import add, subtract`. The existing `import
  "./other.om"` whole-file textual splice is unchanged —
  `compiler/omnic/lexer.om`/`parser.om` still depend on it, verified
  unbroken. Bare unquoted-identifier imports (`import http`) are a clear
  "package imports aren't supported yet" parse error — real package
  imports land with item #7 below. Landed entirely in `parser.py`, zero
  `types.py`/`infer.py`/`interpreter.py` changes: `from...import` still
  splices the whole target file (same as plain `import`), and only
  additionally *checks* that every explicitly-named symbol was
  `export`ed — it does not actually hide non-exported declarations from
  the importing file, since real per-symbol visibility needs a real
  module system, which this deliberately still isn't (see
  spec/03-types-and-inference.md for the full writeup, including a
  `parsing_stack` guard added for circular `from...import` between two
  files). `examples/12_modules_export_import.om` +
  `examples/helpers/geometry.om` for a worked example.
- [x] M15 — `weak`/`unowned` references + atomic ARC refcounts. Terms
  already named (unimplemented) in Phase C's outline — Swift's model.
  Landed as `weak parent: Node?` / `unowned owner: Node` **class field
  modifiers** — the roadmap's original `weak var`/`unowned let` sketch
  was adjusted to fit Omni's actual field grammar, which has no `let`/
  `var` distinction on class fields at all (introducing one would've
  been unplanned scope creep). `weak` auto-nils to `none` the instant its
  target deallocates; `unowned` is a runtime error if read afterward.
  Neither retains its target, and `find_cycles()` correctly stops
  treating either as a cycle-forming edge — this is the actual
  cycle-breaking mechanism, not just parsed syntax. **Consequence: ARC
  tracking is no longer opt-in** — it's unconditionally on now
  (`--trace-arc` only controls event printing), since weak/unowned need
  real bookkeeping to function. Atomic refcounts: locked in as a decision
  (ADR #16), no code — Phase A/B are single-threaded, nothing to
  synchronize against yet; revisit at Phase C. See
  spec/04-memory-model-arc.md for the full design,
  `examples/13_weak_and_unowned_references.om` for a worked example.
- [x] M16 — Panic model lock-in + `exit()`. Panics stay unconditional and
  unrecoverable by design — no `try`/`catch` ever, keeping ADR #8's "no
  exceptions" rule intact (pure documentation — `panic` was already this
  from M11, no code changed). New builtin `exit(code: Int)` for
  controlled process termination (clean 0/non-zero exit, no error
  output) — distinct from a panic, closes the real "no way to end a
  program on purpose" gap. Implemented as an internal `ExitSignal`
  control-flow exception, deliberately uncaught inside the interpreter so
  it unwinds past every function/loop/task-group boundary up to
  `cli.py`'s `cmd_run`, which turns it into the real process exit code
  (including from inside a `spawn`ed async task, verified). Rejected
  inside `compute(pure)`. See spec/07-error-handling.md,
  `examples/14_exit_and_panic_model.om`.
- [ ] M17 — Sized integers. `Int8/16/32/64`, `UInt8/16/32/64` as new
  builtin type names (`Int` documented as an alias for `Int64`, default
  unchanged). Overflow panics by default everywhere (no silent
  wraparound) — an explicit `wrapping_add`-style opt-in can relax this
  later without a breaking change.
- [ ] M18 — FFI. `extern def sqrt(x: Float) -> Float from "libm"`. Parse
  + validate only in this pass (same scope cut as `compute(gpu)` in M9)
  — real linking has no meaning until Phase C has native codegen; the
  grammar and type signature just need to exist now so later phases
  aren't retrofitting syntax.

## Ecosystem & Process (tracked, non-gating)

From the same completeness audit as Phase A2, but none of these change
`omnic`'s parsing/typechecking surface, so none of them block Phase B.
Sequencing notes are per-item below; pick these up whenever convenient,
including in parallel with Phase A2/B.

- [ ] Package manager. Manifest file `omni.toml` (name, version,
  dependencies — TOML for the same reason Rust/Python both converged on
  it). `omni add`/`omni build` commands. Sequenced after M14 (needs
  `export`/real modules) and realistically after Phase B produces real
  compiled output — a package manager for an interpret-only language has
  limited value.
- [ ] Testing framework. `test "adds two numbers" { assert(add(1,2) == 3,
  "should be 3") }` (new `TEST` token, reuses existing `assert`/`panic`).
  `omni test` CLI discovers and runs all `test` blocks in a file/directory.
- [ ] Formatter. `omni fmt` — no new syntax; a pretty-printer over the AST
  `compiler/omnic/parser.om` already produces.
- [ ] Doc comments + generator. `///` doc comments (Rust/Swift
  convention) directly above a declaration. Needs a small lexer change:
  `_skip_whitespace_and_comments` currently discards *all* `//`/`/* */`
  comments outright (`interpreter/omnilang/lexer.py:68-86`) — `///` needs
  to become a captured token, attached by the parser to the following
  declaration. `omni doc` walks the AST and emits Markdown.
- [ ] Governance & versioning policy. Documented as a locked decision in
  `docs/decisions.md` ADR #14, no code — see there.
- [x] LICENSE. MIT — added at repo root; see `docs/decisions.md` ADR #13.
- [ ] Security model documentation. Locked decision in `docs/decisions.md`
  ADR #15, no code — v1 has no sandboxing.
- [ ] IDE auto-import suggestions (Java-like: suggest as you type, insert
  on accept). An LSP/editor feature, not new syntax — once M14 (`export`)
  exists, an LSP indexes every file's exported symbols and offers
  completion items with an auto-insert edit (`from "./x.om" import
  name`), the same generic mechanism VS Code/IntelliJ already use (LSP
  `completionItem.additionalTextEdits`). Shares its LSP groundwork with
  the Linter below — sequenced after M14.

## Phase B — Self-hosting (paused until Phase A2 is complete)

M6b (above) is done — Phase B is unblocked and underway, but **paused**
after `lexer.om`/`parser.om` until every Phase A2 box above is checked:
`types.om`/`codegen.om` need the enum/module/weak-ref/sized-int/FFI
grammar to exist first so they aren't written once now and rewritten
again once Phase A2 lands.

- Write `omnic` (the Omni compiler) in Omni itself, restricted to the subset
  the Phase A interpreter supports.
- Stage 0: Python interpreter runs `omnic.om` directly.
- Stage 0 compiles `omnic.om` → Stage 1; Stage 1 recompiles `omnic.om` →
  Stage 2; diff Stage 1 vs Stage 2 output as the self-hosting fixed-point proof.
- Target Stage 0/1 output: Omni → Python transpilation (reuse the trusted
  Python substrate; no new execution engine yet).
- Keep the Phase A interpreter as a **permanent** differential-testing
  oracle — not a throwaway bootstrap stage to retire once the self-hosted
  compiler seems trustworthy, but a standing cross-check kept in the
  toolchain going forward, including through Phase C.
- Risk to isolate: self-hosting correctness vs. LLVM codegen correctness are
  two separate risks — don't let Phase B grow into "also emit LLVM IR."

### Progress

- [x] `compiler/omnic/lexer.om` — a complete, faithful port of
  `interpreter/omnilang/{tokens,lexer}.py`, including `${...}` string
  interpolation. Verified byte-for-byte identical to the Python reference
  lexer's token stream across every file in `examples/` (golden examples
  *and* the error corpus) and, as a self-hosting preview, tokenizing its
  own ~500-line source (3046/3046 tokens match exactly). See
  `spec/10-self-hosting.md`.
- [x] `compiler/omnic/parser.om` — a complete port of
  `interpreter/omnilang/{ast_nodes,parser}.py`. Every AST node
  represented uniformly as `Node { kind: String, line: Int, column: Int,
  fields: Map<String, Any> }` (Omni has no tagged-union/sum-type
  construct for ~34 distinct node shapes). Verified via top-level
  statement counts matching `omni ast` exactly across every file in
  `examples/`, plus `compiler/omnic/parser_self_test.om` — a self-hosted
  test driver (no Python oracle) checking operator precedence, generics,
  `.?`/`??`, string interpolation, trailing commas, and the `.?`-vs-`?.`
  regression specifically. See `spec/10-self-hosting.md`.
- [ ] `compiler/omnic/types.om` — a *subset* type checker (full parity
  with infer.py's M6b generics is not required for Stage 0/1 to work; the
  Phase A interpreter remains the source of truth for anything omnic's
  own checker doesn't yet cover).
- [ ] `compiler/omnic/codegen.om` — Omni → Python transpiler. New
  territory; Phase A never needed a codegen (it's a tree-walking
  interpreter, not a compiler).
- [ ] `compiler/bootstrap.sh` (or `.py`) — orchestrates Stage 0/1/2 and
  the fixed-point diff.
- [ ] Stage 0 run of the complete `omnic.om` on itself.

Writing `lexer.om` and `parser.om` surfaced many real, previously-latent
gaps in the Phase A language/interpreter — fixed along the way rather
than worked around, since they'd have blocked every subsequent compiler
file too. See `spec/10-self-hosting.md` for the full list: file I/O +
`args`, spellable `Any`, single-character string indexing, `import
"./other.om"` (textual include — didn't exist at all) with a real diamond-
dedup bug of its own, trailing commas rejected everywhere, class methods
unable to see top-level functions/`let`s, map/array literals unable to
unify against an expected type (worked around, not fixed — see
spec/10), `unwrap()` extended to `Result` (previously `Option`-only),
and two "no way to write a literal `${`/no import-time `main()` side
effects" gaps worked around rather than fixed at the language level.

## Tooling — Linter (planned, after Phase B's `codegen.om`)

Shares its LSP groundwork with the "IDE auto-import suggestions" item
under Ecosystem & Process above — both are future consumers of the same
`Diagnostic`-shaped structured object, and both want a long-running
language-server process, not just a one-shot CLI check.

Not yet started. `docs/decisions.md`'s open items already flagged this
gap ("Tooling (LSP/formatter): deferred, but `errors.py`'s `Diagnostic`
is built as a structured object — span, severity, message, related-info
— from M6 onward so it pays off for a future LSP without extra rework").
The linter is that payoff: distinct from the type checker (which only
ever reports hard errors) — warnings, not failures, for things that are
legal Omni but probably mistakes.

- [ ] Unused `let`/`var` bindings, unused function parameters, unused
  imports (`import "./x.om"` where nothing from `x.om` is referenced).
- [ ] Unreachable code (statements after an unconditional `return`).
- [ ] Shadowing warnings (a `let`/param reusing a name already bound in
  an enclosing scope — currently silent).
- [ ] Suggested fixes / quick-fixes, not just messages — reusing
  `Diagnostic`'s `related-info` field, which was built for exactly this
  and has sat unused since M6.
- [ ] `omni lint file.om` CLI command.

Deliberately sequenced *after* Phase B's `codegen.om` lands, not before:
a linter's value is highest once there's a real end-to-end compile
pipeline people are writing programs against — right now that's still
just the Python reference interpreter, and priorities may shift once
`omnic` can actually produce output. Revisit this ordering once Phase B
is further along.

## Phase C — LLVM native backend (outline)

- ARC lowering: explicit retain/release around copies/drops, modeled on
  Swift's approach; optimization pass to elide redundant pairs comes later.
- Cycle collection: no runtime cycle collector — require explicit
  `weak`/`unowned` annotations to break cycles (Swift model), consistent
  with the opt-in-`unsafe` philosophy.
- Runtime library: refcount primitives, panic/abort on unwrap failure, and a
  native task scheduler for structured async (highest-risk component).
- Trait dispatch: static dispatch/monomorphization by default; vtable
  dispatch only for explicit `dyn Trait` objects.
- `compute(gpu)`: parse-and-validate only in Phase C v1; real GPU codegen is
  out of scope (Phase D).
- Stdlib rewritten in Omni + thin native primitives.
- Carry the Phase A `examples/` golden-file suite forward as a three-way
  oracle: interpreter vs. self-hosted VM vs. native binary.
