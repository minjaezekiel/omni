# Spec Changelog

## Unreleased
- M0: initial skeleton for all spec sections; decisions.md and roadmap.md
  established in `../docs/`.
- M1–M3: lexical grammar, syntax grammar (minimal subset), tree-walking
  interpreter + `omni` CLI. First checkpoint: `omni run examples/01_hello.om`.
- M4: loops (`while`/`for`/`break`/`continue`), arrays, maps, indexing,
  compound assignment.
- M5: classes & traits evaluated (composition model) — class literals,
  field access/mutation, method dispatch (own method, then trait default).
- M6: static type checking (bidirectional, not full HM) wired into
  `omni run`/`omni check`, with plain-English statement-level diagnostics.
  User-defined generics and `Option<T>` explicitly deferred — see
  03-types-and-inference.md.
- M7: `Result<T, E>` with `Ok`/`Err` constructors and the `?` try-shorthand
  operator, checked both at runtime (propagates the exact `ErrValue`) and
  statically (the propagated error type must match the enclosing function's
  declared `Result` error type).
- M8: opt-in ARC simulation (`Interpreter(track_arc=True)` / `omni run
  --trace-arc`) covering class instances — retain/release accounting plus
  cycle detection. Documents why a genuine two-class cycle can't be built
  in pure Omni source until nullable references exist (M6b).
- Post-M8: renamed the `struct` keyword to `class` throughout the language,
  interpreter, and docs (decisions.md #4/#5) — same no-inheritance
  composition model as before, just a more familiar keyword. No behavior
  changed.
- M9: `compute(gpu)`/`compute(pure)`/`compute(unsafe)` modifiers before
  `def`, on both top-level functions and class methods. `gpu`/`unsafe` are
  parsed and recorded only; `pure` is statically enforced (no I/O, no
  mutating a captured outer variable) — see 08-compute-modifiers.md for
  what's deliberately still out of scope (field mutation, transitive
  purity).
- M10: structured `async def`/`await`/`spawn`, backed by real
  `asyncio.TaskGroup` per async-function-activation (the interpreter's
  whole `_exec`/`_eval`/`_call` dispatch is now genuinely async, not
  simulated) — see 06-concurrency.md. Calling an async function yields a
  `Task<T>`, which `await` unwraps; `spawn` schedules a concurrent child
  task on the nearest enclosing async function's task scope, and that
  scope always joins its children before returning (child tasks cannot
  outlive their parent, per decisions.md #7). No new special-cased "must
  await" check was needed — it falls out of `Task<T>` vs `T` being
  ordinary assignability.
- M11: standard library breadth pass — `push`/`pop`/`len`/`map`/`filter`/
  `reduce` for `Array<T>`, `keys`/`values`/`has`/`remove` for `Map<K,V>`,
  `assert`/`panic`, and a concrete (non-generic-system) `Option<T>`
  (`Some(v)`/`none`/`is_some`/`is_none`/`unwrap`), all as free functions
  (`push(arr, x)`, not `arr.push(x)` — dot-method dispatch only exists
  for user-defined classes). Also `"${expr}"` string interpolation,
  handled entirely at the lexer level (new `ISTRING_PART`/`INTERP_START`/
  `INTERP_END` tokens) so a plain string with no `${` is unaffected. New
  `interpreter/omnilang/builtins.py` module holds the pure-Python
  builtins; `map`/`filter`/`reduce` stay in interpreter.py since they
  need to call back into the interpreter to invoke a caller-supplied
  function value.
- Post-M11: `ArcSimulator` now unwraps `Some(...)` before its heap checks
  — `Option<T>` is exactly what spec/04 predicted would eventually make
  genuine two-class reference cycles constructible in real Omni source
  (a field can be left `none` and filled in after both instances exist),
  and that prediction started holding the moment M11 shipped. Without the
  unwrap, `Some(classInstance)`-wrapped fields were invisible to
  retain/release and to `find_cycles()`. See 04-memory-model-arc.md.
- M12: v0.1 polish / release checkpoint. Audited every diagnostic-raising
  call site across the lexer/parser/interpreter/type-checker/builtins for
  plain-English consistency (one real fix: `push`'s element-type-mismatch
  message named the wrong argument — reworded to match the existing
  "argument N expects..." convention). Reconciled every spec/*.md file
  against actual code behavior — 03-types-and-inference.md and
  docs/decisions.md still said `Option<T>` was unimplemented/gated on
  generics; corrected now that M11 shipped a concrete version.
  README.md's quickstart still said "once M3 lands"; updated to describe
  the full v0.1 feature set and verified every documented CLI command
  actually runs. No new language features — Phase A (M0–M12) is complete.
- M6b: user-defined generics (`def f<T>(...)`, `class Box<T> { ... }`,
  `<T: Trait>` bounds) and the `Option<T>` sugar layer (`T?`, `.?`
  optional chaining, `??` nil-coalescing) — see 03-types-and-inference.md.
  Type erasure at runtime (zero interpreter changes; all the work is a new
  `TypeVar`/`substitute()` mechanism in the type checker). Inference only,
  no explicit call-site instantiation — explicit type args only appear in
  annotation positions, avoiding backtracking in the parser. One real
  design fix discovered mid-implementation: `?.` (the originally-sketched
  spelling for optional chaining) collides with the existing M7 `?`
  try-operator followed by `.member` (`result?.field` already meant
  "unwrap then dot-access" and was tested, shipped syntax) — respelled to
  `.?` instead, with zero impact on existing `?` behavior. ARC needed no
  changes here (it's fully type-erased at the runtime-value level, so a
  cycle built through a generic class's fields looks identical to one
  through a non-generic class — already covered by the post-M11
  regression test in test_arc.py). This is the last milestone gating
  Phase B — self-hosting is now unblocked.
- Phase B (started): `compiler/omnic/lexer.om` — a complete, faithful
  Omni-language port of `interpreter/omnilang/{tokens,lexer}.py`,
  including `${...}` string interpolation. Verified byte-for-byte
  identical to the Python reference lexer's token stream across every
  file in `examples/` and, tokenizing its own ~500-line source,
  3046/3046 tokens matching exactly. Writing it surfaced six real gaps
  in the Phase A language/interpreter that ~300 unit tests across ten
  milestones hadn't caught — all fixed rather than worked around (bar
  one, arguably not a bug): no file I/O or `args`; no spellable `Any`
  (needed for a class field that can hold more than one type); strings
  weren't indexable at all; trailing commas were rejected in every
  comma-separated list in the grammar; class method bodies couldn't see
  top-level functions or `let`/`var` (the type checker's
  `_register_class_details` body-checked methods against
  `TypeEnv(self._builtin_env)`, never the file's own global scope — the
  single most impactful bug found, silently broken since M5 and never
  hit because no prior example had a method call a free function); and
  no escape for a literal `${` in a string (worked around, not fixed).
  Also added `Result<T,E>` inspection (`is_ok`/`is_err`/`unwrap_err`),
  symmetric with `Option<T>`'s existing `is_some`/`is_none`/`unwrap` —
  needed so `omnic`'s own CLI driver can report a file-read error instead
  of silently propagating it. Full writeup: spec/10-self-hosting.md.
- Phase B: `import "./other.om"` — a real prerequisite once `omnic` needs
  more than one file (`parser.om` referencing `lexer.om`'s `Token`/
  `tokenize`/token-type constants), not speculative infrastructure.
  Textual-include only, resolved eagerly at parse time, per
  decisions.md's open items — no exports list, no qualified names, no
  module scoping. `Parser` gained a `file_path` param (to resolve `./`-
  relative imports) and a shared *mutable* `import_stack` set (fixing a
  real bug found immediately: an initial `frozenset`-per-branch design
  correctly stopped cycles but let diamond imports — `a.om` and `b.om`
  both importing `helper.om` — double-import, since sibling branches
  couldn't see each other's already-imported files). See
  spec/10-self-hosting.md.
- Phase B: `compiler/omnic/parser.om` — a complete port of
  `interpreter/omnilang/{ast_nodes,parser}.py`. AST nodes represented
  uniformly (`Node { kind, line, column, fields: Map<String, Any> }`,
  since Omni has no tagged-union/sum-type construct for ~34 distinct node
  shapes) — optional fields simply omitted from the map, position
  embedded directly on every node rather than needing ast_nodes.py's
  identity-keyed side table (Omni has no `id()`-equivalent to replicate
  it with anyway, and doesn't need to: a plain class field sidesteps the
  whole problem). Verified via top-level statement counts matching `omni
  ast` exactly across every file in `examples/`, plus a self-hosted test
  driver (`parser_self_test.om`, `assert`/`panic`, no Python oracle)
  checking operator precedence, generics, `.?`/`??`, string
  interpolation, trailing commas, and specifically that `foo()?.bar`
  still parses as try-then-member, not optional chaining.
  Two more real discoveries: (1) array/map literal type synthesis only
  ever unifies a literal's own values against each other, never against
  an expected type from context — so a literal mixing e.g. `String` and
  `Node` fields (which almost every AST-node constructor needs) fails to
  type-check outright, regardless of any `Map<String,Any>` annotation on
  what it's assigned to. Worked around (not fixed — the correct fix is
  making container-literal synthesis bidirectional, a real type-checker
  change not worth the risk mid-Phase-B) by building such nodes'
  field-maps incrementally through indexed assignment into an empty
  literal instead of one mixed literal, since an *empty* map literal
  already synthesizes as `Map<Any,Any>` and assigning into it only ever
  checks each value against `Any`. (2) `import`'s textual-include
  semantics mean a library file ending in a bare top-level call (as
  `lexer.om` did, for its own CLI driver) runs that call *every time it's
  imported* — parser.om importing lexer.om silently ran lexer.om's driver
  too. Fixed by convention: dependency files define `main()` but never
  call it; separate `lexer_cli.om`/`parser_cli.om` files do the
  importing-and-calling for standalone use. Also extended `unwrap()` to
  accept `Result` as well as `Option` (previously `Option`-only, with no
  equivalent for `Result` at all outside of `?`) — matching Rust's own
  convention of one shared `.unwrap()` rather than two names. Full
  writeup: spec/10-self-hosting.md.
- M13 (Phase A2 — language completeness pass, gating Phase B's resume):
  user-defined `enum`s with positional payload-carrying or payload-less
  variants (`enum Shape { Circle(Float), Empty }`), and a `match`
  statement (`match s { case Circle(r) => ...  else => ... }`) with
  compiler-enforced exhaustiveness — a `match` missing a variant and with
  no `else` arm is a compile error naming exactly what's missing. `else`
  reuses the existing keyword as the wildcard/default arm rather than new
  punctuation. `Option`/`Result` — still hardcoded built-ins, not
  migrated onto the new enum machinery — gained `case Some(x)`/`case
  none`/`case Ok(x)`/`case Err(e)` match-arm support with no separate
  syntax needed. New tokens: `enum`, `match`, `case`, `=>`. Scope cuts:
  non-generic enums, positional (not named/struct-style) payloads,
  `match` is a statement not an expression — see
  03-types-and-inference.md. One real design consequence surfaced during
  implementation: a payload-carrying variant is registered as an ordinary
  global function (`Circle(2.0)` type-checks through the exact same
  `CallExpr`/`FunctionType` path a real function call does, zero new
  checker logic needed for construction) and a payload-less variant as a
  plain global value (the same way `none` already is) — so variant names
  now share one flat global namespace with top-level function names and
  each other, and colliding (`enum Shape { Circle(Float) }` plus `def
  Circle(...)`) is a new checked error rather than silent shadowing, with
  no qualified `Shape.Circle` spelling to fall back on yet (no module
  system — see docs/decisions.md ADR #12). See docs/roadmap.md's Phase A2
  and docs/decisions.md ADR #11 for the keyword-choice rationale.
- M14 (Phase A2, continued): `export` marks a top-level `let`/`var`/
  `def`/`class`/`trait`/`enum` declaration eligible to be named by
  another file's `from "./math.om" import add, subtract`. Entirely
  parser-level — zero changes to types.py/infer.py/interpreter.py, since
  `from...import` still splices the *whole* target file (same textual-
  include machinery, same `import_stack` diamond-dedup, as the unchanged
  plain `import "./other.om"`); the only new behavior is that every name
  explicitly listed after `from...import` must be `export`ed in the
  target, checked at parse time ("'X' is not exported from '...'" / "'X'
  is not declared in '...'"). This means `export` documents and *checks*
  a public surface without actually hiding anything — a target's
  non-exported declarations still end up spliced in and callable, since
  real per-symbol visibility needs a real module system, which this
  isn't (deliberate scope cut, not an oversight — see
  03-types-and-inference.md). Also added: a `parsing_stack` guard turning
  a circular `from...import` between two files into a clear parse error
  instead of infinite recursion (needed because, uniquely,
  `from...import` must inspect a target's declarations even when it's
  already fully spliced elsewhere, which means re-parsing it
  independently of the existing splice-dedup decision); and a dedicated
  "package imports aren't supported yet" parse error for a bare
  unquoted-identifier import (`import http`), reserving that syntax for a
  future (non-gating) package manager rather than either working or
  failing with a confusing message. New tokens: `export`, `from`. See
  docs/roadmap.md's Phase A2 and docs/decisions.md ADR #12.
- M15 (Phase A2, continued): `weak`/`unowned` class field modifiers
  (mutually exclusive) — `weak parent: Node?` (must be Optional class
  type; auto-nils to `none` the exact moment the target deallocates,
  tracked via a new `ArcSimulator.weak_holders` registry) and `unowned
  owner: Owner` (must be a non-Optional class type; a runtime error if
  read after the target's already gone, checked lazily at access time via
  `ArcSimulator.is_alive`). Neither retains its target — both are no-ops
  for refcounting purposes — and `find_cycles()` now excludes both as
  graph edges (`ArcSimulator.non_owning_fields`), so a cycle that only
  closes through a `weak`/`unowned` field is correctly no longer reported
  as one; that's the actual mechanism this milestone's "how do you break
  a cycle" answer, first sketched in Phase C's original outline and
  spec/04-memory-model-arc.md's M8-era prediction, finally lands as real,
  runnable behavior. New tokens: `weak`, `unowned`. **ARC tracking is no
  longer opt-in** — `weak`/`unowned` need real bookkeeping to function,
  not just `--trace-arc`'s debug printing, so `Interpreter` now always
  constructs an `ArcSimulator`; `track_arc` is kept as an accepted,
  now-inert parameter for backward compatibility, and `trace_arc` still
  controls only event printing. This has no observable effect on programs
  that don't use `weak`/`unowned`/inspect `interp.arc` directly. The
  "ARC refcount ops must be atomic" half of this roadmap item is a locked
  decision (docs/decisions.md ADR #16) with no accompanying code — Phase
  A/B are single-threaded (even `asyncio` concurrency is cooperative, not
  preemptive), so there's no real race to protect against until Phase C's
  native threads exist. See spec/04-memory-model-arc.md for the full
  writeup, `examples/13_weak_and_unowned_references.om` for a worked
  example.
- M16 (Phase A2, continued): the panic model lock-in half of this
  milestone is pure documentation — `panic` was already unconditional and
  uncatchable from M11 onward, so nothing changed in code; `docs/decisions.md`
  ADR #16 now records that as a deliberate, permanent design decision
  (there is no `try`/`catch` in Omni and never will be), not an
  unaddressed gap. The real addition: `exit(code: Int)`, a clean,
  deliberate stop distinct from `panic` — a real process exit code, no
  error output. Implemented as `ExitSignal`, an internal control-flow
  exception raised by the `exit` builtin and deliberately *not* caught
  anywhere in `interpreter.py` (unlike `_Return`/`_PropagateErr`, each
  bounded to their nearest function call) — it has to unwind past every
  function call, loop, and `asyncio.TaskGroup` boundary a `spawn`ed task
  might be running inside, all the way to `cli.py`'s `cmd_run`, which
  catches it (directly, or unwrapped from a `BaseExceptionGroup` via the
  same `_unwrap_exception_group` helper already used for ordinary
  runtime errors) and uses it as the process's real exit code. Statically
  typed `AnyType` like `panic` (never returns normally); rejected inside
  `compute(pure)` (halting the whole process is about as observable a
  side effect as exists). See spec/07-error-handling.md for the full
  writeup, `examples/14_exit_and_panic_model.om` for a worked example.
- M17 (Phase A2, continued): sized integer types — `Int8`/`Int16`/
  `Int32`/`Int64`/`UInt8`/`UInt16`/`UInt32`/`UInt64`
  (`SizedIntType(bits, signed)` in types.py). `Int` is deliberately *not*
  made an alias for `Int64` — that would have meant overflow-checking
  every existing arithmetic operation in the language, a sweeping change
  to already-shipped code disproportionate to this milestone's actual
  goal (explicit-width types for FFI/systems use). Type-erased at
  runtime, the same pattern M6b's generics already established — zero
  interpreter.py changes, and the honest, documented consequence:
  runtime arithmetic overflow is **not** checked (`UInt8(200) +
  UInt8(100)` silently prints 300, doesn't panic or wrap). What **is**
  checked, statically: an out-of-range integer literal assigned directly
  to a sized-int-typed `let`/`var` (handles a negated literal too, since
  `-100` parses as `UnaryExpr("-", IntLiteral(100))`); and two
  *different* sized types never implicitly mix in arithmetic (`Int8 +
  Int16`, `Int8 + Int`, `Int8 * Float` are all compile errors, via a
  `numeric_result()` extension reusing the exact existing "cannot
  add"/"expects numbers" error paths — no new error strings needed
  there). Comparisons are deliberately more lenient than arithmetic — a
  sized int comparing against the ordinary unsized `Int` (`x < 0`, a bare
  literal) is allowed, since a comparison's result is always `Bool`
  regardless of operand types, unlike arithmetic where the result type
  would be genuinely ambiguous between two different sized types.
  `assignable()` treats sized-int-to-plain-Int as bidirectional (same
  runtime representation) — this is also the mechanism that makes `let
  x: Int8 = 5` possible at all, since an `IntLiteral` always synthesizes
  as plain `IntType`. See spec/03-types-and-inference.md for the full
  writeup, `examples/15_sized_integers.om` for a worked example.
- M18 (Phase A2, final milestone): `extern def sqrt(x: Float) -> Float
  from "libm"` — foreign function *declarations*, parse and statically
  validate only (the same scope cut `compute(gpu)` used in M9) — real
  native linking has no meaning until Phase C's LLVM backend exists.
  `ExternFunctionDecl` (signature only, no body) hoisted into global
  scope exactly like an ordinary function; a call type-checks through the
  *exact same* `CallExpr`/`FunctionType` path a plain function call does
  (arity/argument-type checking, zero new checker logic). At runtime,
  calling one is a **deliberate error, not a silent no-op** — unlike
  `compute(gpu)`, which still has a real Omni body to execute in Phase
  A/B, an `extern` declaration has no body at all, so there's nothing to
  fall back to running; `Interpreter._exec_ExternFunctionDecl` registers
  a `NativeFunction` that unconditionally raises a clear "not linkable
  yet" runtime error naming the function and its library. Not
  combinable with `async`/`compute(...)` in v1 (no Omni body for either
  to apply to). New token: `extern` (reuses the existing `from` token
  from M14 — no ambiguity, since it appears in a completely different
  syntactic position). **This closes out Phase A2** — every gating item
  from the language-completeness audit (M13–M18) is now landed; Phase B
  (self-hosting) resumes at `compiler/omnic/types.om` next. Full
  writeup: spec/11-ffi.md (new file — FFI's own subsystem, not folded
  into 03-types-and-inference.md, since it's conceptually distinct even
  though the type-checker changes were thin). Worked example:
  `examples/16_ffi_extern_declarations.om`.
- Phase B: `compiler/omnic/types.om` — a *subset* self-hosted type
  checker, ported from `types.py`/`infer.py` but deliberately not full
  parity (per docs/roadmap.md's Phase B framing). Scoped against what
  `lexer.om`/`parser.om` themselves actually use: no user-defined
  generics, no `enum`/`match`/`weak`/`unowned`/sized-ints/`extern` as
  target-program features (each a clear, specific rejection — and
  `parser.om` itself can't parse M13–M18 syntax yet either, a separate
  pre-existing gap), no `async`/`await`/`spawn`, no import splicing, no
  `compute(pure)` enforcement. Represents the type system itself as a
  recursive Omni `enum` (`ArrayT(OmniType)`, `FunctionT(Array<OmniType>,
  OmniType)`, ...) — M13's `enum`/`match` landed after `lexer.om`/
  `parser.om` were written, so this is the first `omnic` file free to
  use it, and a much better fit than the AST's own `Node`-style
  `Map<String, Any>` workaround. Verified via a 23-case self-hosted test
  driver (`types_self_test.om`), the real `examples/*.om` sweep, and —
  the actual bar for this milestone — `lexer.om` checking cleanly
  standalone plus a manual `lexer.om`+`parser.om` concatenation (to work
  around the import-splicing gap) confirming the combined ~1,400-line
  file type-checks cleanly and agrees with `omni check`. Found and fixed
  a real pre-existing bug along the way: `lexer.om` and `parser.om` each
  independently declared a driver function named `main` — silently
  shadowed before M14's collision detection landed, never caught until
  three files were combined into one namespace for the first time here
  — renamed to `lexer_main`/`parser_main`. Full writeup:
  spec/10-self-hosting.md.
- Phase B: `compiler/omnic/codegen.om` — the Omni → Python transpiler.
  Same subset scope as `types.om`; a program is type-checked first, so
  codegen never re-derives static types, it's a purely syntactic
  transform structured almost identically to `interpreter.py`'s own
  `_eval_X`/`_exec_X` tree-walk (producing a Python-source string
  instead of computing the value directly). Two things checked
  empirically before committing to a design, not assumed: `Int / Int`
  in the reference interpreter is Python's own true division (`7 / 2`
  is `3.5`, despite the type checker claiming `Int` — a real,
  pre-existing static/dynamic mismatch, faithfully reproduced rather
  than silently "fixed" here), and nested/recursive `enum` equality
  (reused from `types.om`'s own verification). `?` propagation is
  ported as a real Python exception (`_OmniPropagateErr`, every
  generated function body wrapped in a matching `try/except`) rather
  than a general statement-hoisting pass — chosen after grepping real
  usage first and finding `?` nested inside call arguments throughout
  `lexer.om`/`parser.om`/`types.om`, not just as a bare `let x = f()?`;
  this directly transplants how `interpreter.py` already implements `?`
  at runtime, rather than inventing a new mechanism. Classes compile to
  Python `@dataclass` (free correct `__init__` and, importantly,
  correct *structural* `__eq__` — matching `ClassInstance.__eq__`, which
  plain undecorated Python classes would get wrong via identity
  equality instead); traits compile to plain base classes, letting
  Python's own method resolution implement trait-default inheritance
  with no bespoke dispatch logic. `==`/`!=` route through a ported
  `omni_equals` helper (not raw Python `==`), since raw Python's `True
  == 1` is `True` but must be `False` in Omni — verified directly
  against that exact case before being wired in. Verified three ways: a
  13-case self-hosted test suite (`codegen_self_test.om`); the real
  `examples/*.om` compatible with the scope cuts, each compiled and
  **actually executed** via a real `python3` subprocess and diffed
  byte-for-byte (including exit code) against `omni run` — all matched;
  and `lexer.om` (plus the combined `lexer.om`+`parser.om`) compiled and
  used, as generated Python, to actually tokenize/parse `lexer.om`
  itself, matching the reference exactly (3,051 tokens; 79 top-level
  statements). Full writeup: spec/10-self-hosting.md.
- Phase B: `compiler/bootstrap.sh` — orchestrates the Stage 0/1/2
  self-hosting fixed-point proof, completing Phase B. Required one
  prerequisite fix: `types.om`'s `OmniType` used M13's `enum`/`match`,
  which `parser.om` (written before M13) can't parse, so the
  self-hosted parser could never parse `types.om`'s own source — the
  sole blocker, confirmed by grep (`types.om` had 44 real `enum`/`match`
  declarations; `lexer.om`/`parser.om`/`codegen.om` had none). Rewrote
  `OmniType` to a tag-`String`-plus-`fields: Map<String, Any>`
  representation (matching `parser.om`'s own `Node` pattern) instead of
  extending the self-hosted lexer/parser for all of M13–M18's syntax
  (disproportionate to what bootstrap.sh needs — `lexer.om` doesn't even
  tokenize the relevant keywords). Same behavior throughout;
  `types_self_test.om`'s 23 cases needed no changes. This surfaced a
  real, previously-latent `codegen.om` bug along the way: a local
  variable named `args` in `parser.om`'s `type_expr()` was silently
  rewritten to the CLI-args global by a scope-blind special-case in
  `emit_expr` — fixed by binding the generated global to the name
  `args` itself instead of `omni_args`, so Python's own lexical scoping
  shadows it correctly, matching the reference interpreter's real scope
  chain with no scope-tracking added to `codegen.om`. `bootstrap.sh`
  flattens `lexer.om`+`parser.om`+`types.om`+`codegen.om` (stripping
  cross-file `import` lines, since the self-hosted parser doesn't splice
  them), runs Stage 0 → Stage 1 (trusted interpreter compiles the
  flattened source to Python) and Stage 1 → Stage 2 (that generated
  Python, standalone, compiles the same source again), and diffs the
  two — byte-identical. A self-compiled-compiler sanity check against
  `examples/05_classes_and_traits.om` also matches `omni run` exactly.
  Full writeup: spec/10-self-hosting.md.
- Stress-testing pass (before Phase C): a robustness pass, not a
  performance one — Omni runs on Python underneath either way right
  now, so throughput isn't actionable yet. Three efforts, motivated by
  bootstrap.sh's own experience (a large real input surfaced two bugs
  no unit test caught). (1) Fuzzed the lexer/parser
  (`interpreter/tests/test_fuzz.py`): corpus-mutation fuzzing over
  every `examples/*.om` file, pure-random fuzzing, and deep-nesting
  cases, asserting `tokenize()`/`parse_program()` only ever succeed or
  raise a clean `OmniError`. Found deeply-nested input (>~1000 levels)
  leaked a raw `RecursionError` from the recursive-descent parser —
  fixed by catching it at `parse_program()`'s entry point and
  re-raising as a normal `ParseError`. (2) Broadened `compiler/
  bootstrap.sh`'s sanity check into a full sweep of every
  self-hosted-subset-compatible example plus a generated ~11,900-line
  synthetic stress program, all matching the reference exactly — no
  new bugs, but now a permanent, repeatable check instead of a one-off.
  (3) ARC/cycle stress (`interpreter/tests/test_arc_stress.py`):
  high-churn allocation loops, a long reference chain into
  `ArcSimulator.find_cycles`, many independent cycles, weak-ref churn
  under load. Found the same class of bug as (1) in a different
  subsystem: `find_cycles`'s DFS was recursive, so a long
  owning-reference chain (buildable with a real loop) raised a raw
  `RecursionError` past ~1,000 nodes — fixed in `omnilang/arc.py` by
  making the DFS iterative (explicit stack), same behavior, no
  recursion. Both fixes get regression tests, same standard as every
  other bug found this session. Full pytest suite: 484 passing.
