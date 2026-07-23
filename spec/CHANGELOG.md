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
