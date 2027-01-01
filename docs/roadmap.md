# Omni — Roadmap (living document)

See [references.md](./references.md) for the researched best practice
behind the memory, string and verification milestones below — including
the recommended algorithm for each remaining Phase D item and the
measurements that chose between competing ones.

See [decisions.md](./decisions.md) for the locked design decisions this
roadmap builds on.

> **Status: the language is feature-complete.** Every
> language-completeness milestone has shipped (M0–M42, ADR #1–#56), all
> 22 `examples/*.om` compile natively and match `omni run` byte for
> byte, every one leak-free, and the two runtimes have no known
> disagreement left. What remains adds no language surface: **Phase D**
> from D3 is optimization behind unchanged semantics — with **atomic
> refcounts as the gate before anything concurrent** — and **Phase E**
> is self-hosting. The deferred items are named where they belong (M37's
> lazy DFA and capture groups, M38's FFI widening, and the one container
> -renderer scope cut that M38 and M40 share).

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

## Phase A2 — Language completeness pass (complete — gated resuming Phase B)

Added after an audit of what Omni still needs to be "complete and ready
... stable with long term support" (full discussion + keyword rationale
in `docs/decisions.md` ADR #11–#16). These six items changed what `omnic`
itself needs to parse and typecheck, so they landed **before** Phase B
resumed past `lexer.om`/`parser.om` — otherwise `types.om`/`codegen.om`
would get written once and rewritten again once these features existed.
Non-gating items from the same audit (package manager, testing framework,
formatter, doc generator, governance, LICENSE, security model, IDE
auto-import) are tracked separately below, under "Ecosystem & Process" —
none of those blocked this phase. The package manager and LICENSE have
since shipped (`opm`, ADR #69); the rest are still open.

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
- [x] M17 — Sized integers. `Int8/16/32/64`, `UInt8/16/32/64` as new
  builtin type names. **`Int` was deliberately NOT made an alias for
  `Int64`** — that would have meant overflow-checking every existing
  arithmetic operation in the language (a sweeping, high-risk change to
  already-shipped code); `Int` stays exactly the ordinary, unsized
  default it always was. Type-erased at runtime (zero interpreter.py
  changes, same pattern as M6b's generics) — the honest consequence:
  "overflow panics by default everywhere" landed as a **static-only**
  check (an out-of-range literal assigned to a sized-int `let`/`var` is
  a compile error; two different sized types can't implicitly mix in
  arithmetic), not runtime-checked arithmetic — genuinely catching
  runtime overflow would need sized ints to carry their width at
  runtime, a much bigger change than this milestone's actual scope. See
  spec/03-types-and-inference.md, `examples/15_sized_integers.om`.
- [x] M18 — FFI. `extern def sqrt(x: Float) -> Float from "libm"`. Parse
  + validate only in this pass (same scope cut as `compute(gpu)` in M9)
  — real linking has no meaning until Phase C has native codegen; the
  grammar and type signature exist now so later phases aren't
  retrofitting syntax. A call type-checks through the exact same
  `CallExpr`/`FunctionType` path a plain function call does (zero new
  checker logic beyond signature registration) — but calling one at
  runtime is a **deliberate error, not a silent no-op**: unlike
  `compute(gpu)`, which still has a real Omni body to execute in Phase
  A/B, `extern` has no body at all, so there's nothing to fall back to
  running. New token: `extern` (reuses the existing `from` token from
  M14 — different syntactic position, no ambiguity). See spec/11-ffi.md
  (new spec file — FFI's own subsystem), `examples/16_ffi_extern_declarations.om`.

**Phase A2 is complete as of M18 — every gating item from the
completeness audit has landed.** Phase B resumes below.

## Modules and packages — M43 ✅ (shipped — ADR #64, spec/14)

- [x] **M43 — a real module system.** `import` was a textual splice into
  one flat global scope (ADR #12's documented scope cut). The shipped
  standard library had outgrown it: `std/regex.om` has 56 top-level
  declarations and exports 9, so importing it occupied 56 global names
  and a program declaring its own `search` would not compile.

  Name resolution is a pass between parse and typecheck — not the
  parser (no scopes, and hoisting means it cannot have them) and not the
  type checker (two implementations of one scoping rule, in the one
  subsystem where a disagreement between the runtimes is a silently
  wrong answer). Declarations are qualified with their place in the
  dependency graph, separator `::`, root module unprefixed — so the
  generated LLVM IR for all 41 corpus programs that import nothing is
  byte-identical to before.

  Shipped with it: `as` aliasing and qualified `geo.thing`; bare package
  imports (`import geo`, `import geo.vec`, `from geo import a`), which
  were reserved syntax; `export` as a real boundary across a package
  boundary; `omni flatten`, so `compiler/bootstrap.sh` stops
  reimplementing imports with a `grep -v`; per-file lint and symbols;
  and type errors that name the file they are in.

  Three bugs it found that predate it: the two runtimes disagreed about
  printing a generic class instance, and two linter checks were asking
  the wrong question. See ADR #64.

- [ ] Separate compilation. Now *possible* rather than blocked: stable,
  module-derived symbols were the missing prerequisite. Needs
  object-per-module, a signature-metadata format, and incremental
  relink. Compile time is currently whole-program on every build.
- [ ] Re-export (`pub use`), glob import, and visibility finer than
  `export`. All additive; costs listed in spec/14-modules-and-packages.md.

## Ecosystem & Process (tracked, non-gating)

From the same completeness audit as Phase A2, but none of these change
`omnic`'s parsing/typechecking surface, so none of them block Phase B.
Sequencing notes are per-item below; pick these up whenever convenient,
including in parallel with Phase A2/B.

- [x] Package manager — **`opm`**, the Omni Package Manager (complete).
  A separate command, which is Cargo's relationship to `rustc`; the plan
  of record here was `omni add`, and **ADR #69 says why that was
  wrong**: the compiler must not be the binary that can fetch.
  `omnilang/manifest.py` reads `omni.toml`/`omni.lock` and has no
  network import and no `subprocess`; everything that fetches lives in
  `omnilang/opm.py`, which the compiler never imports. One executable
  under two names (`argv[0]` dispatch), so the toolchain is still one
  download.

  Shipped: manifest `omni.toml`, lockfile `omni.lock`, `path`/`git`/
  `url` dependencies, transitive resolution, SHA-256 pinning on
  archives and commit-id pinning on git (verified after checkout, and a
  `rev = "main"` is locked to the commit it pointed at), `^`/`>=`/exact
  version checking, and **no build scripts** — asserted against
  `opm.py`'s own source, not demonstrated with a package, because the
  claim is that no code path could run one. Commands: `init`, `add`,
  `remove`, `install`, `update`, `list`.

  Deliberately not shipped: a registry, and therefore version *search*
  rather than a conflict check. ADR #69 has the full table and says
  where MVS goes when one exists.

  The stated prerequisite — "needs `export`/real modules" — was right,
  and was **done** first: see M43 below. Two dependencies that each
  declared `parse` could not coexist in one program, which made a
  package manager meaningless until that was fixed.
- [x] Testing framework. `test "adds two numbers" { assert(add(1,2) == 3,
  "should be 3") }` (new `TEST` token, reuses existing `assert`/`panic`).
  `omni test` discovers and runs all `test` blocks in a file or
  directory. A block lowers to a zero-argument function under an
  unspellable name, so the type checker, both runtimes and the
  differential oracle cover test bodies with no changes, and nothing
  calls it under `omni run`. Each test runs isolated — a failed
  `assert` ends the process in *both* runtimes, so a single run could
  only ever report the first failure.
- [x] Formatter. `omni fmt` — `interpreter/omnilang/fmt.py`, with
  `--check` for CI and `--stdout` for format-on-save. No new syntax.
  **The AST was not enough on its own**: the lexer discarded comments
  before the parser saw them, so a pretty-printer over the AST deleted
  every comment in the file. `lexer.py` now records them as well as
  skipping them (`tokenize_with_comments`), which is also the
  groundwork the `///` item below needs. Correctness is three
  properties checked over every `.om` file in the repository, not a
  sample: re-parsing the output gives an equal AST, formatting twice
  changes nothing, and no comment is lost.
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

## M22 — Real encapsulation (complete)

Raised directly: does Omni have true (Java-like) encapsulation?
Checked first, not assumed — it didn't (`export`, ADR #12, is
*file*-level visibility only). Landed as a Phase A (reference
interpreter/type-checker) feature — `llvm_codegen.py` (Phase C)
doesn't support classes at all yet, so native codegen needed zero
changes. Full reasoning and every tradeoff actually weighed: `docs/
decisions.md` ADR #18. Full semantics/examples: `spec/03-types-and-
inference.md`'s "Real encapsulation" and "Nested classes" sections.

- [x] `private` on class fields/methods — public by default, opt-in,
  scoped to *the class, not the file* (Java's model — a method can read
  a different same-class instance's private members too), enforced
  statically only.
- [x] `private` inside `trait { }` bodies — Java 9's interface-private-
  method pattern, a helper for a trait's own other default methods,
  never part of the public contract. `protected` deliberately not
  added — no subclassing exists for it to mean anything.
- [x] `def __init__(...) { self.field = value }` constructors — chosen
  over an initially-drafted `static def factory(...)` design
  specifically because it was real, ongoing boilerplate for the common
  case with no single obvious idiom. Adapted to Omni's own conventions
  (no explicit `self` param, positional-only args), not copied verbatim
  from Python. Defining `__init__` disables class-literal construction
  for that class from outside it.
- [x] A real, scoped **definite-assignment check** for `__init__` —
  every field must be provably assigned on every path before it
  returns, conservative by design (`while`/`for`/`match` bodies don't
  count toward "assigned after," matching Java's own similarly
  conservative edge-case rules) rather than maximally precise.
- [x] **Fixed a real, pre-existing bug found while scoping this**:
  nested classes (a `class { }` inside a function/method body) parsed
  fine but failed type-checking with "unknown class" — the interpreter
  already handled them correctly (confirmed by testing it directly,
  bypassing the type checker), so this was purely a type-checker
  registration gap. Fixed with two explicit, narrower scope cuts
  (order-sensitive registration, matching the interpreter's own
  sequential behavior — not hoisted, to avoid a real static/dynamic
  soundness gap; and a flat, global namespace shared with top-level
  classes) rather than building full Java-style non-static inner
  classes (implicit outer-instance reference, real ARC/reference-cycle
  complexity) — flagged as a distinct, bigger future feature if ever
  wanted.
- [x] Nested (inner) functions were checked too, empirically — already
  worked correctly, including recursion. No gap, nothing to do there.
- [x] Verified end to end, not just via unit tests: a real combined
  program (private fields, `__init__`, a trait-private helper, a nested
  class used inside its enclosing function, and cross-instance private-
  field comparison) compiled, type-checked, and actually run via `omni
  run` — correct output, and captured as a new golden example
  (`examples/17_encapsulation.om`). Full pytest suite: see
  spec/CHANGELOG.md.

## Phase B — Self-hosting (complete)

M6b and Phase A2 (M13–M18) are both done — `lexer.om`/`parser.om` were
written and paused there deliberately, so that resuming now with
`types.om` means writing the self-hosted type checker *once*, against
the language's now-settled grammar (enums/`match`, real modules,
`weak`/`unowned`, sized ints, `extern`), instead of writing it early and
having to retrofit six milestones' worth of new syntax into it
afterward.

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
- [x] `compiler/omnic/types.om` — a *subset* type checker (full parity
  with infer.py's M6b generics is not required for Stage 0/1 to work; the
  Phase A interpreter remains the source of truth for anything omnic's
  own checker doesn't yet cover). Scoped against what `lexer.om`/
  `parser.om` themselves actually use: no user-defined generics, no
  `enum`/`match`/`weak`/`unowned`/sized-ints/`extern` as target-program
  features (a target program using one is rejected with a clear,
  specific message, not silently mishandled — and `parser.om` itself
  can't even *parse* M13–M18 syntax yet, a separate, pre-existing gap),
  no `async`/`await`/`spawn`, no import splicing (an `"Import"` node is
  an inert no-op), no `compute(pure)` enforcement. Uses Omni's own
  `enum`/`match` (M13) for the Type representation itself — a natural
  fit the AST's own `Node`-style `Map<String, Any>` workaround doesn't
  need to share. Verified three ways: a 23-case self-hosted test driver
  (`compiler/omnic/types_self_test.om`, no Python oracle); the real
  `examples/*.om` sweep (every pre-scope-cut example type-checks
  cleanly and agrees with `omni check`; every example exercising a scope
  cut fails naming exactly that cut); and `lexer.om` itself (no
  `import`s, checks cleanly standalone) plus a manual concatenation of
  `lexer.om`+`parser.om` (simulating real import-splicing) to confirm
  the ~1,400-line combined file — classes, `Result`/`?`, string
  interpolation, recursive parsing logic — type-checks cleanly and
  agrees with the Python reference. Along the way, found and fixed a
  real pre-existing bug: `lexer.om` and `parser.om` each independently
  declared a driver function named `main`, silently shadowed before
  M14's collision detection landed and never caught until three files
  were combined for the first time here — renamed to `lexer_main`/
  `parser_main`. See `spec/10-self-hosting.md` for the full writeup.
- [x] `compiler/omnic/codegen.om` — Omni → Python transpiler. New
  territory; Phase A never needed a codegen (it's a tree-walking
  interpreter, not a compiler). Same subset scope as `types.om` (a
  program is type-checked first; codegen never re-derives static types,
  it's a purely syntactic transform). Structured almost identically to
  `interpreter.py`'s own `_eval_X`/`_exec_X` tree-walk — the difference
  is producing a *string of Python source* instead of computing the
  value directly, and that similarity was a real design aid throughout
  (e.g. discovering, by actually running it, that the reference
  interpreter's `Int / Int` is Python's own true division — `7 / 2` is
  `3.5` — despite the type checker claiming `Int`; codegen faithfully
  reproduces that, doesn't "fix" it). The trickiest piece, `?`
  propagation, is ported as a **Python exception** (`_OmniPropagateErr`,
  every generated function body wrapped in a matching `try/except`) —
  a direct transplant of how `interpreter.py` already implements it at
  runtime, chosen over a general statement-hoisting pass after
  confirming real usage needs it: `?` appears nested inside call
  arguments throughout `lexer.om`/`parser.om`/`types.om`
  (`push(statements, p.declaration()?)`), not just as a bare
  `let x = f()?`. Classes compile to Python `@dataclass` (free correct
  `__init__` *and* correct **structural** `__eq__`, matching
  `ClassInstance.__eq__` — plain Python classes would get wrong,
  identity-based equality instead); traits compile to plain base
  classes, so Python's own method resolution implements trait-default
  inheritance with no bespoke dispatch code. `==`/`!=` route through a
  ported `omni_equals` (not raw Python `==`), since raw Python considers
  `True == 1`. Verified three ways: a 13-case self-hosted test suite;
  the real `examples/*.om` compatible with the scope cuts, each compiled
  and **actually executed** with a real `python3` subprocess, diffed
  byte-for-byte (including exit code) against `omni run` — all matched
  exactly; and — the real bar — `lexer.om` compiled and used, as
  generated Python, to tokenize its own ~580-line source (3,051 lines,
  identical to the reference), plus the same test one layer up for the
  combined `lexer.om`+`parser.om` parsing `lexer.om` (79 statements,
  identical). See spec/10-self-hosting.md for the full writeup.
- [x] `compiler/bootstrap.sh` — orchestrates Stage 0/1/2 and the
  fixed-point diff. True self-hosting needed one prerequisite fix
  first: `types.om`'s `OmniType` originally used M13's `enum`/`match`,
  which `parser.om` (written before M13) can't parse — so the
  self-hosted parser could never parse `types.om`'s own source, in any
  file. Rewritten to a tag-`String`-plus-`fields: Map<String, Any>`
  representation (matching `parser.om`'s own `Node` pattern), with the
  same behavior — `types_self_test.om`'s 23 cases needed no changes.
  This also surfaced a genuine, previously-latent `codegen.om` bug: a
  local variable named `args` in `parser.om`'s `type_expr()` was
  silently rewritten to the CLI-args global by a scope-blind
  special-case, fixed by binding the generated global to the name
  `args` itself so Python's own lexical scoping shadows it correctly,
  same as the reference interpreter already does. `bootstrap.sh`
  flattens `lexer.om`+`parser.om`+`types.om`+`codegen.om` into one
  self-contained file (stripping cross-file `import` lines, since the
  self-hosted parser doesn't splice them), then runs Stage 0 -> Stage 1
  (the trusted Python interpreter compiles the flattened source to
  Python) and Stage 1 -> Stage 2 (that generated Python, standalone,
  compiles the same source again), diffs the two — byte-identical —
  and sanity-checks the self-compiled compiler against a real example.
  See spec/10-self-hosting.md for the full writeup.
- [x] Stage 0 run of the complete `omnic.om` on itself — verified via
  `bootstrap.sh` (above): the fixed point holds, and the self-compiled
  compiler's output for `examples/05_classes_and_traits.om` matches
  `omni run`'s exactly.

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

## Stress-testing pass (complete — before Phase C)

A deliberate robustness pass, not a performance one — Omni runs on
Python underneath either way right now (the tree-walking interpreter,
or the self-hosted compiler's transpiled-to-Python output), so
throughput numbers wouldn't be actionable before Phase C exists to
benchmark toward. Motivated directly by Phase B's `bootstrap.sh` work:
pushing the self-hosted compiler on a real, large input (its own
~3,800-line source) surfaced two genuine bugs no small unit test had
caught. This pass looked for more of that pattern in three places:

- [x] **Fuzz the lexer/parser** (`interpreter/tests/test_fuzz.py`) —
  corpus-mutation fuzzing over every `examples/*.om` file, pure-random
  fuzzing over an alphabet including Omni's punctuation/operators/
  quotes/unicode, and dedicated deep-nesting cases (nested brackets,
  `if`-blocks, unary `-`), all asserting `tokenize()`/`parse_program()`
  only ever succeed or raise a clean `OmniError` — never an unrelated
  Python exception. Found a real bug: deeply nested input (past ~1000
  levels) raised a raw `RecursionError` out of the recursive-descent
  parser. Fixed by catching it at `parse_program()`'s single entry
  point and re-raising as a normal `ParseError` ("input is nested too
  deeply to parse"), same standard as every other parse failure.
  Corpus-mutation and pure-random fuzzing found no other crashes.
- [x] **Broaden the self-hosted pipeline sweep** (`compiler/
  bootstrap.sh`) — extended from one sanity-check example to a full
  sweep of every example compatible with the self-hosted subset
  (`01`-`07`, each diffed byte-for-byte against `omni run`), plus a
  generated ~11,900-line synthetic stress program (real, valid Omni —
  functions, classes/traits, loops, `Result`/`?` — not random garbage,
  which is `test_fuzz.py`'s job) compiled and run through the
  self-compiled Stage 1 compiler. All matched the reference exactly; no
  new bugs found this pass, but the sweep is now permanent and
  repeatable rather than the one-off manual check it started as.
- [x] **ARC/cycle stress** (`interpreter/tests/test_arc_stress.py`) —
  high-churn allocation loops, a long owning-reference chain fed into
  `ArcSimulator.find_cycles`, hundreds of independent cycles at once,
  and weak-ref churn under load. Found a second real bug, the same
  class as the parser one: `find_cycles`'s inner DFS was recursive (one
  Python stack frame per graph edge), so a long reference chain — the
  kind a real program builds with a loop — raised a raw
  `RecursionError` past ~1,000 nodes. Fixed in `omnilang/arc.py` by
  making the DFS iterative (an explicit stack of `(key,
  neighbor-iterator)` pairs), same traversal order and cycle-detection
  behavior, no recursion.

Both fixes follow the session's standing rule: a stress test finding a
crash is a real bug, fixed with a regression test, not documented and
left. Full pytest suite: 484 passing (453 before this pass, plus 22
fuzz + 9 ARC-stress tests).

## Tooling — Linter ✅ (shipped — `omni lint`)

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

- [x] Unused `let`/`var` bindings, unused function parameters, unused
  imports (`import "./x.om"` where nothing from `x.om` is referenced),
  and a duplicate import that contributes nothing. Also unused loop
  variables and `match` payload bindings, which this list did not ask
  for and which turned out to be where most real findings are.
- [x] Unreachable code (statements after an unconditional `return`,
  `break`, `continue`, `panic` or `exit`, and after an `if` whose
  branches all exit or a `match` whose arms all do).
- [x] Shadowing warnings, stopping at a function boundary — the same
  parameter name in two functions is not shadowing, and a linter that
  said so would be unusable.
- [x] Suggested fixes, through `Diagnostic.notes` — each finding carries
  the *other* location where one is relevant (the binding being
  shadowed) and the replacement text a quick-fix would insert. A test
  requires every finding to have at least one, so a future lint cannot
  ship as a complaint without a fix.
- [x] `omni lint file.om`. Exits 1 on any finding so CI can gate on it,
  which is **not** the same as a warning being an error: `omni run` and
  `omni build` are unaffected and still compile the program. It also
  does **not** type-check first — a linter is most useful on code that
  is mid-edit, so withholding it until the types resolve would withhold
  it exactly when it is wanted.

**Two things the plan above assumed were in place, and were not.**

- **`errors.py` had no `Diagnostic`.** This section, and ADR's open
  items, described it as "built as a structured object — span, severity,
  message, related-info — from M6 onward so it pays off for a future
  LSP". It was never built: `errors.py` held `OmniError`, an exception
  with a message, a line and a column — no severity (an exception is
  always fatal), no code, no related information. That is enough for a
  compiler that refuses bad programs and not enough for a tool whose
  entire output is non-fatal and whose value is the suggested fix. So
  `Diagnostic`, `Span`, `Note` and `Severity` are part of this
  milestone. `OmniError` is unchanged and still renders byte-identically
  — every error string in the suite is pinned to its exact text — and
  now converts, so a future language server has one type to serve.
- **An unused import was not checkable at all.** Omni's `import` is a
  *textual include* (ADR #12): the target's statements are spliced in
  and the import statement never becomes an AST node, so nothing
  downstream could tell an import had been written. `Parser.imports`
  (an `ImportRecord` side table, in the same spirit as
  `Parser.positions`) is what makes the check possible rather than
  merely unimplemented.

**Suppression is a leading underscore**, as in Rust, Go and Python. It
is deliberately a *linter* convention and not a language one: the type
checker gives `_x` no special meaning, nothing in codegen looks at it,
and no program's behaviour can depend on it. A lint-silencing mechanism
that changed what a program does would be a worse bug than the lints it
silences. A lint nobody can silence gets ignored wholesale, and then so
do the real ones.

**Scope resolution is duplicated, and that is a named cost.** The type
checker resolves names already (`infer.TypeEnv`) but does not record
*uses*, which is this tool's only input — so `lint.py` is a second walk,
and a second walk can disagree with the first. The guard is a test that
pins the linter's output over **all 38 real Omni programs in the
repository** (22 examples, 13 stress programs, `std/regex.om`, the
benchmarks): 29 lint completely clean and the other 9 were each read and
confirmed to be true findings. A linter's failure mode is not a crash,
it is a false positive — one wrong warning on working code and people
stop reading the output, which costs more than the lint was worth.

**What it found, and what was then fixed with it: 114 findings across 9
of 44 programs, now down to 14.** `std/regex.om` alone had 33 — every
one a call whose return value was bound to a name only because it had to
go somewhere (`let ignored = advance(c)`). A bare call statement is
legal Omni and discards its result, so each became one, which *removes*
the binding rather than renaming it to `_ignored`. That cleared
`examples/21` and `stress/regex_engine.om` too: both `import` the
library, so the findings were never in them.

**A linter whose own standard library fails it is not credible**, which
is why that was fixed first. It is also the largest Omni program here
being edited on the strength of a brand-new tool, so it was verified as
such: **4836 differential regex cases against Python's `re`, through
both runtimes, zero disagreements**, plus byte-identical output,
`alloc == free`, zero leaks, ASan and the scribbling allocator.

The remaining 14 are in stress programs and are left on purpose —
`nested_scan.om`'s degenerate loops exist to compile a loop whose body
never runs, so loop variables nothing reads *are* the fixture, and
`examples/14`'s unreachable `println` is described as unreachable by its
own comment.

79 new tests, **1379 passing.**

Still not built, and still tracked under "Ecosystem & Process": the
long-running language-server process both this and the IDE auto-import
item want. `Diagnostic` is now the thing it would serve.

## Tooling — Editor support ✅ (shipped — `editors/vscode/`)

Not on the original plan, and it turned out to be the thing that makes
the linter worth having: a warning nobody sees is a warning nobody acts
on. See **ADR #61**.

- [x] **A VS Code extension**, `editors/vscode/` — syntax highlighting
  for `.om`, errors and warnings in the editor as you type, outline /
  breadcrumbs / go-to-symbol, 15 snippets, and run/build commands.
  **Zero dependencies and no build step**: it installs by symlinking the
  folder into `~/.vscode/extensions`, because a toolchain the user has
  to maintain in order to read their own code is the friction this
  project exists to avoid.
- [x] **The compiler is the single source of truth.** Diagnostics come
  from `omni analyze` and the outline from `omni symbols`, both
  LSP-shaped JSON built by the real parser and type checker. Nothing in
  the extension re-implements any part of the language — one scanning
  text with its own regexes would disagree with the compiler the first
  time the grammar changed, and would disagree *silently*.
- [x] **Highlighting is the one exception**, because a TextMate grammar
  is how VS Code colours text before anything has run. It is therefore
  the only part that can drift, so a test checks it against the lexer's
  own `KEYWORDS` and `_ESCAPES` tables: a new keyword cannot quietly
  start rendering as a plain identifier. Validated by tokenising all 23
  example files plus `std/regex.om` through VS Code's own TextMate
  engine — 9182 tokens, nothing falsely flagged invalid, and every
  unscoped token an ordinary local identifier, which is exactly what a
  plain variable reference should be.
- [x] **The unsaved buffer is what gets analysed**, written to a hidden
  sibling file rather than to `/tmp` — Omni resolves an `import`
  relative to the importing file, so a copy elsewhere would report every
  import as missing. Live-tested with a real relative import.

### What the extension needed that did not exist

- [x] **`omni analyze`, `omni symbols`, and `--json` on `check`/`lint`.**
  There was no machine-readable output of any kind, so an extension
  would have had to regex-parse human-readable text — the wrong
  architecture, and broken the first time a message was reworded. The
  payload is LSP's own `PublishDiagnosticsParams` rather than an
  invented format, so it is already right for any editor and cannot
  drift from what a language server would send.
- [x] **The type checker reported one error and stopped.**
  `check_program(..., collect_errors=True)` reports every statement's
  error instead. A compiler is right to stop; an editor is not — showing
  one squiggle at a time, and revealing the second only once the first is
  fixed and saved, is the difference between a language that feels
  supported and one that does not. Off by default, so every existing
  caller behaves exactly as before down to *which* error it reports.
  Statement granularity, which is what the checker already reports at,
  plus a recovery binding so one bad `let` does not make every later use
  of that name a second, fictional error.
- [x] **Parameters had no recorded position**, so an unused-parameter
  warning underlined the whole `def` line — which in an editor reads as
  "something about this function" rather than "this parameter".
  `Parser._param_list` records them now, and a binding's squiggle covers
  the name's own extent rather than the statement's.

**Built:** `omni lsp`, a language server on stdin/stdout —
diagnostics against the *unsaved buffer*, document symbols, hover,
go-to-definition and formatting. Every answer comes from the module
the CLI already uses (`diagnostics`, `symbols`, `fmt`), so an editor
cannot disagree with `omni check` or `omni fmt`; a disagreement there
is invisible until CI rejects a file the editor said was fine.

**Still not built:** completion, rename and find-references. Hover and
go-to-definition resolve by *name* against the open document rather
than by scope, so a local shadowing a top-level function points at the
function — a real limit, and still the answer a reader wants most of
the time. Scope-aware resolution is what those three want too, so it
is one piece of work rather than four.

## Phase C — LLVM native backend

The first time Omni produces real machine code instead of leaning on
Python. Scoped the same way every milestone before it was: the
smallest checkpointable vertical slice first (M19), broader language
coverage as later, separately planned M2x milestones — not one giant
"build the whole backend" push. `docs/decisions.md` ADR #9 already
committed to LLVM as the backend; everything below is how.

### M19 — first native binary (complete)

- [x] `interpreter/omnilang/llvm_codegen.py` — lowers Omni's AST (the
  same one `Parser.parse_program()`/`TypeChecker.check_program()`
  already produce and validate, reused as-is) to an LLVM module via
  `llvmlite.ir.IRBuilder`. Deliberately tiny subset, matching Phase A's
  own M1–M3 checkpoint bar ("`omni run examples/01_hello.om` works"):
  string literals and `print`/`println` (lowered to libc's `puts`) are
  *all* it supports — everything else raises a clear, named
  `LLVMCodegenError` rather than silently mishandling it, the same
  standard `compiler/omnic/{types,codegen}.om` hold themselves to.
- [x] `omni build file.om -o out` (new CLI subcommand,
  `interpreter/omnilang/cli.py`) — parses + type-checks (reused as-is;
  a program that fails type-checking never reaches codegen), builds the
  LLVM module, verifies it (`llvmlite.binding.parse_assembly(...)
  .verify()`), emits a native object file, then links it into a real
  executable via the system linker (`cc`).
- [x] **Tooling decision, reached after two false starts this
  milestone** (both worth recording — real, not hypothetical, risks):
  hand-writing textual `.ll` and shelling out to whatever `clang`
  happens to be on the host's PATH was rejected first — real
  version-skew risk, different LLVM majors can disagree on IR/
  target-datalayout details. `llvmlite` (bundles a specific, pinned
  LLVM version inside the wheel) was chosen instead — but has **no
  prebuilt wheel for x86_64 macOS** (only `arm64` macOS wheels are on
  PyPI), so installing it here needed `brew install llvm` (Homebrew's
  plain `llvm` formula — currently LLVM 22, which is specifically what
  `llvmlite` 0.48.0 requires; an initially-tried `llvm@18` pin was
  wrong and had to be corrected) plus a from-source build:
  `LLVM_CONFIG=.../llvm-config LLVM_DIR=.../lib/cmake/llvm pip install
  llvmlite`. `llvmlite` is now the project's first native
  (non-pure-Python) dependency — see `interpreter/pyproject.toml`'s
  comment for the exact setup recipe.
- [x] A real, macOS-specific linking gotcha found and fixed empirically
  (not assumed): the default LLVM relocation model produces object code
  with text relocations that modern macOS `ld` rejects ("Illegal
  text-relocations") — fixed by requesting `reloc="pic"` explicitly
  when creating the `TargetMachine`.
- [x] Verified the real bar, not just "it compiled": `omni build
  examples/01_hello.om -o /tmp/hello_native`, ran the resulting binary,
  diffed its stdout byte-for-byte against `omni run
  examples/01_hello.om` — identical. Unit tests in
  `interpreter/tests/test_llvm_codegen.py` cover module structure,
  string-constant deduplication, and that every unsupported construct
  raises `LLVMCodegenError` cleanly.

### M20 — arithmetic, variables, Int/Bool `print` (complete)

- [x] `let`/`var` — both lowered identically to a stack `alloca` in
  `main`'s entry block (`store` at declaration/assignment, `load` at
  each use), the standard "unoptimized-but-correct" LLVM codegen
  pattern. `compile_to_object`'s existing `opt=2` runs LLVM's own
  `mem2reg`-family passes over this automatically, so the emitted
  *machine code* isn't actually alloca-heavy despite the IR looking
  that way — no separate optimization work needed for this.
- [x] `Int` -> `i64`, `Bool` -> `i1`. `+ - * % < > <= >= == !=` map
  directly to LLVM's integer instructions. **A real, new, honestly-
  documented divergence**: `spec/03-types-and-inference.md` (M17) is
  explicit that `Int` is *not* `Int64` — it's the interpreter's
  unsized, arbitrary-precision default. Native code has no
  arbitrary-precision integer without a bignum runtime (real, further-
  out scope) — `i64` is the practical default (same call Swift's `Int`
  makes), correct for every value any milestone's checkpoint produces
  so far, but a real gap vs. the interpreter for values beyond `i64`'s
  range that doesn't exist there today.
- [x] `&&`/`||` get **real short-circuit evaluation** (basic blocks +
  a final `phi`), not eager `and`/`or` on both operands — matches the
  reference interpreter's actual semantics and is the correct pattern
  once side-effecting operands (function calls) exist in a later
  milestone, not a shortcut that would need redoing then.
- [x] `print`/`println` extended beyond M19's string-literal-only path
  to Int (`printf` with a `"%lld\n"` format string — `puts` alone can't
  format a number) and Bool (`select` between "true"/"false" string
  constants, then `puts`, no `printf` needed).
- [x] **`/` explicitly excluded**, carrying forward Phase B's own
  `codegen.om` finding: `interpreter.py` performs real Python true
  (float) division for `Int / Int` despite the static checker calling
  the result `Int` — correctly lowering that mismatch is its own
  deliberate design decision, not something to silently assume away as
  integer division. **`%`'s negative-operand sign convention is a
  known, documented gap**: LLVM's `srem` truncates toward zero (C's
  rule); Python's `%` (what the interpreter executes) floors — they
  disagree for negative operands. M20's checkpoint only exercises
  positive operands, so this doesn't block verification, but it's real
  and not swept under.
- [x] **Float deliberately excluded**, not just "later" — its own
  future milestone. `_stringify` (`interpreter.py`) falls through to
  Python's shortest-round-trip `str()` for floats (`str(10.0) ==
  "10.0"`, always a decimal point); C's natural equivalent,
  `printf("%g", ...)`, does *not* show a trailing `.0` for whole-number
  floats, and matching Python's exact digit-count algorithm in general
  needs more than a bigger `%.Ng` — real, distinct work, not folded
  into M20 where it'd be rushed.
- [x] Verified the real bar, not just "it compiled": a hand-written
  checkpoint program (`let`/`var`/arithmetic/comparisons/short-circuit
  `&&`/`||`/Int+Bool `print` — deliberately Float-free, since no
  existing `examples/*.om` file avoids Float while covering this
  subset) compiled via `omni build`, run as a real native binary,
  diffed byte-for-byte against `omni run` on the same source —
  identical. 12 new unit tests in `interpreter/tests/test_llvm_codegen
  .py` (arithmetic/comparison coverage, real short-circuit branching —
  not eager `and`/`or` — confirmed via IR inspection, `printf`/`select`
  call-site checks, and that `/`, `Float`, undefined variables, index-
  target assignment, and control flow all still raise
  `LLVMCodegenError` cleanly).

**Explicitly deferred to later M2x milestones** (none started): Float
(own milestone, see above), `if`/`while` control flow, functions/
recursion; classes/traits and therefore ARC lowering + cycle collection
(Swift's model: no runtime cycle collector, `weak`/`unowned` required
to break cycles); arrays/maps (need a real allocator strategy);
`Result`/`Option`, enums/`match`, generics, async/await (a native task
scheduler is flagged as the highest-risk future component), weak/
unowned, sized integers (`i8`/`i16`/.../`i128` — a natural extension of
M20's operator-lowering infrastructure once built, not a redesign),
real `extern`/FFI linking; trait dispatch (static/monomorphized by
default, vtables only for explicit `dyn Trait`); `compute(gpu)`/
`compute(pure)` real codegen (parse-and-validate only through all of
Phase C so far — see `spec/08-compute-modifiers.md` — real GPU codegen
is Phase D; `compute(pure)` eventually becoming real LLVM function
attributes like `readnone`/`nounwind` is a natural future optimization
lever once there's more to optimize); `/` division and correct
negative-operand `%`; stdlib rewritten in Omni + thin native
primitives; carrying `examples/*.om` forward as a standing oracle
(interpreter vs. native binary, and eventually a three-way check
once/if the self-hosted compiler grows its own native backend); and
any self-hosted-in-Omni LLVM backend at all (`compiler/omnic/` stays
Omni→Python-only — Phase B's own roadmap entry already flagged
"self-hosting correctness vs. LLVM codegen correctness are two separate
risks," and M19/M20 followed that: `llvm_codegen.py` lives in the
Python reference toolchain, the same order Phase A's `interpreter.py`
preceded Phase B's `codegen.om`).

### M21 — `if`/`while` control flow (complete)

- [x] `if`/`else`/`else if` — `ast_nodes.py`'s `else_block: Block |
  IfStmt | None` already models `else if` as a nested `IfStmt`, so
  lowering it recursively fell out for free (no special-casing).
  Standard three-block pattern (`then`/`else`/`merge`), `cbranch` on
  the condition, both arms bridge to `merge` unless they already ended
  in a terminator.
- [x] `while` with `break`/`continue` — three blocks (`cond`/`body`/
  `after`); a small stack of `(continue_target, break_target)` block
  pairs, pushed on loop entry and popped on exit, lets `break`/
  `continue` reach the right target regardless of nesting depth.
  `continue`'s target is the *condition* block, not the body's start —
  confirmed against `interpreter.py`'s `_exec_WhileStmt` (Python's own
  `continue` inside `while _truthy(...)` does exactly this) before
  assuming it, not after.
- [x] **The terminator problem, solved once and reused everywhere**: an
  LLVM basic block can have only one terminator, and `break`/`continue`
  mean a block can now end early — every "bridge to the next block"
  branch checks `builder.block.is_terminated` first, and a new
  `_lower_stmts` helper skips lowering anything after a block is
  already terminated (dead code following `break`/`continue`), rather
  than crashing or producing invalid IR. Both have direct regression
  tests, not just incidental coverage.
- [x] **A named, narrow scope cut, not a silent gap** — **closed by the
  stabilization pass's S3 (see ADR #19)**: M20's flat
  `dict[str, ir.AllocaInstr]` symbol table let a `let`/`var` declared
  *inside* an `if`/`while` body codegen correctly but stay visible after
  the block ended, disagreeing with the type checker's own scoping.
  Replaced with a real scope chain (`self._scopes`, pushed per `{ ... }`
  in `_lower_block`, popped on exit including early exit via
  `break`/`continue`/`return`), looked up innermost-to-outermost.
- [x] Verified the real bar: a checkpoint program (a `while` loop with
  nested `if`s using `break`/`continue`, plus `if`/`else if`/`else`,
  reusing M20's arithmetic/variables/print) compiled via `omni build`,
  run as a real native binary, diffed byte-for-byte against `omni run`
  on the same source — identical. 14 new unit tests in
  `interpreter/tests/test_llvm_codegen.py`, including direct IR-level
  checks that `break` targets the after-block (not the condition
  block), `continue` targets the condition block (not the body), and
  that a block ending in `break` doesn't get a bogus second terminator.
- [x] `and`/`or`/`in` (landed in Phase A between M20 and M21) needed
  zero native-codegen work: `and`/`or` already lower identically to
  `&&`/`||` (this module dispatches on `expr.op`, never the source
  spelling); `in` needs array/string runtime representations this
  backend still doesn't have.

**Explicitly deferred to later M2x milestones**: `for` loops (need
arrays/ranges with a real runtime representation), functions/
recursion, and everything else M20's own deferred list already named
(classes/traits + ARC, `Result`/`Option`, generics, async/await,
sized integers, `extern` linking, `compute(gpu)`/`compute(pure)` real
codegen, stdlib, self-hosted-in-Omni native codegen). **Float, `/`
division, negative-operand `%`, and proper lexical scoping — resolved
by the stabilization pass, see below.**

## Stabilization pass (complete) — fixing known gaps before M23

M23 (user-defined functions/recursion in native codegen) was fully
designed and ready to start, then explicitly paused: Omni should be
stable long-term (Java-style LTS), so every known, worth-fixing gap —
"even if its decimal/floats" — gets fixed before more compiler work,
not after. A full audit of every "deferred/scope cut/known gap" marker
across this file, `docs/decisions.md`, `spec/CHANGELOG.md`, and
`interpreter/omnilang/*.py` separated real bugs from permanent design
decisions (untouched: `is` excluded, sized-int overflow unchecked,
`compute(gpu/pure/unsafe)` inert, trait default-method bodies
unchecked, enums non-generic/`match`-as-statement) and unbuilt
features. See ADR #19 in `docs/decisions.md` for the full write-up of
each item; summarized here:

- [x] **S1** — `_map_has`'s raw-equality bug, actually fixed (`in`/
  `has()`/Map indexing now use structural `equals()`, not raw Python
  dict semantics); a same-area unhashable-key crash fixed alongside it.
- [x] **S2** — `\$` escapes a literal `${` in string interpolation
  (previously impossible to write at all).
- [x] **S3** — native codegen's block-scoping gap, closed (see the M21
  section above for the full write-up).
- [x] **S4** — Int/Int truncating division and modulo (a real
  soundness bug: `let x: Int = 7 / 2` type-checked as `Int` but held a
  `Float` at runtime), plus the matching native-codegen unlock for `/`
  and `%` (`sdiv`/`srem`, no longer excluded).
- [x] **S5** — bidirectional container-literal type synthesis in
  `infer.py`: a mixed-type literal (e.g. `{"a": 1, "b": "text"}`
  against a `Map<String, Any>` annotation) now checks each element
  against a known expected type instead of only unifying its own
  elements against each other.
- [x] **S6a** — Float support in native codegen: values, arithmetic
  (`fadd`/`fsub`/`fmul`/`fdiv`, `sitofp` widening for mixed Int/Float),
  ordered comparisons (`fcmp_ordered`). Printing stays unsupported.
- [x] **S6b** — Float print formatting matching Python's `str(float)`
  exactly: magnitude-based `%f`/`%e` format choice (not `%g`, whose
  fixed/scientific switchover mismatched Python for values like
  `100.0`), a `snprintf`/`strtod` round-trip precision search, and a
  `strpbrk`-based `.0`-append that correctly leaves `nan`/`inf`/`-inf`
  bare. Verified as a real compiled binary against a broad value
  spread, byte-for-byte identical to both Python's `str(float)` and
  `omni run`.

**Stabilization pass complete — all six items (S1-S6) landed and
verified, 631 tests passing.** M23 (user-defined functions/recursion
in native codegen) resumes next.

## M23 — user-defined functions + recursion in native codegen (complete)

See ADR #20 for the full write-up. Resumed after the stabilization
pass; design checked two things empirically first (does native code
need stricter "returns on every path" than the interpreter enforces —
yes; are function parameters mutable at runtime — yes), matching every
prior milestone's discipline of verifying rather than assuming.

- [x] Two-pass compilation: `_declare_function` registers every
  top-level `FunctionDecl`'s signature first, `_define_function` builds
  each body after — forward references and self-/mutual recursion need
  zero special-casing beyond this. `main` compiles last, from whatever
  top-level statements aren't `FunctionDecl`s.
- [x] Each function gets a fresh top-level scope, built on the
  stabilization pass's S3 real scope chain (superseding the originally-
  planned "reset a flat dict," which predated S3's existence).
  Parameters get their own `alloca` (mutable in Omni, matching
  `let`/`var`).
- [x] A value-returning function must provably return on every path
  (`is_terminated`, already tracked for free by `_lower_if`/
  `_lower_while`) — a deliberate divergence from the interpreter's more
  permissive fall-through-to-`nil` behavior, confirmed empirically
  during planning, not assumed. A void function gets an implicit
  `ret void`.
- [x] Calls to a known function become a real `call` instruction,
  arity-checked; `return` lowers to `ret`/`ret void`; an Int value
  flowing into a Float parameter/return widens via `sitofp`.
- [x] Explicit scope cuts, each raising `LLVMCodegenError` cleanly:
  nested (inner) function declarations (needs closure-capture semantics
  not built yet — confirmed nested functions already work in Phase A's
  interpreter, so this is codegen-only), `async def` (needs a real
  native task scheduler — already flagged as the highest-risk future
  Phase C component), generic (`<T>`) functions, and non-scalar
  (String/Array/Map/class) params/returns. `compute(...)` modifiers
  ignored entirely, matching every other construct.
- [x] **Found and fixed along the way**: verifying Float-parameter
  support against `omni run` surfaced a real, previously-undiscovered
  bug — the interpreter never actually performed the Int-to-Float
  runtime conversion its own static types promise (`let x: Float = 5`
  printed `5`, not `5.0`). Same bug class as S4 (a static type promise
  unhonored at runtime). Fixed via `_coerce_int_to_declared_float`,
  applied to `let`/`var` annotations and function/constructor/method
  parameter/return sites. A broader, related gap (`Array<Float>`
  elements, class `Float` fields) was confirmed and — **closed
  immediately after, see ADR #21** — fixed by generalizing the same
  coercion helper to recurse into `Array<T>`/`Map<K, V>` instead of
  needing full expected-type threading.
- [x] Verified the real bar: self-recursion (factorial),
  forward-referenced mutual recursion (`isEven`/`isOdd`), a void helper
  function, and Int-to-Float widening at both a call site and a return
  site — each compiled via a real system linker, run as a native
  binary, diffed byte-for-byte against `omni run` — identical
  throughout, including after the widening fix. New tests in
  `test_llvm_codegen.py`/`test_interpreter.py`. 653 tests passing.

## Native codegen language-coverage priority order (confirmed)

A dedicated planning pass audited native codegen's actual coverage: of
18 numbered example programs, only 3 (`01_hello`, `02_variables_and
_arithmetic`, `07_compute_modifiers`) would compile via `omni build` —
every other example needs String, Array/Map, or classes as real
values, none of which existed yet. Confirmed with the user: close this
gap before ecosystem tooling (package manager/formatter/LSP — then 0%
built) or toolchain distribution, both of which this project's own
docs already say to defer until native-codegen coverage broadens.
Priority order: **String (M24) → Array/Map (M25) → Classes/ARC (M26)
→ for-loops → enums/match → generics → extern/FFI → async** (async
last, on purpose — the only construct flagged "highest-risk future
component" three separate times across this file).

## M24a — String as a real value in native codegen (complete)

See ADR #22 for the full write-up.

- [x] `String` landed as a real, general value — previously only a
  *direct literal argument to `print`/`println`*. The representation
  (`i8*` into a global constant, via `_string_constant`) already
  existed; the gap was structural — nothing else routed through it. A
  general `StringLiteral` case in `_lower_expr` closes this;
  `print`'s old inline special case was removed as redundant.
- [x] `+` concatenates via new `malloc`/`strcpy`/`strcat` externs
  (result length isn't known at compile time); `==`/`!=` compare via
  a new `strcmp` extern — content comparison, not `icmp eq i8*, i8*`
  (which would compare addresses).
- [x] **Deliberate, named scope cut**: concatenation's buffer is
  `malloc`'d and never freed — real memory management needs a real
  ownership story, deferred until Classes/ARC (M26) gives this
  backend one to hook into.
- [x] Renamed `_resolve_scalar_type`/`_LLVM_SCALAR_TYPES` to
  `_resolve_value_type`/`_LLVM_VALUE_TYPES` while touching this code —
  a pointer isn't a "scalar," fixed now rather than compounding it
  once Array/Map join the same table.
- [x] Verified the real bar: String `let`, concatenation (including
  inside a function returning a String), equality/inequality on
  matching and non-matching content, printing a String held in a
  variable — compiled via a real system linker, run natively,
  byte-for-byte identical to `omni run`. New tests in
  `test_llvm_codegen.py`. 665 tests passing.
- [x] **M24b — String interpolation (`"${expr}"`) (complete)** — see
  ADR #23. `_print_int`/`_print_bool`/`_print_float` split into a thin
  print wrapper plus a `_stringify_*` sibling returning the formatted
  buffer instead of printing it (`_stringify_float` reuses the entire
  existing round-trip-search machinery unchanged — verified the split
  alone was behavior-preserving, 665 tests unchanged, before adding
  any new logic). A new `_stringify_value` dispatches by LLVM type; a
  new `_lower_interpolated_string` folds parts together via
  `_concat_strings` (extracted from M24a's `+`, now shared rather than
  duplicated). Verified as a real compiled binary mixing String/Int/
  Float/Bool interpolated parts, byte-for-byte identical to
  `omni run`. New tests in `test_llvm_codegen.py`. 669 tests passing.
- [x] **Real bug found and fixed while checking example coverage**
  (unrelated to String itself): `examples/03_functions_and_control
  _flow.om`'s `classify` — an `if`/`else if`/`else` where *every*
  branch `return`s — was wrongly rejected as "doesn't return on every
  path." `_lower_if`'s `merge_block` is created unconditionally; when
  both branches terminate, nothing ever branches into it, leaving it
  empty (and an empty block isn't itself "terminated," even though
  it's genuinely unreachable dead code, not a real fall-through path).
  Fixed by emitting `unreachable` (a real LLVM terminator) into
  `merge_block` exactly when there's an `else` and both branches
  terminated — correctly recurses through arbitrarily deep `else if`
  chains too, since a nested `_lower_if` already leaves its own merge
  block terminated the same way before returning. Found by actually
  trying to compile a real, pre-existing example program, not by
  guessing at edge cases — the same discipline this project holds
  itself to throughout. (`examples/03` still doesn't fully compile
  after this fix — it also needs `UnaryExpr`/negation support, a
  separate, smaller, not-yet-prioritized gap, not part of M24's own
  scope.)

## Stress-testing pass (post-M24): global variables in native codegen

Per explicit directive: stress-test for long-term stability, fix real
errors found. See ADR #24 for the full write-up.

- [x] **A real, significant gap found and fixed**: a function
  referencing *any* top-level `let`/`var` (an ordinary pattern —
  counters, loggers, config — and ordinary Omni semantics, confirmed
  against `interpreter.py`) unconditionally raised "doesn't support
  this use of X yet." M23's fresh-per-function-scope design had no way
  to represent it; untested until a real stress-test program (a global
  accumulator mutated from inside functions) surfaced it.
- [x] Fixed via a new `_declare_globals` pass: every directly-top-level
  `let`/`var` with a literal initializer becomes a real
  `ir.GlobalVariable`; `_lookup_var` falls back to it after local
  scopes are exhausted. A real correctness trap was caught before
  landing: checking "already promoted" by name alone would have
  silently turned a legitimate nested shadowing declaration into a
  no-op — fixed by checking the exact statement object instead.
- [x] Non-literal top-level initializers referenced by a function
  remain a narrower, honestly-scoped remaining gap — not silently
  assumed away.
- [x] Verified the real bar: a global counter mutated across multiple
  functions, short-circuit `&&` with real function-call operands
  (confirming the RHS is genuinely skipped — meaningfully testable now
  that real function calls exist), and deep nested block-scope
  shadowing — compiled via a real system linker, run natively,
  byte-for-byte identical to `omni run`. 6 new tests in
  `test_llvm_codegen.py`. 677 tests passing.

**M24 complete (both checkpoints), plus this stress-testing pass.**
Next in the confirmed priority order: **M25 — Array/Map as real
values** (see the priority-order section above).

## M24c — unary operators and `exit` in native codegen (complete)

See ADR #26 for the full write-up.

- [x] `-x` (`neg`/`fneg`) and `!x` (`not_`) — absent until now, which
  is why every negative number across this repo's own native-codegen
  tests and checkpoints was written `0 - x`, and why `examples/14`
  couldn't compile at all (`!validate(n)`). Roughly fifteen lines, so
  it went first, before M25's much larger build.
- [x] A `-` applied directly to a numeric literal is constant-folded,
  so `let x = -5` (a `UnaryExpr` wrapping a *positive* literal — the
  lexer has no negative-number token) doesn't silently lose the global
  promotion ADR #24 gave it.
- [x] `exit(code)` maps onto libc's `exit`, declared `noreturn`.
- [x] Checkpoint: `examples/14_exit_and_panic_model.om` compiles and
  matches `omni run` on stdout, stderr, *and* exit code. 8 new tests.
  686 tests passing.

## M25 — Array, Map, and `for` in native codegen (complete)

See ADR #27 for the full write-up. `for` was deliberately folded into
this milestone rather than left for later: arrays without iteration are
a half-feature, and the natural checkpoint (`examples/04_collections
.om`) needs both `for n in numbers` and `for n in 0..5` to compile at
all.

- [x] **New lower layer, `interpreter/omnilang/llvm_runtime.py`** —
  the shared LLVM type constants, `LLVMCodegenError`, and a
  `RuntimeHelpers` class that builds and caches the generated-IR
  container helpers. Deliberately *not* a separate C runtime library:
  `omni build` stays "one object file plus a `cc` link" with no new
  build inputs to cross-compile and ship per target, which is what the
  toolchain-distribution section below actually needs. The one real
  trap — building a helper mid-expression repositions the codegen's
  builder — is handled by a `_building` context manager that saves and
  restores builder, scopes, and loop stack.
- [x] **`Array<T>` = `%Array.<T>* = { i64 len, i64 cap, T* data }`**,
  one monomorphized struct per element type: elements unboxed and
  contiguous (Rust's `Vec<T>` layout, not Python's list-of-pointers),
  with a pointer handle giving the reference semantics the interpreter
  already has. Nested `Array<Array<Int>>` falls out of recursive type
  resolution for free. Literals are one allocation plus N stores;
  `push` doubles capacity for O(N) amortised growth.
- [x] **`Map<K, V>` = a real insertion-ordered hash table** (compact
  ordered `entries` array + open-addressed linear-probed `index`
  table — CPython-dict / Swift-Dictionary shape), not a linear-scan
  association list. Chosen per the standing directive to always take
  the faster *and* safer design over the smaller build. O(1) average
  operations and insertion order preserved, so printing, `keys`,
  `values`, and `for k in m` match the interpreter exactly. `remove`
  writes a tombstone (clearing the slot would cut probe chains and hide
  later keys); rehashing compacts dead entries out while preserving
  order, which is what reclaims them.
- [x] **Bounds checks are not optional**: every indexed read/write is
  range-checked, a missing Map key panics, `pop` on empty panics. All
  failures route through a shared `omni.panic` whose wording matches
  `interpreter.py` exactly — so native **stderr and exit code** are
  diffable against `omni run`, not just stdout.
- [x] **`for`** over ranges (`0..n`, end-exclusive), Arrays, and Maps
  (iterating keys). An array's length is re-read each iteration,
  matching CPython's own list iterator when the body pushes.
- [x] **`_declare_globals` now promotes every directly-top-level
  `let`/`var`** — a non-constant initializer gets a zero-initialized
  global plus its real store in `main`. This closes the "non-literal
  top-level initializer" gap the post-M24 stress-testing pass named and
  left open above.
- [x] **String gained its missing container operations**: `len(s)`,
  `s[i]` (a length-1 String — Omni has no Char type), and `sub in s`
  (substring matching).
- [x] Verified the real bar: `examples/04_collections.om` compiles and
  matches its `.expected` file byte for byte. Four realistic
  hand-written programs (word-frequency counting, a sieve plus matrix
  multiply, nested containers mutated through aliases, containers
  across function boundaries with recursion) compiled and diffed
  byte-for-byte against `omni run` — all identical, **no bugs found**.
  The hash table was stressed specifically where a small map proves
  nothing: 200 inserts forcing several rehashes, 100 removals filling
  the index with tombstones, then 200 more inserts reusing them, with
  every surviving key findable and insertion order intact. 31 new
  tests. **719 tests passing.**
- [x] Performance sanity check: 200k map inserts + 200k lookups + 500k
  array pushes + 500k iterations run natively in ~0.04 s of user time;
  the reference interpreter needs ~2.8 s for one *hundredth* of the
  same work.

**Native example coverage: 3 of 18 -> 7 of 18.** The remaining 11 need
classes, enums, generics, async, FFI, or `Any` — each already sequenced
below.

### Named scope cuts carried forward from M25

- Containers are `malloc`'d and never freed — the same cut M24a took
  for concatenated strings, resolved at **M26 (Classes/ARC)**, which is
  the milestone that gives this backend a real ownership story.
- `==` on two containers is *rejected* rather than lowered to a pointer
  compare, which would silently answer a different question than the
  interpreter's structural `equals`.
- `Array<Any>` needs a boxed dynamic value representation — belongs
  with generics. `map`/`filter`/`reduce` need function values — belong
  with closures.
- (Done, ADR #81.) The panic path uses POSIX `write`, so Windows will need `_write`;
  tracked with the rest of the per-platform work below.

**Next in the confirmed priority order: M26 — Classes/ARC**, which also
resolves the never-freed-container cut above.

## M26a — classes, traits, and methods in native codegen (complete)

See ADR #28 for the full write-up.

- [x] A class is `%Class.<Name>*`, a pointer to its heap-allocated
  field struct — the reference semantics spec/05 requires, which
  `examples/05` checks directly. Identified struct types are created
  opaque first, so a field may name another class or its own.
- [x] Classes and traits hoisted into one flat namespace, including
  classes nested inside a function body, matching the interpreter and
  spec/03.
- [x] **Method dispatch is fully static — no vtable.** Own method
  first, then the conformed trait's default, resolved at compile time.
  Omni composes rather than inherits, so what is a dynamic problem in
  Java or C++ is a compile-time lookup here, and every call lowers to a
  direct `call`. Trait defaults are monomorphized per conforming class.
- [x] `__init__` returns the instance it initialized (one call at the
  use site); a bare early `return` in a constructor hands back `self`.
- [x] `==` on instances is **structural**, field-by-field and recursing
  into instance fields — never a pointer compare. A class holding a
  container field can't be compared yet and says so.
- [x] `private` needs no codegen work — the type checker already
  enforces the boundary.
- [x] Checkpoints: `examples/05_classes_and_traits.om` and
  `examples/17_encapsulation.om` compile and match their `.expected`
  files byte for byte. A hand-written checkpoint (field reads/writes,
  methods returning new instances and mutating in place, aliasing,
  nested-instance equality, trait defaults with a trait-private helper,
  constructors with early returns, instances in an Array and a Map) was
  diffed byte-for-byte against `omni run` — identical on the first
  native run. 12 new tests. **731 tests passing.**

**Native example coverage: 7 of 18 -> 9 of 18.**

Deferred and named: generic classes (need monomorphization driven by
real call sites) and `weak`/`unowned` fields (Optional-typed, so they
need `Option<T>` in this backend first).

## M26b — ARC in native codegen (designed next, not started)

The remaining half of M26, and the milestone that also resolves M25's
never-freed-container cut. Currently class instances, arrays, maps, and
concatenated strings are all `malloc`'d and never freed.

This is deliberately **not** appended to M26a. Correct reference
counting needs retain/release at every binding, reassignment, field
store, container insert, and scope exit, plus statement-level temporary
cleanup — and getting it subtly wrong produces use-after-free crashes
rather than mere leaks, which would be a serious regression for a
language whose whole point is being safe out of the box. It needs its
own design pass, at minimum covering:

- Where the refcount lives (a header word on every heap object) and how
  `_field_index` shifts to accommodate it.
- The ownership convention at function boundaries (caller-owned
  arguments, callee retains/releases — matching what `arc.py`'s
  simulator already models).
- Statement-level temporary cleanup, the part most likely to be subtly
  wrong: `println(Point { x: 1, y: 1 })` creates an instance bound to
  nothing.
- Recursive dealloc: an instance releases its instance/container
  fields; an array releases its elements; a map releases keys and
  values.
- `weak` (auto-nil at target dealloc, so it needs a weak registry) and
  `unowned` (error on read after dealloc) — both blocked on `Option<T>`
  landing in this backend first.

Note that the reference interpreter's ARC is an opt-in *simulation*
(`--trace-arc`), so this milestone changes memory usage, never program
output — the verification bar is "output still matches `omni run`
exactly, and memory is actually reclaimed."

## M26b — real ARC in native codegen (complete)

See ADR #29 for the full write-up.

- [x] Every managed heap object (class instance, Array, Map) is
  allocated by `omni.alloc`, which places an `%omni.Header = { i64
  refcount, void (i8*)* destroy }` immediately *behind* the payload.
  Header-behind-payload is what kept the change contained: every
  pointer type, field index and libc call keeps working untouched.
- [x] `omni.retain`/`omni.release` are type-erased, so the whole
  program shares one pair. Per-type knowledge lives in the header's
  `destroy` pointer — a minimal vtable-for-destruction, and the only
  dynamic dispatch reference counting needs.
- [x] Ownership convention: producers +1, loads +0, every slot store
  retains (new before old, so `x = x` is safe), every statement
  releases its own temporaries, scope exit releases *and nulls* every
  slot, `return` hands back at +1. Arguments are caller-owned;
  `__init__` transfers its instance's +1 straight back out.
- [x] **Fixed a serious pre-existing bug found along the way**:
  `alloca` was emitted into the block being lowered, so one inside a
  loop body grew the stack per iteration — a plain Int loop segfaulted
  at two million iterations, and had since M20. Every function now gets
  an alloca-only `entry` block branching into `body`.
- [x] Verified by the checks that can actually prove it (a leaking
  program produces identical output): `leaks --atExit` reports **zero**
  leaked instances/arrays/maps across every example and stress program;
  AddressSanitizer finds no double-free or use-after-free; peak RSS
  stays flat (614KB -> 676KB) with **ten times** the allocations. 10 new
  tests. **741 tests passing.**

## M26b-2 — strings join the ARC header model (complete)

See ADR #32 for the full write-up.

- [x] A String is still one `i8*` at NUL-terminated bytes; those bytes
  now always sit immediately behind an `%omni.Header`. Heap strings come
  from `RuntimeHelpers.string_alloc` (`omni.alloc` + the shared no-op
  destructor); literals are emitted as `{ %omni.Header, [N x i8] }`
  globals whose payload pointer is field 1. Every `strlen`, `strcmp`,
  `strstr`, `puts` and `printf("%s")` in the backend works on both
  unchanged.
- [x] **Literals are immortal by saturation, not by a checked flag.** A
  literal's count starts at `IMMORTAL_REFCOUNT` (2^62), so `release` can
  never walk it to zero and `retain`/`release` stay branch-free for
  *every* managed type. CPython's PEP 683 takes the other branch, so
  that variant was built and A/B timed rather than argued about: the
  check cost **+0.95%** on `rc_churn` and **+10.9%** on
  `word_frequency`. The counter's cache line is loaded either way, so
  the early-out skips only a subtract into L1 while adding a branch to
  the common path. The trade flips once refcounts become atomic, where
  the skipped work is a contended atomic RMW; the constant's own comment
  and `docs/references.md` §1.3 record it.
- [x] A string literal is `TRIVIAL` in OmniIR despite `String` being
  managed, which is what makes `let s = "hi"` cost exactly what it cost
  before strings were counted: zero.
- [x] `is_managed` gaining one clause did most of the work. The
  container runtime already asked it about element and key/value types,
  so `Array<String>` and `Map<String, V>` picked up retain/release with
  no string-specific path. What needed writing was the string
  *builders*: `fold_strings` now releases each intermediate in
  `_concat_strings`, `array_str`, `map_str`, `repr_value` and
  `build_message`, each of which used to abandon one buffer per element
  rendered.
- [x] **Two further leaks found while verifying this**, both pre-existing
  and neither string-related: iterating a `Map` snapshots its keys into
  a fresh Array that *nothing* released, and the AST tree walk still had
  the early-`return`-out-of-a-`for` leak the IR path was fixed for. Both
  are now the loop owning its iterable in a scope of its own, on both
  paths.
- [x] Verified on both lowering paths: `leaks --atExit` reports **zero
  bytes** on both stress programs, all nine natively-compiling examples,
  and a purpose-built string-torture program; AddressSanitizer finds no
  double-free or use-after-free; output stays byte-identical to `omni
  run` throughout. Peak RSS on the string-heavy benchmark fell **68%**
  (1,816KB -> 576KB). 9 new tests. **830 tests passing.**

**Benchmark counters were re-baselined, deliberately.** Allocation and
RC counts rose sharply on string-heavy programs (`word_frequency`:
1,200 -> 76,400 allocations) because string allocations now go through
`omni.alloc` and are *counted*, where before they were raw `malloc`s
that were invisible to the instrumentation and never freed. The honest
comparison is peak RSS, which fell by two thirds. Wall time was flat or
better everywhere (`rc_churn` -18%).

The one genuinely wasteful item the numbers expose: `rc_churn` gained
800,000 RC operations, exactly one release per destroyed instance whose
`String` field holds a *literal*. Those releases are no-ops on an
immortal object. D3's elision removes the `drop`-side half; the
destructor-side half needs either the immortal check above or per-field
static knowledge, and is recorded here rather than hidden.

### Carried forward

- **M26c — `weak`/`unowned`**: reference cycles are not collected, as
  spec/04 describes — pure refcounting cannot. These are the answer and
  are Optional-typed, so they are blocked on `Option<T>` reaching this
  backend first.
- **ARC optimisation**: no retain/release elision or uniqueness
  analysis yet. Correct first; LLVM already removes some redundant
  pairs at `opt=2`.

## Atomic refcounts — a blocking prerequisite of native threads/async

**Nothing that introduces a second thread may land before this.**

M26b implemented reference counting with **non-atomic** load/add/store.
That is correct today only because the native backend is
single-threaded: `async def` and `spawn` are both rejected outright by
`_declare_function`, so no second thread can exist to race a refcount.
It is also the fastest possible form — Rust's `Rc`, not `Arc`.

ADR #16 locks in that Omni's refcount operations **must** be atomic once
Phase C has real threads, and ADR #29 confirmed the deferral on exactly
that condition. Concretely, before a native threading or real async
backend lands:

- `omni.retain` and `omni.release` in
  `interpreter/omnilang/llvm_runtime.py` must use `atomicrmw add`/`sub`
  with release/acquire ordering (acquire fence before the destructor
  runs, so the deallocating thread sees every prior write).
- Nothing else in the codebase touches a refcount — that was the whole
  reason for routing every change through those two functions — so the
  edit itself is small. **The risk is forgetting it, not doing it**,
  which is why it is recorded here and as an open item in
  `docs/decisions.md` rather than as a comment.
- Non-atomic refcounting could later be *reinstated* selectively where
  an object provably never escapes its thread (Swift and Rust both make
  this distinction). That is an optimisation, and must not be used as a
  reason to delay making the default correct.

**How to meet this affordably (added with ADR #30).** "Make everything
atomic" is correct and slow — refcount traffic is on every binding,
field store and scope exit. Two mechanisms make the cost acceptable, and
both should be designed in *before* threads rather than bolted on after:

- **Region-local objects need no atomics at all.** Under the concurrency
  model in `spec/12-performance-and-concurrency-model.md`, a region is
  owned by one thread, so counts on its interior objects are non-atomic
  by construction. This is the largest win and it is free — it falls out
  of the ownership model rather than costing anything extra.
- **Biased reference counting** (Choi et al., PACT 2018) covers what
  remains: split the count into a non-atomic half owned by the object's
  owning thread and an atomic half shared by every other thread, both
  checked against zero on release. Reported at ~7.3% average throughput
  over full-atomic counting while preserving immediate reclamation.

So the prerequisite is not "switch two instructions to `atomicrmw`" —
it is "switch the *fallback* path to atomic, and make sure the common
path never reaches it."

## Phase D — efficiency, memory safety, and concurrency safety (designed, not started)

Full design: **`spec/12-performance-and-concurrency-model.md`**.
Decision and rationale: **ADR #30**.

This phase exists because a survey of the current literature against
this repository's own documents found the architecture needed to reach
Omni's slogan was not deferred anywhere — it was **absent**. In
particular Omni has *no data-race-freedom design at all* (ADR #7 and
spec/06 cover task lifetimes, never shared state), and *no IR* (the type
checker discards its results; codegen tree-walks the AST).

The governing rule, now stated in the README and spec/12:

> The compiler does the proving. Where the proof succeeds, Omni
> optimizes to Rust-class code. Where it fails, Omni falls back to a
> safe dynamic mechanism and keeps compiling — it never hands the
> obligation to the programmer.

### D1 — Benchmarks (complete)

`interpreter/benchmarks/` — six programs plus a runner recording wall
time, peak RSS, dynamic allocations, retains/releases, **RC operations
per allocation**, bounds checks executed, and how many retain/release/
alloc *call sites* the compiler emitted. See
`interpreter/benchmarks/README.md`; baseline committed as
`baseline.json`.

- [x] Dynamic counters come from `compile_to_object(..., instrument=True)`,
  which is **off for every ordinary build** and reports on **stderr**, so
  an instrumented binary's stdout stays byte-identical to an
  uninstrumented one's and to `omni run`'s. The runner asserts that on
  every run — the measurement can never quietly change what it measures.
- [x] `--check` cross-verifies every benchmark's native output against
  `omni run`. Opt-in because it is slow by design (the interpreter needs
  minutes for workloads the native binary finishes in milliseconds), and
  to be run whenever a benchmark program is added or edited.
- [x] `--compare` fails on a **counter** regression (allocations, RC
  operations, bounds checks — these are exact) but only reports wall
  time and RSS, which are noisy. Treating jitter as a regression trains
  people to ignore the tool.
- [x] 4 new tests pinning the instrumentation. **745 tests passing.**

Deliberately first: correctness here is verified rigorously, but
performance was **not measured at all**, which made "as fast as Rust"
unfalsifiable. From D1 onward, no optimisation milestone lands without
before-and-after numbers in its ADR.

**What the baseline already shows** — the case for D3/D4/D9, in numbers
rather than argument:

| Benchmark | allocs | RC ops | rc/alloc | bounds checks |
|---|---|---|---|---|
| `rc_churn` | 1,200,000 | 7,600,000 | 6.33 | 0 |
| `escape_locals` | 500,000 | 3,500,000 | 7.00 | 0 |
| `matrix` | 122 | 688 | 5.64 | 10,368,012 |
| `sieve` | 20 | 80 | 4.00 | 5,861,540 |

Six to seven reference-count operations per allocation is the naive-ARC
tax D3 exists to remove. `escape_locals` allocates half a million
objects that provably never escape their iteration — under D4 that
column should approach zero. And `matrix`/`sieve` execute millions of
bounds checks that a range analysis can prove cannot fail (D9).

### D2 — OmniIR (the enabling milestone)

A typed, ownership-annotated SSA IR between the type checker and
`llvm_codegen.py`, in `interpreter/omnilang/ir/`. Everything below it in
Phase D is a dataflow analysis over SSA and is unreachable without it.

Split into four steps, because the fourth replaces a large amount of
working, verified code and deserves to be attempted against an IR that is
already known-good rather than alongside one being written:

**D2a — the type checker keeps its results (complete).**
`check_program` returned `None`; it now returns a `TypedProgram` carrying
every expression's inferred type, every `let`/`var` slot's type, and the
resolved class-field, method, constructor and function signatures.
Recording happens in `_synth`, the single dispatcher every typed
expression already flows through, so the table is complete by
construction rather than by a second walk that could drift. 95% of
expression nodes carry a type; the remainder are callee positions
(dispatched by name, so no type is wanted) and trait-default bodies,
which the checker documents as unchecked. An expression synthesized at
two different types — the same generic body checked against two
instantiations — is recorded as *ambiguous* and reported as untyped,
rather than silently keeping whichever binding was checked last.

**D2b — the IR itself (complete).** `core.py`, `opcodes.py`,
`printer.py`, `verify.py`, `build.py`; 33 tests.

- **Block arguments, not phi nodes.** A phi splits one control edge's
  data flow across two blocks and has nowhere natural to record whether
  an incoming value was owned or borrowed. A block argument is an
  ordinary value with an ownership kind. SIL, MLIR and Cranelift made the
  same call.
- **`dup` produces a value**, as OSSA's `copy_value` does, rather than
  merely bumping a counter — otherwise "turn this borrowed value into an
  owned one" is inexpressible and the verifier has nothing to follow.
  `dup` has no side effects, so an unused one is plain dead code; `drop`
  does, because it can run a destructor.
- **Language types, not machine types.** `Array<Int>` and `Array<Any>`
  are both a pointer once lowered, and an escape analysis needs the
  difference.
- **A verifier that enforces the invariants**: one terminator per block,
  SSA dominance, branch-argument agreement, and — the one that pays for
  itself — that every owned value is consumed exactly once per path.
  Dropping in both arms of an `if` is fine; two drops in sequence is a
  double free, and the difference is precisely whether one consuming use
  dominates the other.
- **SSA is constructed directly** (Braun et al., CC 2013), with no stack
  slots and no `mem2reg`. Omni has no address-of operator, no reference
  parameters, and no closures capturing by reference, so every local is
  promotable and the memory round trip would be pure waste — waste that
  would then have to be undone before any analysis could see anything.

**D2c — AST -> OmniIR (complete).** `lower.py`; 33 tests. Types come from
the checker, control flow becomes a real CFG (including `&&`/`||` as
branches), and ARC becomes explicit `dup`/`drop` under M26b's unchanged
rules. Every one of the nine natively-compiling examples, all six
benchmark programs, and all 46 programs the LLVM backend compiles across
the test suite lower and verify. Scope cuts are word-for-word the
existing backend's, so a program that could not compile natively still
cannot, and says so identically.

**D2d — OmniIR -> LLVM (complete).** `llvm_from_ir.py`. Every binary
Omni produces is now lowered from OmniIR: `compile_to_object` runs the
front end into the IR, verifies it, and emits LLVM from that.

`LLVMCodegen` is subclassed rather than replaced. About half of it was
never analysis — libc declarations, string constants, the `_stringify_*`
formatters that make native output match `omni run` byte for byte, the
container runtime, entry-block allocas, the ARC header — and
reimplementing that would have risked precisely the byte-level
divergences the verification bar exists to catch. The front half is
overridden; the back half is inherited. Block arguments become phi nodes,
created empty and filled in after every block is lowered, because a back
edge carries a value defined further down the function.

**Verification.** All 812 tests green. Every example and benchmark
program compiled *both ways*, linked, run, and diffed: 15 of 15
byte-identical in stdout and exit status. `leaks --atExit` zero and
AddressSanitizer clean on an ARC-heavy stress program whose output is
byte-identical to `omni run`. Benchmarks: no counter regressions.

**What the switch-over cost, and what it paid.** Three real bugs were
found by the differential harness rather than by reasoning: string
constants materialized while patching phis landed *after* a terminator;
blocks were lowered in creation order rather than reverse postorder, so
a nested loop could use a value before its definition; and `main`
returned `i64` instead of C's `i32` — invisible on x86-64, where the
exit status comes from the low half of the register anyway, which is
exactly why it is now stated in the code rather than left to a test that
cannot see it.

The payment, before D3 has started:

| benchmark | RC ops before | after | change |
|---|---|---|---|
| escape_locals | 3,500,000 | 500,000 | **-85.7%** |
| sieve | 80 | 20 | **-75.0%** |
| word_frequency | 6,800 | 2,000 | **-70.6%** |
| matrix | 688 | 250 | **-63.7%** |
| rc_churn | 7,600,000 | 2,800,000 | **-63.2%** |

`rc_per_alloc` on `rc_churn` fell from 6.33 to 2.33, and on
`escape_locals` from 7.00 to 1.00. None of this is an optimisation pass;
it falls out of SSA making a fact visible that stack slots hid. Binding
a freshly built object to a local is a **move** — the temporary already
holds the +1 — where the AST backend could only see a store into a slot
and dutifully emitted a retain, then released the temporary, then
released the slot at scope exit, then released it again on the next
iteration's re-entry. Allocation counts and bounds-check counts are
unchanged to the digit, which is the evidence that nothing else moved.

**D2d cleanup — the tree walk is deleted (complete).** See ADR #36.
`compile_program`, `_static_type_of`, the `via_ir` switch and 56 other
methods: **1,672 lines**, leaving `llvm_codegen.py` as the shared
runtime half that `IRToLLVM` inherits. All ~115 tests migrated onto the
shipping path one assertion at a time.

The migration is what justified it, not the line count:

- [x] **A soundness hole, live since D2d.** "A value-returning function
  must return on every path" existed *only* in the tree walk. When
  OmniIR became the shipping path the rule left with it, and
  `def f(x: Int) -> Int { if x > 0 { return 1 } }` began compiling to a
  fall-through marked `unreachable` — undefined behaviour. **Fixed in
  `infer.py`**, so it is a rule of the language and both `omni run` and
  `omni build` see it. `while true` with no `break` and an exhaustive
  `match` both count as returning; without the latter, `examples/11`
  would have been rejected. 13 new tests.
- [x] **Four diagnostics restored.** `async def`, generic functions, a
  void call initializing a variable, and an empty `[]`/`{}` literal had
  all degraded to one message — `'Any' can't be lowered yet` — that
  named none of them. Reported at the declaration or binding now.
  **Fixed in the compiler, not by lowering the assertions.**
- [x] **The benchmark harness was measuring two compilers.**
  `_static_counts` still read the tree walk while every dynamic counter
  beside it described the OmniIR binary. Pointed at the shipping path,
  static retain sites fall by about half (`matrix` 8 -> 4, `rc_churn`
  7 -> 2, `word_frequency` 15 -> 7, `sieve` 1 -> 0) — the first correct
  measurement, not a change.
- [x] **Baseline re-recorded.** `matrix` and `containers` sat above
  their stored `rc_ops` because the baseline was saved partway through
  M26b-2/D2e/M27, before strings became managed. `matrix`'s extra op is
  one per loop-carried `var row = []` re-store — exactly what D3's first
  two steps elide.

Cost: the differential harness loses the half that compared two of our
own compilers to each other. It keeps the half that matters — `omni run`
against the native binary — and the three leak oracles are untouched.
**893 tests passing.**

### D2e — One cleanup stack (complete)

See ADR #33. **Named because the same bug had been fixed four times**
and, when this milestone started by looking for a fifth, found three
more.

- [x] **One cleanup stack**, replacing `_scope_drops` and `_temporaries`
  and the loop stack's hand-rolled scope arithmetic. A depth names
  "every cleanup above point N", exactly as SILGen's `CleanupsDepth`
  does, so an exit path unwinds to a level instead of enumerating what
  to release.
- [x] **One `_emit_cleanups(depth)` primitive**, used by `return`,
  `break`, `continue`, scope exit and statement end alike. No construct
  emits a `drop` of its own. It does not pop the stack, because the code
  that follows on the *other* path still needs those cleanups.
- [x] **Ownership transfer as a state change** (`active = False`), not
  list removal, retiring `_claim`'s search-and-delete.
- [x] **A verifier rule** — `_check_cleanup_coverage`. The ownership
  check only ever asked "does a consumer exist?"; this walks the CFG
  forward from each definition and rejects any path that reaches a `ret`
  still holding the value, or that arrives back at the definition with
  the previous one unconsumed. `exit`/`panic` end the process rather
  than the function and are exempt.

**Three more real bugs, all found by the new check on the first run:**

1. **A `return` inside a statement leaked that statement's temporaries.**
   `if target in evens(n) { return true }` — the `if`'s condition made an
   array, and `return` drained only the innermost statement's frame.
   4,000 arrays, 1.15 MB, output byte-identical to `omni run`.
2. **A `while` condition leaked one allocation per iteration.** The
   header re-executes every iteration; the statement containing it ends
   once. `while len(evens(4)) > i` released exactly one of the arrays it
   made. Conditions now close their own cleanup scope inside the header,
   which is sound because a condition's result is a `Bool` and never
   managed.
3. **`a && (2 in evens(n))` did not compile at all.** The right operand
   of a short-circuit is evaluated conditionally, so its temporary's
   `drop` landed in the join block, which the definition does not
   dominate — a verifier error, not a leak. Fixed by the same
   own-cleanup-scope treatment. **A capability gained, not just a leak
   closed.**

Verified: `leaks --atExit` zero on both stress programs, all nine
natively-compiling examples, and every probe; ASan clean; output
byte-identical throughout; no benchmark counter changes. 9 new tests,
**839 passing**.

### M27 — the leak bug class, fixed at its root (complete)

See ADR #34. D2e fixed the *proximate* cause of eight leaks. This fixes
the root, which was one layer further down and in two places at once.

- [x] **The invariant is written down.** `spec/04`'s rules table was
  binding-centric and had no row for a value produced and bound to
  nothing — a temporary — nor any statement of coverage. Every one of the
  eight bugs lived in that silence. spec/04 now carries the ownership
  convention as four rules, the missing temporary row, the **coverage
  invariant** ("released exactly once on *every* path from creation to
  function exit") with its three corollaries, and a table naming how each
  layer enforces it.
- [x] **The reference interpreter models all of it.** `ArcSimulator`
  tracks classes, arrays and maps; a fresh value starts at +1 owned by
  the executing statement; `_exec` pushes a frame and pops it in a
  `finally`, so `return`/`break`/`continue` — exceptions — unwind through
  it and the interpreter is correct on every path *for free*. Strings are
  excluded on purpose: CPython interns `str`, so identity-based
  accounting would be unsound.
- [x] **`+1 returned, no release`**, replacing the release-then-re-retain
  simplification. Not for the cosmetic reason spec/04 gave, but because
  while the two models differed they could not be compared.
- [x] **A destructor the model never had.** Class fields were retained at
  construction from M8 and never released — every instance with a managed
  field leaked one object in the simulation, invisible for nineteen
  milestones because nothing had asked what was alive at the end.
- [x] **A portable leak oracle for the backend**: a `free` counter beside
  D1's `alloc`, making `alloc - free` the exact live count at exit. No
  sanitizer, every platform, and *more* precise than `leaks`. Required
  **tearing down module-level globals** in reverse declaration order —
  without which every program ends holding one object per managed global
  and the counter would need a per-program fudge factor.
- [x] **A portable leak oracle for the interpreter**: `omni run
  --check-leaks`, which covers the **nine examples the native backend
  cannot compile at all** — memory behaviour nothing else in this project
  had ever checked.

**Why this mattered: before M27, a Linux or Windows CI run proved nothing
about memory.** Every leak test was `pytest.skip`ped without macOS
`leaks`, and Apple's ASan refuses `detect_leaks=1`.

**The oracle was proven to fire before being trusted.** With
`fold_strings`' releases reverted in a scratch tree, the same program
reported **799 live objects** against **0** in the fixed tree — a leak
*below* OmniIR, which the D2e verifier structurally cannot see. Reverting
the D2e while-condition fix instead is caught by the verifier at compile
time, before the counter runs: the two checks are complementary, and that
is demonstrated rather than asserted.

**It then found a leak nothing else had.** `word_frequency` leaves
**23,200 objects alive on the AST tree-walk path** — `if w[i] == "o"`
inside a loop releases the condition's temporary only on iterations where
the body runs. The D2e bug class, still live in the deprecated backend.
Deliberately **not patched**: patching a path scheduled for deletion is
the temporary fix. It gives D2d a correctness justification it lacked.

Cost, measured: the interpreter is **+18% slower on arithmetic-heavy and
+34% on allocation-heavy** code, down from +54% after three optimisations
(flat temporary list with marks, a `type(...) in <set>` pre-filter on the
per-expression path, and an opt-in event log — every retain and release
had been formatting a string nothing would read). Made cheaper, not
optional. **880 tests passing.**

### M28 — Native `async` / `spawn` / `await`

See ADR #37. `spec/06-concurrency.md` closes with "Phase C: native
scheduler (open risk) — deferred", and this roadmap has called it the
highest-risk component of that phase since it was written. It has worked
in `omni run` since M10; `examples/08_async_await.om` is one of the nine
examples the native backend cannot compile at all.

**The design: real stackless coroutines via `llvm.coro.*`, plus a
single-threaded FIFO scheduler matching `asyncio`'s ready-queue order.**

Not a deferred-run scheduler, which needs no coroutines and is
observationally wrong — two async functions that each spawn a child and
await it print in a different order than `omni run` does, because a task
must *suspend* at its `await` and let a sibling reach its own suspension
point before either resumes. Stackless rather than fibers because a
frame is exactly as large as the state live across the suspension,
resuming is an indirect call rather than hand-written assembly, and it
is the mechanism Rust, Swift and C++20 all chose.

- [x] **M28a — the compiler runs an LLVM pass pipeline.** It never has:
  `compile_to_object` went from `parse_assembly` straight to
  `emit_object`. Coroutines make this non-optional — the `llvm.coro.*`
  calls we emit are placeholders that `CoroSplit` replaces, and an
  object file emitted without it links to symbols that do not exist.

  **At O0, deliberately.** Omni's own optimisations are Phase D and
  operate on OmniIR, where types and ownership are still visible; LLVM's
  operate on a form that has forgotten both. Turning LLVM's optimiser on
  now would make every Phase D measurement read a number LLVM had
  already moved. Verified: 893 tests pass, every benchmark counter
  identical to the digit, every program still byte-identical to
  `omni run`.

  **The risk was retired with a binary, not an argument.** llvmlite
  exposes no `add_coro_split_pass`, so whether it could lower coroutines
  at all was the load-bearing unknown. A minimal switched-resume
  coroutine was built, run through `PassBuilder`'s pipeline, emitted,
  linked with `cc` and executed — it printed either side of its
  suspension, zero `llvm.coro` intrinsics left in the module,
  `task.resume` generated. Two findings worth keeping: the coroutine
  passes are in the **O0** pipeline (so async imposes no optimisation
  level on the rest of the language), and **`llvm.coro.end` returns
  `void` in LLVM 22**, not the `i1` the documentation and every tutorial
  show — the verifier says only "Intrinsic has incorrect return type!",
  naming neither the expected type nor the argument.

- [x] **M28b — an `async def` is a coroutine (complete).**
  `presplitcoroutine`, `llvm.coro.id`/`size`/`begin`/`suspend`/`free`/
  `end`, and the frame allocated through **`omni.alloc`, not `malloc`**
  — a frame is a heap object with a lifetime, and M27 made `alloc -
  free` the portable leak oracle, so a frame allocated behind the
  runtime's back would make that count a lie.

  **The final suspend is the load-bearing detail.** Without
  `isFinal = true`, a coroutine runs entry -> body -> cleanup -> suspend
  and frees its own frame *before* returning, so the caller reads the
  promise out of memory already back with the allocator. C++20 spells
  this `final_suspend`. It is why a coroutine that never suspends still
  needs a suspend point, and it was found by building the shape in raw
  LLVM first rather than by reasoning about it.

  OmniIR gained one field, `Function.is_coroutine`. `return_type` stays
  the *plain* declared type: `Task<T>` is what a caller sees and is what
  makes "forgot to await" an ordinary assignability error, while OmniIR
  records what the function computes. The coroutine shape — a function
  returning a handle, with the value in a promise — belongs to code
  generation.

  `await` on a direct call lowers to the call. **Not a simplification —
  it is what `omni run` does**: a tree-walker has no mid-expression
  suspension, so spec/06 states the pass-through explicitly and says
  real concurrency only comes from `spawn`.

  Verified against a real binary, byte-identical to `omni run`, across
  an Int-returning async function, an async *method* with a `self`,
  `await` on a direct call, a String return (a managed value crossing
  the promise) and a void async function. `alloc == free`,
  `leaks --atExit` zero. 7 new tests, **900 passing**.

  Two adaptations worth recording. llvmlite has no `TokenType` (nothing
  it was written for needed LLVM's opaque `token`), so one is defined
  here — the entire implementation is its spelling. And
  `attributes.add` validates against a list of known function
  attributes that predates coroutines and rejects `presplitcoroutine`;
  `set.add` is the same set's unvalidated insert, preferred over
  widening `ir.FunctionAttributes._known`, which would mutate a
  third-party class for every llvmlite user in the process.
- [x] **M28c — the task object, the scheduler, `spawn` and `await`
  (complete).** `examples/08_async_await.om` compiles natively and
  matches its expected output byte for byte — one of the nine examples
  the backend could not compile *at all*, now eight.

  **The proof this is a scheduler and not a queue drainer** is the
  program from ADR #37, which prints

      A-mid  B-mid  a1  b1  A-end  B-end

  natively, exactly as `omni run` does, and *not* the
  `A-mid a1 A-end B-mid b1 B-end` that running each task to completion
  would give. `A` parks at its `await` and lets `B` reach its own before
  either child runs.

  - **The initial suspend** is what `spawn` needed: `asyncio`'s
    `create_task` schedules rather than starts, so `spawn f()` must hand
    back a task that has not run an instruction of `f`. A coroutine
    begins executing when called, and suspending immediately is the only
    way to produce that. C++20 spells it `initial_suspend`.
  - **The promise became `{ i8* waiter, T value }`**, waiter first. The
    scheduler has to find "who is waiting on this" from a bare handle
    and cannot know `T`; at offset 0 one type-independent helper serves
    every coroutine in the program.
  - **`Task<T>` is `%omni.Task = { i8* handle }`**, ARC-managed, with a
    destructor that calls `llvm.coro.destroy`. A wrapper rather than the
    bare handle because a task is an ordinary Omni value with an
    ordinary lifetime, and because the handle and the frame pointer
    being the same address is an ABI detail `llvm.coro.free` exists so a
    compiler need not depend on.
  - **`await` suspends; only synchronous callers block.**
    `omni.task.await_blocking` drives the queue for top-level code;
    using it for `await` would serialise the very tasks `spawn` exists
    to interleave.

  **Stress-tested against the rest of the language, not at it** (ADR
  #38). Three new programs in `stress/` found three bugs, and **two of
  them were not async bugs**: an ordinary `while` loop with a `break`
  and a managed accumulator did not compile at all — for `String`,
  `Array`, `Map` and class instances alike — and `spawn f(i)` in a loop
  captured `i` late *in the interpreter*, the first time the
  differential harness has caught the reference implementation rather
  than the compiler. `Array<Task<T>>` also gained lowering. All three
  programs are now gated on byte-identical output and zero live objects.

  **The leak oracle earned its keep again.** `%omni.Task*` was not
  recognised by `is_managed`, so every release of a task emitted
  *nothing at all* — silent, invisible in the output, and invisible to
  `leaks` on a program that exits promptly. `alloc=7 free=1` found it.
  Now `alloc == free` and `leaks --atExit` is zero on every async
  program, with no benchmark counter changes. 11 new tests, **911
  passing**.

- [ ] **M28d — structured concurrency and panics.** Every `async def`
  activation joins its own children before returning — the
  `asyncio.TaskGroup` guarantee from ADR #7, which is what stops a task
  outliving the scope that started it. A panic inside a task surfaces at
  its parent's boundary with `omni run`'s exact stderr and exit status.

  **Until then a dropped-unfinished task stops the program and says so**,
  rather than silently never running and printing something `omni run`
  does not. A wrong answer that looks like a right one is the worst
  outcome available; the guardrail is deleted by making the situation
  unreachable, not by removing the check. The join needs a per-activation
  child list and an inline suspend loop at every function exit —
  blocking there instead would reintroduce exactly the ordering
  divergence M28c exists to avoid.

**The ARC interaction is the part to watch.** A coroutine frame outlives
the stack frame that created it, so any managed value live across a
suspension is owned by the frame rather than by the cleanup stack that
would otherwise release it at scope exit (ADR #33). D2e's verifier rule
— every +1 released exactly once on every path — is what will catch
getting this wrong, and it should be extended to treat a suspension as a
path split rather than trusted to.

### M29 — Sum types natively (complete)

See ADR #39. `match`, user `enum`s, `Option`, `Result` and `?` — the
largest remaining native scope cut. `examples/06_result_and_try.om` and
`examples/11_enums_and_pattern_matching.om` now compile natively and
match their expected output byte for byte, leaving **six** of the
original nine non-compiling examples.

- [x] **`Option` and `Result` are lowered as enums**, not as two more
  built-ins. `Option<T>` is `enum { none, Some(T) }`; giving it its own
  representation would mean a second `match`, a second destructor and a
  second set of ARC rules. Printing `Err("bad")` with the string quoted
  then took no code at all — `Err` is a variant, and the enum renderer
  already handled variants.
- [x] **An enum is an ARC-managed heap object at the constructed
  variant's exact size.** `%Enum.Shape = { i64 tag }` as the common
  prefix, `%Enum.Shape.Circle = { i64 tag, i64 radius }` per variant.
  `omni.alloc` takes a runtime size, so a payload-less `Empty` is one
  word where an unboxed union costs as much as the widest arm in every
  value. Heap rather than unboxed because every other Omni aggregate is
  — one lifetime discipline, and D4 makes non-escaping ones free for
  classes, tasks and enums with one mechanism.
- [x] **`match` lowers to a real `switch`**, a new OmniIR terminator.
  At O0 nothing rewrites a compare chain afterwards, and LLVM turns a
  `switch` into a jump table or a binary search. Its edges carry no
  block arguments — an arm reads its payload from the subject it already
  holds — which is what kept the terminator small.
- [x] **`?` reuses that `switch`**, with the `Err` arm returning instead
  of joining, at the enclosing function's own return type.

**The leak oracle found the one bug, for the fourth milestone running.**
The first enum program to run natively reported `alloc=3 free=0`:
`is_managed` had not been told about `EnumTypeRef`/`OptionType`/
`ResultType`, so no `drop` was ever emitted. Correct output, silent
leak. **942 passing**, no benchmark counter changes.

### M29b — Nested-loop stress pass (complete)

See ADR #40. `interpreter/stress/nested_scan.om` — every loop in it is
the innermost of three, every layer owns a heap value, and the exits
cross those layers. Three findings; the running total from whole
programs is now twelve.

- [x] **A `break` in a nested loop did not compile** when the inner loop
  read a managed value from an enclosing scope. `break` leaves the inner
  step block unreachable, that block still passes `undef` to the loop
  header, and SSA construction treated `undef` as a second value — so a
  spurious *owned* block argument survived and the verifier demanded a
  release for a reference nobody took. `undef` now counts as agreement
  in the triviality test, which is Braun et al.'s rule and LLVM's.
- [x] **`let s = f()?` leaked its String** — the `Ok` payload came back
  at +1 unregistered, so the binding took a second reference. Hidden by
  every existing `?` returning `Result<Int, _>`.
- [x] **`??` and `.?` lower natively**, reusing M29's `switch`. A gap
  since M6b, not a bug — and only a program that actually used them
  would have surfaced it.
- [x] **`weak`/`unowned` were silently strong natively** — the modifier
  was dropped at lowering, so `examples/13` compiled and printed the
  opposite of its own `.expected`, the target outlived its last strong
  reference, and a cycle through a `weak` field leaked. Rejected loudly
  now; M30 implements it.
- [x] **Every `examples/*.om` is now gated**: it either fails to compile
  with a diagnostic or matches its `.expected` byte for byte, with no
  third outcome, driven off a glob so a new example cannot be quietly
  omitted. Five individual example tests and an eleven-entry leak gate
  existed before; nothing covered the other seven, and `13` was one.

**Neither of the two real nesting bugs came from the leak counter.** The
verifier caught both by refusing to compile, and could only catch the
second once a `Result` with a managed payload existed. The example gate
caught the third. **968 passing**, no benchmark counter changes.

### M30 — `weak` and `unowned` natively ✅

**Complete — see ADR #50.** The header now carries `{ i32 strong, i32
weak, destroy* }` (Rust's `RcBox`, still 16 bytes). A `weak`/`unowned`
field stores a raw target pointer and bumps the target's weak count; the
destructor runs at `strong == 0` and the storage is freed at `strong == 0
&& weak == 0`. A weak read is `strong == 0 ? none : Some(retain(p))`; an
unowned read panics where a weak read is `none`. `examples/13` compiles
natively and matches `omni run` — weak nils to `none` when its target
dies, unowned-after-death panics, and a weak-broken cycle is reclaimed —
all leak-free (`alloc == free` once the weak references themselves die).

Unblocked by M29 (`Option<T>` exists in this backend now) and made
urgent by ADR #40: both modifiers were rejected at lowering,
which is honest but is not support.

Researched against four shipped designs — see `docs/references.md` §9
and ADR #46. The choice below is unchanged; two of its details are.

- [ ] **A second count in the object header — Rust's `RcBox`, not a side
  table.** A weak field bumps `weak`; the destructor runs at
  `strong == 0`; the storage goes back at `strong == 0 && weak == 0`.
  O(1), no allocation, no hash lookup on any path. Objective-C's global
  hash map makes weak *reads* fast but pays a mutex and a hash on every
  create and destroy; Swift's side table spares objects that never have
  a weak reference, at one indirection for those that do.
- [ ] **Pack `strong`/`weak` as two `i32`s from the start**, so
  `%omni.Header` stays at **16 bytes**: `{ i32 strong, i32 weak,
  destroy* }`. The earlier plan was to grow to 24 bytes and pack later
  if a measurement complained — but packing immediately means there is
  no growth, no benchmark to re-run and no second decision, and 2^31 is
  the bound Swift already ships against. Overflowing it is a check, not
  a wrap, the way every other Omni limit is.
- [ ] **Expect the zombie allocation, and test for it.** Under `RcBox`
  the destructor runs at `strong == 0` but the storage is not returned
  until `weak == 0`. That is permanent to the design — it is why Swift
  moved to a side table — and M27's `alloc - free` gate counts
  *allocations*, so an outstanding weak reference legitimately reads as
  a live one. The M30 tests must assert that shape rather than assert
  zero, or the leak gate will look broken when it is right.
- [ ] **A weak read is `strong == 0 ? none : Some(retain(p))`.**
  `spec/04` describes proactive nil-out at the moment of dealloc,
  walking a `(holder, field)` set — that is what the *interpreter* does,
  and it is over-specification: Omni can observe a weak slot only by
  reading it, so the two are indistinguishable. Ship the O(1) one and
  amend spec/04 to state the guarantee (a weak read after the target
  dies is `none`) rather than the mechanism.
- [ ] **`unowned` shares the mechanism** and panics where `weak` returns
  `none` — same header, same counts, different arm.
- [ ] **Vale's generational references were considered and deferred**,
  not overlooked: an 8-byte generation per object, a weak read that is a
  compare rather than a dereference-and-check, no zombies, free weak
  creation, and a reported 2.3x over reference counting. They lose here
  only because they replace the memory model instead of extending it —
  reuse depends on virtual-memory techniques rather than on the
  allocator Omni has. **D9** is where that is reopened, since the
  allocator and object layout are already on the table there.
- [ ] `examples/13_weak_and_unowned_references.om` compiles natively and
  matches its `.expected`, and a two-class cycle through a `weak` field
  runs every destructor. Note the gate is *destructors run*, not
  `alloc == free`: a live weak reference holds its allocation by design
  (see the zombie bullet above), so the counter is only expected to
  balance once the weak references are gone too.

## Language completeness (M31–M40)

An audit run on 2026-08-08 measured what a developer can actually write
today, by compiling and running it rather than by reading these
documents. Three things it found, recorded here so they are not
rediscovered:

1. **`+=` `-=` `*=` `/=` `%=` are complete** — lexer through native
   backend, on locals, fields, `arr[i]` and `map[k]`, for `Int`,
   `Float` and `String`. Nothing to do; noted because it was asked.
2. **12 of the 20 stdlib builtins do not lower natively.** Only
   `push`/`pop`/`len`/`has`/`keys`/`values`/`remove`/`print`/`println`/
   `exit` reach a binary. `panic` and `assert` among the missing is the
   sharp end: compiled programs currently have no failure model at all.
   *(M31/M32 closed eight of the twelve, M35 closed `map`/`filter`/
   `reduce`, and M38 closed `read_file`/`write_file`. **All twenty lower
   natively** — a test now asserts that for every builtin the checker
   knows, so a new one cannot be added without a lowering.)*
3. **The `String` surface is `len`, `s[i]`, `+`, the six comparisons,
   `in`, and interpolation.** No `split`, no `trim`, no case mapping, no
   `to_int`. No math functions either, and no `sort`/`reverse`. A text
   file cannot be processed in Omni today, which also blocks Phase E:
   `omnic`'s own lexer needs most of M33. *(M33 closed the String half —
   17 functions, both runtimes; M34 closed the math and `sort`/`reverse`
   half.)*

The order below is deliberate. M31/M32 are small and close a
correctness hole; M33/M34 are the largest user-visible gap; M35
unblocks three separate things at once; M37 is built *on* M33 rather
than beside it.

**Every language-completeness milestone is done** — M30, M31–M40 (ADR
#42–#45, #47–#53). **The example gate is empty**: `09` closed by M35, `10` by M36, `13` by M30,
`15` by M40, and `16`/`18` by M38 — every example in the repository
compiles natively and matches `omni run` byte for byte. **After M40, no
Omni integer arithmetic is unchecked, and after M38 the two runtimes
have no known disagreement left.**

M34 also found that the two runtimes had never agreed about arithmetic:
`Int` division by zero **crashed a compiled program with SIGFPE**, and
`Float` division by zero, `Float` `%`, and `pow` each answered
differently under `omni run`. Four are fixed there; `Int` overflow was
**M39**, now complete.

### The order the rest should be done in

M31–M35 and M39 are done. What is left was researched against languages
that have shipped an answer — `docs/references.md` §7–§11, decided in
ADR #46 — and that pass changed the sequence as well as the designs.
Four of these unblock each other, so the order is not arbitrary:

| | Milestone | Why here |
|---|---|---|
| ~~1~~ | ~~**M35** — closures~~ | **Done (ADR #47).** `map`/`filter`/`reduce`, `examples/09`, function values and by-value capture, all native and leak-free. `sort` with a comparator is the one M35-scoped item still open (tracked below) |
| ~~2~~ | ~~**M36** — generics~~ | **Done (ADR #48).** Monomorphization: generic functions, generic classes + methods, transitive/nested instantiation, trait-bounded generics. `examples/10` native and leak-free. M38's `Any` decision is now the one made *after* this |
| ~~3~~ | ~~**M40** — sized integers~~ | **Done (ADR #49).** Checked `+`/`-`/`*`/`/`/`%` at every width, signed/unsigned, in both runtimes; unsigned print/compare; interpreter now sees static types. Closed the **last** known runtime divergence — no Omni integer arithmetic is unchecked now |
| ~~4~~ | ~~**M30** — `weak`/`unowned`~~ | **Done (ADR #50).** Two counts in one 16-byte header (`RcBox`): weak read auto-nils to `none`, unowned read after death panics, weak-broken cycles reclaim. `examples/13` native, leak-free |
| ~~5~~ | ~~**M38** — the remainder~~ | **Done (ADR #51, #52).** `extern` links and calls for real in *both* runtimes (`ctypes` under `omni run`), safe by type restriction rather than by `unsafe`; `Any` is one tagged ARC box with a **checked** unbox; `read_file`/`write_file` on POSIX descriptors; `args` from `main`'s `argv`. Closed the example gate |
| ~~6~~ | ~~**M37** — regex~~ | **Done (ADR #53).** A Thompson NFA and a single-pass Pike VM — never backtracking, O(pattern × input) on every input. Written **in Omni** (`std/regex.om`, the standard library's first module), so both runtimes execute the same engine; verified against Python's `re` over 4836 cases, zero disagreements |

**All six are done**, and **M41** — bitwise operations — joined them
after the fact, because the question "what would a `Binary` type be?"
turned up that Omni had none at all. Omni is feature-complete as a
language: every milestone on this list has shipped, every example in the
repository compiles natively and matches `omni run` byte for byte, and
the two runtimes have no known disagreement left.

Next is Phase D from D3 onward, with **atomic refcounts as the gate
before anything concurrent**, and Phase E (self-hosting) after that.
Neither adds language surface — D is optimization behind unchanged
semantics, and E is writing Omni's compiler in Omni, which `std/regex.om`
(M37) is the first real evidence the language can carry.

Two small defects found by the same audit are tracked at the end of this
section. Neither blocks anything, and each fits into whichever milestone
touches its file first.

### M31 — `panic` and `assert` natively ✅

The failure model existed in the interpreter and in the runtime's own
bounds checks, and nowhere in between. `omni build` rejected both
builtins outright, so a compiled program could not fail deliberately.
**Complete** — see ADR #42.

- [x] `panic(msg)` is the `panic` **terminator**, not a call. The
  message is folded in `ir/lower.py` out of `to_str`/`str_concat` — the
  same two instructions interpolation uses — so the wording lives next
  to the interpreter's rather than in a second backend, and
  `_emit_panic` in `llvm_from_ir.py` is two lines.
- [x] `assert(cond, msg)` is a `cond_br` into `assert.fail`/`assert.ok`.
  Lowering it as control flow is what lets D-phase passes see the branch
  and delete a redundant check, and what makes a passing assert cost one
  compare and one not-taken branch.
- [x] **The message is evaluated only in the failing block**, and
  `Interpreter._eval_assert` does the same. Measured: 1000 passing
  asserts with an interpolated message allocate **nothing**. A language
  rule, so it is in spec/09, not just in two implementations.
- [x] `PANIC_BUILTINS` alongside `CONTAINER_BUILTINS` (`ir/lower.py`),
  so the dispatch is still one table lookup.
- [x] stdout, stderr *and* exit status match `omni run` byte for byte,
  over nine failure paths. Getting there needed one renderer:
  `_stringify`/`_repr` moved from `interpreter.py` to `values.py` as
  `stringify`/`repr_value`, because `builtins._panic` had been using a
  Python f-string and printing `True` where the backend printed `true`.
- [x] A panic **does not** unwind — now normative in spec/07. The leak
  counter reports the abandoned objects, which is correct behaviour;
  `omni.panic` emits the counters with a **`panicked`** flag so
  `_live_objects(..., expect_panic=True)` can read the number as
  abandonment instead of the gate having to skip the program. The
  panic's own message is released first, so the count is the program's
  own.
- `emit_panic` writes via POSIX `write`, so Windows still needs `_write`
  (tracked with the rest of the Windows port; done in ADR #81).

### M32 — `Option`/`Result` inspection builtins natively ✅

`is_some` `is_none` `unwrap` `is_ok` `is_err` `unwrap_err`. Six of the
twelve missing builtins, and after M29 each is a tag compare or a
payload read. **Complete** — see ADR #42.

- [x] `is_some` / `is_none` / `is_ok` / `is_err` are one `icmp` against
  the constant the enum layout already knows. No branch, no call, no
  allocation.
- [x] `unwrap(v)` is a `switch`: the good arm is `enum_payload` at +1,
  the bad arm panics with the wording `builtins.py` produces for the
  same failure. M31 was the prerequisite, which is why it was first.
- [x] `unwrap` is one lowering dispatched on the argument's type, over
  both `Option` and `Result` — one function in spec/09, one function
  here.
- [x] The payload is `_as_owned` + `_own_temporary`'d — the exact bug
  ADR #40 finding 2 was. Covered with `String`, `Array<String>` and a
  class instance, not just `Option<Int>`.
- [x] `stress/failure_model.om` exercises the surface on a whole
  program: `assert` inside three levels of nesting, `unwrap` into a
  container, `?` alongside `unwrap`, and `is_some` on a function that
  returns `none` for half its inputs. Byte-identical to `omni run`,
  `alloc == free`, zero macOS `leaks`.

### M33 — The String library ✅

The largest user-visible hole, and a Phase E prerequisite. Free
functions, not dot-methods — spec/09 is explicit that `MemberExpr` is
wired exclusively to user classes, and changing that is a language
change, not a library one. **Complete** — see ADR #43.

- [x] `split(s, sep) -> Array<String>`, `join(parts, sep) -> String`
- [x] `trim(s)`, `trim_start(s)`, `trim_end(s)` — ASCII whitespace, a
  fixed six-character set so the two runtimes cannot drift
- [x] `upper(s)`, `lower(s)` — **ASCII only, and spec/09 says so.**
- [x] `replace(s, from, to)`, `repeat(s, n)`
- [x] `find(s, needle) -> Int?` — an `Option`, not `-1`. `starts_with`,
  `ends_with` are their own `memcmp`, not `find(...) == Some(0)`: O(|p|)
  rather than O(|s|), which a lexer testing keyword prefixes notices
- [x] `substring(s, start, end)` — half-open, and **panics** out of
  range rather than clamping the way Python would
- [x] `chars(s) -> Array<String>` — length-1 Strings, one per byte
- [x] `to_int(s) -> Int?`, `to_float(s) -> Float?`, `to_string(x)`.
  Strict grammars, written out rather than delegated to `int()`/`strtod`,
  both of which accept notations spec/09 does not

Implementation, as built:

- [x] Every result is allocated through `runtime.string_alloc`, so it
  carries an ARC header and is counted. `split` allocates its Array at
  the exact final length and **stores** the pieces rather than pushing
  them, so each one's `+1` becomes the array's with no retain/release
  pair in between.
- [x] LLVM-level runtime helpers next to `string_char_at`, **not** libc
  `strtok`/`strdup`. libc still does the reading — `strlen`, `strstr`,
  `memcpy`, `memcmp`, `strtod` — because reading allocates nothing.
- [x] `builtins.py`'s `BUILTINS`, typed through one table in `infer.py`
  rather than seventeen near-identical methods. Both runtimes in the
  same milestone.
- [x] Pure and deletable when unused — only the four that can panic
  carry `effects`. That is what makes each a D3/D4 candidate.
- [x] **UTF-8 stated, not implied.** `len` counts bytes and `s[i]`
  indexes bytes — and the differential fuzzing found that `omni run` had
  disagreed since M3, counting code points. spec/09 now says bytes and
  the interpreter was corrected to match (`values.as_bytes`).
- [x] `examples/19_string_library.om`, `stress/text_processing.om` (a
  CSV filter and a tokenizer), 20 tests, and ~5,000 fuzzed calls diffed
  against `omni run` with `alloc == free` throughout.

### M34 — Numeric and Array builtins ✅

**Complete** — see ADR #44.

- [x] `abs`, `min`, `max` on `Int` and `Float`; `sqrt`, `pow` on
  `Float`. Single LLVM intrinsics or two instructions — no libm call, no
  allocation.
- [x] `min`/`max` are `a < b ? a : b` — one compare and one `select`,
  branchless. The *definition*, not `llvm.minnum`, so `nan` lands the
  same way in both runtimes by construction rather than by copying
  LLVM's rule into the interpreter.
- [x] `floor`, `ceil`, `round` return **`Int`**, not `Float`: `Float`
  never narrows implicitly and Omni has no conversion function, so a
  `Float` result would be unusable as an index. The narrowing is
  **checked** — `fptosi` out of range is poison, not a trap.
  `round` breaks ties away from zero (C/Rust), not to even (Python).
- [x] `sort(arr)` and `reverse(arr)` — in place, mutating, matching
  `push`/`remove`. `Array<Int>`, `Array<Float>`, `Array<String>`; an
  arbitrary comparator waits for **M35**, and `sort` on any other
  element type is a named refusal pointing there.
- [x] `sort` is a real **introsort** — quicksort with median-of-three,
  insertion sort under 16 elements, and a heapsort fallback at depth
  `2·log₂ n`. Verified against `stress/dsa.om`'s shapes; the fallback
  was verified by forcing the depth limit to zero and re-running the
  whole sort corpus.
- [x] `sort` on `Float` uses a **total** order (IEEE 754 totalOrder,
  Rust's `f64::total_cmp`), so the sorted array is a function of its
  input and the two runtimes must agree element for element — with every
  `nan` folded to one key, because the sign of a produced `nan` is
  unspecified and LLVM's folder and x86 disagree about it.

Five pre-existing divergences found while building it, four fixed here
and one deferred:

- [x] **`Int` division by zero crashed a compiled program with SIGFPE**
  where `omni run` printed a clean error. `INT_MIN / -1` too. Both are
  UB in LLVM; both now panic in both runtimes.
- [x] `Float` division by zero raised in the interpreter and followed
  IEEE natively. The interpreter now follows the standard.
- [x] `%` on `Float` floored under `omni run` (Python) and was a native
  scope cut. Now `frem` in both — truncating, sign of the dividend.
- [x] `pow`/`fmod` raised in Python where libm returns `inf`/`nan`.
- [ ] **`Int` overflow is still divergent** — wraps natively, unbounded
  under `omni run`. A language decision touching every `+`/`-`/`*`, so
  it is **M39** below rather than a footnote here.

### M35 — Closures and function values ✅

**Complete — see ADR #47.** A function is a first-class value: a
`def (...) { ... }` literal, a top-level function passed by name,
`map`/`filter`/`reduce` with a callback, and closures that capture their
enclosing locals **by value at creation time**. Both runtimes, verified
byte-for-byte and leak-free (`alloc == free`). `examples/09` compiles
natively — the first of the six remaining example cuts, closed.

The representation changed from the `{ code, env }` pair ADR #46
recorded to a **single managed box** `{ i8* code, ...captures }` — a
bare managed pointer, so the existing ARC/destructor/leak machinery
covers it with no new value kind; see ADR #47 for the full argument.

Unblocked three things at once: `map`/`filter`/`reduce` natively,
`examples/09_stdlib_breadth.om`, and — still open, the one M35-scoped
item not yet landed — `sort` with a comparator (the runtime `sort`
takes a fixed ordering; a comparator sort needs to `closure_call` per
comparison, and neither runtime supports it yet — `builtins.py` and
`ir/lower.py` both reject it with a message pointing here).

- [ ] A function value is a **closure pair** — `{ i8* code, i8* env }`
  — not a bare function pointer. A bare pointer works only for top-level
  functions, which is exactly today's limitation, and widening it later
  would change the calling convention of every higher-order function.
  Pick the representation that does not need revisiting.
- [ ] **Defunctionalization is the Phase D follow-up, and it is an
  argument *for* this representation rather than against it.** Where the
  set of closures reaching a call site is known — which a whole-program
  compiler can see, and Omni is one — the indirect call becomes a switch
  on an integer tag: direct calls, inlining that works because the
  target is explicit, and environments that can stay on the stack. Roc
  goes furthest here with *lambda sets*, carrying the possible-function
  set in the **function type**.
  **Do not copy that.** Lambda sets are a type-system commitment —
  `FunctionType` would have to carry the set and the checker to unify
  them — for a win that is really about the calling convention.
  A `{ code, env }` closure can be lowered to a tag switch wherever the
  target set is known, and neither the surface syntax nor the type
  system ever learns about it. Ship the general form; specialise later.
  See `docs/references.md` §7.2.
- [ ] The environment is an ARC-managed heap object holding the captured
  values, allocated by `omni.alloc` with a destructor that releases
  them. A closure capturing nothing gets a null env and no allocation.
  **Allocate it through the ordinary ARC path** and let D4's partial
  escape analysis stack-promote it — a closure environment has a
  syntactically visible lifetime, so it is an unusually easy case for
  that pass. Inventing a second stack-allocation mechanism for closures
  alone would be work that D4 then has to work around.
- [ ] Capture is **by value, at closure-creation time** — the same rule
  M28's `spawn` settled on (ADR #37, bug 8), and for the same reason: a
  loop variable captured late is a bug factory. Captured `var`s are
  copied, not shared; a closure that needs to mutate an outer variable
  is a design smell Omni does not need to support in v1.
- [ ] Syntax: `def (x: Int) -> Int { return x * 2 }` as an expression,
  reusing the existing `FunctionDecl` parser with an optional name. No
  new arrow form — one way to write a function.
- [ ] Type side: `FunctionType` already exists in `types.py`. The
  checker mostly needs the expression form; the inference rule is
  bidirectional from the expected parameter type, so
  `map(xs, def (x) => ...)` can omit the annotation.
- [ ] `compute(pure)` (spec/08) already reasons about captured outer
  variables. Check that rule still holds once closures are first-class,
  and extend D10's effect system to closures at the same time.
- [ ] Interpreter and native backend in the same milestone, as always.

### M36 — Generic functions: monomorphization ✅

**Complete — see ADR #48.** Monomorphization in the native backend: one
specialization per distinct concrete instantiation, keyed on the
substituted type tuple, reusing M29's per-instantiation enum machinery
rather than a third mechanism. Generic functions, generic classes and
their methods, multiple type parameters, generics nested in generics,
generics composed with `map`/closures, and trait-bounded generics all
compile natively and match `omni run` byte-for-byte, leak-free.
`examples/10` — the last whole-declaration scope cut — is closed.

Collection is transitive on a worklist to a fixed point (shared with
M35's closure worklist), with a depth bound rejecting a non-terminating
generic. Code-size (monomorphization's real cost) is not yet measured;
Rust-style **polymorphization** is the named remedy when a benchmark asks
for it (ADR #48).

- [ ] **Monomorphize, do not erase.** The interpreter erases; the native
  backend must not, or every generic call pays a boxing cost and Omni
  loses the claim in its own slogan. One specialization per distinct
  concrete instantiation, keyed on the substituted type tuple.
- [ ] **Record why not witness tables**, because it is the alternative
  that will be raised again. Swift passes a table carrying a type's size
  and its move/copy/free operations, so one compiled body works with any
  type without boxing *or* monomorphization — and it buys that for **ABI
  stability and dynamic linking**, so a shipped library works with types
  its compiler never saw. Omni has neither requirement: it is a
  whole-program compiler with no stable ABI to maintain, so it would be
  paying Swift's cost (a dynamic lookup on every generic call) for
  Swift's benefit without having Swift's problem. Rust tried a
  polymorphic design first and backed off. `docs/references.md` §8.2.
- [ ] The mechanism already exists in miniature: M29 builds
  `Option.Int`/`Result.Int.String` on demand per instantiation
  (`_builtin_enum` in `ir/lower.py`), and M26a monomorphizes trait
  defaults into classes. Generalize that, do not build a third one.
- [ ] Collect instantiations from **call sites**, transitively — a
  generic function calling another generic function instantiates it too.
  Worklist to a fixed point; a bound on depth to reject infinite
  instantiation (`f<T>` calling `f<Array<T>>`) with a real diagnostic
  rather than a hang.
- [ ] Generic *classes* (`class Box<T>`) come with the same pass. Fields
  are already typed per instantiation by the checker.
- [ ] Emit specializations with internal linkage and let LLVM's inliner
  see them; measure the code-size cost on `benchmarks/` before and
  after, because monomorphization's real risk is binary size, not speed.
- [ ] **Attach a remedy to that measurement, not just a number.** Rust's
  **polymorphization** is the principled one: where a body does not
  actually depend on the type parameter, the instantiations can share a
  copy instead of each getting one. Omni is better placed to do it than
  Rust is — OmniIR is typed, and the instantiation worklist this
  milestone has to build already knows which substitutions each body
  used. Swift keeps both halves (erased by default, specialised for
  `@inlinable`); monomorphizing by default and sharing where provably
  identical is the same hybrid approached from the other side, and is
  where Omni should expect to end up.

### M37 — Regex ✅

**Complete — see ADR #53.** Deliberately last of the library work: it is
built *on* M33's String functions and M35's closures, and a regex engine
written before `split`/`find` existed would have duplicated them.

- [x] **A DFA/NFA simulation with linear time guarantees — Thompson
  construction, not backtracking.** `seen[pc] == step` bounds the
  engine: a program counter is added at most once per input position, so
  the work is O(len(pattern) × len(input)) on *every* input. Measured —
  2000 `a`s against `(a+)+b` returns immediately, where Python's own
  `re` needs roughly a third of a second for **22** characters.
- [x] **Target the hybrid, and decide it now.** Step 1 shipped: the
  Thompson NFA and the Pike VM, which this entry called "a shippable
  M37" on its own, plus step 2's literal-prefix prefilter (reusing
  M33's `find`). **Step 3, the lazy DFA, is not here** — it is
  performance work behind an unchanged surface, and what had to be
  settled now was only that the NFA is built to be shared by both.
  It is.

  **One thing this entry did not anticipate, and it mattered more than
  the DFA would have:** the obvious Pike VM runs the simulation once per
  *starting* position, which is O(n²·m) on an unanchored search. The fix
  is standard and is *simpler* than what it replaced — seed a thread at
  the current position on every step, appended last so every earlier
  start still outranks it, and stop seeding once a match is recorded.
  One pass, O(n·m). Getting that wrong first cost ~35× on the ReDoS
  benchmark, which is a larger factor than the lazy DFA is expected to
  buy.
- [x] Consequence, stated up front: **no backreferences and no
  lookaround**, because neither is expressible in a finite automaton.
  Documented in spec/09 rather than left to be discovered.
- [x] Surface — and it takes a compiled `Regex`, not a pattern String:
  `regex_match(re, s) -> Bool`, `regex_find(re, s) -> Option<String>`,
  `regex_find_all(re, s) -> Array<String>`,
  `regex_replace(re, s, to) -> String`,
  `regex_split(re, s) -> Array<String>`, and `regex_span(re, s)` as the
  primitive the rest are built from.
- [x] **Compile the pattern once.** `regex(pattern) -> Result<Regex,
  String>` — an invalid pattern is a `Result`, not a panic.

  **Changed from the plan:** there is deliberately *no* convenience form
  that takes a pattern String and caches on it. It reads better and it
  hides the cost — the compile is the expensive step, and a cache keyed
  on the pattern string is a global the program can neither see nor
  bound. The explicit form is one extra line, and Omni asks for the
  line.
- [x] **Implemented in Omni itself** — `std/regex.om`, the standard
  library's first module. Both runtimes execute the same source, so
  there is no second implementation free to disagree with the first.
  Needed one addition: an `import` whose path is not explicitly relative
  resolves against the Omni installation (`import "std/regex.om"`).

  And it needed an *independent* reference, because two runtimes running
  the same engine agreeing with each other proves nothing about whether
  the engine is right: `stress/regex_sweep.py` compares 4836 (pattern,
  subject) cases against Python's `re` through both runtimes. Zero
  disagreements.
- [x] Syntax stayed out of it — no `/pattern/` literal.

**Two real bugs found by writing it, neither about regex:** arrays and
maps had value semantics under `omni run` and reference semantics
natively (spec/04 says reference, so the backend was right), and an
owned local live at a `panic` was reported as a leak by the ownership
verifier. Both fixed in this milestone; see ADR #53.

**Deferred, and tracked rather than forgotten:** the lazy DFA (step 3
above); capture groups, which the Pike VM is already shaped to carry —
each thread holds capture slot zero today, and widening that to a slot
array is the whole change; and Unicode-aware `\w`/`\d`/`\s`, which are
ASCII today because doing it properly needs character property tables
and faking it would be worse than not having it.

### M38 — The remaining native scope cuts ✅

**Complete — see ADR #51 (FFI) and #52 (the dynamic box).** The four
items below were each meant to be independently small; two of them
turned out to carry real design content, and both are recorded as their
own ADR rather than as a line here. **This milestone closed the example
gate**: every example in the repository now compiles natively and
matches `omni run` byte for byte.

**Sized-integer printing moved out of this list** — it went to **M40**,
because it needed the same missing fact that sized-int overflow did.

- [x] **`extern` declarations** (`examples/16_ffi_extern_declarations.om`)
  — and they *link and call* now, in both runtimes: the native backend
  emits a direct call and passes one `-l` per named library, and
  `omni run` reaches the same symbol through `ctypes`. The work was
  where this entry predicted — "the type mapping, and refusing anything
  that cannot be passed safely, not codegen" — and the refusing half
  turned out to be the whole safety story, since Omni has no `unsafe`
  to fall back on. Only register-passed scalars cross (`Int`,
  `Int8`–`UInt64`, `Float`, `Bool`, `None` as a return), checked at the
  declaration. ADR #51.
- [x] **A boxed dynamic value for `Any`**
  (`examples/18_container_literal_inference.om`) — `{ i64 tag, i64
  payload }` behind the standard ARC header, exactly as this entry
  proposed, and **not** NaN boxing, for exactly the reason it recorded
  (kept in ADR #52). Settling it after M36 was right for a second
  reason the entry did not anticipate: with generics in place, the
  remaining demand for `Any` is `Map<String, Any>`-shaped, which is what
  made "five scalar tags" the right first scope rather than a general
  dynamic value.

  The part that was **not** foreseen: because `assignable()` treats
  `Any` as a wildcard in *both* directions, `let n: Int = m["name"]`
  type-checks and nothing static catches it. The unbox is therefore
  checked and panics on a tag mismatch, in both runtimes — which closed
  a live soundness hole in the reference interpreter, not just a gap in
  the backend. ADR #52.
- [x] **`read_file`/`write_file` natively** — POSIX `open`/`read`/
  `write`/`close`, not `fopen`: the same choice `panic` made, and for
  the same reason (a `FILE*` means a platform global). The error text is
  `strerror(errno)` in both runtimes — the interpreter stopped reporting
  Python's `[Errno 2] ...: 'path'` rendering, which a C program has no
  way to reproduce.
- [x] **`args` natively** — `main` gained C's `(argc, argv)` so there is
  something to read; OmniIR's `main` stays parameterless, because the
  arguments are a property of the process rather than something an Omni
  function declares. `argv[0]` is dropped, matching `omni run`, and each
  element is copied into an ARC string rather than aliasing the C
  runtime's storage.

**One named native scope cut carried forward:** an `Array`, `Map`, class
instance or enum *inside* an `Any` is refused at the boxing site. It
needs the box to carry an element type for the renderer — the same
missing fact as M40's sized-ints-in-containers cut, and the two should
be closed together when a program needs either.

**FFI's restriction is a floor, not a ceiling.** No strings, arrays,
structs, callbacks or opaque handles cross today, so a C API taking a
`char*` is out of reach. The way in is not `unsafe` — it is a specific
widening with its own design, earned one type at a time. A borrowed,
NUL-terminated `String` argument is the obvious first candidate, since
Omni strings already *are* NUL-terminated `i8*` and a borrowed argument
transfers no ownership. Tracked here so it is a future milestone rather
than a hole.

### M39 — `Int` overflow: one answer, in both runtimes ✅

**Complete** — see ADR #45.

Found by M34 and deliberately not settled inside it. Today
`9223372036854775807 + 1` is `-9223372036854775808` in a compiled binary
and `9223372036854775808` under `omni run` — a value no Omni `Int` can
hold — because a Python `int` has no range and the interpreter never
imposed one. Every `+`, `-` and `*` on `Int` is affected, in both
runtimes, and no test had ever noticed.

This is a **language** decision, not a library one, and there are three
real answers:

1. **Wrap**, two's complement. C, Go, Java, and Rust in release mode.
   Free, and silently wrong.
2. **Panic on overflow.** Swift always; Rust in debug. `llvm.sadd.with.
   overflow` makes it a flag test and a well-predicted branch, so the
   cost is small but not nothing, and it is paid on every arithmetic
   instruction rather than on the few that D9 can prove safe.
3. **Unbounded integers.** Python. Requires a bignum representation and
   an allocation on overflow, which ends the performance story.

**Recommendation: panic (2).** It is the only one of the three that
cannot silently produce a wrong number, Omni already pays for bounds
checks on the same reasoning, and the north star is explicitly "as safe
as or safer than Rust" — Rust's *safe* mode here is the checked one, and
its release default is a performance concession Omni has D9 to make
differently. The interpreter would gain the same range check, which is
also what finally gives a Python `int` an Omni-sized boundary.

**Decided: panic (2)** — and the argument that settled it needed no
other language. Omni already refused every integer overflow it could
produce *except* these three operators, so one program could print
`0 - INT_MIN` as a silently wrong negative and then panic on
`abs(INT_MIN)`, the same computation. Wrapping was not a policy sitting
alongside the others; it was the absence of one.

- [x] Recorded as ADR #45 before the code — this changes the meaning of
  existing programs.
- [x] `iadd`/`isub`/`imul`/`ineg` gained checked forms via
  `llvm.sadd.with.overflow` and friends; `INT_MIN` negation joins `abs`
  and `INT_MIN / -1`. The helpers are `alwaysinline`, without which the
  O0 pipeline (ADR #36) left a real call per `+` — measured at +63% on
  `sieve` before the fix.
- [x] The interpreter's Python `int` gained an Omni-sized boundary.
- [x] Out-of-range **literals** refused at compile time, as Rust and Go
  do — a third divergence of the same family, found while implementing.
- [x] Differential fuzzing over the boundaries: `stress/arithmetic_sweep.py`,
  1445 cases, zero disagreements.
- [x] Benchmark impact measured, not assumed: -7.6% to +2.1% across the
  five programs with no consistent direction, and every deterministic
  counter unchanged. The suite's own noise floor on 20-140ms programs is
  wider than the effect.

Two things the audit that framed this also fixed, both in ADR #45:
`min`/`max` on `Float` were asymmetric on `nan` (and `min(nan, 1.0)`
equalled `max(nan, 1.0)`), and `INT_MIN % -1` was refused though `0` is
its exact answer.

**Still open — sized-int overflow**, now **M40** below.

### M40 — Sized integers, properly ✅

**Complete — see ADR #49.** Checked arithmetic (`+`/`-`/`*`/`/`/`%`) at
8/16/32/64 bits, signed and unsigned, in both runtimes; unsigned printing,
comparison and string interpolation; and `TypedProgram` threaded into the
interpreter so it sees static types at arithmetic sites. `examples/15`
compiles natively and matches `omni run`. **This closed the last known
case where the two runtimes could disagree on integer arithmetic** — the
checkboxes below are all done except the optional
`stress/arithmetic_sweep.py` extension.

**One named native scope cut carried forward:** rendering a sized integer
*inside a container* (`println` of an `Array<UInt8>` or a `Map<_, Int16>`)
is refused natively with a clear message — the container renderer is keyed
by LLVM type alone, and `Int8`/`UInt8` are both `i8`, so it cannot recover
signedness without threading the OmniIR element type through the whole
`array_str`/`map_str`/`repr_value` path. `omni run` handles it, so this is
a refusal (compile-time), not a wrong answer. A scalar sized value prints,
interpolates and compares correctly. Closing it is a small, self-contained
follow-up when a program needs it.

Two items that were filed separately turn out to be **one missing
fact**, which is why they are now one milestone (ADR #46):

- M39 left `Int8`–`UInt64` arithmetic wrapping at its own widths, and
  recorded the blocker — the reference interpreter is handed the AST
  with the checker's results discarded, so it cannot know a value is a
  `UInt8` at an arithmetic site.
- M38 separately listed "sized-integer printing needs a width-aware
  `_stringify_int`" (`examples/15_sized_integers.om`).

Both need exactly the same thing: **the interpreter has to see static
types.** `TypedProgram` already exists and the native backend already
consumes it, so this is threading, not invention — and doing the two
together pays that cost once.

This also closes **the last known case where the two runtimes can
disagree**, which is why it is scheduled early rather than with the rest
of M38. A `UInt64` above `2**63-1` currently wraps natively and is
refused by `omni run`.

- [ ] Thread `TypedProgram` into `Interpreter`, or record the static
  type on the nodes the interpreter already walks. Prefer whichever
  keeps the interpreter's "walk the AST" character — it is the readable
  reference implementation and that is worth protecting.
- [ ] Checked arithmetic at each sized width, the M39 rule applied at
  8/16/32/64 bits, signed and unsigned. Reuse `llvm.sadd.with.overflow`
  and friends at the narrower widths and `llvm.uadd.with.overflow` for
  the unsigned ones; the helper shape from `int_arith` generalises.
- [ ] Width-aware printing in both runtimes, which is the same fact used
  a second time.
- [ ] `examples/15_sized_integers.om` compiles natively and matches its
  `.expected`.
- [ ] Extend `stress/arithmetic_sweep.py` to the sized widths — the
  boundary operand pool is per-width, but the harness is unchanged.
- [ ] spec/03's "runtime arithmetic overflow is not checked" paragraph
  and spec/09's arithmetic section both updated: after this, **no**
  Omni integer arithmetic is unchecked.

### Tracked defects (found by the M39 audit) ✅

- [x] **No float exponent literal.** `1.0e300` was `error: expected ')'`
  — it lexed as `1.0` followed by the identifier `e300`, so Omni had no
  exponent syntax at all and no way to write a large float literal.
  `e`/`E` with an optional sign is in the lexer now, and the value was
  already a Python/LLVM double, so nothing downstream changed.

  **The fractional part stays required**, as spec/01 said it would:
  `1e9` is not a Float literal. C, Rust, Go and Python all accept the
  bare form; Omni does not, because `Int` and `Float` never implicitly
  narrow into each other and a literal that is a Float has to look like
  one. Since `1e9` is exactly what a newcomer types, it is refused with
  a message naming the fix rather than left to lex as two tokens.

  One thing this entry did not anticipate: `1.0e400` is `inf` as an
  IEEE double, and a literal the source wrote out that cannot be held is
  the same class of mistake M39 refused for integers. It is refused the
  same way.
- [x] **The generic-class refusal does not name its milestone.** Closed
  by M36, which deleted the refusal: `let b: Box<Int> = Box { value: 7 }`
  compiles.

Every `examples/*.om` compiles natively and the "declared scope cut"
branch of the example gate (`tests/test_llvm_codegen.py`) has nothing
left to take — both of those tests inverted into their positive form in
M38. **That was the completeness bar for this phase, and it is met.**

### M41 — Bitwise operations ✅

**Complete — see ADR #54.** Omni had **no** bitwise operators at all:
`&`, `|`, `^`, `~`, `<<` and `>>` were `error: unexpected character`. A
language that cannot express a hash, a bitset, a flags word, a checksum
or a PRNG is not a systems language, and every one of those is ordinary
code. Found by asking what a `Binary`/`Bits` type would need to be.

- [x] **On the integer types, not a separate `Bits` family.** A
  `UInt64` already *is* a 64-bit pattern; a second hierarchy would
  restate the sized types while doubling the integer surface. The
  argument that settled it: the code wanting bitwise operators also
  wants arithmetic — FNV-1a is `h = (h ^ byte) * prime` — so a
  no-arithmetic bit type would not be the type hash functions are
  written in.
- [x] **The only integer operations with no runtime check.** Every bit
  pattern of a given width is a value of that width, so `&`/`|`/`^`/`~`
  cannot produce a result that does not fit. One instruction, no
  branch, where `iadd` is an instruction plus a flag test.
- [x] **Precedence is Python's and Rust's, not C's** — all of it binds
  tighter than a comparison, so `flags & MASK != 0` reads as it looks.
  Cost one thing: `Box<Box<Int>>` lexes its tail as a single `>>`, and
  the *parser* splits that token (C++11/Rust/Java/C#'s answer) because
  only the parser knows it is in a type context.
- [x] **A shift at or past the width is defined**, not undefined:
  every bit moves out, so the answer is 0 — or the sign fill for an
  arithmetic `>>`. Not the wrapping ADR #45 refused; truncation to the
  width is what a fixed-width shift *means*, and
  `hash >> (64 - k)` with `k == 0` is ordinary code that C turns into a
  bug. A negative count panics.
- [x] **Hex, binary and octal literals with `_` separators** — bit work
  in decimal is unreadable.
- [x] **`wrapping_add`/`wrapping_sub`/`wrapping_mul`**, as named
  functions rather than Swift's `&+`/`&*`: wrapping is rare and
  load-bearing, and should read as itself.
- [x] **An integer literal adopts the other operand's width.** Found
  while writing the example: `let b: UInt8 = 200; b + 55` did not
  compile, which made the sized types unusable for the work they exist
  to serve. M17's rule stands for two *types*; a literal is not one.

**Still open, and named**: `rotate_left`/`rotate_right`, `count_ones`,
`leading_zeros`, `trailing_zeros` — one LLVM intrinsic and one builtin
each (`fshl`, `ctpop`, `ctlz`, `cttz`), the obvious next increment. And
`byte_at(s, i)`, which is what a *string* hash needs: `chars` plus
`to_int` covers digits only.

### M42 — An O(1) String length ✅

**Complete — see ADR #56.** `len(s)` was `strlen`, so the most ordinary
loop in the language —

```
while i < len(s) { ... s[i] ... }
```

— was **O(n²)**: the string rescanned once per iteration for the bound,
and again inside `s[i]`'s bounds check. `std/regex.om` contains that
shape, and so does `benchmarks/programs/word_frequency.om`, which had
been in the suite since M25 without anyone noticing what it paid.

The three options this entry recorded before the work, and what
happened to each:

1. ~~**Widen the shared header**~~ — rejected. +8 bytes on *every* heap
   object to serve one type, and with malloc's 16-byte granularity a
   32-byte `Any` box becomes 48: a permanent 50% tax on every class,
   enum and closure.
2. **A length word in front of the header** — **taken.** 8 bytes per
   *string*, and one compare on the free path, where `release` already
   holds the destructor pointer it uses as the tag. The header still
   sits immediately behind the characters, so `retain`, `release`'s
   counting and every weak operation are untouched and the pointer is
   still an ordinary C string.
3. ~~**Leave it to Phase D hoisting**~~ — rejected. Does nothing when
   the string is reassigned inside the loop, and nothing at all for the
   bounds check inside `s[i]`, which is half the problem.

**The cache is lazy, and that is the safety argument.** Seventeen places
allocate a String and several do not know the final length when they ask
for the memory (`snprintf` into a fixed buffer, `read` into a
file-sized one that may come up short). A design where each producer
reported its own length would be seventeen chances to report it wrongly,
and a wrong length here is a silently truncated string rather than a
crash. Sound because an Omni String is immutable. Literals are the
exception and are born knowing their length.

**Measured, in `benchmarks/programs/string_scan.om`** — new, and
deliberately larger than the rest of that directory, because the
existing programs run in 20–140 ms and this suite's noise floor at that
size is wider than most effects (`matrix` swings between −3.9% and
+17.5% across identical runs). A complexity change has to be measured
where the complexity shows:

| | |
|---|---|
| before, O(n) `len` | 6.93s / 7.11s / 7.08s |
| after, O(1) `len` | 0.07s / 0.07s / 0.07s |

**~100×**, identical output, and the factor grows with the input.

**Carried forward, and named**: several runtime helpers still call
`strlen` on an **interior** pointer (`text + offset`, inside `split`,
`trim`, `find`), which has no header and no prefix — reading a cache
there would read adjacent bytes as a length. Only the two hot,
provably-whole-String sites were converted. The rest are each O(n) once
per operation rather than once per character, and converting them needs
a per-site argument about whether the pointer is a start.

### D3 — Reference-count elision

Ownership-passing with `dup`/`drop`, then elision by lifetime analysis,
then **reuse analysis** (in-place update of provably-unique objects).
Perceus (PLDI 2021) is the reference design; Lobster reports ~95% of RC
operations removed at compile time, and Nim's `--mm:arc` adopted that
algorithm. Target metric: RC operations per allocation.

Recommended order, from `docs/references.md` §2.2 — each step is a
refinement of machinery OmniIR already has, not a new subsystem:

1. ~~Delete `dup` whose result is unused, and `drop` of a `TRIVIAL`
   value.~~ **Unreachable, and that is the finding.** A `dup` produces an
   owned value and D2e's verifier refuses a function where an owned
   value is never consumed, so a dead `dup` is not IR this compiler can
   hold; the lowering gates every `drop` on `is_managed`, so there are
   no trivial ones either. The rule written to end the leak bug class
   (ADR #33) had already paid for both. Pinned by a test, not left as a
   note. See ADR #57.
2. **Lobster-style ownership matching** across branches, so a value
   owned on one path and borrowed on another does not force a `dup`.
   Lobster unifies at `if`, defaulting to owned, and detects escaping
   returns to refine it.
3. **Nim-style cursor inference** — turn a copy into a borrow whenever
   neither source nor destination is mutated afterwards. This is exactly
   the `for x in someArray` traversal.
4. **Function specialization by caller ownership**, so one caller
   needing an owned result does not make every caller pay.

Reuse analysis (Perceus's other half) after all of it, as its own
milestone.

**One instance of it has landed early, deliberately dynamic.**
`acc = acc + piece` on a String now appends into the accumulator's own
buffer when its strong count is 1 — a uniqueness test at *runtime*,
where Perceus proves uniqueness at compile time. It took string building
from O(n²) copying to amortised O(n) and `word_frequency` from 1.70x Go
to 1.39x (ADR #73).

It is early because it needed no analysis: `s = s + piece` names the
value being overwritten, so the `+1` to hand over is already identified
by the syntax, and the one fact an analysis would have to prove —
"nothing else refers to this" — is a refcount load. That makes it a
*lower bound* on what reuse analysis is worth here, not a substitute:
the static version removes the check, and applies to objects and arrays
rather than to one pattern on one type. The dynamic version is what can
be had without the dataflow framework, and shipping it first measures
the prize.

#### D3a — ownership forwarding, block-local ✅

`interpreter/omnilang/ir/opt.py`. Step 2's core, where it needs no
dataflow framework: **a last use that is a `drop` is a move, not a
copy.** Where a value's only uses are `dup`s and one `drop`, both are
deleted and the consumer takes the original's +1. Full reasoning in
**ADR #57**.

- [x] Counting uses *is* the analysis. Between the deleted `dup` and the
  deleted `drop` the count is one lower, so soundness needs it not to
  reach zero there — the value's own +1 covers that, provided nothing in
  between *borrows* the value. A borrow is a use, so "no third kind of
  use" rules it out with no aliasing reasoning at all. One basic block,
  so "before" and "after" mean what they look like.
- [x] **`OpcodeInfo.releases`, a new field, because `consumes` was two
  things.** A consumer that *keeps* the +1 (`class_new`, `enum_new`,
  `ret`, a block argument) is safe to forward into; one that *lets go*
  of it (`drop`, `weak_store`, `panic`) is not, because forwarding moves
  the object's death earlier. `examples/13` printed `none` for a live
  `weak` reference the first time this pass ran — a `weak` read observes
  liveness without naming the object as an operand, so use-counting
  cannot see it coming. A test asserts `releases ⊆ consumes` so the next
  consuming opcode has to answer the question rather than inherit a
  default.
- [x] The guard is needed only when the consumer *precedes* the `drop`.
  Where it follows (`%1 = dup %0; drop %0; ret %1` — a function
  returning a local) the `drop` provably frees nothing, since the
  `dup`'s +1 is outstanding when it runs.
- [x] **`rc_churn`: rc ops 3,600,000 -> 2,000,000 (−44.4%), rc/alloc
  3.000 -> 1.667, retains 800,000 -> 0, static retain sites 2 -> 0.**
  Allocations unchanged — that is D4's number. Wall time −11.5%, and
  reported rather than claimed: the committed baseline was recorded on
  other hardware and every benchmark came back faster, including the
  ones this pass does not touch.
- [x] `compile_typed_program` verifies **after** optimising as well as
  before, so a pass's ownership mistake is a compile-time error rather
  than a leak found later, and `optimize=False` keeps a "before" build
  available to bisect a miscompile against.
- [x] 54 new tests, **1265 passing**. All 22 examples and all 13 stress
  programs: byte-identical to `omni run`, `alloc == free`, zero leaks
  under `leaks --atExit`.

**What the corpus says to do next.** Across every example, benchmark,
stress program and `std/regex.om`, the pass fires 11 times and leaves
220 `dup`s standing: 130 where the duplicated value is **borrowed**
(step 3, cursor inference — the `for x in someArray` traversal), 85
where the uses **span blocks** (the rest of step 2), 5 correctly
refused. **None of the 220 is in a measured hot loop** — 216 are in the
regex *parser*, which runs once per pattern. So the next step waits for
a benchmark that shows its cost, per ADR #30. Note that step 3 is where
the analysis stops being local: a borrowed element is valid only while
its container holds it, so cursor inference must prove the container is
neither mutated nor dropped before the last use.

### D4 — Escape analysis: the cheapest object is the one never allocated

Connection-graph and *partial* escape analysis -> stack allocation and
**scalar replacement** (the object never exists, only its fields, in
registers). Region inference (Tofte–Talpin) for bulk lifetimes. A
non-escaping object should cost zero.

#### D4a — stack promotion of non-escaping class instances ✅

`promote_non_escaping` in `interpreter/omnilang/ir/opt.py`. A
`class_new` whose result provably never leaves its frame becomes an
`alloca` of `{ %omni.Header, payload }` in the entry block. Full
reasoning in **ADR #58**.

- [x] **The transform needed no new runtime machinery, which is why it
  is this shape.** The header is born `{ strong = 1, weak = 1 }`, and
  M30 already made `release` run the destructor at `strong == 0` and
  free the storage only at `strong == 0 && weak == 0`, so that a live
  `weak` reference can outlive its target. A stack object is that
  situation exactly, so fields are released on time and `free` is never
  reached — with **no branch added to `retain`/`release`**, which ADR
  #32 measured at +10.9% on `word_frequency` and rejected. An immortal
  refcount was the obvious alternative and is wrong: it never reaches
  zero, so a promoted object holding a `String` would leak it. (That is
  a statement about *promoted objects*, not about immortal counts in
  general: an object with no managed field has nothing to leak, which is
  what string literals have always relied on and what ADR #68's interned
  one-byte Strings use.)
- [x] **The inert case takes it to literally zero.** A promoted object
  with no managed field has a destructor with no work and a count nobody
  reads, so its `drop`s go and `result_ownership` reports `TRIVIAL` —
  the same move `Const` makes for an immortal literal.
- [x] **`OpcodeInfo.reads_only`, default-deny.** Non-escaping only where
  the table says the instruction reads through that operand
  (`field_load`, `field_store`'s *object*, `weak_load`, `drop`).
  Everything unlisted captures, including unclassified opcodes, so a new
  instruction cannot silently widen the transform.
- [x] **D3 must run first.** A `dup` is an escaping use, so `rc_churn`'s
  `Pair` is promotable only after D3a has removed the `dup`s around it.
  The passes compose in one direction.
- [x] **A `br` into an owned block argument escapes**, which is what
  makes one reused entry-block `alloca` per loop sound: a value
  surviving into the next iteration crosses the back edge and is
  consumed there. The hoist itself is not optional — an `alloca` left
  at the `class_new` grows the frame once per iteration, so a long
  enough loop would overflow the stack. A million-iteration test pins
  that.
- [x] **`weak_store`'s value escapes**, and this hazard is a crash
  rather than a leak: `weak_release` is what finally frees a target
  whose strong count already reached zero, so a frame-allocated target
  would mean `free` on a stack pointer. The *holder* of a weak field is
  fine to promote — `examples/13` promotes its `Badge` and not its
  `Owner`.
- [x] Interprocedural, per **parameter** rather than per function, as a
  fixpoint over the call graph starting optimistic and shrinking on
  evidence. `magSq(p)` is the one use in `escape_locals` that is not a
  field read, so without this the benchmark gets nothing.
- [x] **Never inside a coroutine** — a coroutine's stack frame does not
  survive its own suspension.
- [x] **`escape_locals`: allocations 500,000 -> 0, rc ops 500,000 -> 0,
  wall time −69.1%. `rc_churn`: allocations 1,200,000 -> 800,000
  (−33.3%), wall time −31.9%.** Both wall-time figures are outside the
  noise — every other benchmark moved within ±8.4% across the same runs.
  `escape_locals` now costs **nothing at all**, which is spec/12 §3.2
  met literally.
- [x] **Note that `rc_per_alloc` goes *up* on `rc_churn`** (1.667 ->
  2.5) while the program gets a third faster: it is D3's metric, and D4
  changes its denominator. The two must be read together.
- [x] 74 new tests across D3a and D4a, **1279 passing.** All 22 examples
  and all 13 stress programs: byte-identical to `omni run`,
  `alloc == free`, zero leaks.

#### D4b — fixed-size arrays on the stack ✅

**259 of the corpus's 465 constructor sites are array literals**, so
D4a's `class_new`-only scope left most of the opportunity unclaimed. Full
reasoning in **ADR #59**.

- [x] **The rule is the one production compilers use: a fixed size, or
  the heap.** Go's documentation says the compiler can put a slice's
  backing store in the frame *because it knows what size it needs to
  be*, and that a non-constant size means it no longer can. `array_new`
  carries its length as an operand, so a `Const` there is that
  condition; no operand at all is `[]`, a constant zero.
- [x] **`OpcodeInfo.reallocates`**, set only for `array_push`'s array
  operand — the one instruction that can grow an array, and `realloc`
  of a frame pointer corrupts the heap. Deliberately separate from
  `reads_only`, because `array_push` does *not* capture the handle it is
  given; conflating them would wrongly mark an array parameter as
  escaping and block promotions elsewhere.
- [x] **`_MAX_STACK_ELEMENTS = 128`.** Go caps implicit stack allocation
  at 64KB with *growable* stacks; Omni runs on the C stack, so the bound
  is far tighter. In elements rather than bytes, since every Omni
  element is at most 8 bytes — so at most 1KB of frame, and the analysis
  needs no target data layout.
- [x] Two `alloca`s — handle and data buffer — reserved at the same
  `max(count, _MIN_ARRAY_CAPACITY)` the heap path uses, so `len`, `cap`
  and `data` hold what `omni.array.new` would have written.
  `array_destroy` gained a `free_data=False` variant: elements are still
  released on time, only the storage handling differs.
- [x] A **map** is left out, and that is the same decision rather than
  an omission: a hash table rehashes, so its size is never fixed by its
  construction.
- [x] **40 promotions across the corpus, up from 11.**

**And the benchmark suite could not see any of it** — not one counter
moved, because `containers.om` pushes and every other array in the suite
is sized at run time. That is a defect in the measurement, not a
disappointing result: D4b could have shipped broken without a number
changing. `benchmarks/programs/array_locals.om` is therefore part of
this milestone — fixed-size literals built, read and discarded in a
tight loop, **300,000 allocations -> 0, 300,000 rc ops -> 0** —
deliberately the mirror of `containers.om`, because a suite where every
benchmark improves cannot tell an optimisation from a miscompilation.

#### A memory-safety bug in shipped code, found by running ASan ✅

Not D4's and not new: **every class with `__init__` has been releasing
uninitialized memory since M22.** A class with a constructor is built in
two steps — an empty `class_new`, then `call @C.__init__` — and
`field_store` releases the slot's previous occupant, which on the first
store is whatever the allocator left there.

- [x] **It passed all three existing oracles**, on `examples/17`, for
  months: output diff, `alloc - free`, and `leaks --atExit` all green,
  because a fresh page reads as zero and `omni.release(null)` returns
  immediately. Under `MallocNanoZone=0 MallocPreScribble=1` — macOS's
  own allocator, no sanitizer, no instrumentation — it exits 139.
- [x] The silent case is worse than the crash: once the program has
  freed anything of that size class, the stale slot holds a pointer to a
  previously valid object and the release corrupts a live reference
  count with no diagnostic.
- [x] **Fixed by zeroing the payload**, which is Java's model and the one
  `examples/17`'s own comments cite. One `store zeroinitializer`, only on
  the `__init__` path. *Not* by making `__init__`'s stores initializing
  (Swift's `store [init]`): a constructor that assigns a field twice
  must release the first value, and telling the two apart needs a
  definite-assignment analysis that a zeroed slot makes unnecessary.
  There is a parametrized test for exactly that case.
- [x] **Two oracles added to the bar, and they are not redundant with
  the existing three** (two leak oracles and an equality oracle, none of
  which looks at reads of uninitialized memory or frees of pointers the
  allocator never gave out): ASan linked, and the scribbling allocator.
  `MallocNanoZone=0` is load-bearing — the nano zone serves small
  allocations and ignores the scribble flags. Recorded limitation:
  llvmlite exposes no AddressSanitizer *pass*, so Omni's code cannot be
  instrumented and `detect_stack_use_after_return` is unavailable — ASan
  is not the oracle for a stack-promotion escape bug.
- [x] All four regression tests fail with the zeroing removed and pass
  with it, checked by removing it rather than assumed.

#### Three more defects, all in verification steps nobody was running ✅

The `__init__` bug was found by running an oracle the bar *named* and
nothing executed. Finishing the sweep turned up three more of the same
kind. None is a Phase D bug; the pattern is the point. See ADR #59.

- [x] **`write_file` could not write an Omni String.** A String is a
  byte array (spec/09) and the interpreter carries one through
  `values.as_bytes`'s `surrogateescape` round trip, so a slice cutting a
  multi-byte character in half still works — but both file builtins used
  Python's text layer, which refuses to encode a surrogate. `omnic`
  reads its own source, slices it, and writes the result, so
  **`compiler/bootstrap.sh` aborted with an uncaught
  `UnicodeEncodeError`** where a compiled binary (a plain `write(2)` of
  the bytes) had never had the problem. A two-runtime divergence of
  exactly the `len("Ω")` kind (ADR #43). `print` already had the fix;
  both builtins now use binary mode, which also fixes `read_file`
  raising `UnicodeDecodeError` on a file a compiled binary reads fine.
- [x] **The synthetic-stress generator produced a program that
  overflows.** It chains `total = total + compute_i(total)` — doubling
  `total` 86 times. Harmless while Int arithmetic wrapped; **a hard stop
  since M39** made overflow stop the program. Bounded with a modulus
  rather than by breaking the chain, since the chained data dependency
  is what makes the stage a real program rather than a list of calls
  whose results are discarded.
- [x] **`bootstrap.sh` now runs end to end** — stage 1 and stage 2
  byte-identical, all seven example sweeps passing, and the 11,897-line
  synthetic stress file matching the reference interpreter. **The Phase B
  proof works again for the first time since M39.**
- [x] **`benchmarks/run.py --check` aborted the whole run** on
  `string_scan.om`, which has no `let SCALE = N` line on purpose — so the
  one command the benchmarks README tells you to run when adding a
  benchmark had never completed. It now says why it skips that program
  and checks the other seven.

**The thing to take from this.** All four were in verification steps
that were written down, believed in, and cited in the README — and not
run. The bar was not too weak; it was not executed, which is worse than
an undocumented check that is, because it also buys false confidence.

**Still open in D4: scalar replacement**, and it is now much cheaper —
an inert promoted object is one `alloca` with no reference counting,
which is one `mem2reg` away. Note that llvmlite *does* expose
`add_sroa_pass` and `add_argument_promotion_pass`, which is the
interprocedural half (`magSq(p)` has to become `magSq(x, y)` for the
object to disappear entirely); running them selectively rather than
raising the whole pipeline's level would respect ADR #36.

**Partial, and the "partial" is the whole point.** Classical escape
analysis is all-or-nothing: one branch on which the object escapes, no
matter how unlikely, disables the optimization everywhere. Stadler et
al. (CGO 2014, in Graal) made it control-flow sensitive so each branch
is decided separately, and report double-digit gains — largest on code
with many short-lived objects, which is exactly what `escape_locals`
(500,000 allocations, `rc_per_alloc` 1.0) is.

### D5 — Backup cycle collector

Required by ADR #30's rule, not optional: today a leaked cycle is the
programmer's fault for not writing `weak`. Bacon–Rajan localized
concurrent cycle collection (ECOOP 2001) — candidate roots are exactly
the objects whose count dropped without reaching zero, which reference
counting already knows — plus SCC + union-find for frozen immutable
graphs (ISMM 2024). **`weak`/`unowned` become optimisations that avoid
the collector, not obligations without which a program leaks.**

**What makes it affordable is a type analysis, not a runtime trick.**
Nim's ORC emits cycle-collector calls only for types that can possibly
be cyclic, and its own documentation says that annotation "can be
crucial in order to get ORC's performance close to ARC's". Omni should
infer acyclicity rather than requiring an annotation, per ADR #30.

**And Nim shipped a bug in exactly that analysis** — compound types
(`ref seq[int]`, `ref (int, int)`) were all conservatively treated as
cyclic for a long time, which is safe but silently costs everything the
optimization was for. So: **acyclicity must be a tested, printable
property of each type**, not an internal predicate. Same argument that
put `Ownership` in the IR printer.

### D6 — The written memory model

Normative: what is atomic and with what ordering; the happens-before
edges Omni guarantees (behaviour scheduling, `spawn`, `await`, region
transfer); publication safety; what `compute(unsafe)` suspends. **This
blocks threads.** A mechanized soundness proof of the core calculus is a
later goal and explicitly not "never" — RustBelt found a real data race
in `Arc` that everyone believed correct.

### D7 — Regions and inferred capabilities

The hybrid model: regions for granularity, Pony-style deny-capabilities
for the proof, four capabilities (`iso`/`imm`/`mut`/`cown`) rather than
six because regions absorb the rest. Behaviours (`when (a, b) { ... }`)
acquire multiple owners atomically, deadlock-free by construction.
**Capabilities are inferred**; where isolation can't be proved, a
checked dynamic failure with an explainable message — never a rejected
program. `async`/`await`/`spawn` keep their current spelling.

### D8 — Biased reference counting

For what isn't region-local. See the atomic-refcount section above,
which this satisfies.

### D9 — Allocator, layout, and check elimination

snmalloc (message-passing, built for the producer/consumer shape D7
creates) or mimalloc (free-list sharding); per-region bump allocation
with O(1) bulk free. Field reordering by alignment; **niche filling**, so
`Node?` is a nullable pointer rather than a tagged pair. **ABCD**
(PLDI 2000) bounds-check elimination — a check that cannot fail should
not exist in the emitted code.

### D10 — `compute(pure)` as a real effect system

Purity is already statically enforced and then used for nothing. A pure
function is parallelizable, memoizable, reorderable, and cannot race —
the cheapest available source of both optimisation and safety
information.

### D11 — EMI, and a program generator

The verification bar (compile both ways, diff against `omni run`,
`leaks`, ASan) has found every real bug so far, including three in D2
and two in M26b-2 that a green suite had passed. The next step up is
cheap because both halves already exist.

**Equivalence Modulo Inputs** (Le, Afshari & Su, PLDI 2014) needs only a
profile and a differential harness, and Omni has both. Run a program,
record which statements executed, then mutate **only the code that did
not** — the output on that input must be byte-identical. Orion prunes
unexecuted statements, Athena inserts into unexecuted regions, Hermes
mutates live code too. It is the one technique here that finds
*miscompilations* rather than crashes, and it is reported as cheaper in
compute than generative fuzzing.

**A small generator** emitting type-correct Omni programs, run through
the existing harness plus `leaks`, is worth more than more hand-written
feature tests at this point — every bug found recently was a
*combination* bug that no feature test could reach. Csmith is the
precedent; `stress/` is the manual version of the same idea.

Also here: **enable LeakSanitizer in a Linux CI job.** Apple clang's
bundled ASan runtime refuses `detect_leaks=1` on x86_64 macOS
(observed on Darwin 24.6 / clang 17), so `leaks --atExit` is the macOS
oracle and LSan has to run somewhere else to be part of the ordinary
sanitizer pass. See `docs/references.md` §6.4.

### M43 — `acc = acc + piece` appends in place ✅

**Complete — see ADR #73.** Decomposition by deletion put 46% of
`word_frequency` in one line: 288,000 concatenations, each allocating a
new string and copying the old one. `s = s + piece` now appends into the
existing buffer when the target is the only owner, which it checks the
way `Arc::get_mut` does. −32.8% on the program, bringing it level with
`clang -O2` and to 1.39x Go.

### M44 — the five holes a program hits first ✅

**Complete — see ADR #74.** With the language complete and `opm`
shipped, the question became what a *program* cannot do:

- **stdin** — `read_line()` / `read_all()`, over a 64 KiB buffer scanned
  with `memchr`. Without it there are no filters, no REPLs, no piped
  tools at all.
- **`sort_with(a, less)`** — a stable bottom-up merge sort beside the
  existing introsort, because once a comparator exists stability is
  observable. Measured at 24.2 ms against introsort's 24.3 ms on
  300,000 `Int`s: the indirect call is free.
- **`byte_at` / `from_byte`** — Omni had **no** conversion between a
  character and a number in either direction, which made UTF-8, hex,
  base64 and hashing unwritable. Found by `std/json.om` needing
  `\uXXXX`. `from_byte` allocates nothing.
- **the rest of the filesystem** — `exists`, `is_dir`, `file_size`,
  `mkdir -p`, `append_file`, `list_dir` (sorted, so the two runtimes
  agree). No `struct stat` anywhere: its layout differs between Darwin
  and glibc, so `access`, `opendir` and `lseek` do the work instead.

The `sort_with` crash on a value class is the entry worth remembering:
the runtime and the comparator-builder each held their own copy of the
calling convention, and they disagreed. The fix was not to correct one
copy but to leave the runtime with no convention to guess — the thunk
type is now fixed and the unpacking is generated from the OmniIR types.

`list_dir` is the other one: it returned `bcdef.txt` for `abcdef.txt`,
because on Darwin the `readdir` *symbol* decides the `struct dirent`
layout and the IR had declared the legacy one while reading at the
modern offset. Two probes agreed with the wrong answer before a third
settled it.

### M45 — `==` is derived from the type ✅

**Complete — see ADR #76.** Re-checking a claim found that the native
backend's `==` handled `Int`, `String` and `Float` and refused
everything else, while the reference interpreter compared all of it —
`Bool`, `Option`, `Result`, `Array`, `Map`, `Any`, and any class with a
container field. Seven two-runtime divergences, from one missing
abstraction: the lowering had encoded the type in a synthesized symbol
name (`Point.__eq__`) that the backend parsed back out, so it could only
ever name a shape someone had thought to spell.

`x in a` had the same defect a layer down — its comparison was a
*separate* one, dispatched on the LLVM type, so `in` failed to compile
for every composite element type. Four more. The runtime now takes the
comparison as a parameter from the caller that has the Omni type, so
`in` and `==` cannot disagree.

One opcode now carries the operands' type and one generator derives the
walk from it, recursing on the type's own components. Writing the
two-runtime tests then found divergences in the **interpreter**: `values.equals` handed containers to Python's `==`, so
`[nan] == [nan]` was `true` while `nan == nan` was `false`, and
`[true] == [1]` was `true` while `true == 1` was `false`. It
contradicted itself one level in.

Two ergonomic holes closed alongside, both of which had been worked
around in `std/json.om`:

- `x == none` was a **type error** — `none` is `Option<Any>` and failed
  to unify with `Option<Int>`, so `is_none()` was the only way to ask.
  The bare literal now adopts the other side's `Option` type.
- `let b: Bag<Int> = Bag { items: [] }` on a *generic* class compiled to
  `Bag$Any`: an empty literal carries nothing to bind `T` from, and the
  field's declared type `Array<T>` was not concrete enough to check it
  against. The expected type now pre-binds the parameters. The
  interpreter accepted this and the native backend refused it, so it was
  a divergence on an entirely ordinary line of code.

**Was still open**: `None` is not spellable as a type annotation, so a
function that returns nothing cannot say so in a generic position —
`Result<None, String>` has to be written `Result<Bool, String>` with a
`true` that carries nothing. **Closed by M49** below.

### M46 — Time ✅

**Complete — see ADR #77.** `now_ns`, `monotonic_ns`, `sleep_ns`, and
`std/time.om`: durations, Hinnant's civil-calendar conversions, RFC
3339. Nanoseconds as an `Int` throughout, because a `Float` cannot hold
an epoch nanosecond count. UTC only — local time needs the IANA
database, and a stale embedded copy is worse than none.

`CLOCK_MONOTONIC` is **not** the monotonic clock to read on Darwin: it
is `6` there against `1` on Linux, and it counts time the machine spent
asleep. `CLOCK_UPTIME_RAW` (`8`) is the one that matches, and is what
CPython reads. The three readings that settle it are in the ADR.

Writing the module found that **a `var` holding a String and
conditionally reassigned inside a function could not be compiled at
all** — a string literal's pointer was a `getelementptr` *instruction*,
so it died with its block. It is a constant expression now.

### M47 — The process, its environment, and paths ✅

**Complete — see ADR #78.** Ten builtins (`getenv`, `setenv`,
`unsetenv`, `environ`, `cwd`, `chdir`, `remove_file`, `rmdir`, `rename`,
`pid`), `std/os.om` for what they do not give you, and
`std/os/path.om` matching `posixpath` exactly.

`os.path.join` **could not exist** when this landed: spec/14 fixed a
qualified reference at exactly two segments, so `path` was a sibling
module imported `as path` — which is what Python's `os.path` actually
is. **M49 made it work** without reintroducing the hazard the
two-segment rule existed to prevent; it is reachable both ways now.

`rmdir` removes one empty directory and is not recursive; `rm -rf`
behind a short builtin name is an unbounded delete. The recursive form
is `os.remove_tree`, in Omni, refusing `""` and `/`.

### M48 — Hashing, MACs, encodings, randomness ✅

**Complete — see ADR #79.** `random_bytes` as the one builtin, because a
CSPRNG must come from the kernel, and `std/crypto.om` for the rest:
SHA-256, HMAC-SHA256, hex, base64, constant-time comparison.

`getentropy` refuses more than **256 bytes** at a time — 257 is
`EINVAL`, measured — so a larger request must loop or it fails outright.
`getrandom` is Linux-only, so `getentropy` is the single symbol that
serves both targets.

No password hashing function, deliberately: a password needs a slow,
memory-hard function, and SHA-256 is the opposite by design.

**Was still open**: `None` is not spellable as a type annotation, and
M47 made it concrete rather than cosmetic. `write_file` returns
`Result<None, String>`, which an Omni function **could not declare** —
so `os.copy_file` and `os.write_under` had to unwrap and rebuild the
result rather than forward it. **Closed by M49** below, which also had
to settle how `-> None` lowers.

### M49 — A submodule as a member, and `None` as a type and a value ✅

**Complete — see ADR #80.** The two limitations M47 and M48 reported,
both closed without changing the meaning of any program that already
compiled.

**`export import` makes a submodule a member.** `std/os.om` contains
`export import "std/os/path.om" as path`, so `os.path.join("etc",
"hosts")` resolves — and resolves because `os` *declares* it, never
because some other file imported `std/os/path.om` first. That was the
whole reason for the two-segment rule: a namespace tree admits a
partially imported package, where the same source compiles or does not
for a reason that is nowhere in the file. The rule was wider than its
reason; the hazard is the third segment being *discovered*, not the
third segment. One level only (`a.b.c.d` has no spelling, so declaring
it would promise a reference the language cannot express), an alias is
required, and a module is still not a value at any depth.

Resolution collapses the whole chain to a single mangled `Identifier`,
exactly as two segments already did, so nothing downstream ever sees a
module and the call stays on the direct-call path.

**`None` is spellable, as a type and as a value.** The checker already
*printed* the type — `write_file` answers `Result<None, String>` — it
just could not be written down, so `os.copy_file` forwards that result
now instead of rebuilding it. `-> None` lowers as `void`, like no
annotation at all; they disagreed, so a bare `return` compiled in one
spelling and was refused in the other. Inside `Result<None, String>` it
stays the one-bit unit, because an enum variant's arity cannot differ
between the checker and the layout. `let x: None = f()` is refused in
the checker — and `let x = None` with it — so both runtimes agree
rather than only the compiler objecting.

The type alone was half a feature: it made `Result<None, String>`
forwardable and not constructible, because `Ok(None)` was an undefined
variable. `None` is a value too — a builtin binding like `none` and
`args`, so `let None = 5` shadows it by the ordinary scoping rule and
the lexer never learns the word. Nothing new was needed to represent
it: `NoneType` has been one always-zero `i1` since M38, and `Any`'s box
has carried a `None` tag just as long. `std/json.om`'s `expect` builds
one now instead of an `Ok(true)` carrying nothing.

**Writing it exposed two divergences, both the same mistake.** The unit
value *is* an `i1`, so anything in the backend dispatching on the LLVM
type saw a `Bool`: `println(None)` gave `nil` interpreted and `false`
native, and `None == None` gave `true` interpreted and *a compile
error* native. The second is exactly the hole M45 closed for `Bool`, in
the same function — missed then because the type had no spelling to be
compared with. Both dispatch on the OmniIR type now, and the
interpreter's `nil` became `None`, a word that at least appears
elsewhere in the language.

**`omni flatten` broke, and said so**, with ADR #71's guard: *"flattening
produced a program that does not compile."* The parser recorded a span
for the first `.` of a chain only, under a comment citing the rule this
milestone changed. It records the second too, capped at three.

**And a test that could not fail**: `two_runtimes.output`'s
`expect_failure` returned `""` for the native runtime, because an
in-process build writes its diagnostic to the test runner's own stderr.
Every assertion about a compile error's *message* was vacuous. It runs
out of process now. Same shape as M44's dirent test — a check that
cannot fail is worse than no check, because it also reports success.

**Still open, and larger than it looks**: the native backend treats
**every** unannotated function's return as void, while the interpreter
infers it from the `return` statements. `def f() { return 5 }` with
`let x = f()` prints `5` under `omni run` and does not compile. Closing
it means either inferring the return type or requiring an annotation
when a function returns a value — a language decision, and either way a
strictness change for programs that have only ever been run
interpreted. Held as a **strict xfail**
(`test_an_unannotated_return_means_the_same_in_both_runtimes`) so that
fixing it reports as an unexpected pass rather than being forgotten.

## Phase E — Omni compiles itself to native code (after Phase D)

**Not a rewrite in C.** That was asked, researched and rejected — see ADR
#35 for the measurements and the precedents. The short version: a
compiler's host language does not affect the safety or speed of what it
compiles; half of Omni's compile time is already inside LLVM's C++, so a
perfect C rewrite caps near 2x; and writing a memory-safety language's
toolchain in C undercuts its own thesis. Go moved *from* C to Go for
exactly these reasons.

The goal behind the question is right, though, and it is already the plan
of record (ADR #1): **Python should not be in the shipping toolchain
forever.** Two halves exist and have not met.

- `compiler/omnic/` — 3,844 lines of Omni, written in Omni. Phase B
  complete. Transpiles Omni to Python.
- `interpreter/omnilang/` — 15,650 lines of Python. The Phase C native
  (LLVM) toolchain, and everything Phase D has built on top of it.

Phase B deliberately kept them apart ("don't let Phase B grow into 'also
emit LLVM IR'") so that self-hosting correctness and codegen correctness
stayed separable risks. Both are now established independently, which is
what makes joining them safe.

- **E1 — `omnic` gains OmniIR and the LLVM backend.** Port `ir/` and the
  lowering to Omni, against the same verifier rules. The stage
  fixed-point proof extends: Stage 1 and Stage 2 must produce
  byte-identical *native objects*, not just identical transpiler output.
- **E2 — retire Python from the shipping toolchain.** `omni build` runs
  a native `omnic`. The Phase A interpreter **stays permanently**, per
  ADR #1 — not as a bootstrap stage but as the differential oracle that
  has caught nearly every real bug here, including all eight leaks.
- **E3 — self-hosted distribution.** A single native binary with no
  Python runtime, which is what the toolchain-distribution section below
  actually needs.

Sequenced after Phase D because D3–D9 are where the *compiled output*
gets fast, and E is where the *compiler* does. Doing E first would mean
porting an optimizer that is still being designed.

### Compile-time performance is not measured (do this first, it is small)

D1 made runtime performance falsifiable and found real regressions.
**The same gap exists for compile time and nobody has looked**: there is
no compile-time benchmark, no baseline, and no regression gate.

Two facts already in hand from ADR #35's measurements, both actionable
before any of E1–E3:

- **15.4% of compile time is a self-inflicted text round-trip** — the
  LLVM module is serialized to assembly and immediately re-parsed
  (`str(module)` then `parse_assembly`). Constructing through llvmlite's
  binding layer removes both phases with no change of host language, and
  is a bigger win than rewriting the front end would be.
- Current throughput is ~1,000–2,800 lines/sec end to end. Fine at
  today's scale; a 100k-line program would take roughly 40 seconds, and
  `omnic` itself is 3,844 lines and growing.

## Toolchain distribution (desktop shipped; mobile future)

**Status, ahead of the plan below.** The desktop half of this is done
for macOS and Linux:

- [x] A self-contained toolchain — frozen CPython *and* LLVM 22, no
  Python, no pip, no virtualenv, no LLVM on the target machine. Built by
  `packaging/omni.spec`, four targets in CI on a `v*` tag, tested before
  it is published. ADR #62.
- [x] `curl | sh` — `packaging/install.sh`, rustup's shape and layout.
  Installs `omni` and `opm`.
- [x] **A standalone installer** — `Omni-<version>-<arch>.pkg`, the
  shape python.org ships: double-click, Installer.app, one
  administrator password, `omni` and `opm` in `/usr/local/bin`. Built
  by `packaging/build-pkg.sh` with `pkgbuild`/`productbuild` only, so
  it adds no dependency to this project. Unsigned — the signing and
  notarization hooks are in place and named. ADR #70.
- [x] A pinned LLVM per release, enforced by
  `interpreter/tests/test_toolchain.py` rather than by policy. ADR #62.
- [x] **Windows.** This was a *port*, not a packaging gap — the linker
  was invoked as `cc` and the `errno` thunk had no third branch — and
  the untouched suite gave 361 failures there. Done: a per-user
  graphical installer (`packaging/windows/`) that **carries LLVM's
  `ld.lld` and the mingw-w64 C runtime**, because Windows has no
  one-line way to get a `cc` and Visual Studio's libraries cannot be
  redistributed. `omnilang/linker.py` is now the one place that links.
  Verified by hand on Windows 11 x86_64; leaks, ASan and the scribbling
  allocator do not run there. ADR #81 — whose *What is required before
  Windows can be called done* section is the open checklist, because
  the port was merged forward over M44–M49 and that merge has not run
  on Windows.
- [ ] A `.deb`/`.rpm`. `install.sh` covers Linux; a distribution package
  is a policy commitment (dependencies, a maintainer, a repository)
  rather than a build script.
- [ ] Mobile as compile *targets* — unstarted, and the largest piece
  left here.

The original plan, kept as written:

Not a near-term milestone — written down now, while fresh, so it's
tracked rather than lost. The actual end goal (stated directly by the
user during M19's planning): Omni should be buildable/installable/
usable on **any target device — Windows, Linux, Android, iOS, macOS**
— with long-term stability, efficiency, and easy adoption (end users
shouldn't face developer-level install complexity, e.g. M19's own
`brew install llvm` + from-source `llvmlite` build is a *developer*
setup step, not something an end user of Omni should ever need to do).

That splits into genuinely different problems:

- **Desktop developers (Windows/Linux/macOS) writing/compiling Omni
  programs** need a *self-contained* released toolchain — an installer/
  package that bundles LLVM + a linker internally, so `omni build` just
  works after installing "Omni," with nothing installed separately.
  This is what mature toolchains do (Rust's `rustc` links LLVM directly
  into itself; Go/Zig ship a fully bundled toolchain per release).
- **Mobile (Android/iOS) as compile *targets*, never compile *hosts*.**
  No end user compiles on-device — a developer/CI cross-compiles on a
  desktop machine targeting the platform's ABI (Android NDK triples,
  iOS SDK triples) and ships the *result* as an app bundle/APK/IPA.
- **Stability/maintainability** means a deliberate, pinned-LLVM-
  version-per-release policy (Rust's model), not "whatever the
  developer's machine happens to have" — the exact fragility M19's own
  tooling decision (above) already had to navigate once.

This is real, substantial release-engineering work (per-platform
installer builds, CI release infrastructure, defined cross-compilation
target triples) — deliberately sequenced *after* the compiler handles
more than hello-world (M19). There's little point packaging a compiler
that can't yet compile real programs. Revisit once M2x has broadened
native-codegen coverage meaningfully.
