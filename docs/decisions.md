# Omni — Locked Design Decisions

ADR-style log of the foundational choices made before any code was written.
Each entry is locked unless a later spec section explicitly revises it.

For the *external* evidence behind the memory, string and verification
decisions — what Swift, CPython, Nim, Lobster, Koka and rustc actually
do, with the measurements that settled the cases where they disagree —
see [references.md](./references.md). It is the place to read before
starting a milestone, and to update when a measurement contradicts it.

## 1. Delivery strategy
Phase A: formal-ish spec + Python-hosted tree-walking interpreter (reference
implementation, used to validate syntax/semantics quickly).
Phase B: self-hosted — the Omni compiler is rewritten in Omni itself,
bootstrapped from the Phase A interpreter. Was gated on M6b (user-defined
generics + `Option<T>` sugar) landing first — see docs/roadmap.md — since a
compiler is a generics-heavy program and self-hosting one in a language that
still fell back to `Any` for anything generic would have produced
poorly-typed compiler internals. M6b is done, so Phase B is unblocked (not
yet started). The Phase A interpreter is kept on permanently after Phase B
lands, as a differential-testing oracle, not retired once the self-hosted
compiler is trusted.
Phase C: native binaries via an LLVM backend.

## 2. Host language for the Phase A interpreter
Python 3.11+ (needed later for `asyncio.TaskGroup`, which maps closely onto
Omni's structured-concurrency semantics).

## 3. Memory management
Automatic reference counting (ARC) with cycle detection, by default,
everywhere. No borrow checker, no GC pauses. Opt-in `compute(...)` intent
modifiers written directly before `def` unlock special compiler behavior:
- `compute(gpu)` — targets GPU codegen (Phase C+, no-op in Phase A/B)
- `compute(pure)` — compiler-enforced purity (no I/O, no captured-state mutation)
- `compute(unsafe)` — manual/arena memory control

## 4. Syntax
Simplified C-style braces (Go/Swift family), not significant whitespace.
`def name(params) { ... }` for functions. `trait Name { ... }` for traits.
`class Name: Trait { ... }` for class declarations with conformance.

## 5. Composition model
Traits with default method implementations (Rust-trait-like, minus
lifetimes). Classes declare conformance and inherit default bodies from
traits. No class inheritance hierarchy — deliberately: the keyword is
`class` (renamed from an earlier `struct`, for familiarity), but it carries
none of the `extends`/subclassing baggage that word usually implies in
other languages. There is no `extends`, no superclass, no `super`.

## 6. Type system
Annotations optional almost everywhere — the compiler performs strong type
inference (bidirectional / Hindley-Milner-lite), so types are rarely written
out, but writing one down is always allowed to pin down intent. Whether
inferred or written, every program is fully statically checked at compile
time. Type errors render as plain-English messages with exact source line
and column, not compiler jargon.

## 7. Concurrency
Structured async/await (Kotlin/Swift style): `async def`, `await`, and a
task-scope construct where child tasks cannot outlive their parent scope.

## 8. Error handling
`Result<T, E>` return values plus a `?` postfix try-shorthand operator for
propagation. No exceptions.

## 9. Compile backend (Phase C)
LLVM.

## 10. Name
**Omni**. File extension: `.om`. Python package: `omnilang`. CLI command: `omni`.

## 11. Enums & pattern matching
`enum Shape { Circle(Float), Square(Float) }` — payload-carrying variants,
the Rust/Swift/TS/Kotlin convention (the single most-adopted spelling
across modern languages). Matching: `match value { case Circle(r) => ...
case Square(s) => ...  else => ... }` — `match`/`case` read as plain
English; the wildcard/default arm reuses the *existing* `else` keyword
instead of adding new punctuation (Rust's `_`). `Option`/`Result` stay
hardcoded built-ins (per #6/M6b's precedent) but gain `case Some(x) =>`/
`case none =>`/`case Ok(x) =>`/`case Err(e) =>` match-arm support.
Exhaustiveness checking (a `match` missing a variant with no `else` is a
compile error) is in scope, not a cut — it's a core "hard to misuse"
guardrail. **Landed in M13** (`docs/roadmap.md` Phase A2) — non-generic
enums, positional-only payloads, `match` as a statement not an
expression, all confirmed as the shipped scope; see
spec/03-types-and-inference.md.

## 12. Modules
`export` modifier keyword before `def`/`class`/`trait`/`let` at top level
— default is file-private, opt-in public (Rust's `pub` model, reworded as
an English verb). Selective import: `from "./math.om" import add,
subtract` (Python's `from X import Y`). The existing `import
"./other.om"` whole-file textual splice (landed in Phase B) is
**unchanged** — `compiler/omnic/lexer.om`/`parser.om` already depend on
it. Bare unquoted-identifier imports (`import http`) are reserved as
forward-compat syntax space for the future package manager (see
`docs/roadmap.md`'s Ecosystem & Process section) — a parse error until
then, not silently accepted. **Landed in M14** — extended to also cover
`var` and `enum` (M13 landed after this ADR was first written; excluding
enums from `export` would've been an arbitrary gap). Turned out to be
**entirely parser-level** — `from...import` still splices the whole
target file (identical to plain `import`), and only additionally
*validates* that every explicitly-named symbol is `export`ed; it does
not hide non-exported declarations from the importing file. Real
per-symbol visibility enforcement still needs a real module system,
which this isn't — see spec/03-types-and-inference.md's "Modules"
section for the full writeup and the reasoning for accepting that gap
for now.

**Revised by ADR #64 (M43).** The gap accepted above was eventually
paid for by the shipped standard library: `std/regex.om` has 56
top-level declarations and exports 9, so importing it occupied 56
global names and a program that declared its own `search` would not
compile. Omni now has a real module system; `export` is a real boundary
across a package boundary, and bare package imports are no longer
reserved syntax but a working feature. See
spec/14-modules-and-packages.md.

## 13. License
MIT. Simplest, most permissive, lowest-friction choice for a language/
compiler project aiming for broad adoption — see `LICENSE` at the repo
root.

## 14. Governance & versioning policy
Pre-1.0: breaking changes are allowed between minor versions, documented
in `spec/CHANGELOG.md` (as already practiced every milestone). Post-1.0:
strict SemVer, with a deprecation cycle of at least one minor version
before removing anything. No formal RFC process yet — revisit once there
are external contributors.

## 15. Security model
v1 has no sandboxing. `compute(unsafe)`, `read_file`/`write_file`, and
(later) `extern` FFI calls all run with full host-process privilege — the
same trust model Python/Node/Ruby scripts already have. Explicitly out of
scope unless/until Omni targets running untrusted code (e.g. plugins).

## 16. `weak`/`unowned`, panic model, sized integers, FFI
Four smaller locked decisions from the same completeness pass, each
detailed in `docs/roadmap.md` Phase A2:
- **`weak`/`unowned`** (Swift's model, already named in the Phase C
  outline): landed as `weak parent: Node?` / `unowned owner: Node`
  **class field modifiers** (mutually exclusive) — the originally-sketched
  `weak var`/`unowned let` spelling was adjusted, since class fields have
  no `let`/`var` distinction to begin with and inventing one now was out
  of scope. `weak` (must be Optional) auto-nils to `none` the instant its
  target deallocates; `unowned` (must be non-Optional) is a runtime error
  if read afterward. Neither retains its target, and cycle detection
  (`find_cycles()`) correctly excludes both as graph edges — the real
  cycle-breaking mechanism, not just parsed syntax. Consequence: ARC
  tracking is no longer opt-in (unconditionally on as of M15;
  `--trace-arc` now only controls event printing) — weak/unowned need
  real bookkeeping to function. ARC refcount ops becoming atomic: locked
  in as a decision, no code (Phase A/B are single-threaded, nothing to
  synchronize against yet). **Landed in M15** — see
  spec/04-memory-model-arc.md.
- **Panics stay unconditional and unrecoverable** — no `try`/`catch`
  ever, keeping #8's "no exceptions" rule intact. Pure documentation —
  `panic` was already exactly this from M11 onward, so no code changed;
  what's new is this being written down as a deliberate, permanent
  decision rather than an implicit gap. New builtin `exit(code: Int)` for
  controlled process termination, distinct from a panic — implemented as
  an internal `ExitSignal` control-flow exception, deliberately uncaught
  inside the interpreter (unlike `_Return`) so it unwinds past every
  function/loop/`asyncio.TaskGroup` boundary up to the CLI, which uses it
  as the real process exit code; rejected inside `compute(pure)`.
  **Landed in M16** — see spec/07-error-handling.md.
- **Sized integers**: `Int8/16/32/64`, `UInt8/16/32/64`. Adjusted from the
  original sketch: `Int` is **not** an alias for `Int64` — aliasing them
  would have meant overflow-checking every existing arithmetic operation
  in the language, a sweeping change disproportionate to this milestone's
  goal; `Int` stays exactly the ordinary, unsized default it always was.
  Type-erased at runtime (same pattern as M6b's generics, zero
  interpreter changes). "Overflow panics by default everywhere" landed as
  a **static-only** check — an out-of-range literal in a sized-int
  `let`/`var` is a compile error, and two different sized types can't
  implicitly mix in arithmetic — not runtime-checked arithmetic (would
  need sized ints to carry their width at runtime, out of scope here).
  **Landed in M17** — see spec/03-types-and-inference.md.
- **FFI**: `extern def sqrt(x: Float) -> Float from "libm"`. Parse +
  validate only until Phase C has native codegen (same scope cut as
  `compute(gpu)` in M9) — a call type-checks through the ordinary
  `FunctionType` path with zero new checker logic, but calling one at
  runtime is a deliberate error (not a silent no-op — `extern` has no
  Omni body to fall back to running, unlike `compute(gpu)`). **Landed in
  M18** — see spec/11-ffi.md. This was the last Phase A2 gating item;
  Phase B resumes at `types.om` next.

## 17. `and`/`or` keyword synonyms; `in` membership operator; `is` excluded
Raised directly against the language's stated approachability goal —
Python-level readability for developers "from any major," without
giving up Rust/C++-level performance. Three decisions, made after
checking what each would actually require/mean, not assumed:
- **`and`/`or` are additive synonyms for `&&`/`||`** — both spellings
  stay valid permanently, this is not a deprecation or a replacement.
  `TokenType.AND`/`TokenType.OR` already existed (produced only by the
  symbol forms); the parser only ever checks the token type, always
  building the same `BinaryExpr("&&"/"||", ...)` regardless of surface
  spelling — so this was a single keyword-table entry in `tokens.py`,
  zero downstream changes anywhere (parser/`infer.py`/`interpreter.py`/
  `llvm_codegen.py`/self-hosted `compiler/omnic/*.om` all operate on the
  token type or the `op` string, never the lexeme). Extends the same
  "developer's free choice" philosophy already applied to sized-integer
  opt-in and `compute()` intent hints, now to surface syntax too.
- **`in` is a new membership-test operator** (`x in collection`) —
  `Array<T>` (element membership), `Map<K,V>` (key membership, matching
  `has(m, k)`'s existing semantics exactly), `String` (substring test).
  Shares its token (`TokenType.IN`) with the pre-existing `for x in y`
  loop syntax without conflict — the for-loop's `in` is consumed at a
  fixed grammatical position right after the loop variable, never
  through general expression parsing, the same relationship Python's
  own grammar has between `for x in y` and `x in y` as an expression.
  Array membership uses `_equals` (not raw Python `==`), so `true in
  [0, 1, 2]` is correctly `false` — the same `True == 1` trap
  `omni_equals`/`_equals` already exist to avoid elsewhere. Map
  membership delegates to the existing `_map_has` directly, so `in` and
  `has()` agree exactly — **`_map_has` itself has a separate,
  pre-existing gap** (raw `key in dict`, not `_equals`-based) that this
  decision deliberately did not fix, only avoided compounding; a real,
  flagged, still-open item, not silently swept under. `is`/Phase B's
  self-hosted subset/Phase C's native codegen don't need `in` yet — see
  below and `docs/roadmap.md`.
- **`is` is deliberately excluded** — not deferred, not forgotten.
  Checked first: Omni has no reference-identity concept at all (`==` is
  always structural equality, by design, even for classes — no
  `id()`-equivalent exists to alias `is` to). Python's `is` means
  identity, not equality; aliasing Omni's `is` to `==` would teach
  exactly the Python developers this feature is meant to help the wrong
  thing about their own new language. Revisit only if/when Omni ever
  gets real reference-identity semantics as its own designed feature —
  not a spelling decision to make lightly.

## 18. Real encapsulation: `private` (class + trait) and `__init__` constructors
Raised directly: does Omni have true (Java-like) encapsulation? Checked
first, not assumed: it didn't — `export` (ADR #12) is *file*-level
visibility only, nothing hid a field/method *within* a class. Four
decisions, made in stages, each checked against the codebase rather
than assumed:

- **Class-member privacy**: `private` on a `ClassField`/method
  (`ast_nodes.py`) is public-by-default, opt-in (non-breaking — every
  pre-existing example/spec keeps working), scoped to **the class, not
  the file** (Java's model — a method comparing `self.x` to `other.x`,
  both this same class, can read `other`'s private fields too; the
  boundary is "this class," not "this instance"), enforced **statically
  only** — matching every other "real, not cosmetic" Omni guarantee
  (sized-integer overflow, `compute(pure)`), and matching how Java's own
  `private` actually works (no runtime check exists there either).
  `infer.py`'s `_member_type` — the single chokepoint every field/
  method access (reads, assignment targets, `.?` chaining) already
  flows through — is where this is enforced, keyed off a new
  `_current_class` context variable (set for the duration of a class's
  own method-body checking, mirroring the existing `_purity_boundary`/
  `_is_async_context` pattern exactly).
- **The construction problem**: the only way to build an instance was
  (and, for classes without a constructor, still is) class-literal
  syntax (`Player { name: "Aria", health: 100 }`), which needs every
  field supplied externally — a private field removes the only way to
  supply it. A `static def factory(...)` design was drafted first and
  **rejected** — real, ongoing boilerplate for the common case (every
  private-field class needing a hand-named method that just re-states
  the literal inside), and no single obvious idiom (different
  codebases would invent `create`/`new`/`of`/`make`). **Chosen instead,
  per direct request: `def __init__(...) { self.field = value }`**,
  adapted to Omni's own conventions rather than copied verbatim from
  Python — no explicit `self` parameter (matches every other Omni
  method; `self` is already implicit in the body), positional-only
  call arguments (matches every existing call site — no named-argument
  calling convention exists anywhere else in the language). Defining
  `__init__` disables class-literal construction for that class from
  outside it entirely — one construction path, not two that could
  disagree. Making this "as tight and secure as Java," not Python's
  version (which enforces nothing — a forgotten `self.x = ...` there
  just means `x` doesn't exist until it's read and crashes), required a
  real **definite-assignment check** (`infer.py`'s
  `_check_init_definite_assignment`): every declared field must be
  provably assigned on every path through `__init__` before it returns.
  Scoped **conservatively** (sound, not maximally precise) rather than
  attempting full precision: an `if`/`else` (both branches present)
  contributes the *intersection* of both branches' assigned-sets,
  excluding a branch that unconditionally `panic`s/`return`s/`exit`s
  (never falls through, so it needs nothing assigned);
  `while`/`for`/`match` bodies contribute **nothing** to the
  post-construct set at all — proving a loop runs at least once, or a
  match is exhaustive in a way that guarantees assignment, is real
  complexity not worth taking on for a first version; a developer
  needing loop/match-assigned fields assigns a placeholder before, or
  restructures. This is a real, deliberate limitation, not a silent gap
  — and it's the same conservative standard Java's own definite-
  assignment rules hold to in their own edge cases, not a weaker one.
- **Trait-level privacy**: `private` methods inside `trait { }` bodies
  are Java 9's interface-private-method pattern — a helper usable only
  by that trait's own other default methods, never part of the public
  contract a conforming class exposes. Implemented as simply as
  possible: a trait-private method is never merged into a conforming
  class's `class_methods` table at all (`_register_class_signature`),
  so it's unreachable via instance/external access without any new
  enforcement machinery — trait default bodies still aren't otherwise
  type-checked (unchanged existing scope cut). **`protected` was
  deliberately not added** — it means "visible to subclasses"
  everywhere it exists, and Omni has no subclasses (composition over
  inheritance, unchanged and unaffected by any of this); adding it would
  borrow a term with no real boundary behind it to encode.
- **Nested classes — a real, pre-existing bug found and fixed along the
  way, not assumed away**: asked directly whether Omni supports inner/
  outer classes and functions. Checked empirically: nested (inner)
  functions already worked correctly, including recursion — nothing to
  do there. Nested classes were **broken, not just unbuilt** — the
  parser already accepted `class Box { ... }` inside a function body,
  but `infer.py`'s class registration only ever scanned top-level
  statements, rejecting it as "unknown class" immediately. Testing the
  *interpreter* directly (bypassing the type checker) showed it already
  handled nested classes correctly — `_exec_ClassDecl` does real
  registration work every time it runs, not just once at the top level
  — so this was purely a type-checker gap, not a missing interpreter
  feature. Fixed with two explicit, narrower scope cuts rather than
  building full Java-style non-static inner classes (which hold an
  implicit `Outer.this` reference and have their own real ARC/memory-
  safety complexity — a reference-cycle risk the moment an outer
  instance also holds references to its inner instances — a
  substantially bigger, distinct future feature if ever wanted):
  1. **Order-sensitive, not hoisted.** Nested-class registration in
     `infer.py` happens only when its `ClassDecl` statement is actually
     reached during body-checking (`_check_ClassDecl`, mirroring the
     interpreter's own sequential behavior) — never hoisted the way
     top-level declarations are. Hoisting nested classes for
     type-checking while the interpreter stays order-sensitive would let
     a program type-check cleanly and then crash at runtime referencing
     a not-yet-defined class — exactly the kind of unsoundness this
     whole feature exists to avoid.
  2. **Flat, global namespace, unchanged.** A nested class registers
     into the exact same `self.classes`/`class_fields`/etc. top-level
     classes already use — two same-named nested classes in unrelated
     functions collide, exactly like two top-level classes sharing a
     name already do. A real scope-aware class registry (so nested
     `Box`es in unrelated functions don't collide) is a distinct, larger
     piece of infrastructure — variable environments already have a
     real scope chain for this; the class registry does not — named
     here as a deliberate limitation, not silently accepted.

Stays a Phase A (reference interpreter/type-checker) feature only —
`llvm_codegen.py` (Phase C, M19–M21) doesn't support classes at all yet,
so native codegen needed zero changes.

## 19. Stabilization pass: fixing known gaps before resuming native codegen

Explicit directive: Omni should be stable long-term (Java-style LTS) —
any known, worth-fixing problem should be fixed before more native-
codegen work (M23, user-defined functions/recursion, was fully designed
and paused for this reason). A full audit of every "deferred/scope cut/
known gap" marker across `docs/roadmap.md`, `docs/decisions.md`,
`spec/CHANGELOG.md`, and `interpreter/omnilang/*.py` separated real,
worth-fixing bugs from permanent design decisions (`is` excluded, sized-
int overflow unchecked, `compute(gpu/pure/unsafe)` inert, trait default-
method bodies unchecked, enums non-generic/`match`-as-statement — all
untouched) and unbuilt features. Fixed in this pass, each its own
checkpoint:

- **`_map_has`'s raw-equality gap (ADR #17), actually fixed.** Moved
  `_equals` out of `interpreter.py` into `values.py` as `equals()` (no
  behavior change) so `builtins.py` — which `interpreter.py` imports
  `_map_has` *from*, making the reverse import impossible — can use it
  too. `_map_has`/`_map_remove`/`_read_index`/`_assign_index` all now
  scan for a structural `equals()` match instead of raw `key in
  dict`/`dict[key]`. Concretely fixes a real, previously-reachable bug:
  `let m: Map<Any, String> = {}; m[1] = "x"; has(m, true)` used to
  wrongly return `true` (Python's raw dict treats `1` and `True` as the
  same key — `hash(True) == hash(1)` and `True == 1` — a manifestation
  of the exact "Python mistake" this language exists to avoid
  repeating); now correctly returns `false`, matching `equals()`'s
  `isinstance(left, bool) != isinstance(right, bool)` check used
  everywhere else (Array `in`, `==`).
  - **Named, narrow residual limitation, not silently swept under**: a
    *single* Map cannot hold both an `Int` key and a `Bool` key that
    are Python-equal (e.g. `1` and `true`) as two separate entries —
    inserting the second silently overwrites the first's value in the
    backing dict (`m[true] = ...` after `m[1] = ...` collides at the
    Python-storage level, before any `equals()`-based logic runs at
    all). This is a pre-existing limitation of using a raw Python
    `dict` as Map's backing representation, not something this fix
    introduced (verified: the old raw-dict code exhibited the identical
    collision) — fixing it properly means changing Map's internal
    storage representation, out of scope for this pass; only reachable
    via an explicitly heterogeneous `Map<Any, V>` mixing `Int` and
    `Bool` keys.
  - **Bonus, same-file, same-bug-class fix**: `_eval_MapLiteral` and
    `_assign_index` used to let an unhashable key (`Array`,
    `ClassInstance`, `EnumInstance` — none define `__hash__`) crash with
    a raw, unhandled Python `TypeError` instead of a clean Omni error —
    the same "internal exception leaks straight through" bug class
    already fixed three times this session for `RecursionError` (parser
    deep-nesting, ARC's `find_cycles`, the interpreter's own recursion
    limit). Now raises a clean `OmniRuntimeError: Map keys must be Int,
    Float, String, or Bool — got Array`.

- **S2 — `\$` escape for a literal `${` in string interpolation.**
  There was previously no way to write a literal `${` inside an Omni
  string at all — it was unconditionally read as the start of an
  interpolation. Added `"$": "$"` to `lexer.py`'s `_ESCAPES` table (the
  same table already handling `\n`/`\t`/`\r`/`\"`/`\\`). Needed no
  further special-casing: `_scan_string`'s interpolation check (`self
  ._peek() == "$" and self._peek(1) == "{"`) only fires on an
  *unconsumed* `$`, and the escape branch consumes the backslash and
  the `$` together in one iteration, so a `{` that follows is examined
  fresh on the next iteration as an ordinary character — `\${` can
  never trigger interpolation. `\$` alone (not followed by `{`) also
  now produces a literal `$`, consistent with every other escape.

- **S3 — native codegen's block-scoping gap, closed.** M20/M21's
  `self._vars` (a single flat `dict[str, ir.AllocaInstr]`) let a
  `let`/`var` declared inside an `if`/`while` body stay visible (and
  re-assignable) after the block ended — a named gap since M21,
  disagreeing with the type checker's own scoping. Replaced with
  `self._scopes: list[dict[str, ir.AllocaInstr]]`, pushed in
  `_lower_block` for every `{ ... }` and popped on exit (via
  `try`/`finally`, so early exit through `break`/`continue`/`return`
  still pops correctly), resolved innermost-to-outermost via a new
  `_lookup_var` — the same shape as `infer.py`'s own `TypeEnv`.
  `compile_program`'s own top-level body isn't wrapped in a `Block`
  node, so `main`'s scope (`self._scopes[0]`) is never popped, matching
  its always-top-level nature. Verified two ways: pytest cases proving
  codegen itself now rejects an out-of-scope reference (bypassing the
  type checker on purpose, the same pattern every other test in
  `test_llvm_codegen.py` already uses, so this proves codegen's own
  scoping rather than inheriting correctness from the type checker);
  and a real compiled binary (`var x = 1; if true { var x = 2; x = 99
  }; print(x)` → `1`, identical to `omni run` on the same source),
  confirming the inner `x` genuinely shadows rather than leaking into
  or overwriting the outer one.

- **S4 — Int/Int truncating division and modulo (a real soundness
  fix, not a style choice).** Found while auditing the compiler's own
  documented exclusions: `let x: Int = 7 / 2` type-checked as `Int`
  (`numeric_result()` in `types.py` types `Int op Int -> Int`
  uniformly for `+ - * / %`) but `interpreter.py` performed real Python
  true (float) division at runtime — `x` held `3.5`, a value that
  violated its own declared type. This was previously known and
  documented only as *why native codegen excludes `/`* (see the old
  NOTE in `llvm_codegen.py`), never evaluated as a fixable Phase-A bug
  in its own right — until this pass's explicit directive to fix
  anything worth fixing before resuming the compiler.

  **Decision: real C/Rust/Java-style truncating division for Int/Int**
  (`-7 / 2 == -3`, not Python's `//`'s `-4`, and not the old `/`'s
  `-3.5`), with `%` made truncating to match (remainder always has the
  same sign as the dividend, satisfying `a == (a/b)*b + a%b`
  throughout) — the alternative considered was retyping `Int/Int` as
  `Float` to match the old runtime behavior honestly instead of
  changing it, but truncating division is the standard convention
  across every systems language Omni is positioned against (C, Rust,
  Java), and — decisively — it's *exactly* what LLVM's own `sdiv`/
  `srem` instructions already do, so this single fix closes two gaps
  at once: the soundness bug, and native codegen's stated reason for
  excluding `/` and for `%`'s sign-convention mismatch. `%`'s old
  behavior (Python's floor-mod) already disagreed with `srem` for
  negative operands — now resolved the same way.

  Implemented via `_truncating_divmod` (`interpreter.py`) — pure
  integer arithmetic (`abs(a) // abs(b)`, sign-corrected), deliberately
  *not* `int(a / b)`: Omni's `Int` is unsized/arbitrary-precision, and
  a float round-trip would silently lose precision for values beyond a
  double's exact-integer range. Float operands are entirely unaffected
  — `numeric_result()`'s Int-widens-to-Float rule and real float `/`/
  `%` are unchanged. **This is a deliberate breaking runtime-semantics
  change** — audited every existing `examples/*.om`/test usage of `/`
  and `%` on two Ints; only one existing test (`test_try_unwraps_ok`)
  encoded the old float-division output and was updated. `llvm_codegen
  .py`'s `_ARITH_OPS` now maps `/` to `sdiv` directly (previously an
  unconditional `LLVMCodegenError`), with no further changes needed —
  the fix makes the two backends agree, rather than requiring codegen
  to special-case anything. Verified as a real compiled binary (a
  negative-operand `/`/`%` checkpoint program) byte-for-byte identical
  to `omni run` on the same source.

- **S5 — bidirectional container-literal type synthesis.** Previously
  flagged (during the self-hosted parser port, `spec/CHANGELOG.md`) as
  "worked around, not fixed — not worth the risk mid-Phase-B."
  `_synth_ArrayLiteral`/`_synth_MapLiteral` were purely bottom-up: a
  mixed-type literal was checked by unifying its own elements against
  *each other* first (`_unify_all`), which rejects a genuinely mixed
  literal even when a known expected type (e.g. an `Any`-typed slot)
  would trivially accept every element — `let m: Map<String, Any> =
  {"a": 1, "b": "text"}` used to raise a spurious "map values must all
  have the same type" error.

  Added a new, additive entry point, `_synth_with_expected(expr, env,
  expected)`, instead of threading an `expected` parameter through
  `_synth`'s own generic dispatch table (used by all ~44 expression
  kinds — the single most-traveled path in the checker, and exactly
  the risk that made this "not worth it mid-Phase-B" the first time).
  When `expected` is a fully concrete (no unbound generic `TypeVar`
  anywhere inside it — see `_contains_type_var`) `ArrayType`/`MapType`
  matching the literal's own shape, each element is checked against
  the corresponding expected inner type via `assignable()` instead of
  against its siblings; every other case (no expected type available,
  or `expected` is `None`/`AnyType`/still-generic) falls straight
  through to the unchanged, original bottom-up `_synth`.

  Wired up at every call site that already has a concrete expected
  type before synthesizing a value: `let`/`var` type annotations,
  `return` against the declared return type, call arguments (both
  `_synth_constructor_call` and ordinary `_synth_CallExpr`) against
  declared parameter types, and class-literal field initializers
  against declared field types. A real regression was caught and fixed
  during this rollout, not assumed away: passing an array literal to a
  *generic* function (`map_array([1, 2, 3], double)`, parameter type
  `Array<T>` with `T` still unbound at the call site) broke, because
  `assignable()` has no case for a bare `TypeVar` — `_contains_type_var`
  guards exactly this, deferring to the pre-existing `_unify_type_var`
  binding machinery whenever `expected` isn't concrete yet, unchanged
  from before this milestone.

  The old documented workaround (building a mixed-type map via indexed
  assignment into an empty `Any`-typed literal) still works unchanged
  as an alternate path — this fix adds a capability, it doesn't remove
  one. New end-to-end example: `examples/18_container_literal_inference
  .om`.

- **S6a — Float in native codegen: values, arithmetic, comparisons.**
  Float was entirely absent from `llvm_codegen.py` before this — no
  `f64` type usage anywhere. Added `_F64 = ir.DoubleType()`; `FloatLiteral`
  lowers to `ir.Constant(_F64, ...)`; variables need no changes (`alloca`
  is already generic over the value's LLVM type, including the S3 scope
  chain). `_lower_binary` now checks for a Float operand *before* its
  existing Int-only paths and dispatches to a new `_lower_float_binary`:
  arithmetic via `fadd`/`fsub`/`fmul`/`fdiv` (Float `/` is always real
  division — independent of S4's Int-only truncating `/`), ordered
  comparisons via `fcmp_ordered` (not `icmp_signed`) with the natural
  predicate mapping (`<`→`olt`, `>`→`ogt`, `<=`→`ole`, `>=`→`oge`,
  `==`→`oeq`, `!=`→`one`) — "ordered," not "unordered," since Omni
  defines no NaN-aware comparison semantics, the conservative default. A
  mixed Int/Float operand widens the Int side via `sitofp`, matching
  `numeric_result()`'s existing Int-widens-to-Float rule (`types.py`).
  `%` on two Floats stays explicitly unsupported (no `frem` yet) — a
  narrow, named scope cut. Float *printing* stays unsupported (its own
  milestone, S6b) — `print`/`println` of a Float still raises
  `LLVMCodegenError`, unchanged. Verified as a real compiled binary: a
  mixed Int/Float arithmetic-into-a-comparison-into-an-`if`-branch
  checkpoint program, byte-for-byte identical to `omni run` on the same
  source (the furthest such a check can go without S6b's print support).

- **S6b — Float print formatting, matching Python's `str(float)`
  exactly.** `printf("%g", ...)` alone can't do this: it doesn't force
  a trailing `.0` on whole numbers, and — the specific failure mode
  found empirically during implementation — its fixed-vs-scientific
  choice is driven by precision vs. exponent, not by the value's
  actual magnitude the way Python's own repr is (`%g` at low precision
  renders `100.0` as `"1e+02"`, which round-trips via `strtod` but
  isn't what Python prints).

  `_print_float` instead: (1) computes `|value|` via a new `fabs`
  extern and picks between two new format-string constants, `"%.*f"`
  or `"%.*e"`, based on whether the magnitude falls in Python's own
  fixed-notation range (`0`, or `1e-4 <= |value| < 1e16`) — verified
  empirically that C's `%e` output on this platform's libc already
  matches Python's scientific notation byte-for-byte (2-digit-minimum
  zero-padded exponent, explicit sign, no mantissa trailing zeros), so
  no reformatting of the scientific case is needed, only the format
  *choice*; (2) searches increasing precision (0 up to 25, a generous
  ceiling above the real worst case — see `_FLOAT_FORMAT_MAX_PRECISION`
  's own comment) via two new externs, `snprintf` (the attempt) and
  `strtod` (parsing it back), stopping at the first exact `fcmp oeq`
  round-trip against the original value — 17 significant digits is a
  mathematical guarantee of round-tripping for `f64`, so this always
  terminates well under the ceiling; (3) via a new `strpbrk` extern,
  appends `.0` when the result contains none of `.`, `e`, `E`, `n`,
  `i` — the last two specifically to catch `nan`/`inf`/`-inf`, which
  must print bare, not `"nan.0"`; verified no ordinary finite `%f`/`%e`
  output ever contains `n`/`i`, so this is a safe, sufficient
  discriminator without a separate special-value branch. `inf`/`-inf`/
  `nan`'s exact lowercase spelling was verified to match Python's own
  on this platform's (macOS libSystem) libc, the specific edge case
  flagged as worth checking, not assumed, when this milestone was
  first scoped.

  Verified against a broad, diverse value spread — both fixed/
  scientific boundary cases, an irrational quotient (`1.0 / 3.0`,
  needing all 17 significant digits), whole numbers, `0.0`, `-0.0`
  (verified via a hand-built AST, since neither Omni's lexer nor native
  codegen's still-missing `UnaryExpr` support can construct a literal
  `-0.0` from source), and `inf`/`-inf`/`nan` — as a real compiled
  binary, byte-for-byte identical to both Python's own `str(float)` and
  `omni run` on the same source. This closes out the stabilization
  pass: every item scoped in at its start (S1-S6) is now landed.

## 20. M23 — user-defined functions + recursion in native codegen

Resumed after the stabilization pass (ADR #19) closed out. Two real
design questions were checked empirically before assuming anything
(the same discipline every milestone in this file holds to):

- **Does native code need to require a value-returning function to
  provably return on every path, even though the interpreter doesn't?**
  Yes — confirmed the interpreter's own behavior first: `def f(x: Int)
  -> Int { if x > 0 { return 1 } }` type-checks cleanly and runs,
  returning `nil` on the fall-through path. Native code has no way to
  represent "nil" for an `i64`-typed function, so the backend
  **requires** provable termination — a deliberate, documented
  divergence, the same shape as `Int`'s `i64` width already carries.
  Cheap to check: `self.builder.block.is_terminated`, already
  maintained correctly by `_lower_if`/`_lower_while` for free.
- **Are function parameters mutable at runtime?** Yes — confirmed via
  `interpreter.py`: `call_env.define(param.name, arg, mutable=True)`,
  no `let`/`var` distinction for params. So each parameter needs its
  own `alloca`, not a bare SSA value, matching `let`/`var`.

**Design**: two-pass compilation (`_declare_function` registers every
top-level `FunctionDecl`'s signature into `self._functions` before any
body is defined; `_define_function` builds each body afterward) — this
alone is what makes forward references and self-/mutual recursion work
with zero special-casing, the same reason Phase A's own
interpreter/type-checker hoist function signatures before checking any
body. `main` compiles last, from whatever top-level statements aren't
`FunctionDecl`s. Each function gets a *fresh* top-level scope
(`self._scopes = [{}]`) — the natural evolution of ADR #19's S3 real
scope chain, replacing what was originally going to be "reset a flat
`self._vars` dict" before S3 existed. Only `Int`/`Bool`/`Float`
params/returns are supported (`_resolve_scalar_type`); calls to a
`self._functions` name become a real `call` instruction, arity-checked;
`return` lowers to `ret`/`ret void`; an Int argument/return value
flowing into a Float parameter/return type widens via `sitofp`
(`_coerce_to`, shared by both call-argument passing and `return`).

**Explicitly out of scope, each raising `LLVMCodegenError` cleanly**:
nested (inner) function declarations (need closure-capture semantics
this backend has no story for yet — confirmed nested functions already
work in Phase A's interpreter, including recursion, so this is a
codegen-only gap, not a language one), `async def` (needs a real native
task-scheduler runtime, already flagged in `docs/roadmap.md` as the
highest-risk future Phase C component), generic (`<T>`) functions (no
type-erasure-at-codegen story), and String/Array/Map/class params or
returns (no general-value representation for these in this backend
yet). `compute(...)` modifiers are ignored entirely, matching every
other construct's handling of them.

**A real, previously-undiscovered runtime bug, found and fixed along
the way**: verifying M23's Float-parameter support against `omni run`
(the established bar for every checkpoint) surfaced a genuine
divergence — `def widenReturn(n: Int) -> Float { return n }` printed
`7.0` from the compiled binary but `7` from `omni run`. The interpreter
never actually performed the Int-to-Float runtime conversion its own
static types promise (`assignable()` in types.py allows Int to widen
into a declared Float slot, but nothing ever called `float(value)`) —
confirmed this is a *general*, not function-specific, gap: `let x:
Float = 5` also printed `5`, not `5.0`. The same bug class as ADR #19's
S4 (a static type promise not honored at runtime), just for widening
instead of division. Fixed via a new `_coerce_int_to_declared_float`
helper (`interpreter.py`), applied at the same narrow set of sites S4
touched: `let`/`var` type annotations and function/constructor/method
parameter binding and return values — native codegen's new, honest
`sitofp` widening is what surfaced this, and now leads; the
interpreter was brought in line with it, not the reverse.

**A related, broader gap, confirmed here and closed immediately after**
(see the follow-up entry below, done before starting M24): `Array<Float>`
elements and class `Float` fields had the identical problem (`let xs:
Array<Float> = [1, 2, 3]` printed `[1, 2, 3]`, not `[1.0, 2.0, 3.0]`).
Rather than the full expected-type threading `infer.py` gained for
container literals in ADR #19's S5 (ported to runtime evaluation would
be a distinct, larger piece of work), `_coerce_int_to_declared_float`
itself was generalized to recurse into `Array<T>`/`Map<K, V>` — a much
smaller change that reaches every existing call site (let/var, params,
returns, and class fields) for free, with no new call sites needed.

**Verification**: real-binary checkpoints (self-recursion via
factorial; forward-referenced mutual recursion via `isEven`/`isOdd`,
declared in that order so the forward reference is genuine; a void
helper function; Int-to-Float widening at both a call site and a
return site), each compiled via a real system linker, run natively,
and diffed byte-for-byte against `omni run` on the same source —
identical throughout, including after the widening fix. New tests in
`test_llvm_codegen.py` (function signatures, recursion, every explicit
scope cut, arity checking, widening) and `test_interpreter.py` (the
widening fix, at each of its four sites).

## 21. Closing ADR #20's Array/Map/class-field Float-widening follow-up

Done immediately after M23, before starting M24 — small, well-scoped,
already fully understood from ADR #20's own investigation, so fixed
directly rather than left open. `_coerce_int_to_declared_float`
(`interpreter.py`) was generalized to recurse into `Array<T>`/`Map<K,
V>` type expressions: when the declared element/key/value type is
`Float`, each element is coerced the same way a bare `let`/`var`/
parameter/return already was. This reaches every existing call site —
`let`/`var` annotations, function/constructor/method parameters and
returns, and (new) class-literal field construction — automatically,
since they all already route through this one shared helper; no new
call sites were needed for the container case.

Two call sites *were* newly added, for a case ADR #20 didn't originally
name: `self.x = value` field **reassignment** (`_eval_AssignExpr`'s
`MemberExpr` branch) had the identical gap as class-literal
*construction* — found while implementing this fix, not assumed. Left
unfixed, `Point { x: 5 }.x` would correctly read `5.0` but a later
`p.x = 5` would silently regress back to holding a bare `Int` — an
inconsistent, confusing half-fix. A new `_field_type_annotation`
helper (mirroring the existing `_field_kind`, which already looks up a
field by name for `weak`/`unowned` handling) backs both the
construction and reassignment sites.

Verified against every case: `Array<Float>` and `Array<Array<Float>>`
(nested) elements, `Map<String, Float>` values, class Float fields at
both construction and reassignment, and — as a regression guard —
confirmed `Array<Int>`/other non-Float declared types are completely
unaffected (the coercion is a no-op whenever the declared type isn't
`Float` or doesn't contain one). 8 new tests in `test_interpreter.py`.

## 22. M24a — String as a real value in native codegen

Prioritized first among native codegen's remaining language-coverage
gaps (a dedicated planning pass ranked String → Array/Map → Classes/ARC
→ for-loops → enums/match → generics → extern/FFI → async, confirmed
with the user): a full inventory found only 3 of 18 example programs
would compile via `omni build` at all, and String — able to appear only
as a *direct literal argument to `print`/`println`*, never a variable,
parameter, return value, or comparison operand — was the single most
foundational gap (error/panic messages, class field printing, and
string interpolation all need it as a real value first).

The representation was already right: a literal already lowered to an
`i8*` (a GEP into a global constant) via `_string_constant`, used
exclusively by `print`'s own special-cased inline-literal path. The
actual gap was structural — nothing else ever routed a `StringLiteral`
through general expression lowering. Fixed by adding a `StringLiteral`
case to `_lower_expr` (returns `self._string_constant(expr.value)`)
and removing `print`'s old special case as redundant rather than
leaving two parallel paths to the same string constant.

`+` needed real concatenation (`malloc` sized to `strlen(left) +
strlen(right) + 1`, then `strcpy`+`strcat`) since the result length
isn't known at compile time; `==`/`!=` needed `strcmp`-based content
comparison, not `icmp eq i8*, i8*` (which compares addresses, not the
interpreter's actual structural string equality — confirmed as the
right semantics by checking `_equals` in `values.py`, not assumed).
**Deliberate, named scope cut**: the concatenated buffer is never
freed — real memory management needs a real ownership story, which
this backend won't have until Classes/ARC (a later milestone in the
confirmed order) gives it one to hook into.

Renamed `_resolve_scalar_type`/`_LLVM_SCALAR_TYPES` to
`_resolve_value_type`/`_LLVM_VALUE_TYPES` while touching this code
anyway — a pointer isn't a "scalar" in the numeric sense, and fixing
the name now avoids compounding the misnomer once Array/Map join the
same table in a later milestone.

String interpolation (`"${expr}"`) is a deliberately separate
follow-up, M24b — it needs each non-String interpolated part
stringified first (reusing/generalizing the existing `_print_int`/
`_print_bool`/`_print_float` "format into a buffer" logic, which today
only ever prints that buffer directly) before concatenating everything
together — new machinery, not folded in here where it'd be rushed.

**Verification**: real-binary checkpoint (String `let`, concatenation
across three operands including inside a function that returns a
String, equality/inequality on both matching and non-matching
content, printing a String held in a variable) compiled via a real
system linker, run natively, byte-for-byte identical to `omni run` on
the same source — same bar as every prior milestone. New tests in
`test_llvm_codegen.py`; two M23-era tests (`String param/return is
explicitly unsupported`) were updated to verify the new capability
instead of the old limitation.

## 23. M24b — string interpolation in native codegen

The follow-up M24a's own write-up named. `"${expr}"` needed each
non-String interpolated part turned into a real `i8*` value before
concatenating everything together — printing directly (what
`_print_int`/`_print_bool`/`_print_float` already did) isn't the same
operation as producing a *value* usable in further concatenation.

Rather than writing separate "stringify" logic, each existing print
helper was split into a thin wrapper (unchanged: prints via `puts`/
`printf`) plus a new `_stringify_*` sibling that does the same
formatting work but returns the buffer instead of printing it —
`_stringify_float` in particular reuses `_print_float`'s entire
round-trip-search-based formatting machinery (the genuinely complex
part) completely unchanged, just swapping the final `puts(buf)` call
for `return buf`. Verified this refactor was behavior-preserving on
its own, before adding any new interpolation logic, by re-running the
full suite (still 665 passing) with no test changes needed.

A new `_stringify_value(value)` dispatches by the value's *LLVM* type
(`_I64`/`_I1`/`_F64`/`_I8_PTR`) to the right stringify helper (or
passes a String through unchanged) — this is what "supports the same
types as `print`" reduces to at the codegen level, so no separate
type-support table was needed. `_lower_interpolated_string` walks
`InterpolatedStringExpr`'s alternating literal/expression parts and
folds them left-to-right via a `_concat_strings` helper extracted from
M24a's own `+` implementation (which now calls it too, rather than
having two copies of the same concatenation logic) — no new multi-part
algorithm, reusing the two-operand primitive repeatedly. The same
M24a-established "buffer is never freed" scope cut applies to every
intermediate concatenation here as well, not just the final result.

**Verification**: real-binary checkpoint mixing literal segments with
String, Int, Float, and Bool interpolated parts — including inside a
function that builds and returns an interpolated String — compiled via
a real system linker, run natively, byte-for-byte identical to
`omni run` on the same source. New tests in `test_llvm_codegen.py`,
including one confirming that interpolating a still-unsupported
expression (an Array literal — arrays aren't lowerable in this backend
at all yet) fails cleanly rather than crashing or silently mishandling
it.

**A real bug, found (not guessed) by actually trying to compile a real
example program**, `examples/03_functions_and_control_flow.om`'s
`classify` (an `if`/`else if`/`else` where every branch `return`s):
wrongly rejected as "doesn't return on every path." `_lower_if` always
creates a `merge_block`; when both branches terminate, nothing ever
branches into it, leaving it empty — and an empty block isn't itself
"terminated," even though it's genuinely unreachable dead code, not a
real fall-through. Fixed by emitting LLVM's `unreachable` (a real
terminator) into `merge_block` exactly when there's an `else` and both
branches terminated — correctly recurses through arbitrarily deep
`else if` chains, since a nested `_lower_if` call already leaves its
own merge block terminated the same way. Verified against `omni run`
(via the established `0 - n` workaround for the separate, pre-existing
`UnaryExpr` gap — `examples/03` still needs that fix too, unrelated to
this one, before it fully compiles). Two new tests: the fixed case, and
a regression guard confirming an if/else where only *one* branch
returns still correctly requires a later return (merge_block must stay
reachable, not unconditionally marked unreachable).

## 24. Stress-testing pass: global variables in native codegen

Per the explicit directive to stress-test for long-term stability, a
batch of complex, realistic checkpoint programs (many functions,
mutual recursion, deep nesting, short-circuit evaluation with real
function-call operands) were compiled and diffed against `omni run`.
One of them — using a module-level accumulator variable mutated from
inside functions, an extremely ordinary pattern (counters, loggers,
config, caches) — surfaced a real, significant gap: a function
referencing *any* top-level `let`/`var` unconditionally raised
"doesn't support this use of X yet." This wasn't a hypothetical edge
case: it's ordinary Omni semantics (every top-level function's closure
chains up to the global environment — confirmed directly against
`interpreter.py`, not assumed) that M23's fresh-per-function-scope
design (ADR #20) simply had no way to represent — M23's own checkpoint
programs never happened to reference anything outside a function's own
parameters, so this slipped through untested until now.

**Fix**: a new `_declare_globals` pass, run before any function is
declared/defined, promotes every *directly* top-level (not nested
inside an `if`/`while`/block — matching how `interpreter.py`'s own
`self.globals` only ever holds directly-top-level bindings, since a
nested block gets its own child `Environment`) `let`/`var` whose
initializer is a literal (`Int`/`Float`/`Bool`/`String`) into a real
`ir.GlobalVariable`, unconditionally — simpler than first detecting
which ones are actually referenced by some function, and an
unreferenced global costs a few unused bytes, not correctness.
`_lookup_var` now falls back to `self._globals` once local scopes are
exhausted (an `ir.GlobalVariable` supports `load`/`store` identically
to an `ir.AllocaInstr`, so no caller needed to change). `_lower_let_or
_var` skips re-declaring a statement that's already been promoted —
checked by the *exact statement object* (`id(stmt)`), not by name, so
a *nested* declaration that happens to reuse a global's name (a
legitimate shadow) still gets its own real local `alloca` rather than
silently becoming a no-op — a real correctness trap the obvious
name-based check would have introduced, caught before landing, not
after.

A String literal used as a global's initializer needed a genuine LLVM
*constant expression* (`GlobalVariable.gep(...)`, no builder/basic
block required), not the existing instruction-form GEP
`_string_constant` already builds via `self.builder.gep(...)` (globals
are declared before any function's builder exists at all). Refactored
to share the underlying "get or create the string's global" logic
(`_get_or_create_string_global`) between the existing instruction-form
`_string_constant` and a new constant-form `_string_constant_static`.

**Deliberate, honestly-scoped remainder**: a *non-literal* top-level
initializer (e.g. `var x = someCall()`) referenced by a function still
raises the same error as before — now correctly scoped to exactly that
narrower remaining case, not silently left as a blanket limitation.

**A second, unrelated real bug**, found in the same pass by actually
compiling `examples/03_functions_and_control_flow.om`: `classify`, an
`if`/`else if`/`else` where every branch `return`s, was wrongly
rejected as not returning on every path. See the M24b docstring entry
above for the fix (`unreachable` in a fully-covered `merge_block`) —
recorded here too since both bugs were found in the same stress-
testing pass, for the same "actually compile real programs, don't
guess" reason.

**Verification**: real-binary checkpoint combining a global counter
mutated across multiple functions, short-circuit `&&` with real
function-call operands (confirming the RHS is genuinely skipped, now
meaningfully testable since real function calls exist — previously
only theoretically anticipated in M20's own docstring), and deep
nested block-scope shadowing — byte-for-byte identical to `omni run`.
6 new tests in `test_llvm_codegen.py`, including one specifically
proving the name-vs-identity shadowing distinction above.

## 25. Stress-testing pass: a real crash in the interpreter's Float-widening fix

Continuing the same stress-testing directive (ADR #24 covered native
codegen; this covers the reference interpreter). A program combining
closures with a function-returning-a-function signature (`def
makeAdder(base: Int) -> (Int) -> Int { ... }`, a real, ordinary Omni
pattern for building specialized callbacks) crashed with a raw Python
`AttributeError: 'FunctionTypeExpr' object has no attribute 'name'`
instead of running.

Root cause: `_coerce_int_to_declared_float` (added during M23/the
earlier Float-widening follow-up, ADR #20/#21) assumed every declared
type it might see was a plain `ast.TypeExpr` (`.name`/`.args`) and
read `.name` unconditionally. A function-typed annotation is a
*different* AST node, `FunctionTypeExpr` (`params`/`ret`, no `.name`
at all — see ast_nodes.py, added during the earlier stress-testing
pass for generic higher-order functions). Every prior test of the
widening fix happened to use plain scalar/container types, so this
combination — a function-typed *return annotation* flowing through
the exact same coercion call `_invoke_function_body` already makes for
every return value — was never exercised until now.

**Fix**: guard with `isinstance(type_expr, ast.TypeExpr)` before
touching `.name`; a function value is never itself something to
Float-widen, so treating any non-`TypeExpr` annotation as a no-op
(the same as the existing `type_expr is None` case) is always correct,
not just a crash-avoidance patch.

**Verification**: the exact failing program (closures returning
closures, higher-order `applyTwice`, independent counter closures each
correctly capturing their own state, nested closures inside a loop
each capturing a fresh per-iteration binding — confirmed no shared-
closure-state bug of the classic "loop variable capture" kind) now
runs correctly end to end. 1 new regression test in
`test_interpreter.py`. Full pytest suite: 678 passing.

---

## 26. M24c — unary operators and `exit` in native codegen

**Context**: `UnaryExpr` had *zero* support in the LLVM backend. The
symptom had been visible for milestones without being named as a gap:
every negative number in this repository's own native-codegen tests and
checkpoint programs is written `0 - x`, and `examples/14_exit_and_panic
_model.om` could not compile at all because of `!validate(n)`. It is
roughly fifteen lines of lowering, so it went first, before M25's much
larger build.

**Decision**: `-` lowers to `neg` on `i64` and `fneg` on `double`; `!`
lowers to `not_` on `i1`. Omni's `!` is defined only on `Bool`
(`interpreter.py`'s `_truthy` accepts nothing else), so a non-`Bool`
operand is already a type error the checker rejects before codegen
runs — codegen fails clearly rather than inventing a truthiness rule
the language doesn't have.

One non-obvious consequence had to be handled: the lexer has no
negative-number token, so `let x = -5` parses as a `UnaryExpr` wrapping
a *positive* `IntLiteral`. Without folding, ADR #24's
`_declare_globals` would no longer recognise it as a compile-time
constant and the variable would silently lose its global promotion —
turning a working program (a function reading a negative top-level
constant) back into "doesn't support this use of x yet." So
`_constant_initializer` folds `-` applied directly to a numeric
literal.

`exit(code)` landed in the same step — a one-line mapping onto libc's
own `exit`, declared `noreturn` so LLVM can drop the unreachable code
after it. Omni's `Int` is `i64` and libc's `exit` takes an `int`, so
the code is truncated to `i32`, which is the real width of a process
exit status on every supported platform anyway.

**Verification**: `examples/14_exit_and_panic_model.om` compiles and
its native stdout, stderr, and exit code all match `omni run` exactly.
A separate checkpoint covered negation of Int/Float variables, `!` on a
function result, double negation, and a negative constant read back
from a global. 8 new tests. 686 tests passing.

---

## 27. M25 — Array, Map, and `for` in native codegen

**Context**: with String done (ADR #22/#23), collections were the
single largest remaining blocker to compiling real Omni programs: only
3 of 18 example programs compiled natively, and nearly every realistic
program uses an Array or a Map. This is the milestone the confirmed
priority order (see `docs/roadmap.md`) put next.

`for` was deliberately folded in, against the original sequencing.
Arrays without iteration are a half-feature — `examples/04
_collections.om`, the natural checkpoint, needs `for n in numbers` and
`for n in 0..5` to compile at all — and range-`for` is a lowered
`while` over an `i64` induction variable, so it cost little next to the
container work it makes usable.

**Decision — a separate `llvm_runtime.py`**: `llvm_codegen.py` was
already 1244 lines, and M25 adds a large body of *generated IR helper
functions* (bounds-checked access, growth, hashing, probing, container
display). Those moved to a new lower layer holding the shared LLVM type
constants, `LLVMCodegenError`, and a `RuntimeHelpers` class that builds
and caches each helper on first request — the existing lazy-extern
pattern (`_puts()`, `_strcmp()`), applied to functions this backend
*defines* rather than imports. It never imports `llvm_codegen` (it only
receives a codegen instance), so there is no cycle; `llvm_codegen`
re-exports `LLVMCodegenError`, so every existing import still works.

Deliberately **not** a separate C runtime library. Keeping everything
as generated IR preserves `omni build`'s "one object file plus a `cc`
link" model with no new build inputs — which is exactly what the
toolchain-distribution section of `docs/roadmap.md` says this project
needs, and a C runtime would be one more thing to cross-compile and
ship per target.

The one real trap, handled up front: a helper can be requested in the
middle of lowering an expression, and building its body repositions the
codegen's `self.builder`. Every helper body is built inside a
`_building` context manager that saves and restores the builder, scope
chain, and loop stack. Getting this wrong would not fail loudly — it
would silently corrupt whatever function was mid-lowering.

**Decision — `Array<T>` as `%Array.<T>* = { i64 len, i64 cap, T* data }`**,
one monomorphized struct per element type. Elements are stored unboxed
and contiguous: this is Rust's `Vec<T>` layout, not Python's
list-of-pointers, so there is no per-element allocation, no pointer
chasing, and no dynamic dispatch. The handle callers pass around is a
pointer to the header, which is what gives Omni arrays the reference
semantics the reference interpreter already has (a shared Python list
aliases on assignment; `examples/04`'s own `mutable_scores` case
depends on it). Because `_resolve_value_type` recurses, nested
`Array<Array<Int>>` falls out with no extra work.

An array literal calls `omni.array.new.<T>(n)`, which allocates with
the elements left *uninitialized*, and then stores each element
directly — one allocation plus N stores, with no per-element push,
growth check, or bounds check. Growth on `push` doubles capacity, so N
pushes cost O(N) total reallocation, the same amortisation `Vec` uses.

**Decision — `Map<K, V>` as a real insertion-ordered hash table**, not
a linear-scan association list. This was an explicit fork put to the
user, who answered with a standing directive: always choose the design
that makes Omni as fast as or faster than Rust/C++ *and* safe, never
the one that is merely smaller to build. The shape is CPython's dict /
Swift's Dictionary: a compact, append-ordered `entries` array holding
the real key/value pairs, plus a separate open-addressed,
linear-probed `index` table of `i64` slots pointing into it. That buys
three things at once — O(1) average operations; insertion order
preserved for free, so printing, `keys`, `values`, and `for k in m` all
match the interpreter's ordering exactly; and a cache-friendly probe
that walks consecutive `i64`s rather than a linked chain.

Two details are easy to get subtly wrong and are worth recording.
First, `remove` writes a **tombstone**, not an empty marker: clearing
the slot outright would cut any probe chain running through it and
silently hide keys inserted after the removed one. Second, the
load-factor test counts `entry_len` — live entries *plus* tombstoned
ones — rather than the live count, because a probe stops only at a
genuinely empty slot, so it is the non-empty slot total that must stay
under two thirds. Rehashing compacts dead entries out of `entries`
while preserving the survivors' order, which is what reclaims
tombstones; without that, a long insert/remove cycle would degrade
every probe. Keys hash per monomorphized type: Fibonacci mixing plus an
xor-shift fold for Int/Bool (so that 0, 1, 2, … don't all land in
neighbouring slots), the bit pattern for Float, FNV-1a over the bytes
for String — content, never pointer identity, matching `values.equals`.

**Decision — bounds checks are not optional.** Every indexed read and
write on an Array is range-checked, a missing Map key panics, and `pop`
on an empty Array panics. Being safe out of the box is the point of the
language; the cost is a perfectly-predicted branch that LLVM's own
optimizer (already running at `opt=2`) hoists out of loops where it can
prove the range. Every failure routes through a shared `omni.panic`
helper, which uses POSIX `write(2, …)` rather than `fprintf(stderr, …)`
because the `stderr` FILE* global is spelled differently per platform
(`__stderrp` on macOS). Messages are assembled with the codegen's own
`build_message`/`_stringify_int`, so they match `interpreter.py`'s
wording character for character — which means native **stderr and exit
code** are diffable against `omni run`, not just stdout.

**Decision — `_declare_globals` now promotes every directly-top-level
`let`/`var`**, not only constant-initialized ones. A non-constant
initializer gets a zero-initialized global plus its real store emitted
in `main`, in original program order. This was forced by `let xs = [1,
2, 3]` at top level (an array literal is not an LLVM constant), and it
closes the "non-literal top-level initializer" gap that ADR #24 named
and left open. `_static_type_of` works out such a global's type without
lowering it, and is deliberately partial: anything it cannot type
simply is not promoted, so being conservative costs coverage, never
correctness. One divergence follows and is documented rather than
hidden — such a global reads zero until `main` reaches its declaration,
where the interpreter would instead report an undefined variable; that
only differs in an already-broken program.

**Also closed, while the runtime layer was fresh**: the container
operations String was still missing — `len(s)`, `s[i]` (a length-1
String, since Omni has no Char type; read-only, no slicing, exactly as
`_read_index` documents), and `sub in s` (substring matching via
`strstr`, the one case where `in` is not element-wise equality). And
the unlowerable-call error now names the callee: "doesn't support
'CallExpr' yet" said nothing about *which* call failed on a real
program.

**Named scope cuts** (recorded, not silently swept away):
- Containers are `malloc`'d and never freed — the same cut M24a took
  for concatenated strings, resolved at M26 when Classes/ARC gives this
  backend a real ownership story. Freeing them now would mean building
  ARC early and, given reference semantics, double-freeing real
  programs.
- `==` on two containers is **rejected**, not lowered. Both handles are
  pointers, so `icmp eq` would compare addresses and silently answer a
  different question than the interpreter's structural `equals` — the
  same trap M24a already had to avoid for Strings, which is why those
  compare through `strcmp`.
- `Array<Any>` needs a boxed dynamic value representation and belongs
  with generics; `map`/`filter`/`reduce` need function values and
  belong with closures.
- The panic path uses POSIX `write`, so Windows will need `_write` —
  tracked with the rest of the per-platform work in the
  toolchain-distribution section of `docs/roadmap.md`.

**Verification**: the checkpoint is `examples/04_collections.om`
compiling to a native binary whose output matches its `.expected` file
byte for byte. Native example coverage went from 3 of 18 to 7 of 18;
the remaining 11 all need classes, enums, generics, async, FFI, or
`Any`, each already sequenced as a later milestone.

Beyond that, four realistic hand-written programs were compiled and
diffed byte-for-byte against `omni run`: word-frequency counting with a
hand-written string splitter and selection sort; a sieve of
Eratosthenes plus a matrix multiply over `Array<Array<Int>>`; nested
containers mutated through aliases, Float widening into `Array<Float>`
and `Map<_, Float>`, arrays grown past capacity and popped back down;
and containers crossing function boundaries in both directions with
recursion and top-level globals. All identical, and **no bugs were
found** — the design held.

The hash table was specifically stressed where a small map would prove
nothing: 200 inserts (forcing several rehashes), 100 removals (filling
the index with tombstones), then 200 more inserts that must reuse them,
with every surviving key still findable and insertion order intact
throughout. Panic paths were diffed on stderr and exit code as well as
stdout.

On performance, the point of choosing the hash table: a workload of
200,000 map inserts, 200,000 map lookups, 500,000 array pushes and
500,000 iterations runs natively in about 0.04 s of user time. The
reference interpreter needs roughly 2.8 s to do one *hundredth* of the
same work — the compiled program is several thousand times faster on
identical output.

31 new tests across `test_llvm_codegen.py`. Full pytest suite: 719
passing.

---

## 28. M26a — classes, traits, and methods in native codegen

**Context**: next in the confirmed priority order after collections.
Classes are the last major *data* construct missing from the native
backend, and they gate `examples/05`, `examples/13`, `examples/17`, and
most realistic Omni programs.

**Decision — a class is `%Class.<Name>*`**, a pointer to its
heap-allocated field struct. The pointer handle is not an
implementation convenience; it is what gives instances the reference
semantics spec/05 requires, and `examples/05` checks it directly (`var
wounded = hero` must name the same instance). Identified struct types
are created opaque in one pass and their bodies filled in a second, so
a field may name another class — or its own class, which terminates
because the field is a pointer.

Classes and traits are hoisted into a single flat namespace by
`_collect_declarations`, which walks into function bodies, blocks,
loops, and `if` branches. That mirrors `interpreter.py`'s own hoisting
and spec/03's statement that nested classes share the flat namespace
top-level classes use. A nested `ClassDecl` reaching `_lower_stmt` is
correctly a no-op — it is a declaration, not an executable statement.

**Decision — method dispatch is fully static, and there is no vtable.**
`_resolve_method` picks the class's own method first, then the
conformed trait's default, exactly as the interpreter's does. Omni
composes rather than inherits: there is no subtype whose method could
override this one at runtime, so the resolution that is a *dynamic*
problem in Java or C++ is a *compile-time* lookup here. Every method
call lowers to a direct `call`. This is the single biggest performance
consequence of the language's composition-over-inheritance choice, and
it falls out for free.

A trait default is therefore compiled once **per conforming class**
rather than shared: `self` has a concrete type inside it, so each class
gets its own monomorphized copy and the call stays direct. That trades
a little code size for no indirection anywhere, which is the right side
of that trade for this language.

**Decision — `__init__` returns the instance it initialized.** The
alternative (allocate at the call site, then call a void constructor)
repeats the allocate-then-call dance at every use. Making the
constructor's LLVM signature return `%Class.X*` keeps `Player(...)` a
single call. One consequence had to be handled explicitly: a bare early
`return` inside a constructor body must emit `ret self`, not `ret
void`, which would be invalid IR — tracked with an
`_init_self_slot` that `_lower_return` checks first.

**Decision — `==` on instances is structural**, generated per class as
a field-by-field comparison that recurses into instance-typed fields.
Never a pointer comparison: `values.equals` compares the field mapping,
and `examples/05` prints `hero == Player { ... }` expecting a field
comparison whose answer is `false` only because a field actually
differs. This is the same trap M24a had to avoid for Strings (hence
`strcmp`) and M25 for containers (hence rejecting container `==`
outright rather than lowering it wrong). A class holding a container
field cannot be compared yet and says so, rather than comparing
something else.

`private` needs no codegen work at all — the type checker already
enforces the class-not-instance boundary, so codegen would only be
re-deriving a decision already made.

**Verification**: `examples/05_classes_and_traits.om` and
`examples/17_encapsulation.om` — real, pre-existing programs covering
traits with defaults, reference semantics, structural equality, private
fields, a trait-private helper, `__init__`, and a nested class — both
compile natively and match their `.expected` files byte for byte.
Native example coverage went from 7 of 18 to **9 of 18**.

A separate hand-written checkpoint was compiled and diffed
byte-for-byte against `omni run`: field reads and writes, methods
returning new instances and mutating in place, aliasing, structural
equality including nested instances, trait defaults with a
trait-private helper, constructors with early returns, instances stored
in both an Array and a Map, and a class declared inside a function. All
identical on the first native run. 12 new tests. Full pytest suite: 731
passing.

**Deliberately deferred, and named**: generic classes (need
monomorphization driven by real call sites); `weak`/`unowned` fields
(they are `Optional`-typed, so they need `Option<T>` in this backend
first); and ARC itself — see below.

**ARC is not implemented, and this is a named gap rather than an
oversight.** Class instances, arrays, maps, and concatenated strings
are all `malloc`'d and never freed. Correct reference counting needs
retain/release at every binding, reassignment, field store, container
insert, and scope exit, plus statement-level temporary cleanup — and
getting it subtly wrong produces use-after-free crashes rather than
mere leaks, which would be a serious regression for a language whose
whole selling point is being safe out of the box. It warrants its own
designed milestone (M26b) rather than being appended to this one. Worth
recording: the reference interpreter's own ARC is an opt-in
*simulation* (`--trace-arc`), so this gap affects memory usage, never
program output — which is why every checkpoint above still matches
`omni run` exactly.

---

## 29. M26b — real ARC in native codegen

**Context**: the native backend never freed anything. Class instances,
arrays, maps and concatenated strings were all `malloc`'d and leaked —
a carried-forward scope cut from both M25 and M26a, and the last thing
standing between the compiled backend and Omni's stated goal of being
as memory-efficient as Rust/C++. `spec/04-memory-model-arc.md` says
outright that the interpreter's `ArcSimulator` exists to validate these
rules "before Phase C has to implement them for real at the LLVM IR
level." This is that milestone.

Because the interpreter's ARC is opt-in and observation-only
(`--trace-arc`), this work **must not change any program's output**. A
leak and a use-after-free both pass an output diff, so the verification
bar had to be different in kind — see below.

**Decision — one object header, placed *behind* the payload.**

```
%omni.Header = type { i64 refcount, void (i8*)* destroy }
omni.alloc(payload_size, destroy) -> i8*   ; header at payload - 16
```

Putting the header behind rather than in front is the choice that made
this tractable rather than sprawling: every existing pointer type,
every `getelementptr` field index, and every libc call (`strlen`,
`strcmp`, `puts`) keeps working untouched, and `%Class.Point` stays
exactly the user's own fields with no index shifting anywhere. It is
also what will let strings join the same model unchanged in M26b-2.

`omni.retain`/`omni.release` are deliberately **type-erased** (`i8*`),
so the entire program shares one pair of them. All per-type knowledge
lives in the header's `destroy` function pointer — a minimal
vtable-for-destruction, and the only dynamic dispatch reference
counting actually needs. A class whose fields are all scalars shares
`omni.destroy.noop` instead of getting an empty destructor of its own.
An Array's `data` buffer and a Map's `entries`/`index` buffers are
owned outright by their header object and freed by its destructor, so
they need no refcount of their own.

**Decision — the simple, provably-correct ownership convention**,
before any optimisation:

- **Producers hand back +1**: class/array/map literals, constructor
  calls, function and method results, `pop`, `keys`/`values`.
- **Loads hand back +0**: identifier, field read, index, map get.
- **Every store into a slot retains**, taking the new value *before*
  releasing the old — so `x = x` and `a.f = a.f` cannot free the value
  between the two operations.
- **Every statement releases the temporaries it produced.** This is
  what reclaims `println(Point { x: 1, y: 1 })`, whose result is bound
  to nothing at all.
- **Scope exit releases every slot in it, then nulls it.** The nulling
  matters: a loop body reuses the very same entry-block slot each
  iteration, and without it the next iteration would release a value it
  had already given up.
- **`return` hands back at +1**, retaining first if the value was
  borrowed — the "+1 returned, no release" calling convention spec/04
  explicitly recommends for Phase C, rather than the simulator's
  release-then-re-retain blip.

Arguments are caller-owned (+0 to the callee), so a callee simply
retains its parameters into its own slots and releases them at exit —
that falls straight out of "every store into a slot retains", with no
special case. `__init__` is the one genuine exception: the caller
*transfers* the freshly allocated instance's +1 into it, and the
constructor hands that same reference straight back out, so its `self`
slot is neither retained on entry nor released at exit. Registering
both the allocation and the call result as owned temporaries would
double-count the identical reference.

**Decision — non-atomic refcounts, with the atomic switch recorded as
a hard prerequisite.** This backend is single-threaded: `async def` and
`spawn` are both rejected outright by `_declare_function`, so no second
thread can exist to race. A plain load/add/store is therefore both
correct and the fastest possible form — Rust's `Rc`, not `Arc`, and an
`atomicrmw` on every binding, field store and scope exit would be a
real per-operation cost paid to protect against something that cannot
happen yet. ADR #16 locks in that they *must* be atomic once Phase C
has real threads, and routing every refcount change through exactly two
functions is what keeps that a two-line change rather than an audit.
**This is recorded in `docs/roadmap.md` as a blocking prerequisite of
native threads/async — no thread support may land before it.**

**A pre-existing bug had to be fixed first, and it was a serious one.**
`alloca` was emitted into whatever block was being lowered, so one
inside a loop body allocated a fresh stack slot per iteration and the
stack grew without bound. A plain `while i < 2000000 { let x = i * 2
... }` — no classes, no containers, no ARC involved — segfaulted. This
had been latent since M20 and was found only because ARC's own
verification needed a long-running allocation loop. Every function now
gets an alloca-only `entry` block branching into a `body` block
(`_begin_function_body`), which is standard LLVM practice and also what
lets mem2reg promote those slots to registers. The two-block split is
necessary because `_alloca` and ordinary lowering both append as they
go; sharing one block would interleave them, and an alloca could even
land after a terminator.

**Verification.** Matching `omni run`'s output proves nothing here — a
program that leaks everything produces identical output — so three
independent checks were used:

1. **Nothing changed**: 741 tests passing; all 9 natively-compiling
   examples still byte-identical to their `.expected` files; all ten
   M24c/M25/M26a stress programs still diff clean against `omni run`.
2. **No double-free or use-after-free**: every stress program relinked
   with `cc -fsanitize=address` and run — clean. ASan interposes
   `malloc`/`free`, so it catches both even though the objects are
   uninstrumented.
3. **Memory is genuinely reclaimed**: macOS `leaks --atExit` reports
   **zero** leaked class instances, arrays or maps across every example
   and every stress program, and peak RSS stays flat — 614KB at one
   scale, 676KB with **ten times** the allocations. Constant memory in
   the number of allocations is the property that actually matters, and
   it is now asserted in the test suite rather than only measured once.

One real bug was found and fixed during this work by exactly that leak
check: `_begin_function_body` reset the ARC temporary list, and because
a runtime helper can be built in the middle of lowering a statement,
that silently discarded the enclosing statement's pending releases —
every allocation leaked, output unaffected. Nothing but `leaks` would
have caught it.

**Named, carried-forward gaps**: strings were the one remaining
unmanaged heap type — a concatenated or interpolated buffer was never
freed, and those were the only leaks `leaks` reported anywhere. Closed
by M26b-2, which joined them to this header model with an immortal
refcount on literal globals; see ADR #32. And reference *cycles* are not
collected, exactly as spec/04 describes — pure refcounting cannot.
`weak`/`unowned` are the answer and are Optional-typed, so they are
blocked on `Option<T>` landing in this backend (M26c); until then a
cycle leaks, the same as in the reference interpreter, which only ever
detected them. No retain/release elision or uniqueness analysis was
attempted: correct first, and LLVM already removes some redundant pairs
at `opt=2`.

---

## 30. Optimization, not obligation — and the concurrency model that follows

**Context**: a deliberate survey of the current literature against this
repository's own documents found that the architecture needed to reach
Omni's stated goal — as simple as Python, as safe and efficient as or
more than Rust/C++ — was not deferred anywhere. It was **absent**. Two
findings dominated:

1. **There is no data-race-freedom design at all.** ADR #7 and
   spec/06 specify *structured* concurrency — task lifetimes, `Task<T>`,
   children cannot outlive their parent. Nothing anywhere specifies
   safety of *shared state*, because Phase A runs `asyncio`
   cooperatively on one thread and there is none. That is an accident of
   the implementation, not a property of the language: with real
   threads, shared mutable objects plus non-atomic refcounts race in
   both the program's data and the runtime's own metadata.
2. **There is no IR.** `TypeChecker.check_program()` returns `None` —
   every inferred type is discarded — and `llvm_codegen.py` walks the
   raw AST, re-deriving what it needs from LLVM value types
   (`_static_type_of` is a partial re-implementation of work the front
   end already did). Every optimization in the literature is a dataflow
   analysis over SSA; none is reachable from a tree walk.

### Decision 1 — the organizing principle

Rust's bargain is *prove it, or be rejected*. Python's is *never prove
anything*. Omni has been promising the outcomes of both without ever
stating the mechanism that reconciles them. It is now stated, in
spec/12 and in the README:

> **The compiler does the proving. Where the proof succeeds, Omni
> optimizes to Rust-class code. Where it fails, Omni falls back to a
> safe dynamic mechanism and keeps compiling — it never hands the
> obligation to the programmer.**

*Optimization, not obligation.* The corollary is a rule that decides
future arguments before they happen: **any design that makes a
program's correctness depend on the programmer having written an
annotation is wrong for Omni.**

That rule has immediate, concrete consequences, and they are not
cosmetic:

- `weak`/`unowned` must become **optimizations, not obligations**. ADR
  #29 defers cycle reclamation to them, which means today a leaked cycle
  is the programmer's fault for not annotating. A backup cycle collector
  is therefore not optional — see below.
- Capabilities and regions must be **inferred**, with a checked dynamic
  failure as the fallback, not a rejected program.
- Reference counting is the **fallback**, not the plan: elided where
  provably unnecessary, kept where not.
- Bounds checks are never traded away for speed; they are made *free*
  where they can be proved free.

Annotations remain, purely as an opt-in way to convert a dynamic check
into a static guarantee — exactly how type annotations already work
here, where inference is the default and writing a type is a choice.

### Decision 2 — the concurrency model is a deliberate hybrid

Presented with regions-and-behaviours (Verona/BoC) versus Pony-style
reference capabilities, the answer was to combine them. That is
principled rather than a compromise, because the two solve different
halves:

**Regions supply granularity.** A region is a group of objects reachable
from a single isolated sentinel, dominating everything live inside it.
That gives bulk ownership, O(1) bulk free, a per-region allocator, and
the single largest concurrency win available: **region-local objects
need no atomic reference counting at all**, because no other thread can
reach them.

**Capabilities supply the proof.** Pony defines them by what they
*deny* rather than permit, which yields one crisp criterion: a reference
is safely sendable exactly when its local and global deny properties
coincide. That is a sentence that fits in a compiler error.

**Omni's lattice is four capabilities** — `iso` (unique region entry
point, affine), `imm` (deeply immutable, freely shareable), `mut`
(mutable within one region), `cown` (opaque owner handle) — rather than
Pony's six, because regions absorb the distinctions Pony needs `ref`,
`box` and `trn` for. `ref`/`box` collapse into `mut` plus region
membership; `trn` is subsumed by "build inside a region, then freeze the
region to `imm`".

**What makes it Omni's rather than a port** is Decision 1 applied:
capabilities are *inferred*, never required; where inference cannot
prove isolation the compiler emits a **dynamic region check** with an
explainable failure instead of rejecting the program — the approach
validated at PLDI 2025 by retrofitting dynamic region ownership onto
Python itself, with CPython maintainers as co-authors; and `async`,
`await` and `spawn` keep their current spelling and meaning. A beginner
never meets a capability. An expert can write one down to turn a dynamic
check into a static guarantee.

### Decision 3 — a typed, ownership-annotated IR is a prerequisite

**OmniIR**, an SSA IR with types preserved from the front end and
explicit `dup`/`drop` operations, is added between the type checker and
`llvm_codegen.py`. Ownership must be a first-class property of the IR
before it can be optimized — this is exactly why Swift has SIL/OSSA.
Introducing it must change nothing observable: same output, same
diagnostics, same tests.

### Decision 4 — nothing performance-related ships without a number

Correctness here is verified rigorously (byte-identical output against
`omni run`, AddressSanitizer, `leaks`). Performance is currently *not
measured at all*, which makes "as fast as Rust" unfalsifiable. A
benchmark suite with tracked metrics — RC operations per allocation,
allocations/sec, peak RSS under churn, bounds checks executed vs.
emitted, ns/op — is built **first**, before any optimization, and every
subsequent optimization milestone records before-and-after numbers in
its own ADR.

### What this commits Omni to building

In dependency order, each its own milestone: benchmarks; OmniIR;
reference-count elision (Perceus ownership-passing with reuse analysis;
Lobster reports ~95% of RC operations removed at compile time, and Nim's
`--mm:arc` adopted that algorithm); escape analysis with stack
allocation and scalar replacement; a backup cycle collector
(Bacon–Rajan localized concurrent collection, plus SCC+union-find for
frozen immutable graphs); the written memory model; regions and
capabilities; biased reference counting (PACT 2018, ~7.3% throughput
over full-atomic while keeping immediate reclamation) for what remains
non-region-local; a message-passing allocator (snmalloc/mimalloc); and
data-layout work plus ABCD bounds-check elimination (~45% of dynamic
checks).

Full design, with the reasoning and the full reference list, is in
`spec/12-performance-and-concurrency-model.md`. The sequenced milestones
are in `docs/roadmap.md`.

**Deliberately not decided here**: whether the core calculus gets a
mechanized soundness proof. RustBelt/Iris is the precedent and found a
real data race in `Arc` that everyone believed correct, so the answer is
not "never" — but the near-term commitment is a written operational
semantics and memory model, which is the part that blocks threads.

---

## 31. D2 — OmniIR's shape: block arguments, a value-producing `dup`, and directly-constructed SSA

ADR #30 committed to building a typed, ownership-annotated IR. This
records the four decisions taken while building it, each of which was a
real fork rather than an obvious default.

### Decision 1 — block arguments instead of phi nodes

A `phi` says "my value depends on which predecessor jumped here", which
puts the *data* edge in the successor while the *control* edge lives in
the predecessor. The two have to be kept in step by hand, and inserting a
block splits every phi in its successors.

Block arguments put both on the same edge: a branch carries its values
with it, exactly like a call. Swift's SIL, MLIR and Cranelift all made
this choice for that reason alone. For Omni there is a second reason that
matters more: **ownership has to live somewhere**. A phi has no natural
place to record whether an incoming value arrived owned or borrowed,
whereas a block argument is an ordinary value with an ownership kind like
any other.

The cost is one invariant, enforced by the verifier: a `cond_br`'s two
targets must be distinct blocks. With phis, two edges from one branch to
one block are merely awkward; with block arguments they are ambiguous,
since there would be two argument lists for what reads as one edge.
Lowering never needs it — an `if` with two empty arms still gets two
distinct blocks that both branch to the join — so the invariant costs
nothing and removes a class of subtle breakage.

### Decision 2 — `dup` produces a value

The first cut modelled `dup` as OmniIR's equivalent of `retain`: take a
pointer, bump a counter, produce nothing. Writing the lowering showed
this cannot express the operation it exists for. Storing a *borrowed*
value into a field has to produce an owned reference, and with a void
`dup` there is no name for the +1 that was just created — so ownership
would have had to be a property of the runtime counter rather than of an
SSA value, and the verifier would have had nothing to follow.

`dup` therefore returns a new owned value, exactly as OSSA's
`copy_value` does. `%b = dup %a` says the function now holds two
references, one borrowed and one owned, and each has a name.

A consequence worth stating: **`dup` has no side effects and `drop`
does.** An unused `dup` is dead and may simply be deleted, which is the
most basic form of the elision D3 exists to perform. A `drop` can run a
destructor — arbitrary observable code — so removing one is never plain
dead-code elimination but always a deliberate ownership argument.

### Decision 3 — SSA constructed directly, not via stack slots

The conventional route is to give every local a stack slot, emit loads
and stores, and run `mem2reg`. LLVM does it that way because C can take
the address of a local, so some slots genuinely cannot be promoted.

Omni has no address-of operator, no reference parameters, and no closures
capturing by reference. A local's storage can never be observed by
anything but that local's name, so **every** local is promotable and the
memory round trip is pure waste — waste that would then have to be undone
before any Phase D analysis could see anything useful. SSA is therefore
built directly by Braun et al.'s algorithm (CC 2013), which produces
minimal SSA in one pass with no dominance frontiers and no promotion
step.

This is not a small property, and it is worth guarding: if Omni ever
gains closures that capture by reference, or `inout` parameters, this
decision has to be revisited rather than quietly extended.

### Decision 4 — the verifier checks ownership, not just structure

A verifier that only checked block structure and SSA dominance would have
been half the work and a fraction of the value. The rule it enforces
instead is that **every owned value is consumed exactly once on every
path**, which catches both a leak (never consumed) and a double free
(consumed twice in sequence).

The subtlety is that "consumed twice" is not a count. `if c { drop x }
else { drop x }` consumes `x` twice syntactically and is perfectly
correct, because the program takes one path or the other. Two sequential
drops are a double free. The difference is exactly whether one consuming
use *dominates* the other, which is why the check runs against the
dominator tree rather than a counter.

This exists because of a specific, remembered failure: M26b's worst bug
leaked every allocation in the program, produced byte-identical output,
and was found only because someone ran `leaks`. An ownership mistake is
invisible in program behaviour right up until it is a use-after-free.

### Decision 5 — a store into a slot borrows; only an initializer consumes

Writing the backend forced this one to be stated rather than assumed.
The first cut had every store consume its value: `field_store`,
`global_store`, `array_push`, `map_set` all took over the caller's +1.
That leaked every object pushed into a container, because the runtime
helpers those instructions lower to already take their *own* reference —
`array_push` retains, `array_set` and `map_set` retain the new value and
release the displaced one — so the IR and the runtime were each counting
the same reference once.

The fix was to make the IR describe what the runtime actually does. A
**store into a slot borrows**: the slot retains what it is given and
releases what it displaces, retaining before releasing so that `p.x =
p.x` cannot free the value in between. Only `class_new` and `array_init`
consume, because they *initialize* — there is no previous occupant to
release, and no reason to pay for a retain the caller already paid for.

Local variables are the exception that proves the rule: in SSA a local
is a value, not a slot, so there is no store instruction to put the
convention inside. The `dup` and the `drop` of the previous value are
emitted directly, and that visibility is exactly what makes the move
optimisation above fall out for free.

### What was delivered

All four steps. D2a (the checker keeps its results), D2b (the IR, its
printer, its verifier, its builder), D2c (AST -> OmniIR) and D2d
(OmniIR -> LLVM). Every binary Omni produces is now lowered from OmniIR.

Verification, unchanged from the project's standing bar: 812 tests green;
every example and benchmark compiled **both ways**, linked, run and
diffed, 15 of 15 byte-identical; `leaks --atExit` zero and ASan clean on
an ARC-heavy stress program whose output matches `omni run` byte for
byte; no benchmark counter regressions.

Three bugs were found by the differential harness rather than by
reasoning about the code: string constants materialized during phi
patching landed after a terminator; blocks were lowered in creation order
rather than reverse postorder, so a nested loop could use a value before
its definition; and `main` returned `i64` rather than C's `i32`, which is
invisible on x86-64 because the exit status is read from the low half of
the register. That last one is the argument for differential testing and
against trusting a green run: two of the three would have shipped.

**One thing is deliberately not done.** The AST tree walk still exists,
because ~100 tests assert on the LLVM text it returns and those
assertions pin details the IR path legitimately changed — stack slots
that are now SSA values, errors the checker now catches earlier. Until
they are migrated, the tree walk and `_static_type_of` stay. Recorded in
`docs/roadmap.md` as remaining D2d work rather than rushed at the end of
the milestone that made it obsolete.

---

## 32. M26b-2 — Strings join the ARC header model

**Context**: M26b gave class instances, arrays and maps a real reference
count and left one type out. A concatenated or interpolated String was a
bare `malloc` that nothing ever freed — the only thing `leaks` still
reported anywhere, and the gap the DSA stress programs made impossible
to keep deferring: one of them leaked 325 buffers from a single
`render()`, and a `while` loop that appends to a string leaked one
buffer per iteration, unboundedly.

That is not a footnote against a slogan of "as safe and efficient as
Rust". Building a string in a loop is the most ordinary thing a beginner
writes.

### Decision 1 — the header goes behind the characters, as it does for every other object

A String stays exactly one `i8*` pointing at NUL-terminated bytes. What
changed is that those bytes always sit immediately after an
`%omni.Header`, whether they came from `omni.alloc` or from a literal
global emitted as `{ %omni.Header, [N x i8] }`.

This is the same header-behind-payload choice that made M26b tractable,
and it pays off the same way: `strlen`, `strcmp`, `strstr`, `puts` and
`printf("%s")` all keep working untouched, no pointer type changes, and
a String stays one word wide.

**Rejected: a fat pointer carrying its own length.** It is the faster
representation — Rust's `String` and `&str` both carry a length, and
Omni pays an O(n) `strlen` on every `len()` and every concatenation.
But it changes the representation of every String everywhere at once,
and it solves a *speed* problem while this milestone exists to solve a
*correctness* one. Recorded as its own future milestone rather than
smuggled in here, where it would have made the leak fix unreviewable.

### Decision 2 — literals are immortal by saturation, not by a checked flag

A literal lives in the data section for the whole run and must never be
freed, however unbalanced the counting around it gets. Two ways to say
that:

- **A checked immortal flag** — `if count == IMMORTAL: return` at the
  top of `retain` and `release`. Exact, and it lets literal globals stay
  `constant` in read-only memory.
- **Saturation** — start the count at 2^62 so `release` cannot reach
  zero. 2^62 releases at one per nanosecond is about 146 years.

**Chosen: saturation — and then measured, because ADR #30's Decision 4
says a performance argument is not a performance result.**

CPython's PEP 683 takes the *other* branch (an explicit bit check) and
reports the naive form costing about 2%. So the check was built here in
PEP 683's exact form — `IMMORTAL_BIT = 1 << 62`, marker
`(1<<62)|(1<<61)`, an early-out in both `omni.retain` and
`omni.release` — and the two variants were A/B timed on the same
machine, interleaved, minimum of 35 runs each:

| Benchmark | Saturation | Immortal check | Delta |
|---|---|---|---|
| `rc_churn` (22% of releases hit literals) | 109.21 ms | 110.25 ms | +0.95% |
| `word_frequency` (string-heavy, mostly heap strings) | 13.35 ms | 14.81 ms | **+10.91%** |

**Saturation wins, and the reason generalizes.** The check does not skip
the expensive part: the counter's cache line is loaded either way, and
what the early-out avoids is a subtract and a store into a line already
in L1. What it adds is a branch on the common path. Where a fifth of all
releases are on literals that is a wash; on ordinary string code it is a
10% loss. The only cost of saturation is that literal globals become
writable rather than `constant`.

That trade **flips** when refcounts become atomic (see the biased-RC
work in the roadmap): the skipped work becomes a contended atomic
read-modify-write on a line shared by every thread rather than a private
subtract, and the branch then pays for itself many times over. That —
cache-line invalidation, not literal handling — is PEP 683's actual
motivation. `IMMORTAL_REFCOUNT` in `llvm_runtime.py` is where the
decision is written down, next to the constant it governs, and
`docs/references.md` §1.3 holds the measurement.

**One thing to adopt when the check does land**: PEP 683 marks with the
top *two* bits and tests only the top one, so immortality survives
unmatched operations in either direction. Omni's count does drift —
`rc_churn` performs 800,000 unmatched releases on literals — so an
equality comparison against a fixed sentinel would be wrong. Test a bit,
never a value.

### Decision 3 — a string literal is trivial in OmniIR, though `String` is managed

`Const.ownership` stays `TRIVIAL` for a string literal. It is not an
oversight: an immortal value owes nothing and is owed nothing, so every
`dup` and `drop` around a literal is removable *by construction* rather
than by analysis. `let s = "hi"` costs exactly what it cost before
strings were counted at all — zero.

This is the same principle as ADR #30's: where the compiler can prove
the obligation is vacuous, it removes it rather than charging for it.

### Decision 4 — one predicate, not a string path

`is_managed` gained one clause, and that is most of the milestone. The
container runtime already asked it about element and key/value types, so
`Array<String>` and `Map<String, V>` began retaining and releasing their
contents with no string-specific code anywhere; so did class fields,
scope exits, and OmniIR's `_own_temporary`/`_as_owned`.

What genuinely needed writing was the string *builders*. `_concat_strings`
produces +1 and borrows its operands, and a new `fold_strings`
concatenates and then releases both — the step used by `array_str`,
`map_str`, `repr_value` and `build_message`, each of which had been
abandoning one buffer per element it rendered. `_stringify_int` and
`_stringify_float` moved from stack buffers to `omni.alloc`, because
their results are real String values that flow out and get released, and
releasing a stack pointer would read a header that isn't there.
`_print_float` keeps its stack buffer: printing a Float produces no
String value, so nothing owns anything and there is no reason to
allocate.

### What was delivered

Zero leaked bytes, on **both** lowering paths, across both DSA stress
programs, all nine natively-compiling examples, and a purpose-built
string-torture program (concatenation in a loop, interpolation of
classes and containers, `Array<String>`, `Map<String, Int>`, mutated
string fields, string indexing, string ordering, `s = s`). ASan clean.
Output byte-identical to `omni run` throughout. 9 new tests, **830
passing**.

**Two further leaks surfaced while verifying it**, neither
string-related and both pre-existing. Iterating a `Map` snapshots its
keys into a fresh Array that *nothing* released, on either path. And the
AST tree walk still had the early-`return`-out-of-a-`for` leak the IR
path had been fixed for during the stress pass. Both are now the loop
owning its iterable in a scope of its own — a scope `return` already
unwinds — and the Map case owns two things, the map and the snapshot
taken from it, which is the part the first fix missed.

Neither was found by reasoning. Both were found by running `leaks`
against a program small enough to read.

**The benchmark counters were re-baselined, deliberately.** Allocations
and RC operations rose sharply on string-heavy programs — `word_frequency`
went from 1,200 to 76,400 allocations — because string allocations now go
through `omni.alloc` and are *counted*, where before they were raw
`malloc`s invisible to the instrumentation and never freed. The honest
number is peak RSS, which fell **68%** (1,816KB -> 576KB). Wall time was
flat or better everywhere; `rc_churn` improved 18%.

One genuinely wasteful item is visible and worth naming rather than
smoothing over: `rc_churn` gained exactly 800,000 RC operations, one
release per destroyed instance whose `String` field holds a literal.
Those releases are no-ops on an immortal object. D3's elision removes
the `drop`-side half of that pattern; the destructor-side half needs
either Decision 2's immortal check or per-field static knowledge.

---

## 33. D2e — one cleanup stack, and a verifier rule that ends a bug class

**Context**: four separate leaks across three milestones had the same
shape. A `for` loop's iterable leaked on an early `return`; the same bug
again in the other backend; a `Map`'s key snapshot released on no path
at all; a statement temporary released where `break` never reaches. Each
was found by `leaks --atExit` on a program large enough to notice, each
was fixed locally, and each fix was a rediscovery of the same principle.

Four instances is not four bugs. It is one design defect: scope exits,
`return`, `break` and `continue` each carried their own idea of what to
release, and every one of them had to enumerate two different lists —
scope drops and statement temporaries — in the right order. The one that
got it wrong got it wrong silently, because a leak changes no output.

### Decision 1 — one stack, one primitive, no construct emits a `drop`

Swift SILGen's `CleanupManager` (lib/SILGen/Cleanup.h) is the reference,
and the part worth copying is not the data structure but the
**discipline**: a `CleanupsDepth` names "every cleanup above point N" as
a first-class thing, and `emitBranchAndCleanups` is the *only* way an
exit path releases anything.

Omni now has `_cleanups` (one stack), `_mark()` (a depth), and
`_emit_cleanups(depth)`. `return` unwinds to 0, `break`/`continue` to
the loop's recorded mark, scope exit to the scope's mark, statement end
to the statement's mark. Nothing else emits a `drop`.

Two details that are load-bearing:

- **It does not pop.** An early exit unwinds the scopes it is leaving,
  but the code that follows on the *other* path still needs those
  cleanups to exist. Truncation belongs to scope exit alone.
- **Claiming marks a cleanup dead rather than removing it**, so a depth
  handed out earlier keeps meaning what it meant. The previous `_claim`
  searched a list of lists and deleted from it, which is how a stale
  entry could be matched — already the site of one aliasing bug.

The one boundary that is not a lexical scope is the end of a
*statement*, which retires temporaries but not the scope cleanup a `let`
inside it just registered — `p` outlives the statement that declared it.
SILGen draws the same line, between a full-expression and a scope.

### Decision 2 — the verifier checks coverage, not just existence

The ownership check asked "does this owned value have a consumer?". That
is not the same question as "is it consumed on every path", and the gap
between them is precisely where all four leaks lived: a value dropped
after a loop *has* a consumer, and a `return` from inside the loop never
reaches it.

`_check_cleanup_coverage` walks the CFG forward from each definition and
reports two things:

- a path reaching a `ret` with the value still owned — the early-exit
  leak;
- a path arriving back at the defining block with the previous value
  still owned — the loop-carried temporary, which is the same bug with
  the loop on the outside.

`exit` and `panic` end the process rather than the function, so a value
outstanding at one of those is not reported: unwinding on the way out of
a process is work with no observer.

This is the same move the ownership check itself made, one level up. The
bug class goes from "found by `leaks`, if someone writes a program big
enough" to "rejected by the compiler, on any program at all".

### What was delivered

The refactor, the check — and **three more real bugs, all found by the
new check on its first run against existing code**:

1. **A `return` inside a statement leaked that statement's temporaries.**
   `if target in evens(n) { return true }` leaked the array the
   condition built: 4,000 of them, 1.15 MB, in a program whose output
   was byte-identical to `omni run`. This was the fifth instance of the
   original bug, still live after four fixes — which is the argument for
   Decision 1 in one sentence.
2. **A `while` condition leaked one allocation per iteration.** The
   header re-executes every iteration while the statement containing it
   ends once, so `while len(evens(4)) > i` released exactly one of the
   arrays it allocated. Conditions now close their own cleanup scope
   inside the header — sound because a condition's result is a `Bool`,
   which is never managed, so nothing it produced is still needed.
3. **`a && (2 in evens(n))` did not compile at all.** A short-circuit's
   right operand is evaluated conditionally, so its `drop` landed in the
   join block, which the definition does not dominate — malformed SSA
   rather than a leak. Same fix. **A capability gained, not only a leak
   closed**: that expression is now expressible.

Verification: `leaks --atExit` zero bytes on both stress programs, all
nine natively-compiling examples and every probe; ASan clean; output
byte-identical to `omni run` throughout; no benchmark counter changes.
9 new tests, **839 passing**.

Worth stating plainly, because it is the argument for doing this before
D3 rather than after: **the check found in one run what four milestones
of careful review and a growing test suite had not.** D3 moves
`dup`/`drop` placement, and every one of these paths is somewhere it
could get it wrong — now with a verifier watching instead of `leaks`.

---

## 34. M27 — fixing the leak bug class at its root

**Context**: ADR #33 removed the proximate cause of eight leaks — four
competing ideas of what to release — and the question that followed was
the right one: *should this have been fixed further down, in the
reference interpreter?* Yes, and for a sharper reason than "the
interpreter is the reference implementation".

Three findings, in order of depth.

**The invariant was never written down.** `spec/04`'s rules table was
*binding-centric*: `let`/`var`, parameter, `self`, loop variable,
reassignment, field overwrite, and "scope exit — release every value
**bound** in that scope". There was no rule for a value produced and
bound to nothing, and no statement of the coverage property. Every one of
the eight bugs was a temporary, a path that skipped a release, or a
region that ran a different number of times than its statement. **The
spec described the space where no bug occurred and was silent on the
space where all of them did.**

**The oracle was blind to the failure mode.** `ArcSimulator` tracked only
`ClassInstance`, and only values bound into an `Environment`. It gets
path coverage free from Python's `try/finally`, so it *cannot* leak the
way the backends leak — and it never modelled a temporary, so it could
not detect one either. Differential testing against `omni run` has caught
nearly every other bug in this project; for this class it could never
fire.

**Off macOS there was no leak coverage at all.** Every leak test was
`pytest.skip`ped without `leaks`, and Apple's ASan refuses
`detect_leaks=1`. A Linux or Windows run proved nothing about memory.

### Decision 1 — the spec states the invariant, and every layer names how it enforces it

spec/04 now carries the ownership convention as four rules, the missing
temporary row in the table, and:

> Every +1 reference is released exactly once on **every** path from its
> creation to the point where its function exits.

"Exactly once" prevents a double free and was always implied. "Every
path" prevents a leak, and was the missing half. Three corollaries are
stated because each is a bug that shipped: early exits release what they
unwind past; a region executing a different number of times than its
statement owns its own temporaries; a moved value has exactly one owner.

The spec also names *how* each layer enforces it — interpreter by
construction, OmniIR by verification, native binary by counting — because
"who checks this?" is the question whose absence let the invariant go
unstated for nineteen milestones.

### Decision 2 — the interpreter models the whole convention, including temporaries

`ArcSimulator` now tracks class instances, arrays and maps; a fresh value
starts at +1 owned by the executing statement; `Interpreter._exec` pushes
a frame and pops it in a **`finally`**, so `return`/`break`/`continue` —
which are exceptions — unwind through it. The interpreter is correct on
every path *for free*, which is precisely what a compiler cannot be and
why ADR #33 was needed.

**Strings are deliberately excluded.** Omni strings are Python `str`,
which CPython interns, so two equal literals share an `id()` and
identity-based accounting would be unsound rather than merely incomplete.
The bug class is type-independent, so this costs nothing for finding it.

Two things fell out of doing it properly:

- **`+1 returned, no release`** replaces the old release-then-re-retain
  simplification. spec/04 already called the real convention "worth
  adopting in Phase C"; the reason to adopt it now is not the cosmetic
  one it named (a spurious "deallocated" line) but that while the two
  models differed they could not be compared.
- **A destructor the model never had.** Class fields were retained at
  construction from M8 and *never released* — so in the simulation every
  instance with a managed field leaked one object. Invisible for
  nineteen milestones because nothing had ever asked what was still alive
  at the end. Found within minutes of asking.

### Decision 3 — the backend counts, and that is the portable oracle

`omni.alloc` is the only place a managed object is born and the dealloc
arm of `omni.release` the only place one dies, so a `free` counter
alongside D1's existing `alloc` makes **`alloc - free` the exact live
count at exit**. No sanitizer, no `leaks`, every platform — and *more*
precise than `leaks`, which sees libc's allocations too.

This is the piece that actually catches backend leaks, and it is why
Decision 2 alone would not have been enough: an interpreter-side oracle
validates the interpreter. It also sees leaks **below OmniIR**, which the
verifier structurally cannot — a runtime helper abandoning a buffer is
invisible to a check that only reads the IR.

Making it exact required **tearing down module-level globals at exit**,
in reverse declaration order (the order C++ uses for statics). Without
that, every program ends holding one live object per managed global —
which `leaks` does not report, since they are reachable from real roots,
but which would have forced the counter to carry a per-program fudge
factor. A leak counter that needs a fudge factor is not a leak counter.

### What was delivered, and what it caught

**The oracle was proven to fire before being trusted.** A check that has
never failed has not been tested: with `fold_strings`' releases reverted
in a scratch tree, the same program reported **799 live objects** against
**0** in the fixed tree — and that is a leak *below* OmniIR, which the
D2e verifier cannot see. The complementarity is demonstrated, not
asserted: reverting the D2e while-condition fix instead is caught by the
verifier at compile time, before the counter ever runs.

**It then found a real leak nothing else had.** `word_frequency` leaves
23,200 objects alive on the **AST tree-walk path** — `if w[i] == "o"` in
a loop releases the condition's temporary only on the iterations where
the body runs. That is the D2e bug class, still live in the deprecated
backend, which the IR path does not have. **Not patched**: patching a
path scheduled for deletion is the temporary fix. It is recorded here and
gives D2d a correctness justification it previously lacked — it is no
longer "delete dead code" but "delete a path with known memory bugs".

Verification: 880 tests passing (from 839). Every example and stress
program byte-identical to `omni run`, zero under macOS `leaks`, ASan
clean, `alloc == free` on both lowering paths, and **zero leaks under the
interpreter oracle for all 18 examples — including the nine the native
backend cannot compile at all**, whose memory behaviour nothing in this
project had ever checked.

Cost, measured rather than assumed: the interpreter is **+18% slower on
arithmetic-heavy code and +34% on allocation-heavy code**. Three
optimisations took it there from +54% — a flat temporary list with marks
instead of a list per statement, a `type(...) in <set>` pre-filter on the
per-expression hot path, and making the event log opt-in, since every
retain and release had been formatting a string whether or not anything
would read it. Not made optional; made cheaper.

---

## 35. Rejected — rewriting the toolchain in C

**Question asked**: would Omni be better if built in C from the ground up
rather than Python, and if so should that happen once the compiler is
complete, to improve Omni's safety and performance?

**Answer: no.** Recorded here rather than left open, because it is a
reasonable question that will be asked again, and because the reasoning
points at something that *is* worth doing.

### The premise doesn't hold

**A compiler's host language does not affect the safety or speed of the
programs it compiles.** Omni's output is native code from LLVM; a
compiler written in C emits byte-identical machine code to one written in
Python, given the same algorithms. What the host language actually
affects is compile *time*, distribution, and who can contribute.

### Compile time: measured, and Amdahl's law settles it

Per-phase timing of `stress/dsa.om` (414 lines) through the native
pipeline:

| Phase | Time | Share |
|---|---|---|
| AST -> OmniIR (Python) | 8.7 ms | 6.0% |
| verifier (Python) | 9.2 ms | 6.4% |
| OmniIR -> LLVM (Python) | 39.1 ms | 27.1% |
| LLVM module -> text (Python) | 17.8 ms | 12.3% |
| LLVM parse + verify (**C++**) | 4.5 ms | 3.1% |
| LLVM codegen (**C++**) | 65.0 ms | 45.1% |
| **Python total** | **74.8 ms** | **51.8%** |
| **already C++** | **69.5 ms** | **48.2%** |

Half the work is already in C++. A *perfect* rewrite of every Python line
into C therefore caps out near **2x** on total compile time — not the
order of magnitude the question implies.

And 15.4% of that total is a **self-inflicted text round-trip**: the
module is serialized to LLVM assembly and immediately re-parsed
(`str(module)` then `parse_assembly`). Building through llvmlite's
binding layer directly removes both phases with no change of host
language, for a larger win than rewriting the parser and type checker
combined.

### C specifically is the wrong choice for *this* language

Omni exists because C and C++ are memory-unsafe. A compiler is a large,
pointer-heavy, graph-manipulating program — precisely the shape where C
fails. Writing the toolchain of a memory-safety language in the least
memory-safe mainstream language is not merely ironic; it puts the
project's own thesis behind a codebase that cannot demonstrate it.

The precedents run the other way, decisively:

- **Go moved *from* C *to* Go in 1.5**, translating compiler and linker
  wholesale. Their stated reasons: a mixed-language toolchain costs
  "harder refactoring, more fragile boundaries... a steeper contributor
  path"; they had to maintain a custom C compiler just for the runtime;
  and Go is "easier to write (correctly) than C, easier to debug than C".
- **Rust** bootstrapped from OCaml and dropped it as soon as the
  Rust-in-Rust compiler could compile itself (2011).
- **Zig**, **Crystal**, **Nim**, **TypeScript** all followed the same
  arc, away from their bootstrap host toward themselves.

No modern language has moved *to* C.

### What the question is actually reaching for — and it is already the plan

The instinct is right: **Python should not be in the shipping toolchain
forever.** ADR #1 settled that years of milestones ago, and the answer
was self-hosting, not C. It is already partly built:

- `compiler/omnic/` — **3,844 lines of Omni, written in Omni.** Phase B
  is complete. It transpiles Omni to Python today.
- `interpreter/omnilang/` — 15,650 lines of Python, the Phase C native
  (LLVM) toolchain.

The two have not met yet, and that was deliberate: the Phase B section
records "don't let Phase B grow into 'also emit LLVM IR'", to keep
self-hosting correctness and codegen correctness as separable risks.
Joining them is the natural endpoint and is recorded as **Phase E**
below and in the roadmap.

Self-hosting beats a C rewrite on every axis the question cares about:
native speed (compiled by Omni's own backend), memory safety (Omni's ARC
and the M27 invariants, rather than manual `malloc`/`free`), one language
for contributors, and the strongest possible dogfooding — a compiler is
the most demanding Omni program that will ever exist.

**The Phase A Python interpreter stays regardless**, as ADR #1 requires:
not as a bootstrap stage to retire, but as the permanent differential
oracle that has caught nearly every real bug in this project.

---

## 36. D2d cleanup — deleting the second backend, and the soundness hole it was hiding

**Context**: D2d switched code generation onto OmniIR and left the AST
tree walk in place. Two things kept it alive: it was the other half of
the differential harness, and ~115 tests in `tests/test_llvm_codegen.py`
asserted on the LLVM text `LLVMCodegen.compile_program` returned. The
roadmap recorded the migration as "a considered pass over each
assertion", not a rename, and it was right to.

**Decision**: delete it — `compile_program`, `_static_type_of`, the
`via_ir` switch and 56 other methods, 1,672 lines in all.

**Why now, and why not sooner.** M27 measured the tree walk leaking
**23,200 objects** on `word_frequency`: `if w[i] == "o"` inside a loop
released the condition's temporary only on iterations where the body
ran. It was deliberately not patched, because patching a path scheduled
for deletion is the temporary fix. That left the project keeping a
*leakier* backend as a correctness oracle, which is backwards. The real
bar — a native binary whose stdout, stderr and exit status match
`omni run` byte for byte — never depended on the tree walk, and the
three leak oracles (IR verifier, native `alloc - free`, interpreter
`leak_report`) all outlive it.

**What the migration found, which is the actual argument for doing it.**

*A soundness hole, live since D2d.* The rule that a value-returning
function must return on every path existed **only in the tree walk**.
When OmniIR became the shipping path the rule left with it, and

```omni
def f(x: Int) -> Int { if x > 0 { return 1 } }
```

began compiling — to a fall-through marked `unreachable`. That is
undefined behaviour LLVM is entitled to optimise around; `f(0)` had no
defined meaning in a native build for the whole of D2d, D2e and M27.
Nothing caught it because the only test for the rule asserted on the
backend that still had it.

**The fix is in `infer.py`, not in either backend.** This is M27's lesson
applied without being re-learned: a rule that belongs to the language
does not belong to one of its implementations. `omni run` and
`omni build` now agree, and the interpreter never has to invent a nil for
a function declared to return an `Int`. Rust, Java, Go and C# reject the
same program. The analysis is conservative in the same places, and for
the same reasons, as the `__init__` definite-assignment analysis beside
it — with two exceptions worth stating:

- **`while true` with no `break` counts as not falling through**, Java's
  rule, so `loop { ... return ... }` stays writable.
- **An exhaustive `match` counts.** `_check_MatchStmt` already *rejects*
  a match over an enum, Option or Result that misses a variant and has
  no `else`, so an else-less match that reaches the every-path rule is
  exhaustive by construction. Without this, `examples/11`'s
  `match s { case Circle(r) => return ... }` — a shipped example — would
  have been rejected.

*Four diagnostics that had silently degraded.* Errors are user-facing
work product, and "as easy as Python" is not compatible with a compiler
that says `the native backend needs a concrete type here — 'Any' can't
be lowered yet` for three unrelated mistakes. Through OmniIR they had
collapsed into whatever the body happened to trip over first:

| program | tree walk said | OmniIR had degraded to | now |
|---|---|---|---|
| `async def f(...)` | "async def" | `cannot use a Int value where Task<Int> is expected` | names `async def` and that only `omni run` has the runtime |
| `def f<T>(x: T)` | "generic functions" | `doesn't support the type T yet` | names the function and that monomorphization isn't implemented |
| `let x = f()`, `f` void | "void function" | `'Any' can't be lowered yet` | `'f' is a void function — it returns no value` |
| `let xs = []` | "empty array literal" | `'Any' can't be lowered yet` | shows the annotation to write |

Reported at the declaration or the binding, where the mistake is,
rather than wherever `_llvm_type` first met a bare `Any` — which by
construction can say nothing about where it came from. **Fixing the
messages rather than weakening the assertions was the point**; a test
migration that lowers its bar to match a regression has migrated
nothing.

*And what the tests could no longer say.* Several asserted on stack
slots — `alloca i64`, `store i64`, `load i64` — because the tree walk
gave every `let`/`var` one: walking an AST, it could not tell a binding
from a mutable location. OmniIR builds SSA, so those assertions had no
referent. They were rewritten to state the stronger property that
replaced them (a local is a value, and an unread one costs *zero*
instructions, not one stack slot), not deleted. `test_every_alloca_
lives_in_the_entry_block` still tests a live invariant — the only
`alloca` left is `snprintf`'s Float buffer — so its sample program now
prints a Float in a loop.

**Also corrected: the benchmark harness was measuring two compilers.**
`_static_counts` still read `LLVMCodegen().compile_program`, so the
static call-site columns described the tree walk while every dynamic
counter beside them described the OmniIR binary. Pointed at the shipping
path, static retain sites fall by roughly half (`matrix` 8 -> 4,
`rc_churn` 7 -> 2, `word_frequency` 15 -> 7, `sieve` 1 -> 0) — not a
change, just the first correct measurement.

The baseline was also stale in the other direction: `matrix` and
`containers` sit above their recorded `rc_ops` because the baseline was
saved partway through M26b-2/D2e/M27, before strings became managed.
Re-recorded on a verified tree rather than carried as a phantom
regression. `matrix`'s extra op is one per loop-carried `var row = []`
re-store — precisely what D3's first two steps exist to elide.

**Consequences**: one backend, one path from source to object code, and
no second implementation to keep in step. The differential harness keeps
its important half (`omni run` vs the native binary) and loses only the
half that compared two of our own compilers to each other. 893 tests
pass; every example, benchmark and stress program is byte-identical to
`omni run`, `alloc == free`, and `leaks --atExit` is zero.

---

## 37. M28 — native `async`/`spawn`/`await`: LLVM coroutines, not a deferred-run scheduler

**Context**: `spec/06-concurrency.md` closes with "Phase C: native
scheduler (open risk) — deferred", and the roadmap calls it the
highest-risk component of that phase. `async def`, `spawn` and `await`
have worked in `omni run` since M10 on `asyncio.TaskGroup`; the native
backend rejects them outright. `examples/08_async_await.om` is one of
the nine examples that cannot be compiled at all.

**The tempting design, and why it is wrong.** Omni has no I/O — no
sleep, no sockets — so the only suspension point in the language is
`await` on a spawned task. That invites a scheduler with no coroutines
at all: keep a FIFO queue of unstarted tasks, and at each `await` drain
it, running each task *to completion*. No stack switching, no frame
allocation, no LLVM intrinsics.

It is observationally wrong, and a four-line program shows it:

```omni
async def child(tag: String) { println(tag) }
async def A() { let c = spawn child("a1")  println("A-mid")  await c  println("A-end") }
async def B() { let c = spawn child("b1")  println("B-mid")  await c  println("B-end") }
```

Spawning `A` and `B` and awaiting both prints, under `asyncio`:

    A-mid  B-mid  a1  b1  A-end  B-end

and under drain-to-completion:

    A-mid  a1  A-end  B-mid  b1  B-end

Because `A` must *suspend* at its `await` and let `B` reach its own
suspension point before either resumes. Run-to-completion cannot express
that, and the project's bar is byte-identical output against `omni run`
— not "close enough on the programs we tried". **A design that is
observably different from the reference implementation is the temporary
fix wearing a scheduler costume.**

**Decision**: every `async def` lowers to a real **stackless coroutine**
via LLVM's `llvm.coro.*` intrinsics, with a single-threaded FIFO
scheduler matching `asyncio`'s ready-queue order.

Stackless, not stackful (fibers with their own stacks and a
`swapcontext`-style switch), for the reasons that make this the faster
*and* the safer option — the only two grounds this project decides on:

- **A frame is exactly as big as the live state across the suspension**,
  heap-allocated once, sized by LLVM. A fiber pays a whole stack per
  task whether it needs it or not, and either wastes it or risks
  overflowing it.
- **No assembly, no per-platform context switch, no guard pages.**
  Resuming is an indirect call. This is portable by construction, which
  matters for a language whose leak oracles were made portable in M27
  precisely so CI could mean something off macOS.
- **It is the design Rust, Swift and C++20 all landed on**, through the
  same intrinsics. "As efficient as or more than Rust" is not served by
  picking the mechanism Rust rejected.
- **LLVM does the hard part.** `CoroSplit` computes the frame layout and
  generates the resume function. We emit the suspension points.

**De-risked with a binary, not with reasoning.** The open question was
whether `llvmlite` can lower coroutines at all — it exposes no
`add_coro_split_pass`, and an unlowered `llvm.coro.*` call links to a
symbol that does not exist. A minimal switched-resume coroutine was
written, run through `PassBuilder`'s module pipeline, emitted to an
object file, linked with `cc` and executed: it printed before and after
its suspension, exit status 0, with **zero `llvm.coro` intrinsics left
in the module** and `task.resume` generated. The highest-risk component
of Phase C is now a demonstrated capability.

Two facts that cost time and are worth writing down:

- The coroutine passes are in LLVM's **O0** pipeline, not only the
  optimising ones — verified at `speed_level` 0 and 1 alike. Async does
  not force an optimisation level on the rest of the language.
- **`llvm.coro.end` returns `void` in LLVM 22**, not the `i1` every
  tutorial and most of the LLVM documentation shows. The verifier's
  message for getting this wrong ("Intrinsic has incorrect return
  type!") names neither the expected type nor the argument, so it costs
  a bisect to find. llvmlite 0.48 bundles LLVM 22.1.8.

**M28a, landed here: the compiler runs an LLVM pass pipeline at all.**
It never has — `compile_to_object` went from `parse_assembly` straight
to `emit_object`. Coroutines make this non-optional, since the
intrinsics we emit are placeholders that `CoroSplit` replaces.

Deliberately at **O0**. Omni's own optimisations live in Phase D and
operate on OmniIR, where types and ownership are still visible; LLVM's
operate on a form that has forgotten both. Turning LLVM's optimiser on
now would make every Phase D measurement read a number LLVM had already
moved — the same class of mistake as D2d's benchmark harness measuring
one compiler's static counts against another's dynamic ones (ADR #36).
It goes up when there is a baseline to compare it against.

Verified: 893 tests still pass, every benchmark counter identical to the
digit, and every program still byte-identical to `omni run`.

**M28b, landed here: an `async def` is a coroutine.** The shape, and the
one part of it that is not obvious:

    entry:   promise = alloca T
             id      = coro.id(align, promise, null, null)
             frame   = omni.alloc(coro.size(), destroy.noop)
             handle  = coro.begin(id, frame)
    body:    ... store result -> promise ; br final
    final:   coro.suspend(none, isFinal = true)     <- the frame survives
    cleanup: omni.release(coro.free(id, handle))
    suspend: coro.end(handle, false, none) ; ret handle

**The final suspend is not optional.** Without it the coroutine runs
entry -> body -> cleanup -> suspend and frees its own frame *before*
returning, so the caller reads the promise out of memory that has
already gone back to the allocator. C++20 spells this `final_suspend`.
It is the reason a coroutine that never suspends still needs a suspend
point, and it was found by building the shape in raw LLVM and running
the binary — not by reasoning about the intrinsics.

**The frame is `omni.alloc`, not `malloc`.** It is a heap object with a
lifetime, and M27 made "every heap object is counted" the property the
portable leak oracle rests on: `alloc - free` at exit is the live count,
so a frame allocated behind the runtime's back would make that number a
lie. One header per task, in exchange for a coroutine that cannot leak
unnoticed.

OmniIR gained exactly one field, `Function.is_coroutine`, and
`return_type` stays the *plain* declared type. `Task<T>` describes what
a caller sees — which is what makes "forgot to await" an ordinary
assignability error rather than a bespoke diagnostic — while OmniIR
describes what the function computes. The handle-and-promise shape is
code generation's business.

`await` on a direct call lowers to the call, which is not a
simplification: a tree-walker has no mid-expression suspension, so a
directly called async function has already finished by the time `await`
sees it, and spec/06 says so normatively. Lowering it to anything more
elaborate would be implementing something the language does not
specify.

Verified against a real binary and byte-identical to `omni run` across
an Int-returning async function, an async *method* with a `self`,
`await` on a direct call, a String return (a managed value crossing the
promise) and a void async function. `alloc == free`, `leaks --atExit`
zero, no benchmark counter changes. 900 tests passing.

Two llvmlite adaptations, both narrow and both recorded because they
will look arbitrary otherwise:

- **There is no `TokenType`.** LLVM's `token` is opaque by design — it
  cannot be stored, phi'd or bitcast, and exists only to tie an
  intrinsic to the one that produced it — so nothing llvmlite was
  written for needed it. One is defined in `llvm_runtime.py`; the
  entire implementation is its spelling.
- **`attributes.add` rejects `presplitcoroutine`**, validating against a
  list of known function attributes that predates coroutines. `set.add`
  is the same set's unvalidated insert and renders identically —
  preferred over widening `ir.FunctionAttributes._known`, which would
  mutate a third-party class for every llvmlite user in the process
  rather than just this module.

**M28c, landed here: `spawn`, `await`, and the scheduler.** The design
this ADR chose over a deferred-run scheduler is now the design that
runs, and the program it was chosen on is the test that proves it:
natively, `A-mid B-mid a1 b1 A-end B-end` — identical to `omni run`, and
not the `A-mid a1 A-end B-mid b1 B-end` that running each task to
completion produces. `examples/08_async_await.om` compiles natively and
matches its expected output byte for byte.

Four pieces, each forced by a specific fact about `asyncio`:

- **An initial suspend on every coroutine.** `create_task` schedules
  rather than starts, so `spawn f()` must hand back a task that has not
  run a single instruction of `f`. An LLVM coroutine begins executing
  when its function is called, and suspending immediately is the only
  way to produce a handle to something not yet started (C++20's
  `initial_suspend`). It costs a direct call one `coro.resume`, which is
  precisely what `await coro` does: enter eagerly.
- **The promise is `{ i8* waiter, T value }`, waiter first.** The
  scheduler must find "who is waiting on this task" given nothing but a
  handle, and it cannot know `T`. At offset 0 the waiter is reachable by
  one type-independent helper for every coroutine in the program.
- **`Task<T>` is a wrapper, `%omni.Task = { i8* handle }`**, ARC-managed
  with a destructor that calls `llvm.coro.destroy`. Not the bare handle:
  a task is an ordinary Omni value with an ordinary lifetime, its
  reclamation has to run the coroutine's cleanup path rather than a
  plain `free`, and treating the handle as the frame pointer would be
  betting on an ABI detail that `llvm.coro.free` exists so a compiler
  need not know. Sixteen bytes per task is the right price.
- **`await` suspends; only synchronous callers block.**
  `omni.task.await_blocking` drives the ready queue for top-level code.
  Using it for `await` inside an `async def` would serialise the very
  tasks `spawn` exists to interleave — the same divergence, arrived at
  from the other direction.

**The leak oracle earned its keep again, and in the way that matters
most.** `%omni.Task*` was not recognised by `is_managed`, so
`_emit_release` emitted *nothing at all* for every task. Silent: the
output was correct, `leaks` on a short-lived process saw little, and
nothing in the type system objected. M27's counter read `alloc=7
free=1` on the first program that spawned anything. This is the third
milestone in a row where the portable counter found something no other
check could.

**What M28c does not do, and what was done about that.** Structured
concurrency (ADR #7) says an `async def` joins every task it spawned
before returning. M28c has no join, so an unawaited task would simply
never run and the program would print something `omni run` does not.
Doing nothing about that was not an option: **a wrong answer that looks
like a right one is the worst outcome available.** The task destructor
now stops the program and names the missing milestone. M28d deletes the
check by making the situation unreachable — not by removing it.

The join is deliberately not bolted on here, because the cheap version
is wrong in the way this ADR is about: block-driving the queue at scope
exit would let the parent return the instant its children finish, where
`asyncio` puts its resumption behind whatever else was queued. It needs
a per-activation child list and an inline suspend loop at each exit.

**Consequences**: M28d remains — structured joins at scope exit, and
panic propagation across tasks. The ARC interaction is still the part to
watch: a coroutine frame outlives the stack frame that created it, so
anything managed and live across a suspension is owned by the frame.
LLVM's CoroSplit handles the *storage* automatically, which is why
M28c's tasks-held-across-`await` needed no work; what it does not handle
is a coroutine destroyed mid-flight, whose cleanup path skips the drops
the body would have run. Today the guardrail above makes that
unreachable. M28d has to make it correct instead, and D2e's verifier
rule — every +1 released exactly once on every path — should be
extended to treat a suspension as a path split rather than trusted to.

---

## 38. Consumption on a control edge, and why dominance was the wrong tool

**Context**: three stress programs were written to push M28's async
against the rest of the language rather than at it. They found three
bugs, and **two of them had nothing to do with async** — which is the
argument for the exercise. The largest:

```omni
def f() -> String {
    var out = ""
    var i = 0
    while i < 5 {
        out = out + "x"
        if i == 2 { break }
        i = i + 1
    }
    return out
}
```

**This did not compile.** Nor did the same shape with an `Array`, a
`Map`, or a class instance. A string accumulator with an early exit is
not an exotic program; it went unnoticed only because nothing in the
suite or the examples had written one.

Worse, it failed as `VerificationError`, whose own docstring says
"always a compiler bug, never a user error" — so the message a developer
saw was an internal assertion about `^while.cond`.

**Two independent faults in one check, the first masking the second.**

**Fault 1 — an edge argument was treated as consumed on every path.**
`cond_br %c, ^body, ^after(%out)` gives `%out` away *only when the false
edge is taken*; `^body` runs with it still live and must be free to drop
it. The check asked "does the branch's block dominate the drop's block?",
`^while.cond` dominates `^while.body`, and the answer came back "double
free".

The fix is to say where a consume actually happens. A value handed to an
owned block parameter is consumed **on the edge** — not in the
terminator's block, and not in the destination either, but between them.

**Fault 2 — dominance cannot order two consumes of a loop-carried
value.** With fault 1 fixed, the next pair fired: the concatenated
string is passed to `^while.cond` on the ordinary round and to
`^while.after` on the breaking one, and `^while.cond` dominates the
break. Both branches do execute in one run of the program — but on
*different iterations*, and each iteration produces a fresh string.
Dominance answers "does A always run before B", which is simply not the
question.

**Decision**: replace dominance with **reachability that cuts at the
definition**.

> Two consumes are a double free when control can get from one to the
> other **without creating the value again.**

In SSA a value has exactly one definition, so passing that definition
means everything after it belongs to a new instance. A forward walk that
stops at the definition answers it exactly — and it is the same shape as
`_check_cleanup_coverage`'s walk, which is not a coincidence: coverage
asks whether every path *reaches* a consume, and this asks whether any
path reaches a *second* one. They are two halves of one property, and
they should have been written with one mechanism from the start.

Dominance was not a wrong idea so much as an under-powered one. It is
exact for straight-line and branching code, which is all this check had
ever been given; it is silently wrong the moment a value is redefined on
a back edge. The precision was never tested because no program in the
project had the shape.

**Why not just relax the check.** Deleting the report would have made
all four programs compile, and that is the fix this project refuses. A
verifier that accepts everything is worse than none: D2e's whole
argument was that the compiler should refuse to emit a leak rather than
leave it to `leaks --atExit` on macOS. So the relaxation is pinned from
both sides — three tests in `tests/test_ir.py` construct IR that must
still be *rejected*, including the loop-carried case where two consumes
really are reachable from each other.

**Two smaller findings, recorded because the pattern matters:**

**`spawn f(i)` in a loop captured `i` late — in the interpreter.**
`create_task(_eval(call))` hands over an unstarted coroutine, and `_eval`
is itself a coroutine, so the *arguments* were evaluated inside the
child. Four spawns of `tag(i)` produced `t4t4t4t4`. The native backend
was right, because `spawn` lowers to a call and a call evaluates its
arguments — **the differential harness caught the reference
implementation, not the compiler**, which is the first time that has
happened in this project. Fixed in `_eval_SpawnExpr`: Go specifies the
eager rule for `go f(x)`, and Python's own `create_task(f(x))` has bound
`x` before the coroutine object exists.

**`Array<Task<T>>` could not be lowered** — the natural way to write
"spawn N tasks, then await them all". One line: `Task<T>` is one machine
type whatever `T` is, because the value lives in the coroutine's promise
rather than in the task.

**Consequences**: nine bugs have now come from stress programs rather
than from tests written against a feature, and the three async ones
confirm the reason — the bug lives in the *combination*. `stress/` gains
`async_pipeline.om`, `async_control.om` and `async_arc.om`, all three
gated on byte-identical output and zero live objects.

---

## 39. M29 — sum types natively: one enum representation, not four

**Context**: `match`, user `enum`s, `Option`, `Result` and `?` were the
largest remaining native scope cut — three of the nine examples the
backend could not compile at all, and the reason
`stress/s2_control.om` had to be rewritten before it could be compiled
during M28's stress pass.

**Decision 1 — `Option` and `Result` are enums, not built-ins.**

`Option<T>` really is `enum { none, Some(T) }` and `Result<T, E>` really
is `enum { Ok(T), Err(E) }`. Lowering them as anything else would mean a
second `match`, a second destructor, a second set of ARC rules and a
second set of bugs, for two types whose whole definition is already
expressible. They are built on demand per concrete instantiation
(`Option.Int`, `Result.Int.String`), monomorphized the way `Array<T>`'s
helpers already are.

The payoff showed up immediately: printing `Ok("bad")` as `Err("bad")`
with the string quoted, matching `interpreter.py`'s `_repr`, took no
code at all — `Ok` and `Err` are variants, and the enum renderer already
handled variants.

**Decision 2 — an enum value is an ARC-managed heap object, laid out at
the constructed variant's exact size.**

    %Enum.Shape        = { i64 tag }               <- the common prefix
    %Enum.Shape.Circle = { i64 tag, i64 radius }   <- one struct per variant

Reading the tag needs only the prefix, which every variant shares.
Reading a payload happens where the tag has already been proved, so the
bitcast to the variant's own struct is always sound. `omni.alloc` takes
a **runtime** size, so a payload-less `Empty` costs one word — where a
Rust-style unboxed union costs as much as the widest arm, in every
value, forever.

**Heap-allocated rather than unboxed, and this is the part worth
defending.** Rust puts an enum in a register or on the stack. Omni does
not, and the reason is not that unboxing is hard: it is that *every
other Omni aggregate is a counted heap object*. Making enums the one
exception would mean a second lifetime discipline — a second answer to
"what does copying this cost", a second story for `is_managed`, the
cleanup stack, the verifier and the leak oracle. ADR #30's rule is that
the compiler does the proving and the fallback is uniform; D4 (partial
escape analysis and scalar replacement) is the milestone that makes a
non-escaping aggregate free, and it does that for classes, tasks and
enums with **one** mechanism rather than three.

So the cost is real and temporary, and the alternative was permanent
complexity. Under this project's standing rule — take the design that is
supported long term — that is not a close call.

**Decision 3 — `match` lowers to a `switch`, not a chain of compares.**

A new OmniIR terminator, because at O0 — where this compiler runs, and
deliberately (ADR #37) — nothing rewrites a compare chain afterwards.
LLVM turns a `switch` into a jump table or a binary search; it turns a
compare chain into a compare chain. Choosing here is choosing at all.

**Its edges carry no block arguments**, which is what kept it small: a
match arm reads its payload out of the subject it already holds, so
there is nothing for an edge to carry and the per-target argument lists
a general `switch` would need never arise.

`?` reuses the same `switch` with the `Err` arm returning instead of
joining. The payload is retained *before* the original `Result` is
dropped, because on the error path it moves into a freshly built `Err`
at the enclosing function's own return type.

**The leak oracle found the one bug, again.** The first enum program to
run natively reported `alloc=3 free=0`: `is_managed` in `ir/core.py` had
not been told about `EnumTypeRef`, `OptionType` or `ResultType`, so
`_own_temporary` never claimed a constructed value and no `drop` was
ever emitted. Correct output, silent leak — the fourth milestone running
in which `alloc - free` caught something no other check would have.

**Consequences**: `examples/06` and `examples/11` compile natively and
match their expected output byte for byte. **Six of the original nine
non-compiling examples remain**, and `10_generics_and_option_sugar.om`
is now blocked only on generic functions — monomorphization, which is a
milestone of its own and the last whole-declaration scope cut left.

---

## 40. `undef` is not a value: what a three-level nest found

**Context**: `stress/nested_scan.om` was written to put every loop in
the program at the bottom of three, because the previous stress pass had
established that the bugs live in shapes nobody had happened to write
down rather than in features nobody had tested. Every layer of it owns a
heap value — an enum per cell, a String per row, an Array per layer —
and the exits (`break`, `continue`, an early `return`, `?`, `await`)
cross those layers.

Three findings. Only the third is about nesting.

**Finding 1 (critical) — a `break` in a nested loop did not compile.**

The reduction is four lines of ordinary code:

```
def f(g: G) -> Int {
    var hits = 0
    for row in 0..2 {
        for col in 0..g.n {   // reads a managed value from outside
            hits += 1
            break
        }
    }
    return hits
}
```

The message was an internal verifier error — *"`argument 1 of ^for.cond
: G` is still owned when `^for.after` returns"* — complaining about a
reference that was never taken.

`break` in the inner body means nothing reaches that loop's step block.
The step block is still constructed, still branches to the header, and
still has to pass a value for every loop-carried variable — so SSA
construction asks it for a definition of `g`, finds a block with no
predecessors, and hands back `undef`. `_try_remove_trivial_arg` then
compared `undef` against `%g`, saw two distinct values, and kept the
block argument. **A block argument of managed type is owned** (`core.py`
says so, and must: a loop header's argument is the only thing keeping a
loop-carried value alive across the back edge). So the verifier demanded
a release for a `dup` nobody had emitted, on an argument that carries
exactly one value on every path anyone can reach.

**Decision: `undef` counts as agreement in the triviality test**, and is
skipped exactly as the argument itself already is. It is the absence of
information, not a second value. This is Braun et al.'s
`tryRemoveTrivialPhi` — the paper's rule is that operands which are the
phi itself carry nothing, and `undef` carries less — and it is what
LLVM's own phi simplification does. One `isinstance` in `build.py`.

Soundness rests on where `undef` can come from, and there are exactly
two sites in the whole IR: a block with no predecessors, and an argument
whose every incoming operand was already `undef`. The first is
unreachable code (or the entry block reading a variable that was never
written, which the type checker rejects before lowering). So an `undef`
operand always arrives from a path that cannot execute, and folding it
away cannot change what any reachable path computes.

The wrong fix would have been to widen the verifier — to teach it that
this particular owned argument does not need a release. That would have
left the spurious argument in place, kept a `G` in a register around a
loop that never uses it, and moved the rule from "SSA is minimal" to
"the verifier knows about loops". The fix that holds is the one that
stops constructing the argument.

**Finding 2 (major) — `let s = f()?` leaked, and `Result<Int, _>` hid
it.**

`?` handed the `Ok` payload back at +1 without registering it as a
statement temporary, so the `let` could not *claim* it and emitted a
second `dup` of its own — two references taken, neither released. Every
existing test and `examples/06_result_and_try.om` used
`Result<Int, String>`, and an `Int` has no release to skip.

Fixed where the other producers already do it: the payload is now
`_own_temporary`'d, so a binding claims it and `len(f()?)` — which only
borrows — drops it at the end of the statement.

**Finding 3 (gap, not a bug) — `??` and `.?` had never been lowered.**
Documented since M6b, working in the interpreter, rejected by
`omni build` with *"doesn't support 'NilCoalesceExpr' yet"*. Both are
two-arm matches on `Option`, so after ADR #39 they are the `switch` that
already exists: `a ?? b` switches on the tag and joins, `o.?f` switches
and builds an `Option` on both arms. The fallback gets a cleanup scope
of its own, for the reason `&&`'s right operand does (ADR #33) — it runs
on one path and not the other.

**Finding 4 (high, and the one that matters most) — `weak` and
`unowned` were silently strong in the native backend.**

Found not by the stress program but by the sweep run alongside it:
compile every example natively and diff it against the `.expected` file
`omni run` is already held to. `13_weak_and_unowned_references.om`
compiled fine and printed

    leaf's parent after root deallocates: root

against an `.expected` that says `none`. The modifier was dropped at
lowering, so a `weak` field retained its target like any other field.
**Both of the things `weak` exists for were wrong**: the target stayed
alive past its last strong reference, and a cycle through a `weak` field
leaked — with no diagnostic anywhere.

`llvm_codegen.py` had recorded the gap ("blocked on `Option<T>` landing
in this backend"), and M29 removed that blocker. But a recorded gap that
compiles to a wrong answer is worse than no support at all: every other
scope cut in this backend is a refusal to compile, and a refusal is
something a developer can see and plan around.

**Decision: reject `weak`/`unowned` fields at lowering, loudly, and
implement them properly as M30.** Restoring the invariant is not the
easy fix here — it is the one that makes the backend honest again, at
the cost of `examples/13` moving from "compiles" to "declared scope cut"
where it always belonged.

The design M30 will use is Rust's `RcBox`, not the interpreter's:
a second count in the object header, so a weak field bumps `weak` rather
than `strong`, the destructor runs at `strong == 0`, the storage goes
back at `strong == 0 && weak == 0`, and a weak *read* is
`strong == 0 ? none : Some(retain(p))`. That is O(1) with no side table
and no allocation. `spec/04` describes proactive nil-out at the moment
of dealloc, walking a `(holder, field)` set — which is what the
*interpreter* does, and is over-specification: Omni has no way to
observe a weak slot except by reading it, so the two are
indistinguishable, and the O(1) one is what a language claiming Rust's
efficiency should ship. `unowned` shares the mechanism and panics where
`weak` returns `none`.

**What the oracles said.** `alloc == free` on every stress and probe
program (`nested_scan` 1799/1799, a 248,549-allocation triple nest
0 live), zero under macOS `leaks`, byte-identical to `omni run`, and no
benchmark counter moved.

Worth noting for once: the leak counter found none of these. The
verifier found findings 1 and 2 by refusing to compile — and could only
refuse the second once a `Result` with a *managed* payload existed. The
example sweep found the fourth, and that sweep is now a test: **every
`examples/*.om` either fails to compile with a diagnostic or matches its
`.expected` byte for byte, with no third outcome**, driven off a glob so
a new example cannot be quietly omitted. Five individual example tests
and an eleven-entry leak gate existed before; nothing covered the other
seven, and `13` was one of the seven.

---

## 41. The completeness audit, and the eight decisions it forced

**Context**: an audit on 2026-08-08 measured what a developer can
actually write in Omni today by compiling and running it, not by reading
these documents. It found three things worth recording, and settled
eight design questions that M31–M38 (`docs/roadmap.md`) would otherwise
each have had to reopen.

**What the audit found.** Compound assignment (`+=` `-=` `*=` `/=` `%=`)
is complete on every target — locals, fields, `arr[i]`, `map[k]`, for
`Int`/`Float`/`String`, in both runtimes. Against that: **12 of the 20
stdlib builtins do not lower natively**, `panic` and `assert` among
them, so a compiled Omni program has no way to fail deliberately. And
the whole `String` surface is `len`, `s[i]`, `+`, six comparisons, `in`
and interpolation — no `split`, no `trim`, no `to_int`, no math
functions, no `sort`. A text file cannot be processed in Omni today,
which is also what blocks Phase E: `omnic`'s own lexer needs most of it.

The decisions, each recorded because the cheap answer and the durable
one differ:

**1 — `assert` lowers to control flow, not to a library call.** A
`cond_br` to a panic block. As a function it would be opaque to every
D-phase pass; as a branch, D9 can hoist it and the taken path costs
nothing.

**2 — `find` and `to_int` return `Option`, not a sentinel.** `-1` for
"not found" is a C convention Omni has no reason to inherit: it has
`Option`, the checker enforces it, and a language whose north star is
safety should not ship an API whose failure mode is an out-of-range
index.

**3 — String helpers are LLVM-level runtime code, not libc calls.**
`strtok`/`strdup` allocate with `malloc` and hand back buffers with no
Omni header — exactly the shape of the leak M26b-2 spent a milestone
fixing. Every result allocates through `runtime.string_alloc`.

**4 — Strings stay byte-indexed, and spec/09 will say so.** `len` counts
bytes and `s[i]` indexes bytes. A Unicode-correct `len` is a real
milestone with a real cost; documenting the current guarantee is honest,
and quietly changing it later would break every program that indexes a
string. Case mapping is ASCII-only for the same reason — full Unicode
means shipping a table.

**5 — No `StringBuilder`.** Strings are immutable, so every helper is
pure and every result is a candidate for D3's elision and D4's stack
allocation. A mutable builder would be a second string type with a
second lifetime story, to work around a cost the optimizer is supposed
to remove. `benchmarks/word_frequency.om` is where `+=` in a loop has to
prove itself.

**6 — A function value is a closure pair `{ code, env }`, from the
start.** A bare function pointer works only for top-level functions —
which is precisely today's limitation — and widening it later would
change the calling convention of every higher-order function in the
language. Capture is by value at creation time, the rule ADR #37 already
settled for `spawn` after a late-capture bug.

**7 — Generics monomorphize; they do not erase.** The interpreter
erases. The native backend must not, or every generic call pays a boxing
cost and Omni loses the claim in its own slogan. The machinery exists in
miniature already — M29 builds `Option.Int` per instantiation, M26a
monomorphizes trait defaults into classes — so this generalizes one
mechanism rather than adding a third.

**8 — Regex is a Thompson NFA, never a backtracker.** PCRE-style
backtracking is exponential on patterns a user can write by accident
(`(a+)+b`), and ReDoS is a security bug, not a performance quirk. Go's
`regexp` and Rust's `regex` both refuse backtracking; for a language
claiming to be safer than C++, it is not a choice. The cost is honest
and stated up front: **no backreferences, no lookaround**, because
neither is expressible in a finite automaton. The engine gets written in
Omni once M33 and M35 land — both runtimes for free, and a real proof
that the language carries real work.

**Consequences**: M31–M38 in `docs/roadmap.md`, ordered so that each
unblocks the next — M31 before M32 because `unwrap` panics, M33 before
M37 because a regex engine written before `split` exists would duplicate
it, M36 before M38's boxed `Any` because generics may remove most of the
demand for `Any` altogether. The completeness bar is that the "declared
scope cut" branch of the example gate has nothing left to take.

---

## 42. M31/M32 — a failure model that is control flow, not a library

**Status**: accepted, implemented.

**Context**: `omni build` rejected `panic` and `assert` outright, so a
compiled Omni program could not fail deliberately at all. The failure
model existed in the interpreter and in the runtime's own bounds checks
and nowhere in between — the sharpest of the twelve gaps the completeness
audit (ADR #41) found. `unwrap` was blocked behind it, because `unwrap`
panics.

Five decisions, and in each the cheap answer and the durable one differ.

**1 — `assert` is a `cond_br`; `panic` is a terminator.** Neither is
lowered as a call. Two things follow, and both are the reason.

A call is opaque: no later pass can look through it, so a `compute(pure)`
function's asserts would pin every value they mention and D9 could never
prove a check redundant. A branch is visible, hoistable and deletable. And
`panic` as a terminator is what lets `verify.py` know that nothing after
it runs — the coverage walk already stopped at `panic`, before anything
emitted one.

The measured price of a passing assert is now *nothing*: the M31 test
runs `assert(i >= 0, "bad ${i}")` a thousand times and the instrumented
build reports **zero allocations**.

**2 — the message is evaluated only on failure, in both
implementations.** That number is only zero because of this. An ordinary
call evaluates its arguments first, so an interpolated assert message
costs a `to_str` and a `str_concat` per passing iteration — which is
exactly how an assertion becomes something you strip before shipping,
and a language whose north star is "as safe as Rust" cannot afford
assertions people delete.

So `assert` is a special form: `ir/lower.py` builds the message inside
the failing block, and `Interpreter._eval_assert` intercepts the call
before evaluating argument two. Rust's `assert!`, C's `assert` and Java's
`assert` are all lazy in the message; this is the well-trodden answer,
not a novelty. It is a **language rule**, so it is written into spec/09
rather than left as an implementation detail two backends could diverge
on. The visible consequence, stated there: a message expression with
side effects runs only when the assertion fails.

**3 — a panic does not unwind, and the leak oracle learns to say so.**
spec/07 already made panics uncatchable; M31 makes the corollary
normative. Nothing is released on the way out.

That collides with something this project actually has and most don't: a
leak oracle that gates every program. A panicking program's `alloc -
free` is nonzero *correctly*, and macOS `leaks` agrees with it. The easy
answer is to exclude panicking programs from the gate, and an excluded
program is precisely where a real leak would hide. So `omni.panic`
reports the counters before exiting, with a **`panicked` flag**, and
`_live_objects(source, expect_panic=True)` reads the number as
abandonment. Without the flag it raises — and there is a test that the
flag *fires*, because a check that has never failed has not been tested.

The panic's own message is released before the report. It is +1 by
construction and it would otherwise make every panicking program's live
count start at one — compiler-made noise in a number that is only worth
reporting if it is the program's own. The same release now also covers
the bounds-check and empty-`pop` messages the runtime has been building
since M25.

**4 — one renderer, in `values.py`.** `panic(msg)` accepts any value.
`builtins._panic` used a Python f-string, which prints `True` where
every other part of the language — interpolation, `print`, and the
backend's `to_str` — prints `true`. So `omni run` and `omni build`
disagreed on the text of a failure, which is the one thing M31 has to
keep identical. `_stringify`/`_repr` moved out of `interpreter.py` into
`values.py` as `stringify`/`repr_value`, next to `equals`, which is
there for exactly this reason: builtins.py is imported *by*
interpreter.py, so the reverse import is impossible and the private copy
was the only thing available.

**5 — `unwrap` is one lowering over `Option` and `Result`, and the
messages are built in the lowering.** spec/09 makes `unwrap` polymorphic
and the interpreter implements it once; dispatching on the argument's
type here keeps that a single fact. The wording is folded out of
`to_str`/`str_concat` in `ir/lower.py` rather than assembled in
`llvm_from_ir.py`, so a message exists in one place and the backend's
`_emit_panic` is two lines. `is_some`/`is_none`/`is_ok`/`is_err` are one
`icmp` against a constant the enum layout already knows — no branch, no
call, no allocation — which is only true because M29 refused to give
`Option` a second representation.

**Consequences**: `panic`, `assert`, `is_some`, `is_none`, `is_ok`,
`is_err`, `unwrap` and `unwrap_err` all lower natively; eight of the
twelve missing builtins from ADR #41 are done. `stress/failure_model.om`
covers the surface on a whole program, and nine failure paths are held
to `omni run`'s stdout, stderr *and* exit status. No benchmark counter
moved.

---

## 43. M33 — the String library, and the byte-length divergence it found

**Status**: accepted, implemented.

**Context**: the audit (ADR #41) found the `String` surface to be `len`,
`s[i]`, `+`, the six comparisons, `in`, and interpolation. No `split`, no
`trim`, no case mapping, no `to_int`. A text file could not be processed
in Omni at all, which is also what blocked Phase E — `omnic`'s own lexer
needs most of this.

Seventeen functions, in both runtimes, in one milestone. The decisions
that were not obvious:

**1 — semantics are written in spec/09, not inherited from Python.**
This is the load-bearing one. The reference implementation is a Python
function, and delegating to Python's own string methods would have made
Python's choices into Omni's by accident in at least four places:
`.strip()` strips Unicode whitespace (U+00A0 and a dozen others),
`.upper()` maps `ß` to `SS`, `int()` accepts underscores and surrounding
whitespace and has no range at all, and `float()` accepts `inf` and
`nan`. Each is spelled out instead — a fixed six-character whitespace
set, an ASCII translation table, an explicit digit grammar with a
64-bit range check. The native helpers implement the same written
rules rather than reverse-engineering the Python.

**2 — every buffer comes from `string_alloc`, never from libc.** No
`strdup`, no `strtok`. A libc-allocated buffer has no Omni header, so
nothing can release it and the leak counter cannot see it — the exact
shape of the leak M26b-2 spent a milestone closing. libc still does the
*reading* (`strlen`, `strstr`, `memcpy`, `memcmp`, `strtod`), because
reading allocates nothing.

**3 — `find` and `to_int` return `Option`, and the runtime does not know
that.** The helpers answer in machine terms — a byte offset or `-1`, a
"does this parse?" — and `ir/lower.py` builds the `Option` around them,
where M29's `Option.Int` layout already exists. That keeps `find` a
`strstr` and a subtraction instead of an allocation, and keeps the
runtime ignorant of enum layouts.

`to_int` is split into `str_is_int` and `str_to_int` for the same
reason, and there the split does real work: every `Int` is a legitimate
result, so there is no value left over to mean failure, and an in-band
sentinel would have been a lie. The lowering branches on the test and
only parses on the arm where parsing means something.

**4 — only the four that can panic carry `effects`.** `trim`, `upper`,
`find`, `join`, `chars` and the rest are pure and deletable when unused,
which is what makes them candidates for D3's elision and D4's stack
allocation. `split`, `replace`, `repeat` and `substring` can fail, and
deleting a diagnostic is deleting observable behaviour.

**5 — `substring` is bounds-checked, not clamping.** `"hello"[2:99]` in
Python is `"llo"`. Here it panics, like `arr[i]` does. An out-of-range
slice that quietly returns something shorter is how an off-by-one
survives to production.

### What the differential fuzzing found

The milestone was verified by generating ~5,000 calls across the whole
surface and diffing `omni run` against the compiled binary. It found two
things, and neither was in the new code.

**`len("Ω")` was 1 under `omni run` and 2 in a compiled binary — since
M3.** An Omni String is a byte array: the native backend's is an `i8*`
and `len` is `strlen`. The interpreter carried a Python `str`, which
counts code points. Nothing in the suite had ever used a non-ASCII
string, so `len`, `s[i]` and now `find`, `substring` and `chars` had all
silently disagreed for eleven milestones.

The spec had to say one of the two things, and ADR #41 had already
chosen: **bytes**, written down rather than quietly changed, because a
Unicode-correct `len` is a separate milestone with a real cost and
moving to it later would change what every existing program means. Go
makes the same call and documents it the same way. So the interpreter is
what changed: `values.as_bytes`/`from_bytes`, with `surrogateescape` so
the round trip is total — `chars` can cut a multi-byte character in half,
because bytes are what the backend has, and the halves have to survive a
Python `str` and reach stdout as the same bytes.

**A user-defined function did not shadow a same-named builtin in the
type checker.** `interpreter.py` resolves a callee through the
environment, where the program's own globals sit in front of the
builtins, and `ir/lower.py` checks `self.module.functions` before any
builtin table. The checker consulted its builtin table first, so a
builtin name was unshadowable during inference alone. Latent since M11
and harmless while the table held `push`/`keys`/`unwrap`; immediately
visible when M33 added `find`, `replace`, `join` and `chars` to it. A
test had recorded it as a known gap rather than hiding it, which is why
it took one line to find and one line to fix.

**Consequences**: 17 builtins in both runtimes, `examples/19_string_
library.om`, `stress/text_processing.om` (a CSV filter and a tokenizer —
the shape Phase E needs), and 20 tests. `alloc == free` across ~32,000
allocations of fuzzed input; zero macOS `leaks`; no benchmark counter
moved. Phase E's lexer is now writable in Omni.

---

## 44. M34 — numbers, sorting, and the arithmetic the two runtimes never agreed on

**Status**: accepted, implemented.

**Context**: M34's brief was small — `abs`/`min`/`max`/`sqrt`/`floor`/
`ceil`/`round`/`pow`, plus `sort` and `reverse`. Checking the ground it
was to be built on found that the two runtimes disagreed about
arithmetic in five separate ways, one of them serious. Both halves are
below, because the second is the more important one.

### The builtins

**1 — `min`/`max` are the *definition*, not an intrinsic.** `a < b ? a :
b`: one compare and one `select`, branchless, which is what makes them
worth being builtins rather than Omni source. Using `llvm.minnum` would
have been shorter and would have given `min(nan, 1.0)` its own rule,
which the reference interpreter would then have had to reproduce from
LLVM's documentation instead of from the definition. Both runtimes now
implement the definition, so `nan` lands the same way by construction.

**2 — `floor`/`ceil`/`round` return `Int`, and the narrowing is
checked.** `Float` never narrows to `Int` implicitly in Omni and there
is no conversion function, so returning `Float` — Rust's choice, which
it can afford because it has `as i64` — would leave the result unusable
as an index, the reason to call `floor` at all. The check is not
optional: LLVM's `fptosi` on an out-of-range value produces **poison**,
not a trap and not a clamp, and poison flowing into an array index is
the exact class of bug this language exists not to have.

`round` breaks ties away from zero (C, Rust, `llvm.round`), not to even
(Python). The reference interpreter implements the rule by hand rather
than calling Python's `round`.

**3 — `sort` is introsort, and its ordering is *total*.** Quicksort's
O(n²) worst case is reachable by an input a user supplies, which in a
standard library is a denial-of-service surface — the same argument that
makes M37's regex a Thompson NFA. Introsort caps it at O(n log n) with
quicksort's constant factor, and is what libstdc++ and Rust's
`sort_unstable` ship.

Making the *order* total matters as much as the algorithm. `<` is not a
total order on `Float`: it says nothing about `nan` and calls `-0.0` and
`0.0` equal, so an array containing either has no single correct sorted
form and two implementations could disagree while both being right.
Under IEEE 754 totalOrder — Rust's `f64::total_cmp` — the sorted array
is a *function of its input*, so the interpreter's Timsort and the
native introsort must agree element for element. That is what makes the
differential check a test of the specification rather than of two copies
of one algorithm staying in step.

**With one departure, which `stress/numerics.om` found.** totalOrder
reads a `nan`'s sign bit, and IEEE 754 leaves the sign of a `nan`
produced by an invalid operation **unspecified**. It genuinely varies:
`0.0 / 0.0` written over literals is folded by LLVM into a *positive*
`nan`; the same expression over variables is computed by x86 into a
*negative* one. The backend therefore sorted the same array two ways
depending on whether the expression got folded. Every `nan` now maps to
one key above every number, so the answer does not depend on a bit the
standard declines to pin down.

### The five divergences it found

None of these was in new code.

**1 — a compiled program died on SIGFPE where `omni run` printed an
error.** `sdiv`/`srem` by zero, and `INT_MIN / -1`, are undefined
behaviour in LLVM; on x86 they raise a hardware exception. So
`10 / z` with `z == 0` exited with signal 8 and no output, while
`omni run` printed `error: division by zero in '/'` and exited 1. The
opcode table had said *"`idiv`/`imod` carry effects because a zero
divisor panics"* since D2 — the intent was recorded, the check was never
emitted. Both divisors are now refused in both runtimes.

The cost is one compare and one not-taken branch per division. Measured
at 20M checked `%` operations in 0.19s — about 28 cycles each, of which
the `sdiv` itself is most. D9 is the milestone that removes it where the
divisor is a known non-zero constant.

**2 — `Float` division by zero raised in the interpreter and followed
IEEE natively.** The interpreter followed *Python*, which is the outlier
here; C, C++, Rust, Java, Go and JavaScript all produce `inf`/`nan`. The
interpreter changed, and it had to: `sqrt(-1.0)` puts a `nan` in the
language whether or not division does, and having `/` panic while `sqrt`
returns `nan` would be incoherent.

**3 — `%` on `Float` floored in one runtime and truncated in the
other** — and was a native scope cut besides. Python's `%` floors, so
`-7.0 % 2.0` was `1.0` under `omni run`; C's `fmod` and LLVM's `frem`
truncate, giving `-1.0`, which is the rule Int `%` has documented since
M4. `frem` implemented, and the interpreter routed through
`builtins.float_remainder`.

**4 — `pow` and `fmod` raised in Python where libm returns a value.**
`math.pow(0.0, -1.0)`, a negative base with a fractional exponent, and
overflow all raise; `math.fmod` raises for a non-finite dividend. C99
returns `inf`, `nan` and `±inf` respectively. Translated back, so a
program cannot get a runtime error from `omni run` that `omni build`
would never produce.

**5 — `Int` overflow is still divergent, and is deliberately left
alone.** `9223372036854775807 + 1` is `-9223372036854775808` natively and
`9223372036854775808` — a value no Omni `Int` can hold — under
`omni run`, because a Python `int` has no range. This is a *language*
decision (wrap, like C and release-mode Rust, or panic, like Swift and
debug-mode Rust), not a library one, and it touches every `+`, `-` and
`*` in both runtimes. Recorded as **M39** rather than settled inside a
milestone about `sqrt`.

**Consequences**: 10 builtins in both runtimes plus `frem`,
`examples/20_numbers_and_sorting.om`, `stress/numerics.om`, 20 tests, and
~1,600 fuzzed cases diffed against `omni run` — covering nan, ±0.0, ±inf,
`INT_MIN`, and sorts of every adversarial shape at sizes spanning both
the insertion-sort threshold and the heapsort fallback. The fallback was
verified by forcing the depth limit to zero and re-running the whole
sort corpus. No benchmark counter moved.

---

## 45. M39 — the cross-language audit, and `Int` overflow

**Status**: accepted, implemented.

**Context**: every arithmetic decision in this project up to here had
been made by comparing the two Omni runtimes against each other, and
where they disagreed, by asking which one matched "C/Rust/Java/Go" —
from memory, and with Python as the accidental reference on the
interpreter side because the interpreter *is* Python. That method found
real bugs (ADR #44 found five), but it has a blind spot: it cannot see a
case where **both** runtimes are wrong, and it silently inherits
Python's semantics wherever nobody thought to ask.

So this milestone started by installing the reference. Every case was
run as a real program in **C (Apple clang 17, `-O2`), Java 22, Go 1.26
and Rust 1.96** — plus Python 3.13 as the outlier to be measured, not
followed — on this machine, and the answers written down before any
Omni code changed. `volatile`/`black_box`/`//go:noinline` throughout, so
a constant-folded answer could not stand in for what the CPU does.

### What the audit confirmed

Omni was already right, and for better reasons than "it matched
something":

| Behaviour | C | Java | Go | Rust | Omni |
|---|---|---|---|---|---|
| `/` truncates toward zero | ✓ | ✓ | ✓ | ✓ | ✓ |
| `%` takes the dividend's sign | ✓ | ✓ | ✓ | ✓ | ✓ |
| Int `/` and `%` by zero refused | SIGFPE | throws | panics | panics | panics |
| `round` ties away from zero | ✓ | ✗ | ✓ | ✓ | ✓ |
| Float `/` by zero is IEEE `inf` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `pow`/`sqrt`/`fmod` follow C99 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `INT_MIN / -1` refused | SIGFPE | wraps | wraps | panics | panics |
| `abs(INT_MIN)` refused | wraps | wraps | wraps | debug only | panics |
| Float→Int out of range refused | UB | saturates | undefined | saturates | panics |

Two are worth calling out. Omni is **stricter than all four** on
float→int narrowing — Rust and Java saturate, which turns
`floor(1e30)` into a plausible-looking index rather than an error — and
its Int division-by-zero message beats C's bare signal 8. Java's
`Math.round` is `floor(x + 0.5)`, so it answers `-2` for `round(-2.5)`
where C, Go and Rust answer `-3`; Omni follows the three.

Float sorting deserves its own note, because it is where the audit was
most reassuring. Omni's sorted output is **byte-identical to Java's
`Arrays.sort` and Rust's `total_cmp`**. Go's `slices.Sort` puts `NaN`
first and leaves `-0.0`/`0.0` in input order — it cannot separate them,
since `cmp.Less` says neither is less. Python's `sorted()` is outright
broken here: it returned `[-inf, -1.0, 0.0, -0.0, 2.5, 10.25, nan,
inf]`, with `inf` *after* `nan`, because every comparison against `nan`
is false and the sort quietly produces an unsorted array. Omni matches
the two that are right and avoids both that are not.

### What the audit found

**1 — `min`/`max` on `Float` were asymmetric on `nan`, and no language
ships that.** `min(nan, 1.0)` was `1.0` but `min(1.0, nan)` was `nan`,
and worse, `min(nan, 1.0)` and `max(nan, 1.0)` *both* answered `1.0` —
min and max of the same pair agreeing. ADR #44 chose `a < b ? a : b`
deliberately, to avoid `llvm.minnum`'s "own `nan` rule"; the audit shows
why every one of the four wraps that expression in a library function
instead. Every comparison against `nan` is false, so the second operand
always wins by default, and the choice carries no information about
which value is smaller.

The four split 2–2: C's `fmin` and Rust's `f64::min` return the non-`nan`
operand (IEEE 754-2008 `minNum`); Java's `Math.min` and Go's `math.Min`
propagate (IEEE 754-2019 `minimum`). **Omni propagates**, for three
reasons. It is what the rest of the language already does — `nan + 1.0`
is `nan`, so `min` *swallowing* one would have been the exception. It is
the direction the standard moved: 754-2019 introduced `minimum`/
`maximum` precisely because `minNum` is non-associative and discards
evidence that the data was bad. And it is the safer half of the split,
which is the tie-breaker this project is committed to.

The signed-zero half of the same fix is what settled the *implementation*.
`-0.0 == 0.0` is true, so `<` decides nothing and the naive form again
returns whichever operand came second. LLVM's cheaper `minnum` leaves
this case **unspecified** — either operand may be returned — and an
unspecified answer is one two independently written runtimes are free to
disagree about, which is the one thing this project's verification
strategy cannot tolerate. `llvm.minimum` specifies every input pair. It
costs 16 x86 instructions against `minnum`'s 9, and that is the right
trade: `min(-0.0, 0.0)` is now `-0.0`, matching Java and Go exactly
(verified against both) and agreeing with the total order `sort` already
uses.

**2 — `INT_MIN % -1` was refused, and it has an answer.** It is `0`, and
`0` is an `Int`. Only the *quotient* overflows; the remainder is exact,
because -1 divides every integer. x86's `idiv` traps anyway — it
computes both at once — and LLVM calls `srem` undefined for the same
reason, but that is a fact about the instruction, not about the
arithmetic. Java and Go both specify `0`; Rust panics, which its own
`checked_rem` returning `None` documents as the quotient's overflow
leaking into an operation that never had one. Omni had inherited the
hardware's excuse. The branch that dodges the trap was already there, so
answering costs nothing over refusing. `INT_MIN / -1` still panics,
because that one genuinely has no representable answer.

**3 — `Int` overflow, which was the milestone's actual subject.** ADR
#44 recorded the recommendation (panic) and three options. The audit
replaced the argument with a better one, and it needs no other language
at all:

```
subtract: -9223372036854775808     <- 0 - INT_MIN, silently wrong
error: 'abs' overflows...          <- abs(INT_MIN), the same computation, panics
```

Both lines are from one Omni program. Omni already refused **every**
integer overflow it could produce — `INT_MIN / -1`, `abs(INT_MIN)`, a
`floor` result too large to narrow — except the three operators that
produce most of them. Wrapping `+`/`-`/`*` was not a policy choice
alongside those; it was the absence of one, and it left the language
disagreeing with itself about what `abs` means. **Panicking is the
completion of a rule Omni already had.**

A third divergence of the same family turned up while implementing it:
an out-of-range *literal*. `9223372036854775808` printed the bignum
under `omni run` and the wrapped negative natively — for a value that
was never an `Int` either way. Rust ("literal out of range for `i64`")
and Go ("overflows") both refuse before the program runs, and now so
does Omni, at compile time, which is strictly better than a runtime
panic. The bound is one larger for a literal directly under a unary `-`,
since `-9223372036854775808` has no other spelling.

### Cost, measured

`benchmarks/run.py --compare` first read **+63% on `sieve` and +51% on
`matrix`**, which would have been fatal. The cause was not the check: the
module pipeline runs at **O0 on purpose** (ADR #36), so nothing inlined
`omni.int.add` and every `+` became a real call with a stack frame.
Marking the checked helpers `alwaysinline` fixes it — LLVM runs the
AlwaysInliner even at O0 — and the check becomes what it was designed to
be, an `add` and a `jo` on the flag the hardware already set.

Re-measured properly, with both arms built through the same path and
runs interleaved so machine drift hits both equally: **-7.6% to +2.1%
across the five benchmark programs, with no consistent direction**. On a
dedicated 100M-iteration arithmetic loop the checked build was
*marginally faster* than the unchecked one. The cost is below what this
hardware can resolve, because a not-taken, perfectly-predicted branch
beside an `add` is free in a loop that is already memory-bound. The
benchmark suite's own +15–25% swings on 20–140ms programs were its noise
floor, not a signal — which is worth recording, because reading them as
one would have produced the wrong decision twice.

Every deterministic counter — allocations, refcount traffic, bounds
checks — is unchanged.

### What is deliberately not in this

**Sized integers still wrap** at their own widths. spec/03 already
documents that M17's `Int8`–`UInt64` are not range-checked, and giving
them the same rule needs the reference interpreter to know static types
at an arithmetic site — it is handed the AST and discards the checker's
results by design. That is a milestone, not a patch, and the one corner
where the runtimes still disagree (`UInt64` above `2**63-1`) was already
divergent before this and is now loud instead of silent.

**Consequences**: `+`, `-`, `*` and unary `-` checked in both runtimes;
`min`/`max` on `Float` rebuilt on `llvm.minimum`/`llvm.maximum`;
`INT_MIN % -1` answered; out-of-range literals refused at compile time.
`stress/boundaries.om`, `stress/arithmetic_sweep.py`, and 11 tests. The
sweep ran **1445 cases** over every (operand, operator, operand) triple
at the boundaries — 275 of them refused by both runtimes — with zero
disagreements on stdout, stderr or exit status. All 10 stress programs
and every example still diff byte-for-byte with zero leaks.

---

## 46. The remaining milestones, researched — five designs that changed

**Status**: accepted. Documentation only; no code changed.

**Context**: ADR #45 fixed a method, not just a bug. Every arithmetic
rule in the language had been chosen by diffing Omni's two runtimes
against each other and recalling what C, Rust, Java and Go do — a method
that cannot see a case where *both* runtimes are wrong, and that
silently inherited Python's semantics wherever nobody thought to ask.
Installing the real reference found three defects in a milestone that
was supposed to be finished.

The rest of the roadmap has never had that treatment. M30 and M35–M38
each carry a design that was written down once, from memory, and not
checked against anything that shipped. So each was researched against
languages that have an answer in production; the findings are in
`docs/references.md` §7–§11, and the recommendation table there is the
index.

**Most of what was recorded survived** — the `{ code, env }` closure
pair, monomorphization over erasure, `RcBox` over a side table, refusing
backtracking in the regex engine, a tagged box for `Any`. Research that
only confirmed the existing plan stays in `references.md` and is
deliberately *not* an ADR; this records the five that changed something,
plus the ordering that fell out of them.

### 1 — M37 targets the hybrid, not a bare Thompson NFA

The roadmap said "Thompson construction, not backtracking". Refusing
backtracking is right and unchanged: `(a+)+b` is a pattern a user writes
by accident, and ReDoS is a security bug rather than a performance
quirk. But the entry stopped there, and a Thompson simulation *alone* is
the slow path — Rust's own documentation calls the Pike VM "generally
the most powerful regex engine in the crate" and "simultaneously often
the slowest in practice", because it advances every active state in
lock-step carrying up to `len(regex)` copies of the capture groups.

RE2 and Rust's `regex` both ship a meta engine instead: a **lazy DFA**
finds the overall match span, and the Pike VM runs only on that span
when captures are needed. The lazy DFA builds its states during the
search under a memory cap, at most one per byte examined — which is
what dodges a fully compiled DFA's O(2^m) construction while keeping the
linear-time guarantee.

**Decision**: M37 targets the hybrid and says so before the engine is
written, because retrofitting a lazy DFA means writing the engine twice.
The Pike VM stays as the semantic reference and the always-correct
fallback, and step 1 alone is still a shippable milestone.

### 2 — M30 packs the counts now, and expects a zombie allocation

Two amendments to a choice that is otherwise unchanged.

The roadmap said to grow `%omni.Header` from 16 to 24 bytes and "pack
`strong`/`weak` as two `i32`s if it shows up". **Pack them from the
start**: the header stays at 16 bytes, so there is no growth, no
benchmark to re-run, and no second decision to make later. 2^31 is the
bound Swift already ships against, and exceeding it is a check rather
than a wrap, like every other limit in this language.

More important, the research surfaced a property the entry never
mentioned: under `RcBox` the destructor runs at `strong == 0` but **the
allocation is not returned until `weak == 0`**. Rust's own documentation
is explicit that a `Weak` "does prevent the allocation itself (the
backing store) from being deallocated". That is permanent to the design
— it is precisely why Swift moved to a side table in Swift 4 — and Omni
has an oracle that will notice: M27's `alloc - free` gate counts
allocations, not objects, so a live weak reference legitimately reads as
a live allocation. M30's tests must assert that shape rather than assert
zero, or a correct implementation will look like a leak.

Vale's generational references are recorded as **considered and
deferred** rather than passed over: 8 bytes instead of a second count, a
weak read that is a compare rather than a dereference-and-check, no
zombies, free weak creation, and a reported 2.3x over reference
counting. They lose only because they replace the memory model instead
of extending it — reuse depends on virtual-memory techniques rather than
on the allocator Omni has. **D9** reopens it, where the allocator and
object layout are already in scope.

### 3 — Sized integers are one milestone (M40), not two items in two places

M39 left `Int8`–`UInt64` arithmetic wrapping and recorded why: the
reference interpreter is handed the AST with the checker's results
discarded, so it cannot know a value is a `UInt8` at an arithmetic site.
M38 separately listed "sized-integer printing needs a width-aware
`_stringify_int`".

**Those are the same missing fact.** Both need the interpreter to see
static types; `TypedProgram` already exists and the native backend
already consumes it. Filed apart, each looked like it needed its own
plumbing and neither was worth doing alone.

**Decision**: promote both into **M40**, and schedule it third — ahead
of the rest of M38 — because it closes the *last known case where the
two runtimes can disagree*, and two-runtime agreement is this project's
primary correctness invariant.

### 4 — M36 records why not witness tables, and attaches a remedy

Monomorphization was already the decision and is unchanged. Two things
were missing from the entry.

The rejected alternative was not named, which is what lets a settled
question be reopened. Swift's witness tables pass a type's size and its
move/copy/free operations alongside the value, so one compiled body
works with any type without boxing or monomorphization — bought for
**ABI stability and dynamic linking**, so a shipped library works with
types its compiler never saw. Omni is a whole-program compiler with no
stable ABI to maintain: it would pay a dynamic lookup on every generic
call for a benefit it has no use for. Rust tried a polymorphic design
first and backed off.

And the mitigation for monomorphization's real risk was "measure the
code-size cost" — a number with no remedy attached, which is a number
that gets recorded and ignored. Rust's **polymorphization** is the
principled remedy: a body that does not actually depend on the type
parameter does not need a copy per instantiation. Omni is better placed
than Rust to do it, because OmniIR is typed and M36's instantiation
worklist already knows which substitutions each body used.

### 5 — M35 names the optimisation its representation enables

The `{ code, env }` pair is unchanged and correct. What was missing is
the argument *for* it over the more aggressive alternative.

Roc compiles closures with **lambda sets**: the set of functions a
closure might be is carried in the function *type*, so a closure is a
tagged union and a call is a switch on an integer tag — direct calls,
working inlining, environments that usually stay on the stack.

**Omni should not copy that**, and the reason is a distinction worth
stating once:

> Defunctionalization is an optimisation of the **calling convention**,
> not a different **representation**.

A `{ code, env }` closure can be lowered to a tag switch wherever the
set of targets at a call site is known — which a whole-program compiler
can see, and Omni is one through Phase E — and neither the surface
syntax nor the type system ever learns about it. Lambda sets are a
type-system commitment (`FunctionType` would have to carry the set, and
the checker to unify sets) for a win available at lowering time. Ship
the general form in M35; specialise in Phase D. That also keeps the
escape hatch: a closure whose target set is genuinely unknown still
works, where a lambda-set design must prove the set finite up front.

Related: closure environments allocate through the ordinary ARC path,
and **D4's partial escape analysis** stack-promotes them. A closure
environment has a syntactically visible lifetime, so it is an unusually
easy case for that pass — and a second stack-allocation mechanism built
for closures alone would be work D4 then has to route around.

### The order, which the research also changed

Four of the remaining milestones unblock each other, and one was
scheduled behind something it does not depend on. Recorded in the
roadmap: **M35** (closures — the most unblocking item there is), then
**M36** (generics — M38's `Any` decision is explicitly supposed to
follow it), then **M40** (the last runtime divergence), then **M30**
(depends on nothing), then the rest of **M38**, then **M37** (which
wants M35 to exist first). Phase D after, with atomic refcounts as the
gate before anything concurrent.

**Consequences**: `docs/references.md` gains §7–§11 (~290 lines) and 20
sources; its recommendation table now has a row for every unresolved
item, which is what makes it an index rather than a summary. The roadmap
gains M40, an execution order, and two previously untracked defects —
**no float exponent literal** (`1.0e300` does not parse, and spec/01
confirms Omni has no exponent syntax at all) and **a generic-class
refusal that names neither the feature nor its milestone**. No item in
the inventory is now left with "measure it and decide later" as its
whole answer.

---

## 47. M35 — closures as one boxed object, not a `{ code, env }` pair

**Status**: accepted and implemented.

**Context**: M35 makes a function a first-class value — a `def (...) { ... }`
literal, a top-level function passed by name, `map`/`filter`/`reduce`
with a callback, and closures that capture. ADR #46 recorded the
representation as a **`{ code, env }` pair**: a two-word value carrying a
code pointer and a pointer to a separately-allocated environment object.
Implementing it forced one refinement, recorded here because it changed
the representation #46 named.

**Decision — a function value is a single managed box**, laid out
`{ i8* code, capture0, capture1, ... }` and referred to by an ordinary
pointer, not a two-word `{ code, env }` value. The captures *are* the
environment, allocated in the same box as the code pointer rather than
behind a second one.

Three reasons, all of them "reuse what exists":

1. **It is a bare managed pointer, so ARC already covers it.** Omni's
   ownership machinery — `is_managed`, `_own_temporary`, `_as_owned`, the
   cleanup stack, the leak oracle, the per-object `destroy` header slot —
   is defined over *pointers to heap objects*. A closure box is exactly
   that: it retains, releases, and runs a destructor that frees its
   managed captures through the same paths a class instance or an enum
   does. A `{ code, env }` value is neither a scalar nor a managed
   pointer; it would have been a *third* value kind, needing its own
   retain/release rule (retain both words? just `env`?) threaded through
   every one of those sites. The box needs none of that.

2. **One allocation, not two.** `{ code, env }` allocates the environment
   separately from wherever the pair is stored; the box is one
   `omni.alloc`. A closure that captures nothing is still one box (a null
   env in the pair would have been a special case at every call).

3. **The calling convention still never needs revisiting**, which is the
   property #46 chose the pair for. Every function value is a pointer to
   a box whose first word is the code pointer, so a call is: load the
   code pointer, call `code(self, args...)` with the box as `self`. Top-
   level functions used as values get a zero-capture box whose code
   pointer is a one-line thunk, so *even a bare function pointer is a
   box* and the convention has no second form. Defunctionalization (the
   Phase D follow-up #46 describes) applies unchanged — it rewrites the
   *call*, wherever the target set is known, and never sees the box.

The box is modelled on the enum layout (ADR #39) deliberately: a
per-closure struct, a per-closure destructor that releases exactly the
managed captures, allocation at the box's own size. `make_closure`,
`closure_capture` and `closure_call` are three new OmniIR opcodes, and
`ClosureLayout` records the impl symbol and capture types the same way
`EnumLayout` records variants.

**Capture is by value, at creation time** (the rule `spawn` settled on,
ADR #37): the closure snapshots each captured local's *current* value
into its box, so a loop variable captured late is not a bug factory —
`for i in 0..3 { push(fns, adder(i)) }` gives three closures that see 0,
1, 2. Enclosing **locals** are captured; **globals** (top-level `var`s,
other `def`s, builtins) are reached live, not copied — a global is
shared program state by definition, and both runtimes treat it
identically, which is the invariant that actually matters. The free-
variable set both runtimes capture is computed once, in `freevars.py`,
so the tree-walker and the native backend can never disagree about it.

`map`/`filter`/`reduce` lower to **counted loops that `closure_call` the
callback**, not to runtime helpers: a loop over the existing array ops
works for any element and result type with no per-type C code, and
inherits the array/ARC machinery whole. `reduce` releases the previous
accumulator before storing the next, so a String-building reduce neither
leaks nor uses-after-free.

**Also in this milestone**: `NilType` was renamed **`NoneType`** (prints
as `None`, the type of a function or closure with no `-> T` and of the
mutating builtins) — a naming change requested during the work, distinct
from `Option`'s `none` *value*.

**Consequences**: `examples/09_stdlib_breadth.om` compiles natively and
matches `omni run` byte for byte, closing the first of the six remaining
example cuts. Function values flow through arrays, captures, returns and
nested closures, all leak-free (`alloc == free`). The `{ code, env }`
line in ADR #46 and `references.md` §7 is superseded by the box; the
optimisation argument in #46's §5 (defunctionalization over lambda sets)
stands unchanged, because it was always about the calling convention,
which the box keeps.

---

## 48. M36 — generics by monomorphization, in the backend only

**Status**: accepted and implemented.

**Context**: `identity<T>`, `Box<T>`, `show<T: Displayable>` — user
generics (M6b) have type-checked since Phase A2 and run under `omni run`
by **erasure**: the tree-walker binds `x` to whatever value arrives and
never needs `T`'s machine type. The native backend rejected every
generic declaration, which was the last whole-declaration scope cut and
the sole blocker for `examples/10`.

**Decision — monomorphize, do not erase** (as ADR #46 §research and
references.md §8.2 recorded, unchanged). One specialization per distinct
concrete instantiation, keyed on the substituted type tuple:
`identity(5)` and `identity("x")` compile to two functions,
`identity$Int` and `identity$String`, each with fully concrete types.
Erasure would force every `T`-typed value into a boxed representation and
a generic call to pay a dynamic cost — Omni's slogan is that it does not.
Witness tables (Swift) buy ABI stability and separate compilation for
that boxing cost; Omni is a whole-program compiler with no stable ABI to
keep, so it would pay Swift's price without having Swift's problem. Rust
tried a polymorphic backend first and moved off it.

**How it is built — reuse the mechanism that already existed.** M29's
per-instantiation `Option.Int`/`Result.Int.String` enums and M26a's
trait-default monomorphization were the same idea in miniature; M36
generalizes them rather than adding a third:

- A generic function/class is a **template**: it is not declared as a
  function or a class layout up front, it stays in the AST-decl tables.
- At a **call site**, the concrete type tuple is recovered by unifying
  the generic parameter types against the actual argument types (the
  checker already proved they unify; this only reads the binding back),
  and `_specialize_function` emits `identity$Int` on first demand.
- At a **use of a generic class type**, `Box<Int>` is rewritten to a
  monomorphic layout `Box$Int` whose fields and methods are the generic
  ones with `T` substituted. This rewrite lives in one place,
  `_concretize`, applied at every point the backend reads a type out of
  the checker — so the rest of the backend only ever sees concrete
  machine types and needs no generics awareness at all.
- Instantiations are collected **transitively** (a generic that calls
  another generic instantiates it too) on a **worklist to a fixed
  point**, shared with M35's closure worklist since each can spawn the
  other. A depth bound rejects a non-terminating generic (`f<T>` calling
  `f<Array<T>>`) with a real diagnostic rather than a hang.
- Method bodies of a specialized class are **deferred** to the worklist,
  not lowered inline, for the same reason a closure body is: the lowering
  owns a single builder, and defining one function while another is in
  flight would clobber it.

**The `TypeVar`s never reach the machine.** A specialization is lowered
with a substitution active, applied to every type the checker recorded
for the body (which are written with `TypeVar`s in them). Non-generic
code carries an empty substitution and is unchanged.

**Code-size risk is real; the remedy is named** (references.md §8.2).
Monomorphization's cost is binary size, not speed. Rust's
**polymorphization** — sharing one copy where a body does not actually
depend on its type parameter — is the principled bound, and Omni is
better placed to do it than Rust is: OmniIR is typed and the
instantiation worklist already records which substitutions each body
used. Deferred until a benchmark on `benchmarks/` says it is needed, not
built speculatively.

**Consequences**: `examples/10_generics_and_option_sugar.om` compiles
natively and matches `omni run` byte for byte — the last of the
whole-declaration scope cuts, closed. Generic functions, generic classes
and their methods, multiple type parameters, generics nested in generics
(`Box<Box<Int>>`), generics through `map`/closures, and trait-bounded
generics all compile and are leak-free (`alloc == free`). The example
gate has four cuts left: `13` (`weak` — M30), `15` (sized-int — M40),
`16` (`extern` — M38), `18` (boxed `Any` — M38).

---

## 49. M40 — sized integers, checked at their own width in both runtimes

**Status**: accepted and implemented.

**Context**: M39 made plain `Int` arithmetic panic on overflow and
declared sized integers (`Int8`..`UInt64`) "the one place Omni's integer
arithmetic is unchecked" — they wrapped at their own width. Worse, they
wrapped *differently* from `omni run`: the interpreter holds every
integer in a Python `int`, which has no range, so `Int8` 100 + 50 was
`150` under `omni run` and `-106` in a compiled binary — two different
wrong answers, and the last known case where the two runtimes could
disagree, which is this project's primary correctness invariant.
`examples/15` also could not compile at all: the native `print` had no
case for a sized integer, and a `UInt64` above 2^63 would have printed
negative.

**Decision — apply M39's rule at every width, in both runtimes, and make
the interpreter see static types to do it.** Three parts:

1. **Native checked arithmetic** (`int_arith_sized`, `int_divide_sized`):
   `+`/`-`/`*` through `llvm.{s,u}{add,sub,mul}.with.overflow.iN` at the
   operand width, `/`/`%` with the width's zero and (signed) `MIN / -1`
   checks — the exact shape M39 built for `i64`, parameterized by width
   and signedness. An overflow panics rather than wraps.

2. **The interpreter sees the checker's result.** The tree-walker
   computes in unbounded Python `int`s, so it cannot know a value is an
   `Int8` from the value alone. Rather than change the value
   representation (a `SizedInt` wrapper threaded through every operation),
   `TypedProgram` — which already exists and which the native backend
   already consumes — is threaded into `Interpreter`, and one method,
   `_fit_sized`, reads the arithmetic node's static type and holds the
   result to that width. This keeps the interpreter's "walk the AST"
   character: it is one lookup and one range check at the return of an
   arithmetic node, the sized counterpart of M39's `_fit_int`. An
   `Interpreter` built without a `TypedProgram` (a test that skips
   checking) simply gets no sized check, which is sound because it has no
   sized program to run.

3. **Signedness at the two places it is observable.** An unsigned sized
   value **prints unsigned** (`%llu`, after zero-extension) — `%lld`
   would render a `UInt64` above 2^63 negative — and **compares
   unsigned** (`icmp_unsigned`): `UInt8` 200 is 200, not the -56 a signed
   compare sees, so `byte > 0` is true. The comparison counts as unsigned
   whenever either operand is an unsigned sized type, so `byte > 0`
   against a bare literal still does the right thing.

**Consequences**: `examples/15_sized_integers.om` compiles natively and
matches `omni run` byte for byte. Every sized width, signed and unsigned,
agrees between the two runtimes across `+`/`-`/`*`/`/`/`%`, comparison
and printing, and an overflow panics in both rather than producing two
different wrong values. **After M40, no Omni integer arithmetic is
unchecked, and the two runtimes have no known disagreement left** — the
invariant M39 set out to reach. The example gate has three cuts left:
`13` (`weak` — M30), `16` (`extern` — M38), `18` (boxed `Any` — M38).

---

## 50. M30 — `weak`/`unowned` natively: two counts in one header

**Status**: accepted and implemented.

**Context**: `weak parent: Node?` and `unowned owner: Owner` — non-owning
reference fields (M15) — have worked under `omni run` since Phase A2, but
the native backend *rejected* them (ADR #46 made the rejection loud after
an earlier version silently treated them as strong, printing the opposite
of what `examples/13` says and leaking a cycle). Closing `examples/13`
needed real weak references in the compiled runtime.

**Decision — a second count in the object header, Rust's `RcBox`, not a
side table.** The header becomes `{ i32 strong, i32 weak, destroy* }`, and
it stays **16 bytes**: two `i32`s where M26b had one `i64`, so no object
grows. `strong` is the reference count every managed value already had;
`weak` counts the `weak`/`unowned` fields pointing at the object. The
destructor runs when `strong` hits zero (the object is logically dead);
the storage is handed back only when `strong == 0 && weak == 0`, so a
weak read can still observe a dead object's header and answer safely
rather than dereferencing freed memory.

The alternatives were considered and rejected:
- **Objective-C's global weak hash map** makes weak *reads* fast but pays
  a mutex and a hash on every object create and destroy — a cost on
  every object for a feature few objects use.
- **Swift's side table** spares objects that never have a weak reference,
  at one indirection for those that do. Packing two `i32`s into the
  space one `i64` already occupied means *no* object grows and *no*
  object indirects, so the side table's savings do not apply.
- **Vale's generational references** (an 8-byte generation, a weak read
  that is a compare, no zombies) were deferred, not overlooked: they
  replace the memory model — reuse depends on virtual-memory tricks
  rather than the allocator Omni has — and belong to D9, where the
  allocator and layout are already on the table.

**Mechanics.** A `weak`/`unowned` field stores a **raw pointer to its
target** (`Node*`, not the `Option<Node>` the checker types it as) and
bumps the target's `weak` count. `weak_store` takes the target out of the
value it is given, weak-retains it, and drops the strong reference that
value carried, so the field never holds the target strongly.
- A **weak read** is `strong == 0 ? none : Some(retain(p))` — it builds
  the `Option` on demand, strong-retaining the target when it is still
  alive so the `Some` owns a real reference. spec/04 described a
  proactive nil-out walking a `(holder, field)` set at the moment of
  dealloc; that is over-specification (Omni can observe a weak slot only
  by reading it, so the two are indistinguishable), and the O(1) read
  ships instead, with spec/04 stating the *guarantee* rather than the
  mechanism.
- An **unowned read** shares the mechanism and **panics** where a weak
  read is `none`: the target is gone and `unowned` trusted it would not
  be.
- The object's own destructor **weak-releases** each `weak`/`unowned`
  field, which is what finally frees a target this object outlived.

**The zombie allocation is expected, and tested for.** Under `RcBox` the
destructor runs at `strong == 0` but the storage is not returned until
`weak == 0`, so an outstanding weak reference legitimately reads as a
live allocation. `examples/13` still balances `alloc == free` at exit
because every weak reference is itself dropped by exit; the M30 tests
assert that shape (`alloc == free` once the weak references are gone, a
panic-abandoned count where a program exits through an unowned panic)
rather than assuming zero at every intermediate point.

**Non-atomic still.** The two counts are updated with plain loads and
stores, like the single count before them — the backend is
single-threaded (`spawn`/native threads are gated on atomic refcounts,
tracked in the roadmap), and routing every count change through
`retain`/`release`/`weak_retain`/`weak_release` keeps that a contained
change when the day comes.

**Consequences**: `examples/13_weak_and_unowned_references.om` compiles
natively and matches `omni run` byte for byte — a weak reference nils to
`none` when its target dies, an unowned read after the target dies panics,
and a cycle through a weak field is reclaimed. All leak-free. Overflowing
the 2^31 count is a check, not a wrap, the way every other Omni limit is.
The example gate has **two** cuts left: `16` (`extern` — M38) and `18`
(boxed `Any` — M38), both M38. **Both closed by M38 — see ADR #51 and
#52. The gate is empty.**

---

## 51. M38 — FFI for real: safe by restriction, not by `unsafe`

**Status**: accepted and implemented.

**Context**: M18 gave `extern def sqrt(x: Float) -> Float from "libm"` a
grammar and a type check, and stopped there: calling one raised
"FFI calls aren't linkable yet". That was the right cut when there was
no native backend to link against. There is one now, and Phase E's
self-hosted driver needs the boundary to work.

Two questions had to be answered together, because answering either one
alone produces a language that cannot keep its own promises.

**First: what may cross?** Every systems language with an FFI has an
`unsafe` escape: Rust's `unsafe extern`, C#'s `unsafe`, Zig's explicit
pointer casts. Omni has none, deliberately — the north star is "as safe
as Rust or safer", and Rust's *safe* subset cannot call C at all. Three
options:

1. **Add `unsafe` to the language** so `extern` can take any type. The
   honest version of what every other language does, and a permanent
   widening of the language's surface for one feature.
2. **Allow everything and hope.** Not a candidate; a C function handed
   an Omni `Array<String>` would see an ARC header it knows nothing
   about, and a returned `char*` would enter the refcount graph
   uncounted.
3. **Restrict the boundary to types the C ABI and Omni already agree
   on**, and refuse the rest at the declaration.

**Decision: (3).** `Int`, `Int8`–`Int64`, `UInt8`–`UInt64`, `Float`,
`Bool`, and `None` as a return type — every one a scalar passed in a
register, with no layout for a C function to violate and no ownership
to transfer. `TypeChecker._check_ffi_type` enforces it at the
*declaration*, so a program that could not be called safely does not
type-check in either runtime, and the error says why. **The restriction
is the safety story**, which is what lets Omni have an FFI and still
have no `unsafe`.

What that costs is real and worth naming: no strings, no arrays, no
structs, no callbacks, no opaque handles. A C API taking a `char*` is
out of reach today. The way in is not `unsafe` — it is a *specific*
widening with its own design, earned one type at a time (a borrowed,
NUL-terminated `String` argument is the obvious first candidate, since
Omni strings are already NUL-terminated `i8*` and a borrowed argument
transfers nothing). That is a future milestone, not a hole left open.

**Second: what does `omni run` do?** The reference interpreter is the
semantics; the bar for every milestone since M19 is that a compiled
binary's stdout matches it byte for byte. An FFI the native backend
performs and the interpreter simulates would be two implementations of
libm free to disagree — and a `sqrt` that rounded differently between
them would be invisible until it wasn't.

**Decision: the interpreter calls the real function too**, through
`ctypes` and `ctypes.util.find_library` — the stdlib's own C ABI and the
same platform library search the linker performs, so `"libm"` resolves
in `omni run` exactly as `-lm` resolves in `omni build`. No new
dependency. `omnilang/ffi.py`.

Resolution is **eager**, at the declaration rather than on first call,
for the same reason: a compiled binary fails at link time on a symbol
that does not exist, before printing anything. Lazy resolution would let
`omni run` produce output `omni build` never gets far enough to reach.

**Implementation**: `ExternFunction` in `ir/core.py` and
`Module.externs` — deliberately *not* a `Function` with zero blocks,
which every pass that walks `module.functions` would have had to
special-case. `IRToLLVM._declare_externs` emits one LLVM declaration per
signature; the call site is byte-identical to an Omni function's,
because the types already agree. `cmd_build` derives one `-l` per named
library from `ffi.link_flags`, the same function the tests link with.
An argument is range-checked against its declared width before the call:
an `Int` silently truncated to `Int32` at the boundary is a wrong
answer, and it is the single most common FFI bug in any language.

**Consequences**: `examples/16` calls libm and libc for real and matches
`omni run` byte for byte. The example's own text now demonstrates the
`Int` ↔ `int64_t` mapping, because `Int` is *not* C's `int` and a
function declared `int` needs `Int32` — which is the first thing a
reader needs to know and the first thing they would otherwise get wrong.
spec/11-ffi.md rewritten.

---

## 52. M38 — `Any` as one tagged box, and a checked unbox

**Status**: accepted and implemented.

**Context**: `Map<String, Any>` type-checks and runs under `omni run`,
and had no machine representation at all — `examples/18` was the last
example the native backend refused. `Any` is the checker's
"accepts everything" answer, and `assignable()` treats it as a wildcard
in **both** directions, which turns out to be the whole design problem.

**The representation.** A managed heap box, `{ i64 tag, i64 payload }`,
behind the standard ARC header — so an `Any` retains, releases and is
counted by the leak oracle exactly like a String or an Array, with no
new drop path anywhere. Adding `AnyType` to `is_managed` and
`"omni.Any"` to the codegen's pointer predicate is what makes a
`Map<String, Any>` release its values: the container runtime asks that
one question about its value type, so nothing else had to change.

**Not NaN boxing**, and the reason is worth keeping. NaN boxing pays off
when the dynamic representation is the *universal* one — halving its
size halves the program's memory traffic. In Omni every value is
statically typed and unboxed except the ones that reach `Any` through
`Map<String, Any>` and little else, so the cache argument is being made
about a representation most programs never instantiate. Against that, it
would make `Float` the special case in the one type whose `nan`
behaviour ADR #44 and #45 have just finished specifying exactly.

**The unbox is checked.** This is the part with teeth. Because `Any` is
assignable in both directions, `let n: Int = m["name"]` on a
`Map<String, Any>` type-checks, and there is nothing static left to
catch it. Three answers:

1. **Trust it.** What an unchecked cast does, and precisely the hole
   `Any` would otherwise open in an otherwise statically typed language.
2. **Require an explicit cast or a `match` on the dynamic type.** The
   sound, larger design: new syntax, a new pattern form, and a migration
   for every program that already relies on bidirectional `Any`.
3. **Check the tag at the boundary and panic on a mismatch.**

**Decided: (3)**, in both runtimes, with the same wording — "this Any
holds a String, but Int was expected". It is what Omni already does
everywhere else a static promise cannot be kept statically: bounds
checks, integer overflow (ADR #45), unowned reads after death (ADR #50).
Option (2) stays available later as an *ergonomic* addition on top of a
sound runtime, which is the right order; shipping it first would have
meant shipping (1) in the meantime.

Finding this closed a live soundness hole in the reference interpreter,
not just a gap in the backend: before M38, `let n: Int = m["name"]`
carried the Python `str` onward and failed somewhere unrelated, or
printed the wrong thing. `interpreter._check_dynamic` now runs the same
check, at `_coerce_int_to_declared_float` — the one funnel every
declared-type site already passes through (let/var, parameters, returns,
class fields, container elements), so no new call sites were needed.

**Scope cut, named**: the box holds `Int`, `Float`, `Bool`, `String` and
`None`. An `Array`, `Map`, class instance or enum inside an `Any` is
refused at the boxing site with a message that says so. `omni run`
handles them, so this is a compile-time refusal and not a wrong answer —
the same discipline M40's sized-ints-in-containers cut follows. Closing
it needs the box to carry an element type for the renderer, which is the
same missing fact in both places and should be fixed once.

**Consequences**: `examples/18` compiles natively and matches `omni run`
byte for byte, leak-free. **With `16`, the example gate is empty — every
example in the repository compiles natively.**

---

## 53. M37 — regex: the engine is written in Omni, and it cannot backtrack

**Status**: accepted and implemented.

**Context**: the last language-completeness milestone, and deliberately
last: it is built *on* M33's String functions and M35's closures, and a
regex engine written before `split`/`find` existed would have duplicated
them.

**Three decisions, and each one closes off a whole class of later
regret.**

### Never backtracking

Perl/PCRE-style backtracking has exponential blowup on patterns a user
can write by accident — `(a+)+b` against a string of `a`s is the
canonical one, and Python's own `re` needs roughly a third of a second
for **22** characters. ReDoS is a security bug, not a performance quirk.
Go's `regexp` and Rust's `regex` both refuse backtracking for exactly
this reason, and Omni's north star ("as safe as Rust or safer") makes it
the only defensible choice.

So: a Thompson NFA, simulated by a Pike VM. `seen[pc] == step` bounds
the whole engine — a program counter is added at most once per input
position — which makes the work O(len(pattern) × len(input)) on *every*
input. Measured: 2000 `a`s against `(a+)+b` returns immediately, and
doubling the subject roughly doubles the time.

**The consequence is stated up front rather than discovered: no
backreferences and no lookaround.** Neither is expressible in a finite
automaton, and pretending otherwise is precisely what forces an engine
back into backtracking. Written into spec/09 rather than left to be
found.

### Written in Omni, not in either runtime

`std/regex.om` — the standard library's first module. The tree-walker
and the compiled binary run the *same source*, so there is no second
implementation free to disagree with the first, and the byte-for-byte
bar this project holds every milestone to costs nothing extra here.
It is also Phase E's thesis demonstrated on something real: a regex
engine is a good-sized proof that the language carries work.

That needed one small addition: an `import` whose path is not
explicitly relative resolves against the Omni installation
(`import "std/regex.om"`), rather than against the importing file. Two
rules, not a search path with precedence — `./` means "next to me" and
anything else means "shipped with Omni" — so which file an import names
never depends on what happens to sit in the current directory.

**Verified against an independent implementation.** Because both Omni
runtimes execute the same engine, agreeing with each other proves
nothing about whether the engine is *right*. `stress/regex_sweep.py`
compares 4836 (pattern, subject) cases against Python's `re` — an
independent, mature implementation of the same leftmost-first semantics
— through both runtimes. Zero disagreements.

### Leftmost-first, and the single pass that makes it affordable

Matching is leftmost-first: the earliest start wins, and among matches
starting there the pattern's own alternation order decides. `a|ab` finds
`a` in "ab". That is Perl, Python, Go and Rust; POSIX leftmost-longest
would find `ab`, and would surprise every user Omni has. The Pike VM
gets it from thread priority — threads are kept in preference order and
a match cuts every thread behind it, which is one line.

**The mistake worth recording**: the first version ran the simulation
once per starting position, which is O(n²·m) on an unanchored search and
is what the obvious implementation gives you. The fix is the standard
one and is *simpler* than what it replaced: seed a fresh thread at the
current position on every step, appended last so every earlier start
still outranks it, and stop seeding once a match is recorded. One pass,
O(n·m). Each thread carries its own start position — capture slot zero,
and the only slot v1 keeps, since the surface returns whole matches and
a full capture array per thread is the cost Rust's own documentation
names as the Pike VM's main expense.

A literal-prefix prefilter reuses M33's `find` to choose where the pass
begins. The lazy DFA (roadmap step 3) is **not** here: it is performance
work behind an unchanged surface, and the NFA was built to be shared by
both, which is the thing that had to be settled now.

### The surface

`regex(pattern) -> Result<Regex, String>` compiles once; an invalid
pattern is a `Result`, not a panic, because patterns are often data and
a program that reads one from a config file should be able to report the
problem rather than die. Then `regex_match`, `regex_find`,
`regex_find_all`, `regex_replace`, `regex_split`, and `regex_span` as
the primitive.

There is deliberately **no** convenience form taking a pattern String
and caching on it. It reads better and it hides the cost: the compile is
the expensive step, and a cache keyed on the pattern string is a global
the program can neither see nor bound. The explicit form is one extra
line, and Omni asks for the line.

No `/pattern/` literal either — patterns are Strings, which keeps the
lexer unchanged and the escaping rules already known.

**Consequences**: `examples/21_regex.om` compiles natively and matches
`omni run` byte for byte, leak-free across 25,240 allocations.

**Two real bugs found by writing it**, neither about regex:

- **Arrays and maps had value semantics under `omni run` and reference
  semantics natively.** The interpreter rebuilt the container at *every*
  annotated slot — `let`/`var`, parameters, returns, class fields — so a
  function that appended to the array it was passed was invisible to the
  caller under `omni run` and visible in a compiled binary. spec/04
  makes containers reference types, so the backend was right. Fixed by
  returning the original object whenever the widening walk converted
  nothing.
- **An owned local live at a `panic` was reported as a leak.** The
  ownership verifier's "owned but never consumed" check did not know
  what its own cleanup-coverage walk already knew: `exit`, `panic` and
  `unreachable` end the process, so a value outstanding at one is
  *abandoned*, which spec/07 makes deliberate. Nothing before M37 had
  held an owned value across a panic site.

---

## 54. M41 — bitwise: on the integer types, and the only unchecked ones

**Status**: accepted and implemented.

**Context**: Omni had **no** bitwise operators. Not a weak set — none:
`&`, `|`, `^`, `~`, `<<` and `>>` were all `error: unexpected
character`. A language that cannot express a hash, a bitset, a flags
word, a checksum or a PRNG is not a systems language, and every one of
those is ordinary code.

### A separate `Bits` type was the first idea, and it was wrong

The obvious design is a distinct family — `Bits8`…`Bits64` — sealing
"bag of bits" away from "quantity" so `count + flags` cannot typecheck.
It has real arguments: arithmetic on a flags word is nearly always a
bug, and a type with no `+` catches it.

**Rejected**, for two reasons that compound.

First, `UInt64` *already is* a 64-bit pattern. A second family would
restate what the sized types say, and every function taking one would
need a converting twin. Omni's north star is "as easy as Python for
every developer"; two parallel integer hierarchies is the shape that
makes people bounce off a language, and the gain — catching `count +
flags` — is small next to it.

Second, and decisively: **the code that wants bitwise operators also
wants arithmetic.** FNV-1a is `h = (h ^ byte) * prime`. A type that
refused `*` would not be the type hash functions are written in, and a
type that allowed it would be `UInt64` with extra steps.

So: bitwise operators on the integer types Omni already has.

### They are the only integer operations with no runtime check

Every arithmetic operator in Omni panics on overflow (ADR #45, #49),
because a wrapped sum is a number that is not the answer. `&`, `|`, `^`
and `~` need no check at all, and this is a fact about them rather than
a concession: **every bit pattern of a given width is a value of that
width**, so these cannot produce a result that does not fit.

One instruction, no branch, no flag test — where `iadd` is an
instruction plus both. That is worth stating because it is the
performance argument for putting bit manipulation on the integer types
rather than behind any checked abstraction: the fast path is the only
path, and it is fast because of what the operation *is*.

### Precedence follows Python and Rust, not C

C placed `&`, `^` and `|` below `==`, so `flags & MASK == 0` means
`flags & (MASK == 0)` — the best-known precedence mistake in
programming, and one that compiles. Omni binds all of them tighter than
a comparison, so the line reads as it looks. Loosest to tightest: `|`,
`^`, `&`, then the shifts, which sit just above `+`/`-` so `1 << n - 1`
is `1 << (n - 1)` — the mask you meant.

That choice cost one thing: `Box<Box<Int>>` lexes its tail as a single
`>>`. The **parser** splits the token, not the lexer, because only the
parser knows it is in a type context — a lexer that special-cased `>>`
would break `a >> b` everywhere else. C++11, Rust, Java and C# all
landed on the same answer.

### A shift at or past the width is *defined*

`x << 64` on a 64-bit value is undefined behaviour in C, `poison` in
LLVM, and a panic in Rust's debug mode. Omni defines it: every bit moves
out, so the answer is `0` — or the sign fill for an arithmetic `>>`,
which is the same rule applied to the sign.

This is **not** the wrapping that ADR #45 refused. Wrapping gives a
number that is not the answer; shifting every bit out of a fixed width
gives exactly the answer, because truncation to the width is what a
fixed-width shift *means*. The distinction is the same one that ADR #45
drew, applied in the other direction.

It is also the case that matters in practice. `hash >> (64 - k)` with
`k == 0` is ordinary, correct bucket-selection code, and it is
undefined behaviour in C. Here it asks for the top zero bits and gets
zero. The cost is a compare and a `select` — branchless, and Phase D
deletes it wherever the count is a constant in range.

A **negative** count panics. It has no defined answer at any width, so
it stands where a negative array index does.

`>>` is arithmetic for a signed type and logical for an unsigned one,
decided by the operand's own type exactly as `<` already is.

### Wrapping arithmetic, spelled as functions

Hashes, PRNGs and checksums need modular arithmetic, which Omni's `*`
correctly refuses. `wrapping_add`, `wrapping_sub` and `wrapping_mul`
provide it.

**Not** Swift's `&+`/`&-`/`&*` operators. Wrapping is rare and
load-bearing; a reader should not have to notice that one glyph differs
from another to see that a multiply is modular. Omni's pitch is
readability, and `wrapping_mul` reads. The verbosity falls on exactly
the code that should be conspicuous.

### An integer literal adopts the other operand's width

Found while writing the example, and it made the sized types usable for
the first time. `let b: UInt8 = 200; b + 55` did **not** compile —
M17's rule is that a sized type never implicitly mixes with `Int`, and
a literal synthesizes as `Int`. That rule stands for two *types*
(`Int8 + Int16` is still an error), but a literal is not a type: it is a
number with no width until the context gives it one, exactly as in Rust.

The chain reaches through `-` and `~`, since `~0xFF` is as much a
written-out constant as `0xFF` is, and the range check comes along:
`b + 300` now fails naming `UInt8` rather than `Int`.

This also fixed a documentation bug — `docs/manual.md` had claimed
`byte + 55` worked since M17. It never had.

### Consequences

`examples/22_bitwise.om` compiles natively and matches `omni run` byte
for byte. Hex, binary and octal literals with `_` separators came along,
because bit work in decimal is unreadable. A real xorshift64 PRNG
written in Omni matches a reference implementation exactly;
`stress/bitwise.om` runs a Sieve of Eratosthenes over a `UInt64` bitset
(1229 primes below 10000) and checks six bitwise identities over 20,000
random 64-bit values, with zero failures and zero leaks in both
runtimes.

**Still open, and named**: no `rotate_left`/`rotate_right`,
`count_ones`, `leading_zeros` or `trailing_zeros` — each is one LLVM
intrinsic (`fshl`, `ctpop`, `ctlz`, `cttz`) and a builtin, and they are
the obvious next increment. No byte access on a String either
(`byte_at`), which is what a *string* hash needs; `chars` plus `to_int`
covers digits only.

---

## 55. A String is NUL-terminated, and that is what lets one cross the FFI

**Status**: accepted and implemented.

**Context**: ADR #51 closed the FFI boundary to everything but
register-passed scalars and named the cost — "a C API taking a `char*`
is out of reach until a specific, designed widening." This is that
widening, and finding the right shape for it turned up a live bug.

### The bug: `len` disagreed between the two runtimes

A native Omni String is a bare NUL-terminated `i8*` with no length
beside it (M26b-2), so `len(s)` is `strlen`. The reference interpreter
holds a Python `str` and `len` counts characters. For every string the
language could previously *produce* those agree — but `read_file` can
read a file containing a NUL byte, and then:

```
omni run  -> 3
native    -> 1
```

on the same input. Nothing had noticed, because nothing had read a
binary file.

### The fix is a definition, not a patch

**An Omni String contains no NUL byte.** It is a NUL-terminated UTF-8
byte sequence, which is what the native representation has always said
and what the interpreter now enforces. `read_file` reads *text*; a file
with a NUL byte is not text, and it returns `Err` saying so — in both
runtimes, with the same words.

That is a real restriction: you cannot hold binary data in a String.
The right home for binary data is `Array<UInt8>`, which is where it
belongs anyway, and Omni has had sized integers since M17.

Rust draws the same line in the same place, just with two types
(`String` allows NUL, `CString` does not). Omni has one String and
takes `CString`'s rule, because a language with one string type should
have one answer to "what can it hold", and the answer that makes a
String usable at the C boundary with **no copy and no conversion** is
worth more than the ability to keep a NUL in one.

### So a String *parameter* crosses, and a String *return* does not

An Omni String is, at that point, already exactly a `const char*`. It is
passed borrowed: alive for the duration of the call, and no ownership
moves in either direction. No copy, no marshalling, no wrapper — the
same direct call every other extern argument gets.

**A returned `char*` is refused, and that line is the whole design.**
Ownership of a returned pointer is not expressible in a C signature:
`strdup` expects the caller to free it, `getenv` crashes if you do, and
`char *f(void)` does not distinguish them. There is no rule Omni could
apply that is right for both, and guessing would put a foreign pointer
into the ARC graph or leak one. So the boundary stays symmetric: nothing
transfers, in either direction.

That remains the whole FFI safety story, unchanged in character from
ADR #51 — the set of admitted types grew by one, and it grew because
that type turned out to already satisfy the rule, not because the rule
was relaxed.

### Two things found while implementing

**A program may declare a libc symbol the runtime already uses.**
`extern def strlen(s: String) -> Int from "libc"` collided with the
runtime's own declaration and crashed the *compiler* — while `omni run`
happily succeeded, which is a divergence of the worst kind. One module
has one `strlen`: `declare_c` now hands back the existing declaration
when the signatures agree and refuses clearly when they do not, since
two disagreeing declarations of one symbol is an ABI mismatch that
would surface as corrupted arguments rather than as a link error.

**A foreign function that prints interleaved wrongly under `omni run`.**
A compiled program and the C function it calls share one stdout;
`omni run` has two buffers — Python's and libc's — flushing at
different times, so the same program printed the same bytes in a
different order. Both are now drained around every foreign call. The
bytes were never wrong, but "byte-for-byte identical stdout" is the bar
this project holds every feature to, and an ordering difference fails
it.

### Consequences

`examples/16` calls `strlen` and `atoi` on Omni strings, including a
concatenated one and a multi-byte UTF-8 one (`strlen("héllo")` is 6 —
byte semantics, consistently with `len`). Still the same direct call,
still leak-free, still byte-identical.

**Not addressed here, and tracked in `docs/roadmap.md` instead**: `len`
being O(n) at all. Now that a String provably has no interior NUL,
`strlen` is *correct* — it is just not O(1), and `while i < len(s)` is
therefore accidentally quadratic. Fixing that is a representation
change with a real cost (the shared 16-byte ARC header has nowhere to
put a length), so it belongs in Phase D behind a benchmark, not in a
language milestone. The three options and a recommendation are written
down there.

---

## 56. M42 — an O(1) String length, without taxing every other object

**Status**: accepted and implemented.

**Context**: `len(s)` was `strlen`. A native Omni String is a bare
NUL-terminated `i8*` with no length beside it (M26b-2), so the most
ordinary loop in the language —

```
while i < len(s) { ... s[i] ... }
```

— was **O(n²)**: the whole string rescanned once per iteration to
evaluate the bound, and again inside `s[i]`'s bounds check. Two
`strlen`s per character. `std/regex.om` contains exactly that shape, and
so does `benchmarks/programs/word_frequency.om`, which had been in the
suite since M25 without anyone noticing what it was paying.

Rust's `str::len()` is O(1). For a language whose pitch is Rust-class
performance this is not a micro-optimization; it is a complexity bug
hiding in the representation.

### Why it was not simply fixed

The obvious move — put a length word between the header and the bytes —
is blocked by a decision that was right. The ARC header sits *behind*
the payload precisely so every `strlen`, `strcmp`, `strstr`, `puts` and
`printf("%s")` keeps working on an ordinary `i8*`, and so a String stays
one pointer wide. A length word between them would push the header away
from the payload and break the one type-erased `release` every object
shares.

Three real options, and the roadmap recorded them before this milestone
rather than after:

1. **Widen the shared header** to carry a length. Simple, uniform, no
   branches — and **+8 bytes on every heap object** to serve one type.
   With malloc's 16-byte granularity a 32-byte Any box becomes 48: a
   permanent 50% tax on every class, enum and closure, paid to fix
   strings.
2. **A length word in front of the header**, with the free path
   recognising a String. Costs 8 bytes per *string* and one compare,
   on the free path only.
3. **Leave it**, and let Phase D hoist `len(s)` out of loops. Cheapest,
   and it does nothing when the string is reassigned inside the loop —
   nor for the bounds check inside `s[i]`, which is half the problem.

**Decided: (2).**

```
[ i64 len_cache ][ header(16) ][ bytes... NUL ]
                                 ^ the i8* Omni holds
```

The header still sits immediately behind the characters, so
`_header_of`, `retain`, `release`'s counting and every weak operation
are **untouched**, and the pointer is still an ordinary C string. Only
the base of the allocation moves, and that matters in exactly one
place: `free`.

`release` recognises a String by its **destructor pointer** — a
distinct `omni.destroy.string` whose body is empty, existing only as a
tag — and hands back `p - 24` instead of `p - 16`. That pointer is
already in a register three instructions earlier, where `release` loads
it to call the destructor, so the cost is a compare and a `select` on
the path that runs once per object.

### The cache is lazy, and that is the safety argument

The length is **not** written by whoever allocates the string. It is
born as a negative sentinel; `len` measures once with `strlen` and
stores the answer.

That is deliberate and it is the part worth defending. There are
seventeen places that allocate a String, and several of them do not
know the final length when they ask for the memory: `snprintf` into a
fixed 24-byte buffer, `read` into a file-sized one that may come up
short. A design where each producer reports its own length would be
seventeen opportunities to report it wrongly, and a wrong length here is
not a crash — it is a **silently truncated string**, the exact failure
class this project refuses everywhere else.

Measuring on demand means a new String producer needs to know nothing
about the cache at all. It is sound because an Omni String is
immutable: there is no `s[i] = x`, and concatenation builds a fresh
buffer, so a measured length can never go stale.

String *literals* are the one case where the length **is** known at
compile time, so it is written into the global and `len` on a literal
never calls `strlen` at all.

### The hazard, named

This design has exactly one way to corrupt a heap: a value tagged
`omni.destroy.string` that does *not* have the prefix, or the reverse.
Both producers write the layout and the tag in the same breath —
`string_alloc` in one function, and the literal emitter in one
initializer — so they cannot drift, and a test asserts it directly
because nothing else can.

The other hazard is subtler and is why this change stopped where it
did. Several runtime helpers call `strlen` on an **interior** pointer
(`text + offset`, inside `split`, `trim`, `find`), and such a pointer
has no header and no prefix — reading a "cache" there would read
adjacent bytes as a length. Only two call sites were converted, both
provably whole-String values and both the hot ones: `s[i]`'s bounds
check and `+`'s operand lengths. The remaining `strlen` calls are each
O(n) once per operation rather than once per character, and converting
them needs a per-site argument about whether the pointer is a start.
Tracked, not guessed at.

### Measured, not claimed

`benchmarks/programs/string_scan.om` is new, and it is deliberately
larger than the rest of that directory: the existing programs run in
20–140 ms, and this suite's noise floor at that size is wider than most
effects — measured here as `matrix` swinging between −3.9% and +17.5%
across identical runs. A complexity change has to be measured where the
complexity shows.

```
before (O(n) len):  6.93s  7.11s  7.08s
after  (O(1) len):  0.07s  0.07s  0.07s
```

**~100×**, on identical output, and the factor grows with the input
because it is a complexity change rather than a constant-factor one.

Allocation counts are unchanged across every example and stress program
— `19_string_library` 91, `21_regex` 25,240, `stress/regex_engine`
593,968 — which is the check that the accounting moved with the layout.
`leaks --atExit` reports zero leaks and, more to the point, no malloc
error: freeing the wrong base would abort there rather than show up as
a leak.

---

## 57. D3a — ownership forwarding, and the step that turned out to be unreachable

**Status**: accepted and implemented.

**Context**: D1 made ARC's cost falsifiable and the number was bad.
`rc_churn` executed three reference-count operations per allocation and
every one of them was written down by the lowering rather than asked for
by the program. D2 put `dup` and `drop` in the IR precisely so that
something could delete them; this is the first pass that does.

The roadmap's D3 had four steps, in order. **Step 1 does not exist**,
and finding that out is the first result of the milestone:

> Delete `dup` whose result is unused, and `drop` of a `TRIVIAL` value.
> Pure bookkeeping, and the largest single win available.

A `dup` produces an *owned* value, and D2e's verifier refuses a function
where an owned value is never consumed. A dead `dup` is therefore not IR
this compiler can hold — the rule written to end the leak bug class
(ADR #33) had already made the first optimisation a no-op rather than
enabling it. `tests/test_ir_opt.py` asserts the rejection, so the
absence of a pass is pinned by a test rather than left as an
implementer's note. The same applies to `drop` of a trivial value: the
lowering gates every drop on `is_managed`, so there are none to delete.
Two of the four planned mechanisms turned out to be already paid for.

### The decision

Step 2, and only step 2: **a last use that is a `drop` is a move, not a
copy** — Perceus's central claim, applied where it needs no dataflow
framework. Where a value's only uses are `dup`s and one `drop`, the
`drop` is handing a +1 back to the allocator while a `dup` next door is
asking for one, and pairing them off deletes both.

```
%4 = call @makeNode, %3 : Node [owned]        %4 = call @makeNode, %3
%8 = dup %4 : Node [owned]                =>
%10 = class_new %8, ... : Pair                %10 = class_new %4, ...
drop %4
```

**Counting uses is the whole analysis, and that is the point.** Between
the deleted `dup` and the deleted `drop` the object's count is one lower
than it was, so soundness turns on the count not reaching zero there.
The value's own +1 keeps it off zero and survives to the forwarding
instruction — *provided* nothing in between borrows the value, because a
borrow outliving a count that reached zero is a use-after-free rather
than a leak. A borrow is a use, so "no third kind of use" rules it out
with no aliasing reasoning and none of the verifier's dominance
machinery. Restricting to one basic block is what makes "before" and
"after" mean what they look like: a block has no internal control flow,
so a `dup` and a `drop` inside one execute exactly as often as each
other.

### The bug this found, and the field it added to the opcode table

The first version of the pass was wrong, and `examples/13` said so
within one test run: a live `weak` reference read back as `none`.

`weak_store` **consumes its value by releasing it** — it weak-retains
the target, stores it, and drops the strong reference the value carried.
So forwarding a +1 into a `weak_store` does not merely avoid a retain;
it moves the object's death earlier than the program wrote it. A `weak`
reference observes an object's liveness *without naming it as an
operand*, which is why no amount of use-counting sees this coming, and
why the count-based argument above is necessary but not sufficient.

The fix is a new field on `OpcodeInfo`:

```
releases: tuple[int, ...] = ()     # drop=(0,), weak_store=(1,), panic=(0,)
```

`consumes` had been treated as one thing and is two: a consumer that
**keeps** the +1 (a field, an enum payload, the caller's frame, a block
argument) and one that **lets go** of it. Putting the distinction in the
table rather than in the pass is the same bet `opcodes.py` was built on
— the next instruction that consumes-and-releases has to declare itself,
and a test asserts `releases ⊆ consumes` so the question cannot be
inherited by default.

With that in hand the condition splits by position, and one half needs
no guard at all:

- **The consumer is *after* the `drop`** — the shape a function
  returning a local has (`%1 = dup %0; drop %0; ret %1`). That `drop`
  provably frees nothing, because the `dup`'s +1 is outstanding when it
  runs, so deleting the pair moves no destructor. Sound unconditionally,
  whatever the consumer does.
- **The consumer is *before* the `drop`** — the shape a constructor call
  has. The +1 the `drop` would have released goes to the consumer
  instead, so a releasing consumer is refused and a keeping one is not.

### The numbers

`rc_churn`, 400,000 iterations, two `Node`s into a `Pair` each time:

| | allocations | retains | releases | rc ops | **rc/alloc** | retain sites | release sites |
|---|---|---|---|---|---|---|---|
| before | 1,200,000 | 800,000 | 2,800,000 | 3,600,000 | 3.000 | 2 | 15 |
| after | 1,200,000 | **0** | 2,000,000 | **2,000,000** | **1.667** | **0** | 13 |

**−44.4% of the reference-count traffic, and every retain in the
program.** Not a sampled improvement: there is no `dup` left in
`rc_churn` at all, which is why the *static* retain-site count goes to
zero as well as the dynamic one. Allocations are untouched, as they
should be — that is D4's number, not D3's.

Wall time moved −11.5% on the same machine, and that figure is reported
rather than claimed: the committed baseline was recorded on different
hardware, every benchmark in the suite (including the ones this pass
does not touch) came back 10–28% faster, and the suite's own README
already says its 20–140 ms programs have a noise floor wider than most
effects. The counters are exact; the clock is not.

### What it deliberately does not do, and what the corpus says to do next

Across every example, benchmark, stress program and `std/regex.om` —
the largest Omni program that exists — the pass fires 11 times and
leaves 220 `dup`s standing. Classified, because the classification is
the design input for the rest of D3:

| remaining | why | the step that covers it |
|---|---|---|
| 130 | the duplicated value is **borrowed** (`array_get`, `enum_payload`, `array_at`, `field_load`, a `Param`) | D3 step 3 — Nim-style cursor inference |
| 85 | the value's uses **span blocks** | D3 step 2's remainder — Lobster-style ownership matching at joins |
| 5 | a third kind of use, or a releasing consumer | correctly refused |

**And none of the 220 are in a measured hot loop.** `matrix` and
`word_frequency` have two apiece; the other 216 are in the regex
*parser*, which runs once per pattern. So the next step is not chosen by
counting static sites: it waits for a benchmark that shows the cost,
per ADR #30's rule that an optimisation milestone lands with numbers.
The 130 borrowed cases are the `for x in someArray` traversal and are
the largest bucket, but they are also the one bucket where the analysis
stops being local — a borrowed element is valid only while its container
holds it, so cursor inference has to prove the container is neither
mutated nor dropped before the last use, which is a different kind of
argument from counting uses.

**Verified three ways**, per the standing bar: 1265 tests pass (54 new);
all 22 examples and all 13 stress programs compile natively, print
byte-identically to `omni run`, and report zero leaks under
`leaks --atExit`; `alloc == free` everywhere. The two new end-to-end
tests read the before-and-after counters off two real binaries rather
than off the IR, because "the pass fired" and "the program got cheaper"
are different claims — `compile_to_object(..., optimize=False)` exists
for exactly that, and so that a future miscompile can be bisected to
the pass in one command.

**And the pass is verified on its own output.** `compile_typed_program`
runs `verify_module` after optimising as well as before, so an
ownership mistake made by a pass is a compile-time error on the next
program compiled rather than a leak found later. The two calls are
separate on purpose: it attributes the failure to whichever stage
produced it instead of reporting it against a lowering that had already
got it right.

---

## 58. D4a — stack promotion, paid for by a mechanism M30 already shipped

**Status**: accepted and implemented.

**Context**: spec/12 §3.2 states the goal as a sentence — *a non-escaping
object should cost zero* — and D1 measured how far off that was.
`escape_locals` heap-allocated 500,000 `Point`s that never leave the
iteration that built them, and `rc_churn` another 400,000 `Pair`s whose
only uses are a borrowing call and a `drop`. Every one is a `malloc`, a
`free`, and reference-count traffic for an object whose whole life fits
in a stack frame.

### The decision, and the part that made it cheap

A `class_new` whose result provably never escapes its frame becomes an
`alloca` of `{ %omni.Header, payload }` in the entry block. The header
sits immediately behind the payload exactly as `omni.alloc` lays one
out, so `_header_of`, `retain`, `release`, `field_load` and the class
destructor all work on the result without knowing where it came from.

**The header is born `{ strong = 1, weak = 1 }`, and that `weak = 1` is
the whole mechanism.** M30 (ADR #50) made `release` run the destructor
at `strong == 0` and hand the storage back only at `strong == 0 && weak
== 0`, so that a live `weak` reference can outlive its target — a
deliberate zombie allocation. **A stack object is that situation
exactly**: storage owned by something other than the reference count. So
its fields are released on time and `free` is never reached, with

- no new branch in `retain` or `release` — which matters, because ADR
  #32 A/B-timed a branch there at +10.9% on `word_frequency` and
  rejected it;
- no second destructor per class;
- no change to `weak_retain`, `weak_release`, or any existing
  destructor;
- no change to the `alloc - free` leak oracle, which stays exact
  because a promoted object contributes zero to both sides.

The alternative considered was an immortal refcount, reusing the
`IMMORTAL_REFCOUNT` literals already carry. It was rejected because an
immortal count never reaches zero, so the destructor never runs, so a
promoted object holding a `String` would leak it. The weak count gets
the destructor *and* skips the free, which is what was actually wanted.

**And the inert case takes it to literally zero.** A promoted object
whose fields are all trivial has a destructor with no work and a count
nobody reads, so its `drop`s are deleted and `result_ownership` reports
`TRIVIAL` — the same move `Const` makes for an immortal string literal,
and what lets the verifier accept the absence of a `drop` rather than
report it as a leak.

### Escape is decided by the opcode table, default-deny

`OpcodeInfo` gained `reads_only`: operand positions the instruction
merely reads through, leaving the value unreachable from anywhere that
outlives it. `field_load`'s object, `field_store`'s object (**not** its
value), `weak_load`, `drop`. Every unlisted position captures, including
every opcode nobody has classified, so adding an instruction cannot
silently widen the transform. It is independent of `consumes` — `drop`
consumes its operand and captures nothing.

That makes `ret`, `global_store`, `array_push`, `class_new`, `enum_new`,
a `br` into an owned block argument, and `dup` all escaping, which is
correct and is three of the four cases that matter:

- **`dup` escapes** because it hands out a reference whose lifetime this
  analysis cannot see. This is why D3 runs first: forwarding deletes
  `dup`s, and `rc_churn`'s `Pair` is promotable only after D3 has
  removed the `dup`s around it. The two passes compose in one direction
  only.
- **A `br` into an owned block argument escapes**, and that is what
  makes reusing one entry-block `alloca` across loop iterations sound.
  A promoted object inside a loop is one stack slot; reuse is only
  correct if the previous occupant is dead, and a value surviving into
  the next iteration crosses the back edge as a block argument, which
  the branch consumes. So it stays on the heap. The `alloca` has to be
  hoisted regardless — left where the `class_new` is, it would extend
  the frame once per iteration and turn a working program into a stack
  overflow, which is the one way an optimisation here could be worse
  than useless.
- **`weak_store`'s value escapes**, and this is the hazard that would
  have been a crash rather than a leak. `weak_release` is what finally
  frees a target whose strong count already reached zero; against a
  frame-allocated target that is `free` on a stack pointer. The
  *holder* of a weak field is a different question and is fine to
  promote — nothing holds a weak reference to it, and its destructor
  still runs, so it still weak-releases its target on time.
  `examples/13` promotes its `Badge` and not its `Owner`, which is
  exactly right.

**A call argument is the case the whole interprocedural half exists
for**, because in `escape_locals` the one use that is not a field read
is `magSq(p)`. An argument is non-escaping when the callee's matching
parameter is, computed as a fixpoint over the call graph: start by
assuming every parameter is non-escaping and shrink on evidence.
Optimistic is the right direction because escape is evidence-driven —
two mutually recursive functions that each only pass the value to the
other genuinely never store it, and a pessimistic start would never
recover that. The summary is per *parameter*, not per function, so one
capturing argument does not disqualify the others. A callee this module
cannot see — an `extern`, or a call through a value — captures.

**Nothing inside a coroutine is promoted.** A coroutine's stack frame
does not survive its own suspension. LLVM's `CoroSplit` does move an
`alloca` live across a suspend point into the heap frame, but relying on
it to do so for an object whose header another function may be reading
is a bet with a use-after-free on the losing side, and there is no
benchmark asking for it.

### The numbers

| Benchmark | allocations | rc ops | wall time |
|---|---|---|---|
| `escape_locals` | 500,000 -> **0** (−100%) | 500,000 -> **0** (−100%) | −69.1% |
| `rc_churn` | 1,200,000 -> 800,000 (−33.3%) | 2,000,000 (unchanged) | −31.9% |

`escape_locals` now costs **nothing at all** — no allocations, no
reference counting — which is spec/12 §3.2's sentence met literally
rather than approached. `rc_churn`'s `Pair` is promoted but keeps its
count, because its fields are `Node`s that still need releasing.

Both wall-time figures are outside the noise: every other benchmark in
the suite moved within ±8.4% across the same runs, and the two that
changed moved 4 to 8 times that. Compare D3a's −11.5%, which was
reported with a caveat for exactly this reason.

**`rc_per_alloc` goes *up* on `rc_churn`, from 1.667 to 2.5, and the
program is a third faster.** That is not a regression and it is worth
recording why: `rc_per_alloc` is D3's metric, and D4 changes its
denominator. The two have to be read together, or the headline number
for one milestone will keep reporting the other milestone's success as a
failure. The benchmark runner is right to fail only on raw counter
regressions.

### Scope, and what the corpus says next

11 promotions across every example, benchmark, stress program and
`std/regex.om`. Deliberately `class_new` only: **259 of the corpus's 465
constructor sites are array literals**, and an array owns a second,
growable buffer that is reallocated as it fills, so promoting one means
promoting a size the `alloca` does not know. That is where the next
increment is, and it is a different mechanism rather than a wider
predicate — most likely a small-size-optimised inline buffer with a heap
spill, which is a representation change to `Array` and deserves its own
milestone. Scalar replacement (the object never existing at all, only
its fields in registers) is the other half of D4 and is now much
cheaper: an inert promoted object is already one `alloca` with no
reference counting, which is one `mem2reg` away.

**Verified four ways**: 1279 tests pass (74 new across D3a and D4a); all
22 examples and all 13 stress programs compile natively, print
byte-identically to `omni run`, report `alloc == free`, and report zero
leaks under `leaks --atExit`. Two tests exist specifically because this
transform's failure modes are not leaks — one runs a promoted object
through a million iterations to show the frame does not grow, and one
drives the `weak`-reference hazard above through a real binary and
`leaks` rather than asserting that the pass declined to fire.

---

## 59. D4b — fixed-size arrays on the stack, and the `__init__` bug that looking for them found

**Status**: accepted and implemented.

**Context**: D4a promoted non-escaping class instances and stopped at
`class_new`, with a written reason: an array owns a second, growable
buffer that is `realloc`ed as it fills, and `realloc` of a frame pointer
corrupts the heap. That reason was correct about the hazard and wrong
about the conclusion — **259 of the corpus's 465 constructor sites are
array literals**, so stopping there left most of the opportunity on the
table.

### The rule is the one production compilers already use

The literature and the shipping implementations agree, and they agree on
something narrower than "do escape analysis on arrays": **a fixed size,
or the heap.** Go's own allocation-optimizations documentation says the
compiler can put a slice's backing store in the stack frame *because it
knows what size it needs to be*, and that a non-constant size "means the
compiler can no longer allocate the backing store on the stack". Go also
*caps* the size, because a frame is not unbounded.

That maps onto OmniIR exactly, with no new analysis:

- `array_new` carries its length as an operand, so **a `Const` there is
  the constant-size condition**. An `array_new` with no operand is the
  empty literal `[]`, whose length is the constant zero.
- Growth is a property of the *instruction set*, so it belongs in the
  opcode table. `OpcodeInfo` gained **`reallocates`**, set only for
  `array_push`'s array operand — the one instruction that can grow an
  array. It is deliberately separate from `reads_only`: `array_push`
  does *not* capture the array handle it is given, so conflating the two
  would wrongly mark an array parameter as escaping and block
  promotions elsewhere. Two predicates, each meaning one thing.
- **`_MAX_STACK_ELEMENTS = 128`.** A cap is not optional — an unbounded
  one turns a working program into a stack overflow, which is the one
  way this optimisation could be worse than doing nothing. Go caps
  implicit stack allocation at 64KB and has *growable* stacks; Omni runs
  on the C stack, which does not grow, so the bound here is far tighter.
  Every Omni array element is at most 8 bytes — scalars are 8 or fewer,
  a managed element is a pointer — so 128 elements is at most 1KB of
  frame, and the figure is in elements rather than bytes so the analysis
  needs no target data layout.

A promoted array is **two** entry-block `alloca`s, the `%Array.<T>`
handle and its data buffer, reserved at the same
`max(count, _MIN_ARRAY_CAPACITY)` the heap path uses — so `len`, `cap`
and `data` hold exactly what `omni.array.new` would have written, and
every array operation works on the result unchanged.

`array_destroy` gained a `free_data=False` variant for them: a promoted
array's elements still have to be released on time, and only the
storage handling differs. A separate function rather than a runtime
flag, because the header's `destroy` pointer already *is* the per-type
dispatch this needs and the hot path stays branch-free. A map is left
out, and that is the same decision rather than an omission: a hash table
rehashes, so its size is never fixed by its construction.

**Result: 40 promotions across the corpus, up from 11.**

### The benchmark suite could not see it, so the suite was wrong

With all 40 promotions live, **not one benchmark counter moved.** That
is not a disappointing result, it is a defect in the measurement:
`containers.om` pushes (so its array must stay on the heap, correctly),
and every other array in the suite is built at a size discovered at run
time. **No benchmark covered the shape at all**, which means D4b could
have been written, shipped and silently broken without a number
changing.

So `benchmarks/programs/array_locals.om` is part of this milestone, not
an afterthought: fixed-size array literals built, read through a
borrowing call and discarded in a tight loop. It is deliberately the
mirror of `containers.om`, and the useful measurement is that one moved
and the other did not — a suite where every benchmark improves cannot
tell an optimisation from a miscompilation.

| Benchmark | allocations | rc ops | wall time |
|---|---|---|---|
| `array_locals` (new) | 300,000 -> **0** | 300,000 -> **0** | see below |
| `containers` (pushes — must not move) | unchanged | unchanged | unchanged |

Verified against `omni run` at full size rather than scaled down:
`135000450000` from both, which is also independently checkable as
`Σ(3i+3)` for `i < 300000`.

### What this milestone actually found: a memory-safety bug in shipped code

Running **AddressSanitizer** across the corpus — which the verification
bar has always named and which nothing automated was doing —
`examples/17` **segfaulted**, with `omni.release` called on
`0xbebebebebebebebe`. That is ASan's fill pattern for freshly allocated,
uninitialized memory.

The bug is not D4's and not new. **A class with `__init__` is
constructed in two steps:**

```
%1 = class_new {class="Player"} : Player      ; no field operands at all
%3 = call @Player.__init__, %1, "Aria", %2
```

`__init__` then does `field_store %self, %name`, and a `field_store`
**releases the previous occupant of the slot** — which, on the first
store, is whatever the allocator last left there. Every class with
`__init__` in the language has been decrementing a reference count at a
garbage address since M22.

**It survived every oracle this project has.** The output diff passes.
`alloc - free` passes. `leaks --atExit` reports zero. All three, on
`examples/17`, in CI, for months — because a fresh page reads as zero
and `omni.release(null)` returns immediately. It is still a real crash
on a real allocator: under `MallocNanoZone=0 MallocPreScribble=1`,
macOS's own allocator filling fresh blocks with **no sanitizer and no
instrumentation of the program**, `examples/17` exits 139.

And the silent case is worse than the crash. As soon as a program has
freed anything of the same size class, the stale slot holds a pointer to
a *previously valid* object, and the release decrements a count inside
memory that is either freed or in use by something else. That is heap
corruption with no diagnostic — "a wrong answer that looks like a right
one", which this project's own M28d note calls the worst outcome
available.

**The fix is to zero the payload**, which is Java's model — fields hold
their type's zero before the constructor body runs — and the model
`examples/17`'s own comments say Omni's encapsulation follows. One
`store zeroinitializer` that LLVM lowers to the best sequence for the
layout, on a cache line the allocation just touched, and only on the
`__init__` path: a `class_new` that initialises every field already
stores over every slot.

**Why not the alternative**, which looked faster and is what Swift's
SIL does with `store [init]` versus `store [assign]`: making `__init__`'s
stores initializing is only correct for the *first* store to each field
on each path, and a constructor that assigns a field twice —

```
def __init__(t: String) {
    self.tag = "first"
    self.tag = t          // must release "first"
}
```

— needs the second store to release. Telling them apart is a
definite-assignment dataflow analysis; a zeroed slot makes both correct
with none. The second case is a parametrized test for exactly this
reason.

### The verification bar gained two oracles, and they are not redundant

The existing three are a leak oracle, a leak oracle, and an equality
oracle. None of them looks at *reads of uninitialized memory* or at
*frees of pointers the allocator never gave out*, which are precisely
the failure modes stack promotion introduces and precisely what the
`__init__` bug was.

- **ASan, linked.** llvmlite exposes no AddressSanitizer pass, so Omni's
  generated code cannot be ASan-*instrumented*; linking against the
  runtime still interposes the heap API, which catches invalid free,
  double free and heap overflow — and, as it turned out, a release of a
  fill pattern. Worth recording that this limits it: `detect_stack_use_
  after_return` needs instrumentation Omni cannot currently emit, so
  ASan is not the oracle for a stack-promotion escape bug.
- **The scribbling allocator.** `MallocNanoZone=0 MallocPreScribble=1
  MallocScribble=1` needs no instrumentation at all, so it runs against
  the same object file an ordinary `omni build` produces. It is the
  oracle that turned "ASan says something" into "this program
  segfaults", and it is the one that belongs in the ordinary pass. Note
  `MallocNanoZone=0` is load-bearing: macOS's nano zone serves small
  allocations and ignores the scribble flags, so without it the bug does
  not reproduce.

All 22 examples and all 13 stress programs are clean under both, and the
four new regression tests all fail with the zeroing removed and pass
with it — checked by removing it, not assumed.

### Three more things that running the documented commands found

The `__init__` bug was found by running an oracle the bar *named* and
nothing executed. Finishing the sweep turned up three more of the same
kind — tooling that is documented, is part of the verification story,
and had stopped working. None is a Phase D bug; all three are recorded
here because the pattern is the point.

**1. `write_file` could not write an Omni String.** `compiler/
bootstrap.sh` — Phase B's self-hosting fixed-point proof — aborted with
an uncaught `UnicodeEncodeError`. An Omni String is a byte array
(spec/09): `len` counts bytes, `s[i]` indexes bytes, and the interpreter
carries one as a Python `str` through `values.as_bytes`'s
`surrogateescape` round trip precisely so a slice that cuts a multi-byte
character in half still works. `omnic` reads its own source, slices it,
and writes the result — and Python's text layer refuses to encode a
surrogate. The native `write_file` is a `write(2)` of the String's bytes
and never had the problem, so this was a **divergence between the two
runtimes of exactly the `len("Ω")` kind** (ADR #43).

`print` already had the fix: catch the error and write raw bytes, so
both runtimes put the same bytes on stdout (interpreter.py's `_print`).
Both file builtins now go through `as_bytes`/`from_bytes` in binary
mode, which also fixes the symmetric half — `read_file` raised an
uncaught `UnicodeDecodeError` on a file that is not valid UTF-8, where a
compiled binary reads it fine.

**2. The synthetic-stress stage generated a program that overflows.**
With `write_file` fixed, `bootstrap.sh` got further and then aborted
again: `overflow in '+': 8070450532247928818 + 8070450532247928832`. The
generator chains `total = total + compute_i(total)`, which **doubles
`total` on every step**, 86 times. That was harmless while Int
arithmetic wrapped; **M39 made overflow stop the program** (ADR #45), so
from M39 onward this stage could not complete and nobody had run it.

Fixed by bounding the accumulator with a modulus rather than by breaking
up the chain: the chained data dependency is the point of the stage —
each call consuming the previous result is what makes it a real program
rather than a list of calls whose results are discarded.

**`bootstrap.sh` now runs end to end: stage 1 and stage 2 byte-identical,
all seven example sweeps passing, and the 11,897-line synthetic stress
file matching the reference interpreter.** That is the Phase B proof
working again for the first time since M39.

**3. `benchmarks/run.py --check` aborted the whole run.** The benchmarks
README says to run it "whenever a benchmark program is added or edited",
and it raised on `string_scan.om`, which has **no `let SCALE = N` line
on purpose** — its size is the point, and the README records that it was
verified by scaling its input down by hand. So the one command the
documentation tells you to run when adding a benchmark had never
completed. It now prints why it is skipping that program and carries on:
a check that cannot run on one program is not a reason to skip it on the
other seven.

**The common thread, and the thing to take from this milestone.** Every
one of these four was in a verification step that was written down,
believed in, and cited in the README — and not run. The bar was not too
weak; it was not executed. A documented oracle that nothing runs is
weaker than an undocumented one that does, because it also buys false
confidence. Running them is cheap, and it found a memory-safety bug in
shipped code, a broken self-hosting proof, and a broken correctness
gate, in one sweep.

---

## 60. `omni lint`, and the `Diagnostic` that was documented but never built

**Status**: accepted and implemented.

**Context**: the roadmap has had a Linter section since Phase B,
described as the payoff for work already done:

> `errors.py`'s `Diagnostic` structured object (span, severity, message,
> related-info), built from M6 onward, is what all of these build on.

Two of the five planned checks turned out to rest on things that did not
exist.

**`errors.py` had no `Diagnostic`.** It held `OmniError` — an exception
carrying a message, a line and a column. No severity, because an
exception is always fatal; no code; no related information. That is
exactly right for a compiler that refuses bad programs, and it is not
enough for a tool whose entire output is non-fatal and whose value is
the suggested fix. So `Diagnostic`, `Span`, `Note` and `Severity` are
part of this milestone rather than a prerequisite of it.

`OmniError` is unchanged. It keeps its own `render()` rather than
delegating to the new formatter, and converts with `to_diagnostic()`
instead — because every error string in the test suite is pinned to its
exact text, and routing them through a second formatter would be a
chance to change one by accident. `Severity` has two levels, not five:
LSP's "info" and "hint" exist because editors wanted them, and inventing
them before anything emits one would be guessing at a consumer.

**An unused import was not checkable at all.** Omni's `import` is a
textual include (ADR #12): the target's statements are spliced into the
importing program and the import statement *never becomes an AST node*.
So nothing downstream could tell that an import had been written, let
alone whether anything from it was used. That check was impossible, not
unimplemented. `Parser.imports` — a list of `ImportRecord`, in the same
spirit as `Parser.positions` — is the fix: where the import was written,
which names a `from ... import` asked for, which top-level names the
splice actually contributed, and whether another import had already
spliced the same file.

### The decision: what is checked, and what deliberately is not

Reported: an unused `let`/`var`, an unused parameter, an unused loop
variable or `match` payload binding, an unused import, an import of an
already-imported file, code after an unconditional exit, and a binding
shadowing one from an enclosing scope.

**Not reported: an unused top-level `def`, `class`, `trait` or `enum`.**
Because `import` splices a whole file, a helper module's every
declaration lands in the importing program whether used or not —
warning on those would fire on `std/regex.om` for every function the
calling program happens not to call, which is noise in direct
proportion to how good the library is. An `export`ed binding is
likewise never reported: `export` *declares* something to be public
surface, and public surface is used from outside by definition.

Three judgement calls worth recording, each chosen so that being wrong
costs a missed warning rather than a wrong one:

- **A bare assignment is not a use.** `var x = 0; x = 5` leaves `x`
  never read, and saying so is the finding. A compound assignment reads
  it and that falls out for free — `x = x + 1`'s value expression
  contains the read — and a `MemberExpr`/`IndexExpr` target *is* a use,
  because storing through one dereferences the object.
- **Shadowing stops at a function boundary.** The same parameter name in
  two functions is not hiding anything, and a linter that said so would
  be unusable. A *use* still crosses the boundary, because a closure
  body may read an outer binding.
- **Unreachable code is conservative.** An `if` counts only with an
  `else` where both sides exit; a `match` only when every arm does,
  which is sound because the checker already proved it exhaustive. One
  warning per block, not one per statement, so a misplaced `return` does
  not bury the output in repeats of one finding.

### Suppression is a leading underscore, and only the linter knows it

As in Rust, Go's convention and Python's. It is deliberately a *linter*
convention and not a language one: the type checker gives `_x` no
special meaning, nothing in codegen looks at it, and no program's
behaviour can depend on it. **A lint-silencing mechanism that changed
what a program does would be a worse bug than the lints it silences.**
And a lint nobody can silence gets ignored wholesale — and then so do
the real ones.

`omni lint` exits 1 on any finding, so a CI job can gate on it. That is
not the same as a warning being an error: `omni run` and `omni build`
are unaffected and still compile the program, which is the whole
distinction between this and `omni check`. It also does **not**
type-check first — a linter is most useful on code that is mid-edit, so
withholding it until the types resolve would withhold it exactly when it
is wanted. Parsing has to succeed; there is no AST to walk otherwise.

### The duplicated scope resolution, and what guards it

`infer.TypeEnv` already resolves names. It does not record *uses*, which
is this tool's only input, so `lint.py` is a second walk — and a second
walk can disagree with the first. This project's own rule is that a
second answer free to disagree with the first is a bug waiting to
happen, so the cost is named rather than hidden, and the guard is
empirical:

**The linter's output is pinned over all 38 real Omni programs in the
repository** — 22 examples, 13 stress programs, `std/regex.om` and the
benchmark programs. 29 lint completely clean; the other 9 were each read
and confirmed to be true findings. A disagreement with the checker shows
up there as a false positive on code that demonstrably works, and 38
real programs is a stronger statement about a name resolver than any set
of unit tests about one.

**A linter's failure mode is not a crash, it is a false positive.** One
wrong warning on working code and people stop reading the output, which
costs more than the lint was worth. That is why the corpus number is the
headline test and why `_child_nodes` walks dataclass fields rather than
switching on node type: `TryExpr`, `AwaitExpr`, `SpawnExpr`,
`OptionalChainExpr` and `NilCoalesceExpr` all arrived after this kind of
walk existed elsewhere here, and each would have been a silent hole in a
hand-written dispatch — a hole that reads nothing and so reports every
binding it touches as unused.

### What it found, and what was then fixed with it

**114 findings across 9 of the 44 programs, all genuine. The linter was
then used on its own corpus, and that is now down to 14.**

| Program | Was | Now | What |
|---|---|---|---|
| `std/regex.om` | 33 | **0** | a call's return value bound to a name only because it had to go somewhere — `let ignored = advance(c)`, `let r1 = add_range(...)`, and 31 more |
| `examples/21_regex.om` | 34 | **0** | 33 of them were the spliced library; the last was a `case Ok(re) =>` that never names `re` |
| `stress/regex_engine.om` | 33 | **0** | all from the spliced library |
| `nested_scan.om` | 7 | 7 | loop variables in bodies that only count iterations |
| `bitwise.om`, `dynamic_and_ffi.om` | 2 each | 2 each | a closure parameter never read, a `case Ok(text) =>` that ignores its payload |
| `failure_model.om` | 1 | 1 | a parameter shadowing a top-level `let records` |
| `async_pipeline.om` | 1 | 1 | a `var i = 0` left over after a rewrite to `spawn` |
| `examples/14` | 1 | 1 | a deliberately unreachable `println` |

**A linter whose own standard library fails it is not credible**, so
`std/regex.om` was fixed first — and the fix was better than the
suggestion. A bare call statement is legal Omni and discards its result,
so each `let ignored = advance(c)` became `advance(c)`: the binding is
*removed* rather than renamed to `_ignored`. That it also cleared
`examples/21` and `stress/regex_engine.om` is the textual-include model
showing through — both `import` the library, so the findings were never
in them.

This is the largest Omni program in the repository being edited on the
strength of a brand-new tool, so it was verified as such rather than on
the test suite alone: **4836 differential regex cases against Python's
`re`, through `omni run` and through a compiled binary, zero
disagreements** — plus byte-identical output, `alloc == free`, zero
leaks, ASan and the scribbling allocator on every regex program.

What remains is in the stress programs and is left on purpose.
`nested_scan.om`'s degenerate loops exist to compile a loop whose body
never runs, so loop variables nothing reads *are* the fixture.
`failure_model.om`'s shadowed parameter is realistic code and the
finding is the linter earning its keep. `examples/14`'s unreachable
`println` is described as unreachable by its own comment, so the linter
agreeing with the comment is the check working.

79 new tests, **1379 passing.**

Still not built, and still tracked: the long-running language-server
process both this and the IDE auto-import item want. `Diagnostic` is now
the thing it would serve, which is what the roadmap claimed in M6 and is
true as of this milestone.

---

## 61. Editor support: the compiler is the source of truth, and the grammar is the one exception

**Status**: accepted and implemented.

**Context**: ADR #60 shipped a linter that found 114 real problems. It
is run by typing `omni lint` at a terminal, which means in practice it
is run almost never. **A warning nobody sees is a warning nobody acts
on**, and the same is true of a type error that only appears after a
save-and-rerun cycle. The gap was not in the analysis; it was that
nothing put the analysis where the programmer is looking.

### The decision

`editors/vscode/` — syntax highlighting, errors and warnings as you
type, outline/breadcrumbs/go-to-symbol, snippets, and run/build
commands.

**The compiler is the single source of truth.** Diagnostics come from
`omni analyze`, the outline from `omni symbols`, both LSP-shaped JSON
built by the real parser and type checker. The extension re-implements
no part of the language. This is not a stylistic preference: an
extension that scanned the text with its own regexes would disagree with
the compiler the first time the grammar changed, and — because nothing
compares the two — it would disagree *silently*, which is the failure
mode this project rejects everywhere else.

**Syntax highlighting is the one exception, and it is unavoidable.** A
TextMate grammar is how VS Code colours text *before anything has run*,
so it cannot come from the parser. That makes it the only part of the
extension that can drift, and it is treated accordingly: a test checks
the grammar against the lexer's own `KEYWORDS` and `_ESCAPES` tables, so
a new keyword cannot quietly start rendering as a plain identifier.

It was also validated rather than eyeballed. The grammar was run through
**VS Code's own TextMate engine** (`vscode-textmate` plus
`vscode-oniguruma`, in a scratch directory — not a project dependency)
over all 23 examples and `std/regex.om`: 9182 non-blank tokens, nothing
falsely flagged `invalid`, and every one of the 1046 unscoped tokens an
ordinary local identifier (`c`, `ch`, `i`, `n`), which is exactly what a
plain variable reference should be. Checking a grammar by looking at
colours in a screenshot would have proved far less.

**Zero dependencies and no build step.** The extension installs by
symlinking the folder into `~/.vscode/extensions` — no `npm install`, no
bundler, nothing to keep in step with a toolchain. The toolchain-
distribution section of the roadmap says end users should not face
developer-level install complexity; a build system required to *read*
your own code is exactly that, and the only thing it would have bought
is the `vscode-languageclient` package.

### Three things the extension needed that did not exist

**1. There was no machine-readable output of any kind.** An extension
would have had to regex-parse human-readable text — the wrong
architecture, and broken the first time a message is reworded. So
`omni analyze` (errors *and* warnings, one pass), `omni symbols`, and
`--json` on `check` and `lint`.

The payload is LSP's own `PublishDiagnosticsParams` rather than an
invented format. That means it is already correct for any editor, and
that `omni analyze` and a future `omni lsp` cannot drift apart. The
zero-based conversion lives in exactly one function (`diagnostics.to_lsp`)
because LSP positions are zero-based and Omni's are one-based, and that
is the single most likely thing to get wrong here — so the test for it
reads *the text the range covers* rather than comparing integers, since
an off-by-one producing plausible numbers would pass any test that only
compared numbers.

`omni analyze` always exits 0, even on a file full of errors: the
analysis succeeded and the diagnostics are the result. A tool that had
to distinguish "the file has errors" from "omni failed to run" by exit
code could not.

**2. The type checker reported one error and stopped.**
`check_program(..., collect_errors=True)` reports every statement's
error instead. A compiler is right to stop — once a program is rejected,
continuing costs time and risks cascading nonsense. An editor is not:
showing one squiggle at a time, and revealing the second only once the
first is fixed and the file saved, is the difference between a language
that feels supported and one that does not.

Off by default, so `omni run`, `omni build` and every existing caller
behave exactly as before, down to *which* error they report. The
granularity is the statement, which is what this checker already reports
at, so it needed no new position tracking — only a `try` around the two
top-level loops plus `_recover_binding`, which defines a failed `let`'s
name anyway so that one bad `let total: Int = "x"` does not make every
later `total` a second, fictional error about an undefined variable.
Cascades bury the one real finding and an editor draws them as a wall of
squiggles.

**3. Parameters had no recorded position.** So an unused-parameter
warning underlined the whole `def` line, which in an editor reads as
"something about this function" rather than "this parameter".
`Parser._param_list` records them in the same side table statements use,
and `lint.py` now gives a binding's diagnostic the *name's* own extent
rather than the statement's — so the squiggle sits under `label`, not
under 48 characters of signature. A range that underlines the wrong
characters is worse than one that underlines the statement, so
`_name_span` verifies the text at the column really is the name before
narrowing, and falls back to a bare point when it is not.

### What is deliberately not here

**A language server.** `omni analyze` is run per change — debounced,
against the unsaved buffer — which is fast enough at the sizes Omni
programs reach today and needs no protocol implementation. Hover,
completion, rename and find-references are what a long-running server
would buy, and none of them exists yet in any form, so building the
transport first would be building the half that does not carry the
value. `Diagnostic` is already the shape such a server would publish,
which is what the roadmap claimed in M6 and has been true since ADR #60.

**Format-on-save**, because `omni fmt` does not exist and there is
nothing for it to call.

### The detail that would have been a bug

**The unsaved buffer is analysed, not the file on disk** — otherwise the
diagnostics describe what you last saved rather than what you are
typing. The buffer is written to a hidden *sibling* file
(`.name.omni-buffer.om`), not to `/tmp`, because **Omni resolves an
`import` relative to the importing file** (ADR #12): a copy in `/tmp`
would report every import in the file as missing, on every keystroke.
Live-tested with a real relative import, and the file is removed as soon
as the analysis returns, with a timeout sweep so a crashed analysis
cannot leave one behind in someone's project.

49 new tests, **1428 passing.** Three of them failed on the first run
and each was a real defect in what I had written rather than in the
code: the `enum` snippet was missing the commas Omni requires between
variants, and two outline assertions encoded things the AST does not say
(that a trait default belongs to the conforming class, and that every
example declares something). A snippet that does not parse hands the
programmer broken code and blames them for it, which is why every
snippet is expanded and run through the real parser.

---

## 62. CI, atomic refcounts, a written memory model, and shipping the way Rust does

**Status**: accepted and implemented.

Four things, and they belong together: the first makes the other three
checkable, and the fourth is what the first three were for.

### CI — the oracles, as a gate

The verification bar has been named in the README since Phase C and was
run by hand. Running it in one sitting found four defects a green test
suite had passed for months: every class with `__init__` released
uninitialized memory, `bootstrap.sh` could not complete,
`benchmarks/run.py --check` aborted on its first program, and
`pip install -e .` failed outright. **All four were documented, believed
in, and not executed.** A documented oracle nothing runs is weaker than
an undocumented one that does, because it also buys false confidence.

`interpreter/verify.py` is the oracle runner, and the decision that
matters is that **CI calls the same entry point a developer calls** —
`verify.py`, `benchmarks/run.py`, `bootstrap.sh`, `regex_sweep.py`.
Nothing is reimplemented in YAML, so "it passes on my machine" and "it
passes in CI" mean the same thing. Seven jobs: clean install, tests,
oracles, benchmarks, self-hosting, regex, lint.

**The gate was proved, not assumed.** Reintroducing the `__init__` bug
makes `verify.py` fail with `scribbling allocator: DIFFER rc=-11` and
`asan: AddressSanitizer:DEADLYSIGNAL`, and removing it again makes it
pass. A gate nobody has seen fail is a gate nobody knows works.

**Linux is in the matrix and is the experiment.** Everything here was
developed on macOS. The code distinguishes Darwin from glibc/musl where
it must, so Linux is untested rather than unsupported, and the only way
to learn which is to run it — a red Linux job on the first run is a
finding, not a misconfiguration. Two platform-specific oracles had to be
paired rather than skipped: the leak detector is `leaks --atExit` on
macOS and **LeakSanitizer** on Linux (which the roadmap's D11 item asks
for by name, because Apple's bundled ASan runtime refuses
`detect_leaks=1` on x86_64 macOS), and the scribbling allocator is
`MallocPreScribble` there and **glibc's `MALLOC_PERTURB_`** here — from
`mallopt(3)`, which fills allocated memory with the complement of a byte
and freed memory with the byte. Exactly the same oracle.

### Atomic refcounts

ADR #16 locked this in; ADR #29 deferred it on one condition — that it
land before native threads. All four counter sites are now atomic:

| | ordering | why |
|---|---|---|
| `retain`, `weak_retain` | `atomicrmw add … monotonic` | A retain **publishes nothing**: the caller already holds a reference, so the object is already visible to it. `Arc::clone` uses `Relaxed` for the same reason. |
| `release`, `weak_release` | `atomicrmw sub … release` | Everything this thread wrote must be visible to whichever thread runs the destructor. |
| destructor entry | `fence acquire` | Pairs with that release. **The one load-bearing ordering in the runtime** — everything else would be merely slower if stronger; this is where getting it wrong reads memory this thread has no edge to. `Arc::drop` has the same fence, and RustBelt found a real data race in `Arc` that everyone believed correct. |

**The cost, measured across repeated runs**: `rc_churn` — 2,000,000
reference-count operations and almost nothing else — is **11–21%**
slower. `escape_locals` and `array_locals`, whose RC traffic D4 already
removed to zero, pay **nothing**. That contrast is the argument for what
comes next: the cheapest atomic is the one not executed, and D4a's
escape analysis already proves which objects cannot be reached by
another thread.

### The memory model — and the race that is still open

`spec/13-memory-model.md`. Normative for what exists, a design for what
does not.

Writing it found that **making the counters atomic is necessary and not
sufficient**. Storage is freed when *both* counts reach zero and each
path reads the other count independently, so:

```
Thread A — release                 Thread B — weak_release
atomicrmw sub strong -> 0
                                   atomicrmw sub weak -> 0
destroy(payload)
load atomic weak  ==> 0  -> free
                                   load atomic strong ==> 0  -> free
                                                     DOUBLE FREE
```

No ordering fixes it: it is not a visibility problem but two decisions
made from two reads where exactly one decision must be made. **The fix
is `Arc`'s structure** — the strong references collectively hold one
weak reference, so only `weak_release` ever frees and only one decrement
can take that count to zero. Not applied yet because it moves a value
two shipped milestones depend on: M30 gives a new object `weak = 0`, and
D4a uses `weak = 1` as "this storage belongs to the frame". That is a
deliberate change with its own verification.

**Writing it down in full is the point.** RustBelt found its `Arc` race
in code thousands had reviewed; a memory model that summarised this hole
instead of drawing it would let a later proof attempt prove the wrong
theorem. **Omni must not spawn an OS thread until it is closed**, and
now there is one place that says so.

### Shipping the way Rust does

`rustup` downloads a prebuilt toolchain; nobody compiles `rustc` to use
Rust. `packaging/` does the same: one self-contained `omni` carrying a
frozen CPython **and LLVM 22**, needing no Python, pip, virtualenv or
LLVM on the machine that runs it. ~50 MB, from
`curl -LsSf …/install.sh | sh`.

**What it still needs is a system linker, and that is not a gap against
Rust.** `omni build` hands its object file to `cc` exactly as `rustc`
hands its object files to the platform linker on most targets. Rust
documents the same prerequisite. Everything except `omni build` needs no
linker.

**Two things only a real packaging attempt would have found**, both now
pinned by tests:

1. **LLVM must be collected explicitly.** llvmlite's payload is one
   ~117 MB shared library with LLVM 22 linked in. Without
   `collect_all("llvmlite")` the bundle builds happily, weighs 8 MB, and
   fails on the first `omni build`.
2. **The standard library must travel with the executable.** A frozen
   build has no source tree, so `OMNI_HOME` derived from `__file__`
   pointed into a temporary extraction directory and
   `import "std/regex.om"` looked for `/private/tmp/std/regex.om`. This
   is the standard-library-location problem every shipped compiler has;
   `parser._omni_home` now answers it the way they all do — `$OMNI_HOME`
   if set, else the bundle, else the source tree — which is `rustc`
   locating `../lib/rustlib`.

**And `llvmlite` stopped being a hard dependency.** `cmd_build`'s own
docstring said it is imported lazily "so run/check/tokens/ast keep
working even on a setup that never installed the native toolchain" — and
`pyproject.toml` then required it, which made that impossible, because
pip fails before any of those can run. It matters because upstream ships
**no macOS x86_64 wheel**: on an Intel Mac `pip install -e .` took the
interpreter, the type checker and the linter down with it, none of which
need LLVM. It is the `native` extra now, and `omni build` without it is
a plain-English line naming the fix rather than an ImportError through a
third-party package.

**The artifact is tested before it is published.** The release workflow
compiles `examples/21_regex.om` — chosen because it imports the bundled
standard library, which is the thing that broke — from outside the
repository with a stripped environment, and diffs the output against the
committed expected file. Verified locally on macOS x86_64: byte
identical. The other three targets are built by CI and unverified by
hand, which `packaging/README.md` states per platform rather than
implying.

### Addendum: the packaging was 45x too slow, and one command was missing

Written after the fact, because both were found by measuring the thing
that had just been built rather than by designing it.

**A onefile bundle is 45x slower per invocation.** PyInstaller's onefile
mode appends the archive to the executable and extracts it to a
temporary directory *every time the program starts*. With LLVM inside:

| | `omni --help` | `omni lint` |
|---|---|---|
| onefile | 8407 ms | 7404 ms |
| directory | 187 ms | 151 ms |
| a plain virtualenv | 187 ms | 126 ms |

**It would have made the editor worse than no packaging at all** — the
VS Code extension runs `omni analyze` on every keystroke, so a 7-second
start is not a slow compiler, it is a broken editor. Switched to
`COLLECT` (a directory) with `install.sh` unpacking a tarball into
`~/.omni/toolchain` and symlinking `~/.omni/bin/omni`.

And **it is not what Rust does either**. `rustup` installs a directory
tree and `rustc` finds its sysroot relative to the binary. The claim
that mattered was "one download, no prerequisites"; "one file" was never
the claim, and chasing it cost two orders of magnitude. The installer is
staged and swapped, so an interrupted install cannot leave a
half-replaced toolchain — tested by running it twice and by feeding it a
404 page, which it refuses on the gzip magic before touching anything.

**The remaining 126–151 ms is Python startup plus imports**, and ~35 ms
of it was being paid for nothing: `omnilang.interpreter` pulls in
`asyncio` and `omnilang.ffi` pulls in `ctypes.util`, neither of which
`check`, `lint`, `analyze`, `symbols`, `tokens` or `ast` touch. Deferred
to their call sites, matching what `llvm_codegen` already did.
`omni lint` 180 -> 122 ms, `omni analyze` 181 -> 146 ms. Driving it to
zero for the editor needs a long-running server rather than a faster
start, which is the tracked item.

**And producing a runnable binary took two commands and an invented
filename.** `omni build` required `-o`; it now defaults to the source's
stem beside the source, which is `rustc file.rs` producing `./file`. New
`omni exec file.om` compiles natively and runs in one command — `go
run`'s shape — forwarding the program's arguments and its exit status
(negative returncodes, which mean a signal, become 128 + N) and keeping
nothing, because a command that silently drops an executable beside your
source fills the directory with them.

**`omni run` deliberately did not change.** It is the reference
interpreter and a permanent differential oracle (ADR #1); making it
compile would have retired the thing nearly every bug in this repository
was caught by. The cost of that choice is now visible rather than
implied: `examples/21_regex.om` is 4.1 s interpreted against 1.2 s
including compilation under `omni exec`, and that is an argument for
`exec` existing, not for `run` changing.

Both commands share one `_compile_and_link`, because a second copy would
be a second answer free to disagree about link flags — and a missing
linker now names the package that provides it (`xcode-select --install`,
`build-essential`) rather than saying only that it is absent.

---

## 63. Linux was untested, so it was run — three bugs, one of them in the oracle

**Status**: accepted and implemented.

**Context**: ADR #62 added Linux to CI and said its first run was the
experiment, since everything in this repository had been developed on
macOS. That framing was right and the waiting was not: Docker was
already installed on the development machine, so the experiment could be
run in ten minutes instead of being deferred to a push. It was, and
Linux failed in three different ways.

The method matters as much as the findings. A container running
`python:3.13` (Debian trixie, gcc 14) with the repository piped in as a
tar stream, then exactly what CI's jobs do: install, the five commands
that need no LLVM, the native extra, `omni exec` against `omni run` for
every program, the full test suite, and `verify.py`.

### 1. The native backend did not link at all

Six of the twenty-two examples died with `undefined reference to 'fabs'`
— also `pow`, `floor`, `ceil`, `round`.

Omni's float builtins call libm, and **on macOS that linked by
accident**: libm is part of libSystem, so `cc` resolves those symbols
with no flag whatsoever. On glibc it is a separate library and the link
fails. The only example that worked was `examples/16`, and only because
it *declares* `extern … from "libm"`, so `link_flags` happened to emit
`-lm` for an unrelated reason.

libm is now in `ffi._RUNTIME_LIBRARIES`, as a dependency of **Omni's
runtime** rather than something inferred from an `extern def`. That
distinction is the fix rather than an implementation detail: a program
that never mentions libm still reaches it through `sqrt(x)` or
`round(x)`, and `examples/20` declares no externs at all. `-lm` on macOS
is a no-op, so one list serves both platforms and there is no platform
switch to get wrong.

### 2. `nan` printed as `-nan`

With linking fixed, 21 of 22 examples matched. The last was
`20_numbers_and_sorting`, and the diff was `nan` against `-nan`.

glibc's `printf` honours a nan's sign bit; Darwin's libc prints `nan`
either way. x86 produces a **negative** quiet nan for `0.0 / 0.0`. So
the same program printed different text on the two platforms — a
two-runtime divergence of exactly the kind ADR #45 exists to prevent,
and one that no amount of testing on one platform could have found.

`_format_float` now folds every nan to the canonical positive quiet nan
before formatting. **This is a decision this project had already made
once**: the *sort* path folds every nan to one key because IEEE 754
leaves a nan's sign unspecified (`stress/numerics.om` caught that). The
printing path had not been given the same treatment. Normalised by bit
pattern rather than by `fabs`, because `fabs` on a nan is unspecified in
the same way, while `0x7FF8000000000000` is canonical by construction.

### 3. The oracle itself had drifted — and this is the one worth keeping

With both fixed, the examples agreed, and **35 tests still failed**.

Not an output difference: `omni exec` and `omni run` matched each other
*and* matched the committed macOS expected files exactly. The failures
were in the **test harness**, which links its own binaries — and
`_run_object_bytes(object_bytes, link_libs=[])` defaulted to no
libraries at all. Seven more places in that file invoked `cc` with no
flags either.

So the link line was decided in **three** places: `omni build` (via
`link_flags`), `verify.py` (via `link_flags`), and the test harness
(hard-coded, empty). The one that drifted was the one whose job is to
catch drift. `ffi.runtime_link_flags()` is now the single place that
knows, and the mutable `= []` default — a latent bug of its own — went
with it.

**The lesson is the same one this session keeps producing**, and it is
sharper here: a verification harness that reimplements part of what it
verifies is not a verification harness. It passed on macOS for the same
accidental reason the compiler did, which means it was never testing
the thing it appeared to test.

### Result

**Linux passes in full.** 1427 tests (27 skipped, all macOS-only tools
like `leaks`), and all 35 examples and stress programs pass every oracle
— including **LeakSanitizer**, which `docs/roadmap.md`'s D11 item asked
for by name and which had never run, and glibc's **`MALLOC_PERTURB_`**.
macOS is unchanged at 1453 tests and 35/35.

One measurement artifact worth recording, because it cost a diagnosis:
the first Linux run reported **308** failures. Most were `._*` files —
macOS AppleDouble resource forks that `tar` had included and that the
test suite's `*.om` globs picked up as if they were programs.
`COPYFILE_DISABLE=1` removed them and the real number was 35. A test
harness that globs a directory will test whatever is in the directory.

### Windows is not supported, and that is a port

Docker Desktop on macOS runs a Linux VM, so Windows could not be tested
here. It would not have passed: the linker is invoked as `cc`, and the
`errno` thunk picks between Darwin's `__error` and glibc's
`__errno_location` with no third branch. Calling it "untested" would
overstate it — it is unimplemented, and `packaging/README.md` says so
rather than leaving it to a release to discover.

---

## 64. A real module system, because the standard library had already run out of names

**Status**: accepted and implemented.

**Context**: `import` was a parse-time textual splice into one flat
global scope — ADR #12's "minimal textual include", which was the right
scope cut at the time and was documented honestly as one. There was no
namespacing, no aliasing and no symbol mangling, and `infer.py` rejected
any duplicate top-level name.

That stopped being a scope cut and became a bug in shipped code.
`std/regex.om` has **56 top-level declarations and exports 9**, so
importing Omni's own standard library occupied 56 global names,
including `search`, `emit`, `reset`, `peek`, `Node` and `Cursor`. An
ordinary program:

```
import "std/regex.om"

def search(haystack: String, needle: String) -> Bool { ... }
```

```
error: 'search' is already in use — cannot also be used for a function name
```

Two dependencies that each define `parse` could not coexist in one
program at all, which makes a package manager meaningless — so this
landed before one, as its prerequisite.

### Resolution is a pass, not a parser change and not a checker change

Three places were possible and two were wrong.

*The parser* has no scopes and cannot get them: Omni hoists top-level
declarations, so `def f() { return g() }` above `def g` is legal, which
means the parser does not know a module's name table when it parses the
first body in the file. It would also be a second implementation of
"which names does this body bind?", which `freevars.py` already owns.

*The type checker and the interpreter* is where a from-scratch language
would put it, and it is the one place this project cannot afford it.
Module scoping implemented twice is a permanent source of disagreement
between the two runtimes, in the single subsystem where a disagreement
is a silently wrong answer rather than a crash. It would also leave
`ir/lower.py` and `llvm_from_ir.py` still keyed on flat name strings,
needing a third and a fourth implementation.

*A pass between parse and typecheck* is the answer. Everything
downstream of the parser already treats a name as an opaque string —
`function_decls[stmt.name]`, `_functions_by_name`, `_layouts` — which is
not an accident but an invariant this project has already paid for. So
renaming at the source means nothing downstream learns that modules
exist, and because both runtimes consume the rewritten AST they cannot
be made to disagree about it. That is the same property that makes
`freevars.py` shareable.

The measure of whether the pass is in the right place: `IRToLLVM._symbol`
changes **only its comment**, and `ir/lower.py` changes only in the
three-line extern split below.

### The compatibility promise is a diff, not an assurance

The root module has no prefix, so a program that imports nothing emits
exactly the symbols it always did. That is checkable rather than
assertable, and it was checked: the generated LLVM IR for **41 of the 44
corpus programs is byte-identical**, and the three that changed are the
only three that import anything.

The pass landed in four steps, each leaving the full suite and all seven
oracles green: the loader, so a module is parsed exactly once per
program; the resolver seam, so a caller can say where a package's
sources are; the rewriter, wired in as a *proven no-op* with every
prefix empty and the IR diffed to prove it; and then prefixes on. All of
the risk was paid in the step that could not change anything.

### `$` was already taken, three times over

The separator was going to be `$`: legal unquoted in LLVM, impossible in
an Omni identifier. Both true, and both irrelevant — `ir/lower.py`
already uses `$` for generic monomorphization (`Box<Int>` becomes
`Box$Int`, a nested method `Box$Int$$get`) and for closures
(`closure$1$impl`), and `.` for method qualification.

**Two mangling schemes cannot share a separator.** A symbol then has no
unambiguous decomposition: `geo$vec$Point` wants its last component and
`Box$Int` wants its first, and those are the same shape. It surfaced as
`cannot use a Int value where Int is expected` — an error message whose
two sides print identically, because the display rule had reduced
`Box$Int` to `Int`.

The separator is `::`. The earlier stated reason for rejecting it — that
it would force llvmlite to quote every symbol and churn the textual IR
hundreds of codegen tests assert on — was simply wrong: llvmlite quotes
*every* symbol, `@"add"` included. `-`, `::` and `$` were all confirmed
to emit, link and run by building and running a real binary with such a
symbol.

### The two runtimes already disagreed about printing a generic

Found while testing the above, and older than modules:

```
$ omni run  probe.om   ->  Box { value: 42 }
$ omni exec probe.om   ->  Box$Int { value: 42 }
```

The interpreter and the native backend had disagreed about printing any
generic class instance for as long as generic classes have existed. No
program in `examples/` or `stress/` printed one, so the differential
oracle had nothing to compare.

**The dangerous property of this class of bug is that both runtimes can
agree and both be wrong**, which passes every check this project has.
Only a program that prints one and gets read catches it.
`interpreter/stress/display_names.om` is that program: 12 cases through
all seven oracles. Display names are now normative
(spec/14-modules-and-packages.md) rather than cosmetic.

### `extern def` is the one declaration that must not be mangled

Its name is a C symbol, owned by whatever library provides it. But it
still needs a module-local Omni binding, or two packages each declaring
`extern def sqrt` — the normal case, not an edge case — collide. So the
two became two things: `name` is qualified like any other declaration,
and `c_name` is what the linker and `ctypes` resolve. Both runtimes read
`decl.symbol`, and they had to change in the same step: otherwise
`omni run` finds `sqrt` in libm while `omni build` links `geo::sqrt`.

`declare_c`'s existing same-symbol-reuse logic then does exactly the
right thing for two modules declaring the same libc function, which is
behaviour that could not previously be expressed at all.

### What broke, and that it broke is the point

`compiler/omnic/codegen.om` references `Node` 54 times and
`parse_source` once while importing only `./types.om`. It reached the
parser's declarations transitively, through a file that merely imported
them. One added `import "./parser.om"` line fixes it — and makes a real
dependency visible, which is an improvement rather than a cost. The
alternative, transitive re-export, is the flat global scope wearing a
hat.

That was the only breakage in the whole corpus.

### Two linter checks were asking the wrong question

`unused-import` compared *source names* against reads, but a program
references *symbols* — so with prefixes real, every import looked
unused. It now asks about the symbols and reports the names, because the
symbol is not what anyone typed.

`duplicate-import` meant "was this module already imported anywhere in
the program", which is wrong twice: on a legitimate diamond, where two
files importing one helper is how a helper gets used, and on importing
one file both by name and under an alias, where the second line binds
something that was not bound before. The second case made it fire on
`examples/12` — the documentation example for the feature. It now means
what the message says: an import that splices no statements, binds no
name that was not already bound to the same symbol, and introduces no
new alias. Computed, not guessed.

### Diagnostics pointed at the wrong file, three ways

One cause — everything that reported on the program attributed it to the
file being compiled — and three symptoms, each reproduced before being
fixed. `omni symbols` on a three-line file that imported `std/regex.om`
returned **57** symbols positioned against another file's lines, so an
editor rendered 56 outline entries pointing at nothing. `omni lint` on a
two-line `main.om` reported a warning about `helper.om` as `main.om:3:5`
— a line `main.om` does not have. And `omni check` reported a type error
from `broken.om:2` at line 2 of the entry file, under the entry file's
line 2, which was correct code: **a red squiggle on working code,
claiming it returns the wrong type.**

An `OmniError` can now carry the file it is about. The owner map is
built from each module's `positions` rather than its top-level
statements, because a type error is reported at the statement that
caused it — usually a `return` deep inside a body — and the claim
travels across a rewrite, since a rewritten node is a new object with a
new `id`.

### `omni flatten`, and the third time this lesson appeared

`compiler/bootstrap.sh` flattened omnic's four files by concatenating
them in a hand-written order and stripping imports with
`grep -v '^import "./'`. A second, independent answer to two questions
the compiler already answers — what an import is, and what order modules
come in — and it had drifted: the pattern does not match
`from "./x.om" import a`, so a from-import would have survived into a
file handed to a parser that cannot splice it. Nothing in omnic happens
to use that form, which is why nobody noticed.

`omni flatten` answers both from the loader, and removes exactly the
lines the parser consumed for each import, so it cannot miss a form of
import because it never looks at the text. Flattening omnic through it
produces output **byte-identical** to what the shell produced, which is
what makes the replacement a drop-in rather than a leap of faith.

A verification harness that reimplements part of what it verifies is not
a verification harness. That is now three times in this repository
(ADR #59, ADR #63, here).

### Result

`import "std/regex.om"` costs nothing but the names you asked for.
`import geo` and `import geo.vec` work. `export` is a real boundary
across a package boundary — the manual previously said in as many words
that it was not one. Two packages may each declare `parse`.

1604 tests pass, all 36 programs pass every oracle, `bootstrap.sh`
reaches its Stage 0/1/2 fixed point, no benchmark counter moved, and the
generated LLVM IR is unchanged for every corpus program that imports
nothing.

### What is deliberately not here

No re-export, no glob import, no visibility finer than `export`, no
module-as-value, and no separate compilation. The last of those is the
interesting one: stable, module-derived symbols were the missing
prerequisite for it, so it moved from blocked to possible. The rest are
listed with their costs in spec/14-modules-and-packages.md.

---

## 65. The optimiser was never broken — the module never said what machine it was for

**Status**: accepted and implemented.

**Context**: `omni build` ran LLVM's pipeline at `speed_level=0`. ADR #36
justified that narrowly and correctly: the pipeline exists so `async`
coroutines get split, and is a near-no-op otherwise. What that reasoning
concealed is that the level could not have been raised anyway — doing so
miscompiled working programs. `interpreter/benchmarks/crosslang` measured
the cost of that at a **3.0x** loss on arithmetic-heavy code, which is
what made it worth chasing.

### The cause was not in the IR, and four predictions about it were wrong

`docs/performance.md` listed the suspects in order of likelihood: a false
`readnone` attribute, an `inbounds` GEP that is not, lifetime markers
that do not match real lifetimes, and TBAA. Reasonable, informed by
Swift's ARC notes and three real clang TBAA miscompiles. **All four were
wrong.**

The module declared `target datalayout = ""`. With no layout, LLVM falls
back to defaults that are not the target's, so every size, offset and
alignment it computes is a guess.

That turns into a miscompile through one specific mechanism.
`llvm_runtime._sizeof` gets a type's size with the GEP-one-past-null
trick — deliberately, so the compiler needs no target data (ADR #58 made
the same choice for `_MAX_STACK_ELEMENTS`, counted in elements). At level
0 nothing folds it, so it survives as real pointer arithmetic the CPU
evaluates correctly at run time. The moment any optimisation runs,
`instcombine` folds it to a constant **using the module's data layout** —
so with no layout it folded to the wrong size, `malloc` received too few
bytes, and the heap was corrupted.

The deeper point is that the GEP trick's independence from target data
was only ever true *before* optimisation. Nobody had reason to notice,
because the pipeline had never run.

### What found it, and what did not

Three things pointed away from the cause:

- It presented as `stress/map_check_then_insert.om` aborting partway
  through, and bisection showed it needed a map `has` plus an insert of
  the same key *and* an array grown in the same loop, and that it was
  size-dependent — fine at 4 nodes, broken from 20. That is the signature
  of a reallocation, and it sent the investigation at the array and map
  runtime.
- Both `array_push` and `map_set` already reserve before taking a
  pointer, with comments explaining that exact hazard. The obvious
  suspects were demonstrably innocent, which is worth something: those
  comments were written by someone who had thought about it.
- **AddressSanitizer made it pass.** ASan's allocator does not reuse
  freed blocks the way the system one does, so the sanitizer oracle — the
  one built for memory bugs — could never have caught this one.

One thing found it in a single step: **compiling the same textual IR with
`clang` at -O1, -O2 and -O3, which was always correct**, because clang
sets the data layout from its target. Identical IR, right under clang,
wrong under ours. That localises the fault to the driver rather than to
the IR without reading a line of either.

The generalisable lesson is narrower and more useful than "be careful
with LLVM metadata": **when your compiler and a reference compiler
disagree about the same IR, the difference is in how you drove the
library, not in what you handed it.** A second implementation of the
back half is as good an oracle as a second implementation of the front
half, which is the principle ADR #1 already rests on.

### The fix

One line, in `compile_to_object`: set the parsed module's data layout
from the target machine before running the pipeline. Set on the *parsed*
module rather than on the `ir.Module`, so the textual IR that roughly
three hundred codegen tests assert against is byte-for-byte unchanged.

### Level 2, measured, not 3

| | level 0 | level 1 | level 2 | level 3 |
|---|---|---|---|---|
| `sieve` | 130.4 | 57.3 | **48.4** | 49.7 |
| `word_frequency` | 116.6 | 108.7 | **104.7** | 108.7 |
| `fib` | 52.5 | **45.1** | 48.5 | 50.5 |
| `matrix` | 114.9 | 117.5 | 119.8 | 112.2 |
| `rc_churn` | 380.6 | 363.8 | **363.0** | 363.5 |

Level 3's extra loop transforms cost more than they return on this
corpus. `$OMNI_PIPELINE_SPEED_LEVEL` stays as an override, which is how
`crosslang` times two levels in one run and how `verify.py` can be swept
across them.

### Result

All 37 corpus programs pass all seven oracles at every level from 0 to 3.
On the shipped default, `sieve` goes **128.4 ms → 42.6 ms (3.0x)**, which
puts it level with Go and within 1.6x of `cpp-O2`, from 3.8x behind.
`word_frequency` gains 8%.

**Four workloads gained nothing, and that is the finding rather than a
disappointment.** `fib`, `matrix`, `rc_churn` and `rc_escape` are
unchanged, which proves their gaps are not optimiser gaps — so the next
two items of work are not "optimise harder". `rc_escape` needs value
types; `matrix` needs check elimination, and the measurement that
established *that* corrected `docs/performance.md`, which had attributed
it to object representation.

### The process change

The bug survived because **nothing ever compiled the corpus with LLVM's
optimiser on.** `verify.py`'s opt-vs-no-opt oracle compares Omni's *own*
IR passes, and both of those settings were equally broken, so the oracle
that exists to catch exactly this disagreed with nothing.

That is the same shape as ADR #59, #63 and #64, and the fourth time in
this repository: a documented belief that nobody runs is not a verified
property. `tests/test_optimiser_miscompile.py` now exercises the
reproducer at every level from 0 to 3 and asserts the data layout is set,
because the symptom of it being unset is a wrong answer rather than an
error.

---

## Open items (recommended defaults, revisit before the milestone that needs them)

- **Atomic refcounts before native threads (ADR #16, now actionable)**:
  M26b implemented reference counting with **non-atomic** load/add/store,
  which is correct only because the native backend is single-threaded
  (`async def` and `spawn` are rejected outright). Making
  `omni.retain`/`omni.release` use `atomicrmw` with release/acquire
  ordering is a **blocking prerequisite** of native threads or a real
  async backend — not a follow-up to schedule afterwards. Both live in
  `llvm_runtime.py` and nothing else touches a refcount, so the change
  is small; the risk is forgetting it, which is why it is recorded here
  and in `docs/roadmap.md`.

- **Null safety**: `Option<T>` (`Some`/`none`) landed in **M11** as a
  concrete (non-generic-system) stdlib sum type — see
  spec/09-standard-library.md. **`T?` sugar, `.?` optional chaining (not
  `?.` — see spec/03 for why), and `??` nil-coalescing landed in M6b** —
  see spec/03-types-and-inference.md and spec/09-standard-library.md. No
  implicit null either way.
- **Generics**: `def name<T>(x: T) -> T { ... }`, `class Box<T> { value: T }`,
  bounds via `<T: Trait>`. **Landed in M6b** as inference-only generics
  (no explicit call-site instantiation — `identity<Int>(5)` isn't valid
  syntax, only annotation-position type args like `Box<Int>` are), type
  erasure at the runtime level, single optional bound per type param (no
  `where` clause, no multi-bound). Built-in type constructors
  (`Array<T>`, `Map<K,V>`, `Result<T,E>`, `Task<T>`, `Option<T>`) were
  deliberately *not* migrated onto this machinery — they stay individually
  hardcoded in types.py/infer.py, exactly as before. See
  spec/03-types-and-inference.md for the full design and the scope cuts.
- **Stdlib scope (v1)**: scalars, `String` (with `"${expr}"` interpolation),
  `Array<T>`, `Map<K,V>`, `Option<T>`, `Result<T,E>`, `print`/`println`,
  `assert`/`panic`. **Done as of M11** — see spec/09-standard-library.md.
  No file/network I/O beyond maybe `read_line` (still out of scope).
- **Modules**: **resolved — see ADR #12.** `import "./other.om"` textual
  include remains for whole-file splicing; `export`/`from...import`
  selective imports **landed in M14**.
- **Tooling (LSP/formatter/linter/package manager/testing/doc generator)**:
  tracked as concrete roadmap items under "Ecosystem & Process" in
  `docs/roadmap.md`, not an open-ended deferral — `errors.py`'s
  `Diagnostic` structured object (span, severity, message, related-info),
  built from M6 onward, is what all of these build on.
- **Enums/pattern matching, `weak`/`unowned`, panic recovery, sized
  integers, FFI**: **resolved — see ADR #11 and #16.** All landed in
  Phase A2 (`docs/roadmap.md`), M13–M18 — Phase A2 is complete, Phase B
  has resumed.

## 66. `class` is a value type, and the migration was done by asking the compiler

**Decision.** `class` declares a **value type**: assigning one copies it,
and it needs no heap allocation, no ARC header and no reference counting.
`ref class` declares the reference type — heap, counted, shared — for the
cases that need identity, sharing or a cycle. Ten declarations in this
repository say `ref class`; every other class in it is now free.

**Why the default flips rather than adding a `struct` keyword.** The
language's north star is "as easy as Python, as fast and safe as Rust",
and the cost of the old default was not subtle: `rc_escape` made 500,001
heap allocations to hold 500,000 two-word objects, and `rc_churn` 800,000.
A language where the obvious spelling is the expensive one teaches people
to write slow code and then asks them to learn an annotation to undo it.
Swift and Nim both have the two kinds and both make the cheap one the
short word; this takes the same position.

### The measured result

The same program — 100,000 iterations of construct, copy, read a field —
differing only in one keyword:

| | allocs | frees | retains | releases |
|---|---|---|---|---|
| `ref class` | 100,000 | 100,000 | 100,000 | 200,000 |
| `class` | **0** | **0** | **0** | **0** |

`benchmarks/programs/rc_churn.om`: **800,000 allocations to zero, and
67% faster**.

### What it cost, stated plainly

`rc_churn`'s refcount operations went **up** 20%, and the reason is
exact. `ir/opt.py`'s D3 pass fuses a `dup`/`drop` pair by erasing both
and rewiring the consumer to the original value — sound for a reference
type, where the two are a retain and a release of the same pointer. On a
value class `dup` **is** the copy and `drop` **is** the destroy, so
fusing them makes the consumer share the original's storage: the pass now
declines, and the copies it used to remove remain.

Declining was not a judgement call. `std/regex.om` **segfaulted** with
that fusion applied to value classes, and every one of its five classes
triggered it independently, which is what ruled out any single class's
semantics and pointed at the pass. The fix that recovers the lost rc ops
is a real one — prove the source dead after the copy and turn the `dup`
into a *move*, erasing the source's `drop` — and it is a new
optimisation with its own proof obligation, not part of a flip. It would
take `rc_churn` below its old baseline. It is not done, and
docs/value-types.md records it.

### The migration was an audit, not a judgement

The plan was to convert declarations one at a time behind a temporary
`value class` keyword, verifying each. Halfway through it became clear
there was a cheaper route to the same safety: flip every `class` to a
value type **in memory**, type-check the whole corpus, and read the
answer off the errors. `interpreter/tools/value_type_audit.py` does that;
annotate, re-run, repeat:

    17 programs -> 11 -> 2 -> 0
    "nothing to do: the flip is already a no-op for this corpus"

Ten declarations needed `ref class`, each for a reason the compiler
stated: M5 containment (`TypeEnv.parent`), M1 mutation through a shared
cursor (`Lexer`, `Parser`, `Queue`, `LinkedList`, `Player`), M6
weak/unowned (`Node`, `Badge`, `Owner`), and M2 — `std::regex::Inst`,
which is **backpatched in place**: `let s1 = code[split]` takes a handle
to an instruction already in the array and `s1.x = len(code)` patches it
there. As a value type that reads the element out by copy and the patch
is silently lost. No amount of reading would reliably have caught it.

The plan's hand-counted estimate was "~17-20 declarations". The real
number is **10**; the estimate counted mutation *sites* (59), and sites
over-count declarations by about six to one.

### Six bugs the oracles found that type-checking could not

The audit proves the flip *compiles*. It says nothing about what the
programs then do, and six of 39 failed on the first real run — each
caught by a different oracle, and none by the test suite:

1. **A coroutine has nowhere to put an `alloca`**: its entry block ends
   in the initial suspend's switch rather than a branch. A limitation
   that predated value types; `_alloca_bytes` would have hit it too.
2. **Allocas landing in `omni.int.multiply`.** `_building` saves and
   restores every piece of per-function builder state, and I added a
   fourth without registering it there — the exact hazard its own
   docstring warns about, in mirror image. LLVM's verifier caught it.
3. **Three more storage reads** loading where they needed an address,
   found by rendering an `Array<Box<Int>>` and an `Option<Box<Int>>`.
4. **`sret` took a new reference** where a dying local's should
   transfer. One object over, found by `alloc == free`.
5. **The segfault above**, found by `vs omni run`, and localised by
   passing with Omni's own IR passes off.
6. **`Regex` leaked 89 objects and `Node` 34**, because `class_new`,
   `enum_new` and `array_init` **consume** their operands and I was
   retaining. The IR already knew: `consumes_operand` is the answer, and
   the fix was to ask it instead of reasoning about it.

The lesson that generalises: **where OmniIR already tracks a property,
read it.** Four of the six came from the backend deciding something the
IR had recorded.

### The self-hosted compiler is a third runtime

`compiler/omnic` emits Python, where objects are references, so
omnic-compiled programs aliased where Omni copies —
`05_classes_and_traits.om` printed `75/75/false/true` against the
interpreter's `75/100/true/false`, and the interpreter was right. omnic
now emits an `_OmniValue` marker on a value class's dataclass, an
`_omni_copy` prelude helper, and a copy at every binding and assignment:
the same shape as the interpreter's `_copied`, in a third language. Its
parser accepts `ref class` too. Bootstrap is back at its fixed point.

`examples/05`'s lesson was inverted by the flip — its comment read
"Classes are reference values" — so it now demonstrates value semantics
*and* carries a `ref class` section showing the other behaviour.

### Known and not done

**The ARC simulator still models a value class as a heap object.**
`arc.py`'s `is_heap` is true for every `ClassInstance`, so
`omni run --trace-arc` reports retains and releases for values the
compiled program never allocates. That is why only one of `test_arc.py`'s
~50 assertions noticed the flip, and the plan had warned that unchanged
numbers there are a warning sign rather than reassurance. Fixing it means
`_owned_contents` no longer owning a value class's fields and the holder
owning them instead — a redesign of the simulator's ownership model. The
native allocation counter is the authority and is correct, so this is a
model/reality gap in a debugging tool, not a correctness bug. Named here
rather than left for someone to discover.

> **Corrected.** This entry originally reported, as an aside, that D4's
> escape analysis promoted nothing in the corpus — zero `stack` and zero
> `inert` markings — and described the value-class guard below as correct
> but unreachable on that basis. **The measurement was broken**, not the
> pass: `optimize_module` is called from `compile_typed_program`, not from
> `lower_program`, and the harness lowered each program and counted the
> attributes without ever running the pass. Measured correctly over 55
> programs it promotes **40** objects and marks **18** inert.
>
> So the guard is reachable, and load-bearing: it declines **8 real value
> classes**, including `rc_churn.om`'s `Pair` and `escape_locals.om`'s
> `Point`. Without it those eight would have had their `drop`s erased and
> their results marked TRIVIAL, which makes `_as_owned` skip the `dup` —
> an alias compiled where the interpreter copies.
>
> The lesson is the one ADR #65 recorded about the optimiser and #63
> about Linux: **a measurement that reports zero deserves the same
> scrutiny as one that reports a win.** A pass that does nothing and a
> harness that never ran it produce identical numbers. See
> docs/performance.md for the corrected figures.

**Still deliberately out of scope** (docs/value-types.md has the costs):
`inout` parameters, copy-on-write, nested inline storage, struct `Map`
keys, and an `-Ounchecked` flag.

### The wart, named rather than hidden

`class Node { fields: Map<String, Any> }` is a value type whose copies
**share** the Map, because containers stay reference types. Swift has the
same wart and is rescued by copy-on-write, which Omni does not have. It
is silent, identical in all three runtimes, and invisible to the type
system. spec/05 says so in the text, and an `omni lint` rule is owed.

## 67. The bounds check was cheap; its error message was not

**Decision.** A bounds check's panic message is built in
`omni.array.oob(index, length)`, a `cold noreturn` helper, rather than
inline at the check. Nothing about the check itself changes and **no
check is removed**.

`matrix` goes from **147 ms to 27 ms** — 5.4x — and from roughly 9x of
`cpp-O2` to 1.9x, matching Go.

### What was wrong

The check is two compares and a branch. The message is four
concatenations, two integer formatters, a `malloc` each and a
`strcpy`/`strcat` pair: about 123 instructions wrapped around a
3-instruction hot path. Built inline, it made `omni.array.get` about 140
lines, which is far past LLVM's inlining cost model — so **every array
access in every Omni program stayed an opaque function call**.

That one fact cost four things at once, and only the last is obvious:

1. the bounds check was invisible to LLVM, so it could not be hoisted or
   eliminated;
2. `x[i]` in `matrix`'s innermost loop could not be recognised as
   loop-invariant, so LICM could not lift it;
3. the loop could not be vectorised, because a call may do anything;
4. every element access paid call overhead.

### Why this is the entry and ABCD is not

Part 3 of the value-types plan was going to fix `matrix` with ABCD
(Bodík, Gupta & Sarkar, PLDI 2000) — a constraint graph over the SSA
form and a demand-driven query, the largest item in the plan. Reading
`matrix`'s hot loop first showed that ABCD could prove at most half of
its four indexing operations safe anyway: `x[i][k]` needs
`len(x[i])`, which is "all rows are the same length" — an invariant the
program never states and no analysis can derive.

So the planned work would have been large, and worth at best a fraction
of what one restructuring bought. **And it substantially subsumes
itself**: now that LLVM can see the checks, it hoists and eliminates them
on its own. Whether a dedicated range analysis is still worth building is
an open question with a much smaller prize, to be re-measured before
anyone starts.

### What was verified, and what deliberately was not

Measured **interleaved** A/B on prebuilt binaries. Sequential runs had
already produced two false readings during this work, and they inflated
`sieve`'s regression to 12–21% when it is 6.3%.

| benchmark | before | after |
|---|---|---|
| `matrix` (crosslang) | 147.0 ms | **27.1 ms** |
| `matrix` (suite) | 36.3 ms | **10.7 ms** |
| `array_locals` | 11.0 ms | 8.6 ms |
| `containers` | 31.5 ms | 29.6 ms |
| `sieve` | 16.5 ms | 17.6 ms (+6.3%) |

**Safety is exactly preserved and that is the central claim**: the
`bounds_checks` counter is byte-identical, and so is every other counter.
This is not an optimisation that trades a check away — it is the same
checks, no longer hidden from the optimiser. The README's promise that
"where the proof succeeds, Omni optimizes to Rust-class code" is
unaffected, because nothing here needed a proof.

`sieve`'s +6.3% is **unexplained**. Both versions have the accessor
inlined and the new code is smaller (600 lines against 742), so it is not
code bloat. Recorded as a measured regression rather than given an
invented cause.

### The micro-optimisation that was wrong

Replacing `index < 0 || index >= length` with the single unsigned
compare `index >=u length` — textbook, one instruction instead of three
— made **every** benchmark slower, `matrix` by 28%. The two signed
comparisons hand LLVM `index >= 0` as a separate fact it uses for range
analysis; fusing them hides it. Reverted and pinned by a test, because it
is precisely the change someone will make again on first principles.

### The regression guard

The failure mode is silent: inline the message again and every test and
oracle still passes while the benchmark quietly loses 5x. So the *shape*
is pinned rather than the time — the accessor must stay under 40 lines,
the message builder must be its own function of more than 50, and it must
carry `noreturn` and `cold`. A number nobody chose, in the style ADR #30
asks for.

### Where the cross-language standing now sits

| benchmark | omni | go | rust-O3 | cpp-O2 |
|---|---|---|---|---|
| `rc_escape` | **8.8** | 62.4 | 95.4 | 97.4 |
| `rc_churn` | 12.2 | **8.5** | 539.8 | 623.8 |
| `matrix` | 24.0 | 23.5 | 18.6 | **12.5** |
| `sieve` | 50.0 | 49.6 | 41.6 | **32.4** |
| `fib` | 50.5 | 35.1 | 24.9 | **22.7** |
| `word_frequency` | 100.3 | **31.6** | 49.7 | 43.9 |

With value types (ADR #66), `rc_escape` and `rc_churn` are **11x and 51x
faster than Rust and C++**, which hold those graphs in `Rc`/`shared_ptr`.
Omni now matches Go on `matrix` and `sieve`. The two remaining gaps are
`fib`, which is call-overhead bound and untouched by any of this, and
`word_frequency` at 2.3x, which is now the worst and has not been looked
at.

## 68. `s[i]` allocated, `+` was quadratic, and every `+` carried a panic message

**Context**: ADR #67 left `word_frequency` as the worst cross-language
result, 2.3x Go, and said it "has not been looked at". This is that.

### What the profile said, before anything was changed

Bisection by deletion put **98.6 ms of the program's 108.1 ms inside
`split`**. The map counting and the hand-written selection sort — the
parts that look expensive — were noise. Inside `split`, the instrumented
counters gave the shape away: **756,000 allocations for 292,000 character
iterations, about 2.6 per character.**

Two causes, both reached through `s[i]`.

### 1. Every string index allocated a String

`string_char_at` did `string_alloc(2)`: a fresh `malloc`ed, refcounted,
length-1 String per index. And the idiom reads it twice —
`if s[i] == sep { … } else { acc = acc + s[i] }` — so a scan allocates
about two objects per character and frees both.

**Interning is what the languages in this position do.** The split is
clean and it follows from the language's own choice:

- Languages whose index yields a **scalar** never allocate: Rust's
  `as_bytes()[i]`, Go's `s[i]`, Java's `charAt`.
- Languages whose index yields a **string** intern the short ones:
  CPython caches the latin-1 singletons, V8 keeps a single-character
  string cache.

Omni's `s[i]` is a `String`, and changing that would break every program
that uses it. So Omni is in the second group, and the second group's
answer is a cache.

**It needed no new mechanism, which is the strongest argument for it.**
A string *literal* in this backend is already a static
`{ i64 len, header, bytes }` whose header is born `IMMORTAL_REFCOUNT`-
strong (M26b-2): retained and released like any String, never freed. The
table is 256 entries of exactly that layout, so every existing retain,
release, `len`, compare, print and destroy path works on an interned byte
without knowing it is one. 8 KiB of `__DATA`, emitted only in a module
that indexes a string.

The index is **zero-extended**, and that is load-bearing rather than
stylistic: a byte above 0x7F sign-extends to a negative index and reads 8
KiB *before* the table. Every accented character in a UTF-8 source has
such a byte, so this is not a corner case. Pinned by a test, because
`sext` is what the surrounding code uses for every other widening.

### 2. Concatenation was quadratic, twice over

`string_alloc` stores a `-1` sentinel and leaves the length to be
measured on demand. That is a deliberate choice and still the right
default — M42 recorded it, and the reason is that seventeen producers
would be seventeen chances to report a length wrongly, where the failure
is a silently truncated string rather than a crash.

But it made `acc = acc + piece` in a loop quadratic: each concatenation
left its own result unmeasured, so the **next** one `strlen`ed it. That
is precisely the shape M42 removed from `len(s)`, reintroduced one level
up. And `strcat` then scanned the destination to find its end — a second
O(n) pass over bytes the same function had just chosen the length of,
with both lengths already in registers.

So concatenation records the length it already computed and uses two
`memcpy`s at known offsets. **Why breaking the lazy rule is safe in this
one place**: the stored length and the allocation size come from the same
two cached lengths, so a mismatch cannot be silent — it is an
out-of-bounds write, which the sanitizer and scribbling-allocator oracles
both catch. A producer that does not know its length still passes nothing
and still gets the sentinel. `strcat` is now unused and deleted.

### 3. The one that was not being looked for

Re-measuring found `matrix` **14% slower**, which string work cannot
cause. Its hot-loop IR was identical, so the disassembly was the next
place to look, and it said the loop body had grown two bytes — register
allocation had picked `%r12`, whose `0x10(%r12)` addressing needs a SIB
byte — and had moved from a 64-byte-aligned start to offset 16, so it
straddled a fetch boundary.

The cause was the thing the register pressure came from: **`_multiply`
carried four copies of an arithmetic overflow message builder inline.**

`omni.int.multiply`, `omni.int.add` and their sized and division
siblings are `alwaysinline`, and each built its "does not fit in an Int"
message in its own body — about 130 instructions. **`alwaysinline`
ignores the cost model**, so unlike ADR #67's accessor, nothing pushed
back: the message was not discouraging inlining, it was being *forced*
into every `+`, `-` and `*` in every program. `_get_or_define`'s own
docstring claimed these helpers "expand to an instruction and a branch".
They did not, and the docstring now says what has to stay true for that
claim to hold.

Four panic sites moved behind one shared `cold noreturn` helper,
`omni.overflow.<key>`. This is ADR #67's finding at its sibling site, and
the far more common one — array indexing is frequent, integer arithmetic
is everywhere.

### Results

Interleaved A/B on prebuilt binaries, **with the order of each pair
shuffled**. Fixed alternation removes machine drift but leaves an order
effect — the first of a pair warms caches and runs at a different thermal
point — and that effect alone accounted for a spurious +7.6% on
`containers` and +2.1% on `sieve` in the first pass. Median and min are
both reported because when they disagree in sign the reading is noise.

| benchmark | A | B | median | min |
|---|---|---|---|---|
| `string_scan` | 75.3 ms | **36.0 ms** | **−52.2%** | −52.7% |
| `word_frequency` | 14.8 ms | **9.5 ms** | **−35.4%** | −37.4% |
| `escape_locals` | 6.4 ms | **5.2 ms** | −19.2% | −18.8% |
| `array_locals` | 6.3 ms | **5.7 ms** | −9.5% | −11.3% |
| `sieve` | 14.0 ms | 13.3 ms | −5.4% | +4.1% |
| `rc_churn` | 17.5 ms | 16.7 ms | −4.6% | −3.3% |
| `containers` | 23.1 ms | 22.7 ms | −1.5% | −2.1% |
| `matrix` | 8.19 ms | 8.20 ms | +0.1% | +0.1% |

Thirty-one shuffled pairs each. `matrix` is neutral to within 0.1% — the
+14% above was the overflow-message layout effect and is gone.
`array_locals` and `escape_locals` gain from the overflow fix alone;
neither touches a string. `sieve`'s median and min disagree in sign, so
it is reported as roughly flat rather than as a 5% win.

Allocation counters, which are the regression oracle rather than the
clock:

| benchmark | allocations before | after |
|---|---|---|
| `string_scan` | 604,998 | **5,000** |
| `word_frequency` | 76,400 | **24,400** |
| `matrix` | 122 | 122 |
| `sieve` | 20 | 20 |

`string_scan`'s retains move the other way, 1 → 599,999, and that is the
subject of the next section.

**Nothing was removed from any check.** `matrix`'s `bounds_checks` stays
at exactly 10,368,012 and `sieve`'s at 5,861,540; `alloc == free` on both
sides of every benchmark. The eight overflow panic paths were compared
message-for-message and exit-code-for-exit-code between the two
compilers: byte-identical.

### The bug interning nearly shipped: immortal is not the same as balanced

The first version of the table handed out its entry **without a
retain**, on the reasoning that an immortal count does not need one. That
is wrong, and it is the most important thing in this ADR.

`release` decrements unconditionally. There is no immortality check,
deliberately — ADR #32 measured a branch in `retain`/`release` at +10.9%
on `word_frequency` and rejected it. So an immortal count survives only
while retains and releases **pair up**, and `IMMORTAL_REFCOUNT` is a
head start, not an exemption.

A literal's uses do pair up, because nothing hands a literal out once per
operation. An interned byte is handed out once per `s[i]` and the caller
releases it, so every index was a net **−1** on that entry's count. The
counters said so plainly once they were read in the right direction:
`string_scan` went from 604,998 allocations and 1 retain to 5,000
allocations and **still 1 retain**, against 605,000 releases. Around
600,000 unmatched releases per run.

`IMMORTAL_REFCOUNT` is 2**30, so one entry needs about a billion indexes
of the same byte — roughly ten minutes of string scanning, which is well
inside what a real program does. At that point `release` reaches zero,
runs the destructor, finds no weak references and calls `free` on a
`__DATA` address.

**Verified rather than argued.** Shrinking the constant to 1,000 so the
drift arrives in a short run turns a 50,000-index scan loop into a
`SIGABRT` inside `free`; with the retain restored, the identical build
prints the right answer. CPython does exactly this — `Py_INCREF` on the
cached singleton before returning it — and the reason is now recorded
next to the table.

The retain costs an atomic increment per index, which moved
`string_scan` from −52.7% to −52.2% and `word_frequency` from −37.4% to
−35.4%. Two percentage points for correctness, and the figures above are
the ones *with* it.

Two lessons worth keeping:

- **A counter that does not move is evidence too.** `retain` staying at
  1 while `alloc` fell by 600,000 was the whole bug, visible in output
  already being collected, in a table already being read for the
  allocation row. ADR #66 recorded "a measurement that reports zero
  deserves the same scrutiny as one that reports a win"; this is the
  same lesson about a number that reports *unchanged*.
- **The test has to pin the mechanism, because no affordable test can
  reach the failure.** A billion iterations is not a test, so the retain
  is asserted in the IR directly.

Related, and **pre-existing**: the same arithmetic shows ~6,000 net
unmatched releases per run of `word_frequency` landing on string
*literals*, identical on the previous commit. Four orders of magnitude
slower than the interning drift and it has always been there, so it is
not addressed here — but it is the same mechanism, and it is now written
down.

### The counter regression this deliberately accepts

`benchmarks/run.py --compare` flags two, and both are the retain:

| benchmark | `rc_ops` | `allocations` | seconds |
|---|---|---|---|
| `string_scan` | 605,001 → **1,204,999** (+99.2%) | 604,998 → **5,000** (−99.2%) | **−48.5%** |
| `word_frequency` | 151,203 → **203,203** (+34.4%) | 76,400 → **24,400** (−68.1%) | **−20.6%** |

The gate is right to flag it — a rise in `rc_ops` is normally a real
regression, which is why that counter gates and wall time does not. It is
accepted here because the trade is an atomic increment against a
`malloc`/`free` pair, and the measurement says what that costs: the two
builds differ by **0.90 ms over 599,999 retains, 1.51 ns each** — an
uncontended atomic add on an L1-resident line, 2.6% of `string_scan`'s
new runtime. Removing 600,000 allocations to add 600,000 atomic adds is
not a close call, and the clock agrees.

**What would remove it properly**: `s[i]`'s result is annotated `OWNED`
in OmniIR, so call sites release it and the function must therefore
return +1. An interned byte is immortal, so the honest annotation is
`BORROWED` — no retain at the producer, no release at the consumer, and
`rc_ops` would fall by 600,000 instead of rising. That is a change to
ownership propagation in `ir/lower.py`, and the ADR #53 bug class is
exactly "ownership annotated one way in one runtime and another way in
the other", so it is not worth 2.6% as a side-effect of a string
optimisation. Named as the follow-up rather than attempted here.

### A number that was reported at the wrong scale

The first write-up of this work claimed `word_frequency` 115.5 → 56.3 ms,
**−51.2%**. Those timings were taken with the benchmark's `SCALE`
temporarily raised about tenfold to get a clean signal, and the committed
scale is 400. At the real scale the honest figure is **−37.0%**. The
`−53.4%` for `string_scan` was unaffected, since it has no `SCALE` line.

Flagged rather than quietly corrected, because it is the same failure as
the escape-analysis zero in ADR #66: a number produced by a harness whose
configuration differed from the thing being reported on. **The scale a
measurement was taken at is part of the measurement.**

### Where the cross-language standing now sits

| benchmark | omni before | **omni after** | go | rust-O3 | cpp-O2 |
|---|---|---|---|---|---|
| `rc_escape` | 8.8 | **8.7** | 50.3 | 86.3 | 87.2 |
| `rc_churn` | 12.2 | **6.2** | 7.6 | 528.0 | 615.5 |
| `matrix` | 24.0 | **22.1** | 20.1 | 17.0 | **11.8** |
| `sieve` | 50.0 | **39.8** | 44.7 | 36.3 | **27.6** |
| `fib` | 50.5 | **27.2** | 31.8 | 21.1 | **20.2** |
| `word_frequency` | 100.3 | **47.6** | **27.6** | 47.9 | 41.7 |

`word_frequency` was the worst result in the suite at 3.2x Go and ~2x
Rust and C++. It is now **1.7x Go, 0.90x rust-O3 and 0.85x cpp-O2** —
faster than both systems compilers on the same program, and the
remaining gap is to Go alone.

Omni is now fastest or tied on `rc_escape` and `rc_churn`, ahead of Go on
`sieve` and `fib`, and level with it on `matrix`. The honest remaining
gaps are `matrix` and `sieve` against C++ (1.9x and 1.4x), which are the
2.0x safety floor measured in docs/performance.md, and `word_frequency`
against Go, which has not been decomposed. **Decomposed in ADR #73**,
which found the remaining cost was quadratic string building and took
this to 1.39x Go.

### Known and not done

**`omni run` and the native backend disagree on sized-integer overflow
wording.** The interpreter says `overflow in '+': result does not fit in
Int8`; native prints the operands,
`overflow in '+': 100 + 100 does not fit in Int8`. This is pre-existing —
it reproduces identically on the previous commit — and unrelated to the
work here, found while differential-testing the panic paths. Plain `Int`
agrees exactly; only the sized types diverge. Named here rather than left
to be rediscovered.

### The regression guard

Every failure mode here is silent: revert any of the three changes and
output stays byte-identical while the benchmark loses its gain. So the
mechanism is pinned, not the time:

- `s[i]` allocates nothing — asserted both as a counter from a real
  instrumented binary and as the absence of `malloc` in the accessor;
- the table has 256 entries, is born immortal, and is **not** `constant`
  (release writes to the count; immortal means that write is harmless,
  not that it does not happen);
- the index is `zext`, never `sext`, with an end-to-end multi-byte case
  against `omni run`;
- a concatenation does not store the sentinel;
- `omni.int.add`/`multiply` stay under 20 lines, and every
  `omni.overflow.*` helper is `cold` and `noreturn`;
- the checking intrinsics are still in the IR, which is the safety claim.

## 69. `opm`, not `omni add` — a package manager that cannot run code

**Context**: the resolver seam has existed since ADR #64 (M43) and
nothing filled it in. `resolver.py`'s own docstring said "a caller that
knows where a package's sources are — which is the whole job of a
package manager — had nowhere to say so", and `import geo` could only
ever answer `no package named 'geo' is available — a package import
needs an omni.toml declaring it as a dependency`. There was no
`omni.toml`, nothing read one, and the error named a file the toolchain
could not produce. The language half of packages was finished and the
other half did not exist.

### `omni add` was the plan of record, and it was wrong

`docs/roadmap.md` said `omni add`, and separately said "a separate
binary shipped in the same toolchain, which is Cargo's relationship to
`rustc`". Those are two different designs and the file held both. The
split won, for a reason that is not aesthetic:

**The compiler must not be able to fetch.** `omni run` reads the
manifest and the lockfile and that is the whole of its authority —
`manifest.py` has no network import, no `subprocess`, and no code path
that executes anything. Everything that fetches lives in `opm.py`, which
the compiler never imports. If `omni add` existed, the binary that
compiles a program would be the binary that downloads code, and the
property "compiling this program cannot cause a download" would stop
being structural and become a claim about which subcommand you typed.

It also keeps the surfaces honest in the other direction. `omni --help`
lists what the compiler does; `opm --help` lists what the package
manager does. Cargo and rustc, pip and python, go and go mod: the split
is the norm and `omni add` would have been the exception.

**One executable, two names.** The split is in the command, not in the
download: `packaging/omni_entry.py` dispatches on `argv[0]`, the
installer makes a second symlink, and the wheel declares a second
console script. A separate PyInstaller bundle would have duplicated the
117 MB LLVM payload for a tool that never compiles anything.

### No build scripts, and it is structural rather than promised

Cargo's `build.rs` is its largest attack surface: `cargo build` on a
fresh checkout runs arbitrary code from every dependency before any of
it is compiled. `opm` has no equivalent, no post-install hook, no
plugin, no `prepare` script. There is nothing to opt out of.

That is asserted as a property of the source rather than demonstrated
with a package — `test_nothing_from_a_package_is_ever_executed` reads
`opm.py` and requires that `subprocess.run` appears exactly once (git,
with argv, never a shell) and that `os.system`, `eval`, `exec`,
`importlib` and `runpy` appear not at all. A behavioural test would only
show that *this* script was not run; the claim is that no code path
could run one.

`git` is run with `GIT_CONFIG_NOSYSTEM=1` and `GIT_TERMINAL_PROMPT=0`,
so a manifest cannot reach a credential helper or an `insteadOf` rewrite
that would make the locked URL a lie, and cannot hang CI on a password
prompt.

### Three sources, no registry, and the refusal says so

`path`, `git` and `url`. A bare `geo = "1.2.3"` is a refusal naming the
three forms that work, not a lookup against a host that does not exist:

```
[dependencies] geo: a bare version ('1.2.3') needs a registry, and Omni
has none yet. Name the source instead: geo = { git = "https://...",
rev = "v1.2.3" }, { url = "https://...tar.gz" } or { path = "../geo" }
```

Integrity per source, and each is the strongest pin that source offers:

- **git** — pinned by commit id, which is already a hash of the whole
  tree, so a separate `sha256` is refused as redundant. `rev = "main"`
  in the manifest is resolved to a 40-hex commit *in the lockfile*, and
  the checkout is verified to be at that commit after fetching. A
  branch that moves does not move the project.
- **url** — pinned by the SHA-256 of the archive bytes, recorded on
  first lock and verified on every fetch after. Checked **before**
  anything is unpacked, so a tampered archive never reaches the disk as
  files; the error says `Nothing was unpacked`.
- **path** — not pinned, because it is the user's own tree and copying
  it into the vendor directory would make editing a local package
  require a re-install.

Transport: https and ssh. `git://` and `http://` are refused as
unauthenticated *network* transports — a sha256 fetched over plain http
travels on the same channel as the bytes it certifies. `file://` is
allowed for git and is not a hole: it is a local repository, the same
trust level as a `path` dependency, it is what a mirror on an air-gapped
machine looks like, and it is what makes the fetch path testable with no
network at all.

### Transport is checked when the manifest is read, not when it is fetched

`_check_source` runs in the parser. A manifest naming `http://` is wrong
whether or not anybody ever runs `opm install`, and a refusal that
arrives only on the machine that happens to install is one that gets
found late — on somebody else's machine, in CI, at release time.

### "Semver solving" is a conflict check, and that is honest

The roadmap said semver solving. With no registry, **every dependency
names exactly one source, so every package name has exactly one
candidate version**: there is nothing to search. Resolution is the
transitive closure of the manifests plus a conflict check, and a
`version` requirement is *checked* against what was fetched rather than
solved for. Three forms are supported — `1.2.3`, `^1.2.3`, `>=1.2.3` —
and a fourth (`~`, `*`, `1.x`, `||`) is a refusal rather than a guess,
because a requirement silently read as looser than it says defeats the
only thing a lockfile is for.

A requirement against a package with no `omni.toml` of its own is an
error too, not a pass: an unverifiable requirement that always succeeds
is worse than no requirement.

Two packages wanting one name from different sources is a refusal naming
both askers:

```
two different sources for package 'core':
  path+../core  (from omni.toml)
  path+../core2  (from geo (omni.toml))
One name is one package. Agree on a source, or vendor one of them under
a different name.
```

npm nests two copies instead. Omni cannot, and not for want of trying:
**a module's symbol prefix is its package name** (spec/14), so two
`core`s would mangle their declarations to the same symbols. The flat
layout is forced by the language's own mangling scheme, which also means
one name is one version in a program without that having to be a policy.

When a registry exists, this is exactly where MVS goes, and the
conflict error becomes a version search.

### Containment, twice, and the second one was a real hole

A fetched package's `path` dependency is rewritten relative to the root
manifest (the lockfile is flat) **and** contained to that package: it
may name paths within itself and nowhere else. Without it a downloaded
dependency could declare `path = "../../../.."` and have the root
project's `opm install` hand the compiler a directory outside the
project entirely.

**The first implementation contained local path packages too, and that
was wrong** — found by a test, not by review. A `path` dependency is
part of the user's own tree at the same trust level as the root project,
and `../sibling` between two packages in one repository is the ordinary
monorepo layout. Containment is now conditional on the asking manifest
having been *fetched*. The distinction is where the trust boundary
actually is, and the first version drew it at the wrong edge.

Archives are extracted member by member rather than through
`extractall`: any member whose joined, normalised path would land
outside the destination is refused, as is any symlink or special file.
Checked on the resolved path and not by looking for `..` in the name, so
`../x`, `/etc/x` and `a/../../x` are one question. `extractall`'s
`filter="data"` would cover most of this but only on recent CPython
patch releases, and the refusal belongs where it can say which member
was wrong.

### The manifest is edited as text, and that is why TOML was chosen

TOML was picked (roadmap, and the reason Rust and Python both landed on
it) so that **a manifest can carry comments**. The standard library has
a TOML *reader* and no writer, so `opm add` rewriting the file from the
parsed table would have deleted every comment in it the first time
anyone ran it. `edit_dependency` inserts, replaces or removes one line
inside `[dependencies]` and leaves the rest of the file alone. A failed
`add` puts the file back.

### The map arrives by discovery, in one place

`loader.splice` builds the default resolver, so the package map is
discovered there and **every** caller becomes package-aware at once —
`run`, `check`, `lint`, `build`, `exec`, `analyze`, `symbols`, `flatten`
and the editor commands — instead of each growing a `--manifest` flag
somebody would forget to pass.

Discovery walks up from the **entry file**, never from the current
directory, which is spec/14's one rule: `omni run app/main.om` and `cd
app && omni run main.om` must find the same packages. With no manifest
the map is empty and the resolver is exactly `DefaultResolver()` again,
which is the compatibility promise — a program outside a project cannot
tell that any of this exists.

`splice` asks for the map on every parse, so **`tomllib` is imported
inside the function that reads a file rather than at the top of
`manifest.py`**. It costs ~10 ms (it pulls in `re` and `datetime`), and
`omni analyze` runs on every keystroke from the editor — a program
outside a project must not pay for a TOML parser it never reaches.
Measured: 130 ms to 120 ms on `omni analyze`, and pinned by a test that
asserts `tomllib` is absent from `sys.modules` afterwards.

A name is kept in the map even when its directory is missing, so the
resolver can say the actionable thing:

```
package 'json' is declared in omni.toml but not installed
(.../.omni/packages/json does not exist) — run `opm install`
```

and say it **only for a package that is actually imported**. A project
with uninstalled dependencies still type-checks the files that do not
need them.

### Vendored in the project, not in a global cache

`.omni/packages/<name>`, one directory per name, written into
`.gitignore` by `opm init`. A project's dependency tree is inspectable
with `ls` and removable with `rm -rf`, and it cannot be shared — and
therefore cannot be poisoned — across projects. A stale directory for a
dependency that is no longer declared is pruned, because one that `ls`
shows and the compiler ignores is its own kind of confusing.

### What this does not do

| Omission | Cost |
|---|---|
| No registry, no `opm publish` | a dependency is a URL or a path; discovery is somebody else's README |
| No version *search* | two packages needing different majors of a third is a refusal, not a resolution. Needs a registry first |
| Pre-release precedence (`1.0.0-rc1 < 1.0.0`) | `^`/`>=` compare release cores only. With one candidate per name there is nothing to order |
| No `opm test`/`opm run` | the compiler's commands already take a file, and `omni test` is its own roadmap item |
| A `path` dependency has no integrity pin | it is the user's own tree, and editing it has to work without a re-install |
| No parallel fetching | one dependency at a time. Measurable only with a large graph, which needs a registry |

### `omni flatten` was silently wrong, and packages made it reachable

Found by running the new thing against the old commands. `omni flatten`
on a program with `import geo` printed:

```
export def area(w: Int, h: Int) -> Int { return w * h }
println(geo.area(3, 4))
```

— a program that cannot compile. Flattening removes the import
statement, so a module bound as *one name* leaves every reference to it
dangling. It had a guard for a *surviving* import line and none for a
reference that outlives its prefix.

Pre-existing: `import "./x.om" as g` has the same shape and predates
packages. And **the existing test documented the bug rather than the
behaviour** — `test_an_aliased_import_is_removed` asserted only that no
`import` survived, which was true of output that was already broken.

This ADR first shipped a *refusal*, which was a scope cut and is
superseded: **ADR #71 rewrites the reference instead**, driven by what
name resolution already decided.

### Verification

57 tests in `interpreter/tests/test_opm.py`, and the git ones use a real
local repository over `file://` — `git init`, a commit, a fetch of that
commit by id — rather than a stub, so `fetch_git` is the same code path
the https case takes. Seven more in `test_toolchain.py` pin the two
entry points and the "the compiler cannot fetch" property. Full suite:
**1821 passing, 1 skipped.**

End to end, by hand as well as in the suite: `opm init`, `opm add` for a
path dependency and for a git one, `omni run` and `omni exec` against
both (native and interpreter agreeing), `omni lint`, and the same run
from a different working directory.

Three bugs in this came out of reading it back rather than out of a
failing test, and all three are the same shape — a failure path that
loses something:

- `add`'s rollback deleted the line it had added. Re-adding a name that
  is already declared *replaces* its line, so a failed re-add left the
  manifest with no such dependency at all — the one that used to work,
  gone because a different source did not. The whole original text goes
  back now.
- `remove` deleted the vendored directory *after* re-resolving, and the
  re-resolve is offline, so an unrelated uninstalled dependency took the
  removal down with it. The deletion happens first.
- a `[dependencies]` header with a trailing comment was not recognised
  as that header, so `add` appended a second one and TOML refused the
  duplicate table — the manifest stopped parsing at all.

What the tests pin, beyond the happy path: a branch locked to the commit
it pointed at and held there across a later `install` while `opm update`
moves it; a second `install` that does not refetch an unchanged pin
(asserted by making `fetch_git` fail the test if called); the sha256
mismatch leaving nothing unpacked; zip-slip in three spellings plus the
symlink variant; the path-containment escape; the two-sources conflict;
comments surviving `opm add`; a failed `add` leaving the manifest
untouched; and a byte-identical lockfile across runs.

## 70. A standalone installer, the shape python.org ships

**Context**: raised directly — "I also want a standalone installer for
omni like the one python has". What existed was
`curl -LsSf .../install.sh | sh`, which is rustup's shape and assumes
the person installing already has a terminal open and is willing to pipe
a URL into a shell. python.org's macOS download is a double-clickable
`.pkg`: Installer.app, a welcome page, the licence, one administrator
password, done.

`packaging/build-pkg.sh` builds that — `Omni-<version>-<arch>.pkg` —
from the same PyInstaller bundle the release tarball wraps, so there is
no second artifact to keep in step.

**`pkgbuild` and `productbuild` only.** Both ship with the Xcode Command
Line Tools, which `omni build` already requires for the system linker,
so the standalone installer adds **no dependency to the project at
all** — no Packages.app, no Homebrew formula to maintain, no
third-party installer builder.

### `/usr/local/bin`, and that is the one real difference from `install.sh`

`install.sh` installs to `~/.omni/toolchain` with a symlink in
`~/.omni/bin`, and tells the user to put that on PATH. A GUI installer
cannot do that: it cannot ask the user to edit a shell profile, and it
cannot reliably edit one for them — there are four candidate files, the
answer differs per shell, and getting it wrong produces a toolchain that
installed successfully and then "is not found". Python's installer has
the same problem and solves it the same way: write into a directory
every macOS shell already has on PATH.

So the payload goes to `/usr/local/omni` and `postinstall` symlinks both
`omni` and `opm` into `/usr/local/bin`. `preinstall` deletes the
previous toolchain wholesale rather than unpacking over it — an upgrade
that merges two bundles leaves whichever shared libraries the new one no
longer ships, and the new binary may still find and load them.
`install.sh` swaps its directory for the same reason.

`hostArchitectures` in the distribution XML is what makes an arm64 `.pkg`
refuse to install on an Intel Mac, in Installer's own dialog rather than
as a crash the first time `omni` is run.

### The build inspects its own output

`pkgbuild` succeeds on an empty payload, and a 4 KB installer that
installs nothing is indistinguishable from a real one until somebody
runs it. So the script refuses to hand over a package whose
`pkgutil --payload-files` does not contain `./usr/local/omni/omni`, and
it checks the *input* too: a bundle with no `std/` in it would install
cleanly and then fail on `import "std/regex.om"`, which is exactly the
bug ADR #62 found the first time this was packaged by hand.

Verified by building one: `installer -pkginfo` reports `Omni 0.1.0`, the
expanded package carries both scripts executable, the BOM keeps
`-rwxr-xr-x` on `./usr/local/omni/omni`, and `hostArchitectures` is set.

### Gatekeeper, named rather than discovered

**The `.pkg` is unsigned**, and that is a real limitation, not a detail:
a double-click gets "cannot be opened because it is from an unidentified
developer". Right-click → Open works, and `installer -pkg ... -target /`
works. Signing needs a Developer ID Installer certificate and
notarizing needs an App Store Connect key, and this project has neither.
`OMNI_PKG_SIGN_IDENTITY` is the hook for when it does, the script prints
the two `notarytool`/`stapler` commands that follow, and the build says
`signed    no` on every run so nobody has to wonder.

### Windows and Linux are not in this

Deliberately, and for different reasons.

**Windows**: the platform is not supported yet. `packaging/README.md`
records it as "unimplemented rather than untested" — the linker is
invoked as `cc` and the `errno` thunk has no third branch — so a `.exe`
installer would install a toolchain that fails on the first
`omni build`. An installer for a port that does not exist is worse than
no installer.

**Linux**: python.org ships no Linux installer either; distributions do.
`install.sh` covers it, and a `.deb`/`.rpm` is a packaging-policy
commitment (dependencies, a maintainer, a repository) rather than a
build script.

## 71. `omni flatten` rewrites a module path, by asking the resolver what it decided

**Context**: ADR #69 found that `omni flatten` printed a program that
cannot compile whenever a module was bound as one name — `import geo`
then `geo.area(...)`, or `import "./x.om" as g` then `g.area(...)`. The
import line is removed, so the prefix refers to nothing. It shipped a
refusal, which stopped the silent breakage and left the feature missing.
This replaces it.

### Why this looked harder than it is

The obvious implementation is a pass over the token stream: find
`IDENT DOT IDENT` where the first is a known alias, cut it down to the
second. It is also wrong, and the program that shows it is three lines:

```
import "./m.om" as g
def f() -> Int { let g = Box { area: 7 } return g.area }
println(g.area())
```

Both `g.area`s are spelled identically. The first is a field access on
a local that shadows the alias; the second is a module path. A token
pass has to answer "is `g` bound here?", which is the scope question,
and `resolve.py`'s own docstring says why that must not be answered
twice:

> module scoping implemented twice is a permanent source of
> disagreement between the two runtimes, in the single subsystem where a
> disagreement is a silently wrong answer rather than a crash.

A rewrite that re-derived it would be the second implementation —
reporting to a *tool* rather than to a runtime, but drifting from the
compiler just as readily.

### So resolution reports what it decided

`resolve.py` already has the answer, at one point in one walk: a
`MemberExpr` whose base is a bare identifier that is an unbound alias is
collapsed into a single `Identifier`. That site now also records a
`ModulePath` — the file, the span's start, and the two names — when a
caller asks for them. `module_paths=None` for every caller but
`flatten`, so resolution costs exactly what it did.

Reporting needs a source position for an *expression*, and
`Parser.positions` is statement-level by design (spec/03) — adding
expressions to it would move where existing diagnostics point. So the
parser keeps a **second** table, `member_starts`, holding the start of
each `a.b` chain over a bare identifier. Two tables rather than one
richer one, because the existing one has a documented granularity that
other code depends on.

`flatten` then finds the span in the **token stream** from that start,
which is what makes the edit immune to the text looking similar
elsewhere: `// g.area` in a comment and `"g.area"` in a string are not
tokens of that shape, and `g . area` split across a line break is the
same edit as `g.area`.

### The one case that is still refused, and why

Two modules declaring the same name:

```
cannot flatten: 'parse' is declared in both .../json/lib.om and
.../toml/lib.om. Qualified imports let both exist in one program; one
flat file cannot hold two declarations of one name. Rename one of them.
```

Qualification is exactly what lets two packages each declare `parse`
(spec/14), and a flat file cannot hold both. Resolving it means renaming
a declaration, which means printing the program from the AST rather than
from its source — `omni fmt`, a tool that does not exist yet. Refused
with both modules named rather than left to the type check below to
report as a duplicate declaration, because this message can say which
import caused it. Private declarations count too: every module's
`helper` is emitted, so two of them collide even though they are
different symbols in a real program.

### The output is type-checked before it is printed

This is the property the old code could not have. A verbatim
concatenation needs no proof — the files already parsed and resolved as
one program. A *rewritten* one is a claim, so `flatten` parses and
type-checks what it produced and refuses to print it otherwise:

```
error: flattening produced a program that does not compile. This is a
bug in `omni flatten`, not in your program — the original compiles.
```

"Silently broken output" is now structurally unavailable. It costs one
extra type-check, and only when a rewrite happened.

### What did not change, deliberately

A program with no module paths takes the old path exactly — same
concatenation, no rewrite, no type-check. **Every program
`compiler/bootstrap.sh` flattens is in that shape**, and the bytes stay
pinned by `test_flattening_omnic_matches_what_the_shell_script_did`. A
new test pins the *mechanism* alongside it: no module paths recorded, so
nothing to rewrite.

### Verification

19 tests in `test_flatten.py`. The ones that matter are not the IR
shapes:

- **the flattened program's output equals the original's**, run as a
  separate process from outside the project, which is the only test that
  would catch a rewrite that compiles and means something else;
- the shadowed local keeps its field access while the module path next
  to it is rewritten — the program above, run both ways;
- `// g.area` and `"g.area"` survive untouched;
- a path split across lines is one edit;
- the two collision cases, exported and private;
- the type-check is load-bearing, forced by monkeypatching the rewrite
  away and requiring `flatten` to fail.

## 72. The manifest edit is verified by a parse, and both files are written atomically

**Context**: ADR #69 shipped three fixes to `opm`'s manifest editing,
all three found by re-reading the code rather than by a failing test.
One of them — a `[dependencies]` header with a trailing comment not
being recognised, so `add` appended a second one and TOML refused the
duplicate table — was fixed with a better string match. That is a fix to
*one* case of a *family*, and the family is "editing TOML as text."

### The family

TOML was chosen so a manifest can carry comments (ADR #69, and the
reason Rust and Python both landed on it), and the standard library has
a reader and no writer. Rewriting the file from the parsed table would
delete every comment the first time anyone ran `opm add`. So the edit is
over text, and text has edge cases that do not end:

```toml
[dependencies]                 # a trailing comment
geo = { path = "../geo" }      # an inline table
"geo" = { path = "../geo" }    # a quoted key

[dependencies.geo]             # a sub-table — equally legal
path = "../geo"
```

Finding these one at a time, each after it has corrupted somebody's
manifest, is not a strategy.

### The edit now checks its own result

`edit_dependency` parses what it produced and compares the
`[dependencies]` and `[package]` tables against exactly the original's
with the one intended change. **Anything the text editor does not
understand therefore fails loudly and leaves the file alone**:

```
`opm` cannot safely edit this omni.toml (would have lost geo) — nothing
was written. It is probably spelled in a way this editor does not
handle; edit the [dependencies] table by hand.
```

The caller cannot bypass it, because the caller never gets a returned
string to write — a mismatch raises. That converts an open-ended class
of corruption bugs into one refusal with a known message, which is what
makes it a fix rather than three fixes and a wait for the fourth.

The two spellings a human may actually have written are both handled:
the sub-table form is removed before the inline form is inserted, so a
name can never end up declared twice — which would itself be a duplicate
key and a manifest that no longer parses.

### Where the writers live, which a test decided

`write_lock` and `write_atomic` were first put in `manifest.py` beside
their readers, which is where format code belongs — and
`test_the_compiler_cannot_fetch` failed, because writing a file
atomically needs `os` and that test holds `manifest.py`'s imports to a
whitelist of `{__future__, dataclasses, tomllib, pathlib}`.

The test was right and the placement was wrong. The compiler imports
`manifest.py` on **every parse** and never writes a manifest, so a
module it imports should not be able to write files at all. Both
writers moved to `opm.py`.

Worth recording because the whitelist is what made the difference: a
blacklist of scary module names (`urllib`, `subprocess`, `socket`) would
have let `os` straight through, and `os.system` is in `os`. The cost of
the split — the lockfile's reader and writer now sit in different files
and can drift — is covered by a round-trip test over every field of
every source kind.

### And the write itself cannot truncate

`write_text` truncates before it writes. An interrupt, a full disk or a
crash between those two steps leaves an empty or half-written file — and
`omni.toml` and `omni.lock` are the two files in a project that cannot
be recovered by rebuilding. Both now go through `write_atomic`: a
sibling temporary in the same directory (`os.replace` across
filesystems is not atomic, and a temporary directory is often a
different one), `fsync` before the rename, and the temporary removed on
any failure.

Pinned by a test that makes the rename fail and requires the original
contents to still be there, and the temporary file to be gone.

## 73. `acc = acc + piece` appends in place: O(n²) copying becomes amortised O(n)

**Context**: ADR #68 closed with `word_frequency` as the one remaining
cross-language gap — 1.7x Go, having been 3.2x — and said it "has not
been decomposed." This is that, and the answer was not where the
previous two rounds of work had been.

### Decomposed first, by deletion

The method is ADR #68's: build the program with one phase removed at a
time and measure. Startup (4.37 ms) subtracted from each:

| phase | net ms | share |
|---|---|---|
| the loop and `len(source)` | 0.3 | 1% |
| `source[i]` and `== sep` | 4.1 | 10% |
| **`current = current + source[i]`** | **18.2** | **46%** |
| `push(parts, current)` | 3.3 | 8% |
| map counting, 15 words | 7.6 | 19% |
| the selection sort's 110 map lookups per round | 5.5 | 14% |

Concatenation is nearly half the program: 288,000 of them, at 63 ns
each, which is an allocator cost and not an arithmetic one. The map —
where the obvious suspicion fell, since `Map<String, Int>` hashes a key
on every lookup — is a third of the program across two phases, and
FNV-1a over a three-letter key is not the problem.

### What was actually wrong: it was quadratic

`acc = acc + piece` allocated a new buffer and copied the **whole
accumulator** into it, every time. Building `n` bytes copies `n²/2`.
M42 made `len(s)` O(1) and ADR #68 stopped each concatenation rescanning
its own result — both removed *rescanning* from this loop, and left the
copying, which is the larger half. Three rounds of work on this
benchmark had made the constant smaller without changing the exponent.

### `str_append`: hand the accumulator's `+1` to the runtime

A new opcode, `consumes=(0,)` — the ownership mechanism OmniIR already
had for exactly this. `s = s + piece` lowers to it instead of
`str_concat`, and the `+1` being handed over is precisely the one the
ordinary path releases with `drop` on the next line. The runtime may
then write into that buffer, under two checks, **both at runtime rather
than assumed by an analysis**:

1. **The strong count is exactly 1.** The caller has already taken the
   accumulator out of its variable, so a count of 1 means nothing else
   in the program can see the buffer and nothing can observe it
   changing. This is `Arc::get_mut`'s check, read with `acquire` for
   `Arc::get_mut`'s reason: the count is atomic (ADR #62), and reading 1
   has to mean another thread's writes to that buffer are visible here
   before this thread writes into it.

   It also excludes a literal and an interned one-byte String **for
   free, with no second test**: both are born at `IMMORTAL_REFCOUNT`,
   which is not 1. Appending into a literal's static storage would be a
   disaster, and the uniqueness check makes it unreachable rather than
   something a separate check has to remember.

2. **The allocation is already large enough**, as the allocator itself
   reports — `malloc_size` on Darwin, `malloc_usable_size` on
   glibc/musl, picked by `sys.platform` the way `_libc_errno` already
   picks (the host is the target).

**No String grew a field.** The alternative was a capacity word in front
of every String, which is a memory tax on every program to speed up one
pattern. `malloc` rounds every request up to a size class and the slack
is already paid for; reading it back is free. A String of one character
asks for 26 bytes, gets 32, and has six bytes of headroom — which is
most short words in one allocation instead of one per character.

When either check fails the behaviour is exactly the old `+`: a fresh
buffer, both halves copied, the old one released.

**The fresh buffer is over-allocated to twice the accumulator**, and
that is what changes the exponent rather than the constant. Measured, as
allocations for a loop appending one character at a time:

| appends | allocations before | after |
|---|---|---|
| 200 | 200 | **5** |
| 400 | 400 | **6** |
| 800 | 800 | **7** |

Logarithmic in the length, so the bytes copied across the whole loop are
O(n). This is a complexity fix; the benchmark is where it showed up.

### The pattern is narrow, on purpose

`s = s + piece` only, and only when the variable is an **SSA local**:

- `b = a + x` does not qualify — `a` is live afterwards, so its buffer
  is not the caller's to give away. The pattern match establishes that;
  the refcount check is the second line of defence, not the first.
- `s = "y" + s` does not qualify: the accumulator is on the right.
- **A top-level `var` is a global and is deliberately left alone.**
  Nothing else can name a local; a global can be read by any function in
  the program, including one on another thread, and an in-place append
  would turn a torn-pointer race into a corrupted-buffer one. The
  refcount check catches anything that *holds* a reference, not a
  borrowed read in flight. The loops that matter are locals.
- `s = s + (t = "c")` is declined. An assignment inside the right
  operand can make "the value the variable holds" differ before and
  after that operand runs, and then the `+1` handed over is not the one
  the ordinary path would have released. Detected by a generic walk over
  dataclass fields, so a node kind the check has never been taught about
  is still searched — the caller uses it to *decline* an optimisation,
  so the only safe default is "yes, there might be one".

### Results

Cross-language, fastest of 9 runs, same machine, nothing else running.
Go is 26.16 ms, rust-O3 41.05 ms, cpp-O2 35.68 ms on this machine in the
same pass:

| | before | after |
|---|---|---|
| `word_frequency` wall | 53.94 ms | **36.24 ms** (−32.8%) |
| vs Go | 1.70x | **1.39x** |
| vs rust-O3 | 1.10x | **0.88x** |
| vs cpp-O2 | 1.29x | **1.02x** |
| allocations | 24,400 | **7,200** (−70.5%) |
| RC operations | 203,203 | **186,003** (−8.5%) |
| peak RSS | 564 KB | 584 KB (+3.5%) |

The pure accumulation loop — the phase this targets — goes from 25.6 ms
to 10.6 ms net, **−59%**.

`word_frequency` is now level with C++ at `-O2` and ahead of Rust at
`-O3` on the same program, and the remaining gap is to Go alone, which
is 1.39x on a program dominated by its map and its allocator.

**The +3.5% RSS is the over-allocation, and it is the trade.** 20 KB on
this program, in exchange for the exponent. Named rather than omitted.

`fib`, `sieve`, `matrix`, `rc_churn` and `rc_escape` are unmoved, and
the evidence is their counters rather than their times: allocations, RC
operations and bounds checks are **byte-identical** for all five.
`baseline.json`'s second-level figures were re-taken in the same pass
and three of them moved by 5–7% in the noisy direction on a machine
that was also running a full build; the counters are exact and did not
move, which is what `--compare` gates on and why it gates on those.

### `s = s + s` was undefined, and it passed

Found by re-reading the runtime, not by a failing test — which is the
point of recording it. Appending a String to itself reads the buffer it
writes into: the destination starts `len(s)` bytes in, the source at
zero, and `len(s) + 1` bytes are copied, so the regions overlap by
exactly one byte — the original's NUL sitting where the copy's first
byte goes. `memcpy` is undefined on overlapping regions.

It printed the right answer. On this libc, at these sizes, a forward
byte copy happens to read that byte before overwriting it. Every test
passed, both runtimes agreed, and all five oracles were green, because
the program was *undefined* rather than wrong — the worst way for a bug
to behave, and invisible to every oracle this project has.

The in-place path now uses `memmove`. `_memcpy`'s own comment in
`llvm_codegen.py` had asserted "every use here copies within a freshly
allocated buffer, so the regions never overlap" — true when it was
written, and this change was the exception. Corrected there too: an
invariant that has quietly acquired an exception is worse than no
invariant.

Pinned by a test sweeping `s = s + s` across lengths 1 to 11, because
whether the in-place path is taken at all depends on the allocator's
slack — a single length exercises only one of the two paths — and by an
IR assertion that the in-place path calls `memmove` while the
reallocating one calls `memcpy`.

### Verification

Every oracle, over all 40 corpus programs: output against `omni run`,
output with the optimiser off, `alloc == free`, instrumented stdout
against plain, `leaks --atExit`, and AddressSanitizer. All pass.

The three tests that matter are the ones where appending in place would
be *wrong*, because a faster implementation that skipped the uniqueness
check would pass every timing test and fail these:

```
var a = "ab"
let b = a        // two references to one buffer
a = a + "c"
println(a)       // abc
println(b)       // ab  — not "abc"
```

- that program, and the same hazard in the shape it occurs in: each
  snapshot `push`ed into an array keeps its own value, because the array
  holds a reference and the next append must therefore copy;
- appending to a literal leaves the literal intact;
- the uniqueness check is a `load atomic ... acquire`, asserted against
  the emitted IR, because a plain load would be a data race that no test
  could reliably catch.

### The regression guard

Every failure mode here is silent in the same way ADR #68's were:
revert any part and the output stays byte-identical while either the
counter moves or the program becomes undefined. So the mechanism is
pinned, not the time:

- the allocation count for a loop of appends grows **logarithmically**
  (200 → 5, 400 → 6, 800 → 7), which fails loudly if the doubling or the
  in-place path is lost;
- the uniqueness test is a `load atomic ... acquire` on the strong
  count, asserted against the emitted IR;
- the in-place path calls `memmove` and the reallocating one `memcpy`;
- `s = s + s` is correct across lengths 1–11, so both paths are
  exercised whatever the allocator's slack;
- a second reference (`let b = a`, and the `push`-a-snapshot shape)
  leaves the other holder unchanged;
- a literal is unchanged after being appended to;
- `b = a + x`, `s = "y" + s`, a top-level `var` and
  `s = s + (t = "c")` all still emit `str_concat`, so the pattern cannot
  silently widen;
- `alloc == free` for an append loop.

## 74. M44 — the five holes a program hits first: stdin, a comparator sort, bytes, and the rest of the filesystem

**Context**: with the language itself complete (M30–M40) and a package
manager shipped (ADR #69–#72), the question became what a *program*
cannot do. Five things, each of which blocks a category of program
rather than an edge case:

| gap | what it blocked |
|---|---|
| no stdin | every filter, every REPL, every piped tool |
| `sort` had no comparator | sorting by a key, or descending |
| no byte ↔ int conversion | UTF-8, hex, base64, hashing, any parser |
| no `exists`/`list_dir`/`mkdir`/`append` | anything that walks a tree or appends to a log |
| no structural `==` beyond scalars | see ADR #76 — this one grew |

### stdin: one buffered reader, not one `read` per line

`read_line()` and `read_all()`, over a 64 KiB buffer scanned with
`memchr`. The alternative — a `read(2)` per byte until a newline — is
what a naive implementation does and it is a syscall per character.
Buffering is not an optimisation here so much as the difference between
a usable filter and an unusable one, and `memchr` is vectorised in libc
where a hand-written loop would not be.

A line longer than the buffer refills rather than truncating, which is
the case a fixed-buffer reader gets wrong; `test_read_line` drives a
200 KB line through it for that reason.

### `sort_with`: a stable merge sort, and the thunk that cost nothing

`sort(a)` is an introsort — unstable, which is fine when the order is
the values themselves. `sort_with(a, less)` is a **bottom-up merge
sort**, because once a comparator exists stability is observable:
sorting by one key must leave records equal on that key in their
previous order, which is what makes sorting by two keys in sequence
work. Python's `sort` and Rust's `sort_by` both guarantee it; Omni's
now does too, and the two algorithms coexist rather than one replacing
the other.

Measured, 300,000 `Int`s: **24.2 ms** through the comparator against
**24.3 ms** for introsort with the comparison inlined. The indirect
call is free — LLVM inlines the thunk, and the merge's extra memory
traffic is offset by introsort's branchier partitioning. Recorded here
rather than asserted in a test, because a wall-clock assertion in a
unit test is a flaky test; `test_a_comparator_sort_costs_what_the_inlined_one_does`
pins the thing that *makes* it free, which is that the thunk is
`internal` and so visible to the inliner.

#### The second copy of a rule is the defect

The first version crashed on a value class. The merge passed a struct
where the comparator had declared a pointer, and the runtime decided
which to do by re-deriving the calling convention from the element
type — a rule that also existed, independently, in the code that built
the comparator. Two copies of one rule, and they disagreed.

The point fix was a `value_param` flag, and it left the runtime still
*guessing* a convention. The structural fix is that the runtime no
longer has one to guess: the comparator parameter is **always**
`i1 (i8*, i8*, i8*)`, byte-identical for every element shape, and a
generated thunk built from the comparator's own OmniIR types does the
unpacking — with an assertion if a crossing shape appears that it was
not taught.

**The defect was not the wrong rule; it was having a second copy of the
rule at all.** The runtime cannot be wrong about a convention it does
not implement. The same reasoning drives ADR #76.

### `byte_at` / `from_byte`: the conversion that did not exist

Writing `std/json.om` needed `\uXXXX` and found that Omni had **no way
to get an integer from a character, or a character from an integer**, in
either direction. `chars(s)` gives `Array<String>`; `to_int("a")` is
`none`. So UTF-8, hex, base64 and every hash function were unwritable —
not awkward, unwritable.

`byte_at(s, i) -> Int` and `from_byte(n) -> String`, on bytes rather
than code points, because an Omni String is a byte array and a
code-point API would be a second, inconsistent view of it. `from_byte`
allocates **nothing**: it indexes ADR #68's interned single-byte table,
which already existed for `s[i]`. Pinned by
`test_from_byte_allocates_nothing`, since the obvious implementation
allocates and output cannot tell the difference.

`from_byte(0)` is refused: a NUL would make the String's length
disagree with its NUL-terminated bytes, and the two runtimes would
diverge on `len`.

### The filesystem, without `struct stat`

`exists`, `is_dir`, `file_size`, `mkdir`, `append_file`, `list_dir`.

**No `stat`.** `struct stat`'s layout differs between Darwin and glibc,
so reading `st_mode` or `st_size` means a hardcoded field offset per
platform — silently wrong when wrong, rather than a link error. So
`exists` uses `access`, `is_dir` uses `opendir` (whose `DIR*` is
opaque), and `file_size` uses `lseek`. Pinned against the module's
actual declared-symbol set, so that "just call stat" cannot quietly
become the implementation later.

`exists` and `is_dir` return `Bool`, not `Result`: "it is not there" *is*
the answer to both questions, and wrapping it would make every caller
unwrap an `Err` that only ever means what the `false` already means.
`mkdir` is `mkdir -p` and an existing directory is success, because
one-level-at-a-time is a loop every caller would write and
`if !exists(p) { mkdir(p) }` is a race as well as noise.

`list_dir` is **sorted**, and that is not a convenience: `readdir(3)`
returns entries in filesystem order, which is not the order the
reference interpreter's `os.listdir` returns — so an unsorted answer
would make the two runtimes print different things for the same
directory. Sorting makes the result a function of the directory's
contents.

#### `readdir` on Darwin: the symbol decides the struct

`list_dir` returned `bcdef.txt` for `abcdef.txt`. `struct dirent` on
Darwin has two ABIs, and which one a caller gets depends on the
**symbol name**, not on anything in the code:

| symbol | layout | `d_name` at |
|---|---|---|
| `readdir` | `d_ino`(4) `d_reclen`(2) `d_type`(1) `d_namlen`(1) | **8** |
| `readdir$INODE64` | `d_ino`(8) `d_seekoff`(8) `d_reclen`(2) `d_namlen`(2) `d_type`(1) | **21** |

A C program gets the second, because the header renames the call. LLVM
IR that declares plain `readdir` gets the **first**. The IR declared
`readdir` and read at 21 — which is not "one byte late": the legacy
records are packed end to end, so offset 21 lands inside the *next*
entry. Measured on a directory holding one file:

```
entry `.`          -> offset 21 reads "."
entry `..`         -> offset 21 reads "bcdef.txt"
entry `abcdef.txt` -> offset 21 reads ""
```

The name came from the following record. **Both of the first two probes
agreed with the wrong answer**: `offsetof(struct dirent, d_name)` said
21, correctly, because C gets the renamed symbol; and a byte dump looked
right because `d_type` for a regular file is 8 — a backspace — which ate
the quote in front of the name in the terminal. Only a probe that
`dlsym`ed both symbols and printed hex settled it.

Fixed by naming the variant whose layout is relied on, pinned by arch
(arm64 never had the legacy ABI, so there is no alias there and plain
`readdir` already means the 64-bit layout — the symbol varies by
architecture, the offset does not). `opendir` is named through the same
helper so the pair cannot drift; mixing plain `opendir` with
`readdir$INODE64` does in fact work, measured over 300 entries long
enough to refill the library's buffer several times, but that is an
implementation detail holding it up and a C program never asks the
question. `closedir` has no `$INODE64` alias — checked with `dlsym`, it
is absent — because it never touches a `dirent`.

And an empty entry name now **panics**: no directory entry has one, so
an empty one means the layout this build assumes does not match the
platform's. A `list_dir` that stops is better than one that quietly
returns `bcdef.txt`.

#### The test that could not have caught it

The first regression test for this grepped the runtime's own source for
`readdir$INODE64`. That test cannot fail on the platform that matters —
it passes on a machine whose libc disagrees, which is exactly the bug it
was written to guard — and it had the wrong offset written into its
docstring besides, so it would have confirmed a wrong fix.

It now calls libc through `ctypes`, over 200 names long enough to force
buffer refills, and asserts the name is where `_dirent_name_offset` says
it is. Perturbing 21→20 fails. A **second** test was then needed,
because the first asked the runtime which symbol to call and so still
passed when the IR was reverted to plain `readdir`: it checks that the
emitted IR declares the symbol the first test measured. Both
perturbations fail now.

**Lesson, recorded because it generalises**: a test that greps for the
shape of a fix cannot fail where the fix matters. Measure against the
authority — the platform, the oracle, the external library — not against
the source.

## 75. `std/json.om` is a recursive enum, written in Omni, checked against Python's `json`

**Context**: JSON is the first thing a program needs that the language
does not have, and the shape chosen for the document decides whether the
module is usable or merely present.

### `Map<String, Any>` cannot represent JSON

The obvious shape does not work. An `Any` deliberately cannot hold a
container (spec/03, ADR #52) — it is a tagged box over `Int`, `Float`,
`Bool`, `String` and `None`, sized at one word — so `Map<String, Any>`
cannot represent `{"a": {"b": 1}}` at all. Not awkwardly: at all.

So the document is a **recursive enum**. `serde_json::Value` and Swift's
`JSONValue` are the same shape for the same reason, and it buys two
things beyond representability: it is exhaustively matchable, so the
compiler checks that a consumer handled every case; and taking a value
out of it is a `match` rather than a cast that panics.

Keeping `Any` for scalars and the enum for documents was a deliberate
split rather than a compromise — `Any` is gradual typing's escape
hatch, and widening it to hold containers would make every `Any` a
potentially-recursive heap structure.

### Written in Omni, not as a builtin

The same argument as `std/regex.om`: a module written in Omni is
executed by **both** runtimes, so the tree-walking interpreter and the
compiled binary run the *same* parser and there is no second
implementation free to disagree with the first. A builtin would be two
parsers, in two languages, that have to agree about every escape and
every number.

This is also what makes the module an instrument. Writing it found four
language-level defects (below), which a builtin — written in Python and
LLVM, like the rest of the backend — would not have.

### Depth is capped, on purpose

A recursive-descent parser recurses once per bracket, and `[[[[...]]]]`
with 100,000 brackets is a stack overflow — a crash an attacker chooses,
not a bug a user hits. `MAX_DEPTH` is 256 and the parser says so when it
refuses. serde_json caps at 128; Python's `json` leans on its
interpreter's limit. The same argument that makes M37's regex a Thompson
NFA rather than a backtracker: **a parser in a standard library is a
denial-of-service surface.**

### The oracle is Python's `json`, not a table

112 cases, through both runtimes, checked against `json.loads` /
`json.dumps`: where the input is valid, Omni's parse-then-render has to
agree with Python's loads-then-canonical-dumps; where it is invalid,
both have to refuse. A table of expected answers would be the module's
author asserting their own beliefs; `json` is an independent authority
that has already been wrong in public and fixed.

That is what caught the leading-zero rule — `01` parsed as `1`, which
JSON forbids — and the raw control bytes, which this module was emitting
inside strings, producing documents it would itself accept and a strict
parser would reject.

### What writing it revealed about the language

Four findings, each fixed rather than worked around:

- **No byte ↔ int conversion existed**, in either direction. Needed for
  `\uXXXX`. ADR #74 has the fix.
- **`None` is not spellable as a type annotation**, so a function that
  returns nothing cannot say so. Worked around by returning
  `Result<Bool, String>`, where the `true` carries nothing. Still open.
- **`x == none` was a type error**, and **the native backend could not
  compare most types at all** — which turned out to be six divergences,
  not one. ADR #76.
- **A seven-branch `if`/`else` chain was mis-nested**, silently, and
  stopped escaping tabs. Rewritten as flat early returns, which cannot
  be mis-nested. The comment in the source blamed the language for
  lacking `else if`; **that was false** — `else if` works, in both
  runtimes — and the claim has been corrected in place. The rewrite was
  still right, for the reason that actually applies: a chain of early
  returns has no nesting to get wrong.

That last one is the cautionary half of this ADR. The finding was
reported from memory of what had gone wrong rather than re-run, and it
was wrong. Re-run a finding before recording it.

## 76. `==` is derived from the type, not written per shape

**Context**: a review of M44 re-ran three claims that had been *stated*
rather than tested. Two were wrong, and chasing the second one turned up
something much larger: the native backend's `==` supported `Int`,
`String` and `Float` and refused everything else, while the reference
interpreter compared all of it.

| operands | `omni run` | native, before |
|---|---|---|
| `Int`, `String`, `Float` | ✅ | ✅ |
| `Bool` | ✅ | ✗ `'==' only supports Int operands so far` |
| `Option`, `Result` | ✅ | ✗ same |
| class with a container field | ✅ | ✗ `container equality isn't supported yet` |
| `Array`, `Map` | ✅ | ✗ `doesn't support '==' on Array or Map` |
| `Any` | ✅ | ✗ `'==' only supports Int operands so far` |

Seven kinds of operand that `omni run` compared and `omni build`
refused, and `a == b` on two `Bool`s — an `i1` compare, the same single
instruction an `Int` gets — was a compile error. The two runtimes are
each other's oracle (ADR #1); a program the interpreter runs and the
compiler rejects breaks that, and these had been there long enough that
nothing noticed.

The final count, once the tests were written, was higher: four more in
`in` (below), two answers the *interpreter* got wrong (below), and one
in generic class literals. Fourteen in total, from three causes, of
which this ADR's subject is the largest.

### The cause was one abstraction, missing

Class equality *was* implemented, and the way it was implemented is
why nothing else was. The lowering emitted a `call` to a synthesized
symbol name:

```python
FuncRef(BOOL, f"{class_name}.__eq__")
```

and the backend parsed the name back apart to decide what to build:

```python
class_name, _, kind = symbol.rpartition(".")
if kind == "__eq__" and class_name in self._layouts:
    return self._class_equals(class_name)
```

A string can only name a shape someone thought to spell. `Bool`,
`Option`, `Result`, `Array`, `Map` and `Any` were all shapes nobody had,
so each was a separate `raise` in the lowering — independent refusals,
each individually defensible, adding up to a backend that could not
compare most of the language.

The same string also cost accuracy where it *did* work.
`_class_equals` read field types off the **LLVM struct**, because that
is all a class name gives you, and an `i8*` field there could be a
String or an object. So it had to refuse any field whose type was a
container: `class Bag { items: Array<Int> }` could not be compared at
all.

**The defect was not the missing cases. It was that the type had been
thrown away and a string kept in its place.**

### Decision

One opcode, `value_eq`, carrying its operands' OmniIR types, and one
generator that derives the walk from the type it is handed:

- a **scalar** compares inline — `icmp`, `fcmp oeq`, `strcmp`;
- a **class** walks its fields in layout order, recursing on each
  field's *declared* type;
- an **enum** compares tags and then, per variant, the payload fields —
  so `Option` and `Result` are covered by the thing that covers
  `enum Tree`, because they are enums the language spells rather than
  the programmer;
- an **Array** compares lengths and then elements;
- a **Map** compares counts and then looks each of the left's keys up in
  the right;
- an **`Any`** compares the tag and then the payload *as that tag's
  type*.

Composites recurse through the per-type helper rather than being
expanded inline, so a recursive type produces a function that calls
itself. `std/json.om`'s `Json` holds `Array<Json>` and
`Map<String, Json>`; generating its comparison requests its own
comparison partway through building it. That terminates because
`define_helper` registers the function **before** building its body —
the same property `_enum_destroy` already relied on. Without it this is
an infinite recursion in the compiler, not a wrong answer.

Adding a type to the lowering's `_is_composite` is now the whole change
for a new shape. The walk is derived, so there is nothing to forget.

### What this also fixed, and what it cost

`class Bag { items: Array<Int> }` compares now, for free: the recursion
reads the field's declared type, so a container field is no different
from a scalar one. `_class_equals` and its container refusal were
deleted — 49 lines — along with the `__eq__` symbol helper and the
`_class_helper` dispatcher that re-parsed it. The change is net
negative in the backend and net positive in what the language can say.

### `==` must not be a pointer compare, and must not be a word compare

Two places where the derived walk is the only thing standing between a
right and a wrong answer, both of which would have compiled and run:

**Every composite is a pointer at runtime.** An Array handle, a class
instance, an enum box and an `Any` box are all pointers. Comparing the
pointers is one instruction and answers a different question —
identity, not equality — and `examples/05` prints
`hero == Player { ... }` expecting fields to be compared.

**Every scalar in an `Any` box shares one `i64` payload slot.** An `Int`
1 and a `Bool` true are the same bits there. So the tag is compared
first and the payload *per tag*; comparing the words alone would answer
`true == 1` with true, which is Python's `bool`-is-an-`int` quirk and
the very first thing `values.equals` rules out.

### `in` had the same defect, one layer down

`x in a` is a linear scan whose comparison *is* `==`, and in the native
backend it was a **separate** comparison: `array_contains` called
`emit_equals`, which dispatches on the LLVM type. So `in` failed to
compile for every composite element type — an Array of Arrays, of class
instances, of `Option`s, of `Any` — four more divergences, all of which
the reference interpreter handled.

A comment in the runtime asserted the opposite: that `emit_equals`
"already compares two class *handles* structurally". It does not;
`emit_equals` knows `i8*`, `f64` and the integer types, and a
`%Class.P*` reached its final `raise`. Another claim written down and
not run — the same failure mode this round of work opened with.

The runtime now takes its comparison as a parameter,
`(builder, a, b) -> i1`, supplied by the caller that has the Omni type.
Scalars still compare inline, so `1 in nums` costs exactly what it did;
a composite calls the same per-type helper `==` uses, so `in` and `==`
**cannot** disagree about what equality means. That is the point: the
runtime has no business deciding, because it only has the LLVM type,
where an `i8*` could be a String or an object.

`map_lookup` was left alone deliberately. It compares keys, and a Map
key cannot be a composite — `Map<Any, Int>` is refused with its own
named error — so the scalar dispatch there is sufficient and bounded.

### The interpreter was wrong twice, in the same way

Writing the two-runtime tests found divergences where the
**interpreter** was the one at fault. `values.equals` compared an
Array with `left == right` and a class's fields with
`left.fields == right.fields`, handing the contents to Python's `==` —
so the two rules it exists to enforce stopped applying one level in,
and it contradicted *itself*:

| | scalar | inside a container |
|---|---|---|
| `nan == nan` | `false` | `[nan] == [nan]` was **`true`** |
| `true == 1` | `false` | `[true] == [1]` was **`true`** |

The first is Python's list comparison checking identity before
equality; the second is its `bool`/`int` hashing. Both were also
disagreements with the native backend, which compares element by
element because it has no Python to defer to.

`values.equals` now recurses all the way down. The native answers were
the right ones: Rust and Swift both say `vec![f64::NAN] == vec![f64::NAN]`
is false, for the reason that decides it here — structural equality is
element-wise or it is not structural.

### `x == none` was a type error

`none` is defined as `Option<Any>`, because on its own that is all it
is. Comparing it against an `Option<Int>` failed to unify and came back
as `cannot compare Option<Int> and Option<Any>` — so the obvious way to
ask whether an option is empty was a type error in **both** runtimes,
and the answer was to know about `is_none()` instead. For a language
whose north star is being as easy to write as Python, that is a tax with
nothing behind it.

The bare `none` now adopts the other side's `Option` type, which is the
device `_adopt_sized` already uses to let an integer literal take a
sized width. It is a *stamp* on the expression rather than a rule in the
comparison, because the lowering reads `expr_types`: without the stamp
the two operands reach the backend as different types and the structural
comparison has no single type to walk.

Only the **literal** `none` adopts. A variable that genuinely holds an
`Option<Any>` is a different type from an `Option<Int>` — it holds a
different thing — and restamping it would hand the backend a box whose
payload is not what its type claims. That comparison stays refused, and
`test_an_option_of_any_variable_is_not_restamped` is there to keep it
refused.

### Verification

`tests/test_structural_eq.py`, 35 cases, every one through **both**
runtimes with the two outputs asserted equal — the only check that
could have caught any of this, since a test exercising one runtime would
have passed throughout. Where Python is the authority its answer is
*computed*, via `literal_eval`, rather than written into an expected
column.

`stress/structural_eq.om` puts it under all five oracles. The program
compares inside loops on purpose: `==` borrows both operands and owns
neither, so a walk that retained what it loaded would leak one
reference per element compared **and produce identical output**. That is
invisible to every output-comparing oracle and is why the file exists;
`alloc == free`, `leaks` and `_live_objects(...) == 0` are what see it.

Three mechanism pins, because output stays identical when any of them
reverts: that the helpers are cached per type (twenty comparisons of one
type emit **one** function, not twenty correct copies and a larger
binary); that the lowering emits `value_eq` and no `__eq__`-named symbol
survives anywhere; and that `==` leaves the live-object count at zero.

## 77. M46 — two clocks, nanoseconds as an `Int`, and a string literal that died with its block

**Context**: the language was complete and `opm` shipped, but a program
could not ask what time it was. Three builtins, and a calendar written
in Omni on top of them.

### Nanoseconds as an `Int`, not seconds as a `Float`

A `Float` carries 53 bits of mantissa. Epoch nanoseconds today need 61.
So a `Float` timestamp loses a few hundred nanoseconds *now* and loses
more every year — and the loss is invisible, because the number still
looks like a time. CPython split `time.time()` from `time.time_ns()`
over exactly this (PEP 564).

The primitives are therefore exact: `now_ns()` and `monotonic_ns()`
return `Int` nanoseconds, and `std/time.om` offers `as_seconds()` on
top, where the caller can see the precision being given away. Durations
are `Int` nanoseconds everywhere rather than a `Duration` class: one
machine word, no allocation, 292 years either side of the epoch, and
nothing to construct.

### `CLOCK_MONOTONIC` is the wrong clock on Darwin

Two clocks, because neither does the other's job: the wall clock is what
a timestamp *means* and is adjustable, so NTP can step it backwards; a
duration measured with it can come out negative.

Picking the monotonic one is where this gets interesting. The obvious
constant is wrong twice over:

| | Linux | Darwin |
|---|---|---|
| `CLOCK_REALTIME` | 0 | 0 |
| `CLOCK_MONOTONIC` | 1 | **6** |
| `CLOCK_UPTIME_RAW` | — | 8 |

The number differs, which a single constant would get wrong — but worse,
Darwin's `CLOCK_MONOTONIC` **keeps counting while the machine is
asleep** and Linux's does not. The clock that means the same thing on
both, and the one CPython's `time.monotonic_ns()` reads on each, is
`CLOCK_UPTIME_RAW` on Darwin and `CLOCK_MONOTONIC` on Linux.

Measured, not read off a header, because the readings settle it beyond
argument:

```
clock_gettime_nsec_np(6)  -> 5321386393031000
clock_gettime_nsec_np(8)  -> 1796190440268315
CPython monotonic_ns()    -> 1796190488958227
```

Three orders of magnitude apart. `test_both_runtimes_read_the_same_clocks_as_cpython`
brackets each runtime between two CPython readings, so a wrong id cannot
pass — where a test that only checked "monotonic increases" would pass
with either.

**Darwin needs no struct.** `clock_gettime_nsec_np(id)` returns a
`uint64_t` of nanoseconds directly. Where a call exists that hands back
the number, use it: M44's `struct stat` lesson is that a hardcoded field
offset is silently wrong when it is wrong. Linux has no such call, so
`struct timespec` is unavoidable there — a far safer bet than `stat`
(POSIX fixes it at two 64-bit fields) and re-measured through `ctypes`
wherever the suite runs rather than asserted.

**A non-positive sleep does not sleep.** `nanosleep(2)` answers `EINVAL`
and CPython's `time.sleep` raises, and both are the wrong answer for a
caller doing arithmetic: a duration is normally `deadline - now()`, which
goes negative exactly when the deadline has passed. The same reasoning
that makes `mkdir` idempotent.

### The calendar is Hinnant's, and it is total

`std/time.om` is written in Omni, so both runtimes run the same
arithmetic and a difference between them would be a language bug rather
than a calendar bug. Its correctness is checked against CPython's
`datetime` over a sweep weighted toward **negative** timestamps, which
is where this goes wrong.

Omni's `/` **truncates**, like C: `-1 / 1000000000` is `0`, not `-1`. So
a timestamp one nanosecond before the epoch would land on 1970-01-01
with a *negative* nanosecond field instead of on 1969-12-31. An explicit
`floor_div` is what makes the conversions total, and
`test_negative_timestamps_are_not_off_by_a_day` is the test that fails
if it is removed.

`days_from_civil`/`civil_from_days` are Howard Hinnant's, which libc++
and Go's `time` both use in substance. They divide by no negative number
— the era is shifted explicitly — which is precisely why truncating
division is enough once the seconds-to-days step is floored.

**UTC only.** Local time needs the IANA time-zone database, a
multi-megabyte table that changes several times a year by political
decision. A standard library that embeds a stale copy is worse than one
that says it does not have it.

### What `std/time.om` found: a `var` String could not be compiled

Writing `pad()` — six lines, formatting a number — produced
`Instruction does not dominate all uses!` from LLVM. Minimised:

```omni
def f(n: Int) -> String {
    var sign = "a"
    if n < 0 { sign = "b" }
    return sign
}
```

A `var` holding a String, conditionally reassigned inside a function.
About as ordinary as code gets, a **compiler crash** rather than a wrong
answer, and `omni run` executed it fine.

The cause was a comment that told on itself. `_string_constant` built
*"a real `getelementptr` in the current block"* — so a literal's pointer
was an **instruction**, correct only while the literal is used in the
block that created it. The moment one outlives its block, the module is
malformed; here the GEP for `"a"` sat in the entry block while the
release of the overwritten value sat in the branch.

A GEP on a global with constant indices **is a constant**: it has no
position, so it dominates every use by construction and the defect
cannot return in a different shape. It also emits no instruction, so the
fix is strictly less code as well as correct code — and needing no
builder is what let the two former call paths collapse into one.

**The general lesson**: a value that is positionless cannot be in the
wrong position. Where a thing can be a constant, making it one removes a
class of bug rather than an instance.

### Five copies of the test harness had drifted

Adding a fifth module test meant a fifth copy of "compile a driver, run
it both ways, compare" — and the four existing copies had **already**
diverged: the file-I/O one passed `input=""` to the subprocess and the
JSON one did not, so the latter's children inherited the test runner's
stdin. That is the same defect that made `_live_objects` hang on a stdin
program, sitting latent in one copy because it had been fixed in
another.

One copy now, `tests/two_runtimes.py`, and 232 migrated tests pass on
it. Five copies of a rule is five chances for one to be wrong, and the
one that is wrong is the one nobody looked at.

## 78. M47 — the process, and why `os.path` cannot exist

**Context**: ten builtins for the environment, the working directory and
the three filesystem mutations M44 left out, plus the two modules on
top.

### `getenv` is an `Option`; the mutations are `Result`s

An absent variable and one set to the empty string are **different
states**: `PAGER=""` means "no pager", not "no preference". Returning
`""` for both makes the distinction unavailable with no way to recover
it, so `getenv` answers `Option<String>` and `os.env_or` falls back only
on `none`.

The mutations carry a `Result` because `setenv(3)` genuinely fails: an
empty name, or a name containing `=`, is `EINVAL`. Both are checked
*explicitly* in both runtimes rather than left to libc, because
CPython's `os.environ` raises for its own reasons at its own times and
the two would otherwise not agree about what is refused.

Removing a name that is not set is **success** — `unsetenv(3)`'s own
behaviour, and `mkdir -p`'s reasoning: the caller wanted it gone and it
is gone.

### `getenv` copies, and that is not a detail

`getenv(3)` returns a pointer **into the environment block**, which
`setenv` may reallocate and `unsetenv` may free. An Omni String pointing
at it would change under the value holding it, or dangle. So the native
helper copies, exactly as `strerror_now` does for libc's static buffer,
and `test_getenv_copies_rather_than_pointing_into_the_environment`
overwrites the variable twice with longer strings — forcing a
reallocation — and checks the earlier reading is unchanged.

`environ()` splits each entry at its **first** `=`. First, not last: a
value may contain `=` (`FLAGS=-DA=1`) while a name may not, so splitting
anywhere else moves characters out of the value and into the name. Two
tests cover it, one of which cross-checks every entry against `getenv`,
so a splitting bug shows up as a disagreement between two independent
readings of the same state.

### `rmdir` is not recursive, and `remove_tree` is

`rm -rf` behind a short builtin name is an unbounded delete, and the
usual mistake — an empty path, or `/` — destroys everything reachable.
So the builtin removes one empty directory and nothing else.

The recursive version is `os.remove_tree`, in Omni, where the recursion
is visible in the source, and it refuses `""` and `/` outright. It is
still not safe against a hostile filesystem — a symlink swapped in
mid-walk is a race no userspace loop can close — so it is documented as
being for trees the program itself created, which is what the guards
assume.

### `os.path.join` cannot exist

spec/14 fixes a qualified reference at **exactly two segments**:
"there is no namespace tree", deliberately, so that a partially-imported
package — where `import a` makes `a.b.c()` work or not depending on what
else was imported first — cannot exist. Three segments is not a thing
the language can express.

So `path` is a sibling module at `std/os/path.om`, imported `as path`.
That is also what Python's `os.path` *actually* is: a separate module
(`posixpath`) exposed under a name.

The alias earns its keep for a second reason. The module exports `join`,
which is also a builtin. An unqualified `import "std/os/path.om"`
shadows the builtin — **loudly**, as a type error naming
`std::os::path::join`, which is the good outcome and was verified rather
than assumed — but with `as path` both stay reachable:
`join(parts, "-")` is the builtin and `path.join(a, b)` is the module.
`components` is named that rather than `split` so the collision is
limited to the one name where the familiar spelling is worth it.

### `std/os.om` does not re-export the primitives

A second name for one thing is how two names drift apart. `getenv`,
`cwd`, `exists`, `list_dir` and the rest are builtins and stay builtins;
the module holds only what they do not give you — `walk`, `remove_tree`,
`copy_file`, `write_under`, `home`, `temp_dir`, `env_or`, `is_file` —
each of which is several primitives with a decision in the middle.
`test_os_does_not_re_export_the_primitives` keeps it that way.

### Paths are lexical, and match `posixpath` exactly

Nothing in `std/os/path.om` touches the disk. `normalize` resolves `..`
by **text**, so it cannot fail, cannot block and cannot be raced — and
it can therefore name a different file than resolving the path on disk
would, which is the documented contract rather than a limitation.
Mixing the two is how `..` through a symlink becomes a security bug.

Matching `posixpath` exactly is what makes CPython usable as the oracle,
and writing the tests found four places where it did not. Each is a
corner that looks like a quirk and is load-bearing:

- `join("a", "")` is `"a/"`, not `"a"` — the separator marks the result
  as naming a directory.
- `splitext("...")` has **no** extension. Skipping only a *single*
  leading dot called it `"."`; the rule is that everything before the
  dot must contain a non-dot, so `.bashrc`, `..` and `...` all have
  none while `a..b`'s is `.b`.
- `normpath("//")` keeps **exactly two** leading slashes and `"///a"`
  collapses to `"/a"`. POSIX leaves `//` implementation-defined, and on
  the systems where `//host/share` means something, collapsing it
  changes which machine the path names.

## 79. M48 — SHA-256 in Omni, one builtin for entropy

**Context**: hashing, message authentication and encodings, with the one
thing that cannot be written in Omni as the only builtin.

### Randomness is the builtin; everything else is arithmetic

A CSPRNG needs the kernel's entropy pool. A seeded PRNG, or a hash of
the clock, is predictable and therefore is not randomness for any
purpose that matters — so `random_bytes` is a builtin and
`std/crypto.om` builds on it. Everything else here is arithmetic, and
arithmetic belongs in Omni, where both runtimes run the same code and
neither can disagree with the other.

**`getentropy` refuses more than 256 bytes.** Measured: 257 returns
`EINVAL`. So a request for 1000 bytes is not a short read to tolerate —
a single call *fails outright* — and the chunking loop is the only
correct shape rather than an optimisation. 256 is the POSIX-documented
maximum any implementation must support, and both targets enforce
exactly it.

`getentropy` rather than `getrandom`: `getrandom` is Linux-only (absent
on Darwin, measured with `dlsym`), so one symbol serves both platforms
and there is no per-platform fallback whose untaken branch nothing would
ever test.

### `random_bytes` returns `Array<Int>`, not `String`

Random bytes include `0x00`. An Omni String is NUL-terminated **and**
carries a cached length, so a String holding a zero byte would have a
length that disagrees with its bytes — the same invariant that makes
`from_byte(0)` a refusal (ADR #74). An array of byte values has no such
constraint, and `hex_encode` turns it into text when text is wanted.

### 32-bit arithmetic in `Int` with an explicit mask

Both forms work: `UInt32`'s shifts, rotations and `wrapping_add` are all
correct, measured against Python before a line of SHA-256 was written.
The masked `Int` form was chosen because it needs **no conversion**
between an `Int` byte from `byte_at` and a sized word, and a conversion
is the kind of thing that is wrong only for some inputs. `& MASK` after
every operation is one rule applied uniformly, which is the shape that
stays right.

### The oracle is CPython, not a table of vectors

A copied test vector proves one input. `hashlib`, `hmac`, `base64` and
`binascii` are independent implementations and prove every input the
tests can generate, which is several hundred.

The **lengths** matter more than the values. SHA-256 pads with a `0x80`,
then zeros, then the length in *bits* as a 64-bit big-endian integer —
and the padding must spill into an extra block when fewer than 9 bytes
remain. So the sweep covers 55, 56, 57, 63, 64, 65, 119, 120 and 121
explicitly: an implementation that handles the common case and not the
spill is correct for almost every input and wrong for `"a" * 56`.

HMAC's key rules get the same treatment — shorter than the 64-byte block
is zero-padded, longer is **hashed** first, exactly 64 is neither — and
`test_hmac_is_not_a_bare_hash_of_key_and_message` pins the nested
construction as a *difference* from `sha256(key + message)`, which is
vulnerable to length extension and is not a MAC. An "optimisation" that
collapsed it would fail there rather than silently weaken every
signature.

### A lenient base64 decoder is a vulnerability

`base64_decode` is strict: the length must be a multiple of 4, a
character outside the alphabet is an error rather than skipped, and
padding must be a run of one or two `=` at the very end.

The first version checked only that `=` fell in the final quad, which
**accepted `TQ=x` and `T=Qx`**. A decoder that takes those makes two
different inputs decode to the same bytes, and that is one of the
standard ways a signature check gets bypassed. The padding's shape is
now validated in a pre-pass, before any byte is decoded.

### Constant-time comparison, and no password hashing

`constant_time_equal` reads every byte of both operands. The ordinary
`==` returns at the first difference, so how long it takes reveals how
many leading bytes an attacker guessed right — enough to forge a
signature one byte at a time. The lengths are compared first and leak,
unavoidably, and that is not secret for any of the uses this is for.
`test_constant_time_equal_reads_every_byte` asserts the absence of an
early exit structurally, because output cannot show it.

**There is no password hashing function**, and its absence is the
decision. A password needs a deliberately slow, memory-hard function
(scrypt, Argon2); SHA-256 is the opposite of that by design, so
`sha256` on a password is a vulnerability rather than a shortcut. The
function that would invite the mistake is absent rather than present
with a warning, and a test keeps it absent.

## 80. M49 — `export import` makes a submodule a member, and `None` becomes spellable

**Context**: two limitations reported at the end of M47/M48, both fixed
without changing the meaning of any existing program.

### `os.path.join` could not be written, and the reason was sound

spec/14 fixed a qualified reference at exactly two segments, and said
why: a namespace tree admits a *partially imported* package, where
`import a` makes `a.b.c()` work or not depending on whether something
**else** in the program imported `a.b` first. The same source then
compiles or does not for a reason that is nowhere in the file. That is
the single most confusing corner of Python's import system, and ruling
it out was right.

But the rule was wider than the reason. The hazard is not the third
segment; it is the third segment being *discovered* by the importer.

### Decision: the parent declares the member

```omni
// in std/os.om
export import "std/os/path.om" as path
```

```omni
import "std/os.om" as os
os.path.join("etc", "hosts")
```

`os.path` resolves because `std/os.om` **says it does**. The name is a
member of the module, exactly like a `def` it exports, and no other
import anywhere in the program can change whether it resolves. There is
no partial-import state to be in, so the reason the two-segment rule
existed does not apply to this form.

**One level.** A re-exported module may not re-export a third: `a.b.c.d`
has no spelling, so declaring it would promise a reference the language
cannot express. The loader refuses it, naming the file that tried,
rather than accepting a declaration that can never be used.

**An alias is required.** Without one the target's declarations are
spliced in unqualified and there is no single name to export, so
`export` would have nothing to mean.

**A module is still not a value**, at any depth. `let m = os.path` is an
error that says to write `os.path.name` — the same rule a bare alias
already had, for the same reasons (ADR #12): a module value would need a
runtime representation in both runtimes, dynamic member dispatch, and
ARC semantics, for no expressive gain.

### What the resolver does, and what it deliberately does not

Resolution collapses the whole chain to a **single mangled
`Identifier`**, exactly as the two-segment form already did. Nothing
downstream ever sees a module: the type checker, both runtimes and the
IR keep their invariant that a `MemberExpr` is a class field or a
method, and the call stays on the direct-call path rather than becoming
dynamic dispatch. The change is therefore confined to name resolution —
which is where the existing machinery already lived.

### Two bugs found by running it

**`omni flatten` broke, and broke loudly.** It emitted a program that
did not compile, and said so: *"flattening produced a program that does
not compile. This is a bug in `omni flatten`, not in your program — the
original compiles."* That is ADR #71's guard doing exactly its job, and
it is the only reason this was caught before shipping rather than after.

The cause was a comment that had become false. The parser recorded a
source span for the **first** `.` of a chain only:

```python
# Only the first `.` of a chain, and only over a bare identifier:
# `g.a.b` records `g.a` and not `.b`, which matches the language —
# a module path is exactly two segments (spec/14).
```

True when written, and the sentence states its own dependency on the
rule this ADR changes. It records the second `.` too now, capped at
three by requiring the base to be `Identifier.name`. `flatten` then
erases five tokens instead of three — and because the rewrite walks the
**token stream** rather than matching text, `outer.inner . doubled`
across a line break is the same edit.

**A test that could not fail.** `two_runtimes.output`'s
`expect_failure` path returned `""` for the native runtime, because the
in-process build writes its diagnostic to the test runner's own stderr
rather than to a pipe. Every assertion about a *compile error's message*
was therefore vacuous. It runs out of process now. Same shape as M44's
dirent test: a check that cannot fail is worse than no check, because it
also reports success.

### `None` is spellable — as a type *and* as a value

`NoneType` already printed as `None` and already appeared in signatures
the compiler handed back — `write_file` answers `Result<None, String>`.
It simply could not be *written down*, so a function forwarding that
result could not declare its own return type:

```omni
export def copy_file(a: String, b: String) -> Result<None, String> {
    match read_file(a) {
        case Err(e) => return Err(e)
        case Ok(text) => return write_file(b, text)   // forwards now
    }
}
```

Before M49 that body had to `match` the write's result and rebuild it as
`Ok(true)`, with a `Bool` that carried nothing. Accepting the name the
checker already prints changes no existing program, because no existing
program could contain it.

**`-> None` lowers as `void`, like no annotation at all.** They did not
agree: an unannotated function returned `void` while `-> None` returned
the `i1` that `NoneType` uses as an enum payload, so a bare `return`
compiled in one spelling and was refused in the other. Only the *return*
position collapses — inside `Result<None, String>` it stays the one-bit
unit, because an enum variant's arity cannot differ between the checker
and the layout.

**Binding nothing is refused.** `let x: None = f()` asks to store a
value that does not exist. Refused in the checker, so both runtimes
agree rather than only the compiler objecting — and refused with the
type inferred too (`let x = None`), since otherwise the annotation
would be the only thing standing between a program and a binding that
holds nothing.

### The type alone was half a feature

Spelling the type made `Result<None, String>` **forwardable**, and not
constructible: `Ok(None)` was *"undefined variable 'None'"*. A function
could declare that return type only if it returned something else's.
`std/json.om`'s `expect` is the case that shows it — it answers whether
a character was there and has nothing else to report, but it builds its
own result, so the annotation did not help it.

So `None` is a value as well: the unit value of the unit type, as a
**builtin binding** rather than a keyword, exactly like `none` and
`args`. Resolved after the program's own names, so `let None = 5`
shadows it by the ordinary scoping rule in both runtimes rather than by
a special case, and the lexer never has to know the word. It is
distinct from `Option`'s empty variant, which is lowercase `none` — a
test asserts the pair together, so that any future merge of the two
names has to come here and say so.

Nothing new was needed to represent it. `NoneType` has mapped to one
always-zero `i1` since M38, for `Result<None, String>`'s payload, and
`Any`'s box has carried a `None` tag just as long. The interpreter's
unit value is Python's `None`, which is already exactly what
`write_file` puts inside its `OkValue(None)` — so a hand-built
`Ok(None)` and a forwarded one are the same value rather than two
things that merely print alike.

### Writing it exposed two divergences, both the same mistake

The unit value **is** an `i1`. Anything in the native backend that
dispatched on the *LLVM* type rather than the OmniIR type therefore saw
a `Bool`. Two places did:

| | `omni run` | `omni build` |
|---|---|---|
| `println(None)` | `nil` | `false` |
| `None == None` | `true` | *compile error* |

`false` for the print, because `_emit_print` checks `value.type == _I1`
and calls the bool helper. The compile error for `==`, because
`_is_int` says no to an `i1` — which is **exactly** the hole M45 closed
for `Bool`, in the same function, whose own comment calls it "a
two-runtime divergence over the most ordinary expression there is". It
was missed then because the type had no spelling to be compared with.

Both now dispatch on the OmniIR type, before the LLVM one. `==` is
still emitted as an `icmp` rather than folded to a constant `true`: the
operands are `i1 0` by construction so the answer is provably the same,
and an `icmp` would expose a payload that somehow was not zeroed
instead of hiding it. It is needed for more than the literal, too —
comparing two `Result<None, String>`s structurally has to compare their
payloads.

The interpreter's `nil` was the other half of that row, and was wrong
on its own terms: `nil` is a word that appears nowhere else in the
language's surface. Both print `None` now — what the type prints, and
what the `Any` box's `to_string` already emitted for its `None` tag.

Neither of these was reachable before this ADR, so neither is a
regression being fixed. They are the cost of making the type writable,
and they are the reason it had to be made writable *with* the five
oracles rather than after them.

### What it changed in the standard library

`os.copy_file` and `os.write_under` answer `Result<None, String>` and
forward `write_file`'s result instead of unwrapping and rebuilding it.
`std/json.om`'s `expect` answers one too, and builds it. Every caller
of all three already matched `case Ok(_x)` and discarded the payload,
so no call site changed.

`mkdir` and `append_file` keep `Result<Bool, String>`, inconsistently
with `write_file`'s `Result<None, String>`. The reason they differed is
gone, but changing a builtin's return type would change the meaning of
a program that matches on it, and the gain is cosmetic. Recorded in
spec/09 as a deliberate hold rather than left to read as an oversight.

### A wider divergence, found and deliberately not fixed here

Probing the above turned up something older and larger: **the native
backend treats every unannotated function's return as void**, while the
checker types it as `Any` and the interpreter infers it from the
`return` statements. So

```omni
def f() { return 5 }
let x = f()
```

prints `5` under `omni run` and fails to compile with *"cannot use a Int
value where void is expected"*.

Both positions are defensible in isolation — `_return_type_of`'s note
that "`Any` has no machine representation, so at the IR boundary the
absence of an annotation has to mean void" is sound, and so is the
checker's permissiveness for assignability — but they disagree, and the
backend's is the one that ships.

Closing it means either inferring the return type from the `return`
statements or requiring an annotation when a function returns a value.
That is a language decision rather than a repair, and either way it is a
strictness change for programs that have only ever been run
interpreted. Recorded as a **strict xfail** —
`test_an_unannotated_return_means_the_same_in_both_runtimes` — so that
fixing it reports as an unexpected pass rather than being forgotten.
The test asserts the two runtimes *agree*, as one comparison rather than
a parametrised pair, because the interpreted half passes on its own and
that is precisely the divergence.

## 81. Windows: a port, an installer, and what the first real run found

**Status**: accepted and implemented, then **merged forward**. The port
itself was verified by hand on Windows 11 x86_64. It was written against
`main` at `eadd74e`, and merging M44–M49 on top (ADRs #74–#80: stdin,
the filesystem, JSON, time, the process, SHA-256, `None`) added about
6,400 lines of shared code that **no Windows machine has yet run**. What
that merge needed is the last section here; it is written and unrun, and
should be read as a hypothesis until the `windows` CI job is green.

The CI and release jobs are written and have not run yet.

**Context**: ADR #63 left Windows as "unimplemented rather than
untested". The first run of the untouched test suite there gave
**361 failed, 1374 passed**.

### Decisions

- **The installer carries the linker.** macOS and Linux have a one-line
  way to get `cc`; Windows has none. So the bundle includes LLVM's
  `ld.lld` and the mingw-w64 C runtime. Visual Studio's libraries cannot
  be redistributed, which is why the target is `windows-gnu` and not
  `windows-msvc`. Cost: 87 MB unpacked, 24 MB of download.
- **One module links**, `omnilang/linker.py`: `omni build`, `omni exec`,
  `verify.py`, the benchmarks and the tests. ADR #63's lesson, applied.
- **Output is UTF-8 with bare newlines**, the same bytes as elsewhere.
- **NSIS, per-user, no administrator prompt.** PATH is edited by
  `omnilang/windows_path.py`, because NSIS truncates strings at 1024
  characters and would write a long PATH back cut short.

### What broke, and what fixed it

| Problem on Windows | Fix | Regression test |
|---|---|---|
| No linker, and `cc` hard-coded | bundled `ld.lld` | `test_windows_prefers_the_bundled_linker` |
| **The bundled linker would not start**: `libunwind.dll` was missing | ship it, and start the staged linker during the build | `test_the_build_ships_the_dlls_the_linker_loads` |
| That failure printed `linking failed:` and nothing else | report the exit code | `test_a_linker_that_dies_silently_is_still_reported` |
| `read`/`write`/`lseek` count in 32 bits, so a failure's -1 read as success | `_read`/`_write` in a loop, `_lseeki64` | `test_file_io_agrees_in_both_runtimes` |
| `errno` is `_errno()`; files open in text mode | named per platform; `O_BINARY` | the same test |
| Source and output used the legacy code page | UTF-8 everywhere, byte-order marks accepted | `test_source_reads_the_same_from_every_common_encoding`, `test_output_is_utf8_with_bare_newlines` |
| `args` arrived in the legacy code page | a UTF-8 manifest linked into each program | `test_arguments_and_file_names_are_utf8_natively` |
| 1 MB stack, against 8 MB elsewhere | link with 8 MB | `test_a_compiled_program_has_an_8_mb_stack` |
| No `libc`/`libm`; `getpid` exported as `_getpid` | both map to the C runtime | `test_libc_names_resolve_in_omni_run` |
| `labs` takes a `long`, 32 bits there | the examples use `llabs` | `examples/16` |

**One bug was not Windows' at all.** A compiled program displayed
`Ok(None)` as `Ok(false)`: the unit value is stored as an `i1`, and the
variant renderer went by storage type. Every platform had it. The new
file test was the first to compare that output across runtimes.

ADR #80 found the *same* mistake independently, in `_emit_to_str` and
`_emit_print`, and fixed those two — so the merge brought three sites
together and settled the spelling on `None` rather than this branch's
`nil`. The third site, a payload rendered inside its variant, is the one
`write_file` returns and therefore the one a program meets first; it
survives here as
`test_none_inside_a_variant_is_displayed_in_both_runtimes`. Three paths
to one decision, found twice, is the argument for dispatching on the
OmniIR type everywhere rather than case by case.

The remaining failures were tests that assumed a Unix machine:
backslashes in paths pasted into Omni source, the `resource` module, and
`write_text` adding `\r`. Peak memory is now measured natively on
Windows rather than skipped.

### Result, on the port as it was written

Measured on Windows 11 against `main` at `eadd74e`. The merge described
below has not been measured there at all.

- Test suite: **1752 passed, 0 failed**, 27 skipped (26 need macOS' `leaks`).
- `verify.py`: 40 of 40 programs, for output, optimised against
  unoptimised, and `alloc == free`.
- The installed `omni.exe`, with only `System32` on PATH: 40 of 40
  programs agree between `omni run` and `omni exec`.
- `regex_sweep.py --native`: 4836 cases, zero disagreements.
- Install, reinstall and uninstall: PATH restored exactly, files the
  user saved beside the examples kept, and a folder holding somebody
  else's files refused.

### Merging M44–M49 on top

The port branched before five milestones landed. Merging them brought in
a native runtime that calls POSIX by name, and **Windows' C runtime does
not export most of those names** — so these would have failed to *link*,
not misbehaved, which is the one class of defect that cannot reach a
user as a wrong answer. Each is a shim keeping POSIX's signature and
POSIX's return value, so no call site changed:

| Named by the backend | Windows has | Shim |
|---|---|---|
| `getentropy` | nothing; no `/dev/urandom` either | `BCryptGenRandom` with `BCRYPT_USE_SYSTEM_PREFERRED_RNG`, and `_set_errno(EIO)` so a failure's message is not a stale `errno` |
| `setenv`, `unsetenv` | `_putenv_s` only | one shim, `""` being how Windows removes a variable; the `overwrite` flag is honoured even though the only call site passes 1 |
| `nanosleep` | nothing outside winpthreads | `Sleep`, which counts in **milliseconds** — rounded **up**, so `sleep_ns(1)` is not a no-op a loop can spin on |
| `mkdir(path, mode)` | `_mkdir(path)` | drops the mode Windows has no bits for |

And one that would have been silently wrong rather than loud:
`_dirent_name_offset` chose glibc's **19** for anything that is not
Darwin. mingw-w64's `struct dirent` is neither POSIX layout — its
`d_ino` is a `long`, which is **32 bits** on Windows, and it has no
`d_type` at all — so the name starts at **8**, and `list_dir` would have
read from the middle of every filename. The existing guard (an empty
name is refused) would have caught some of those and not others.

`-lbcrypt` joins the base link line for `BCryptGenRandom`: `random_bytes`
is a builtin, so nothing in a program's source says it is used.

What *is* checked, on every platform, is that the shims exist and that
what they emit is valid LLVM IR that names no symbol Windows lacks —
`tests/test_windows.py`, which forces the builders to run under a
patched `IS_WINDOWS` and parses the result. That catches a typo in code
this machine never compiles; it cannot catch a wrong ABI.

### Then the first Windows CI run, which found three more

The four shims above were written from documentation and were not
enough: **259 failed, 2018 passed**. Three symbols were still named that
Windows does not export, and every one was a *link* error.

| Named | Windows has | Shim |
|---|---|---|
| `malloc_usable_size` | `_msize` | one name |
| `environ` | no such symbol; `__p__environ()` answers the same `char **` | `_environ_pointer` |
| `clock_gettime` | nothing linkable — mingw-w64 has one, but not in a library this toolchain links | `GetSystemTimePreciseAsFileTime` for realtime, `QueryPerformanceCounter`/`Frequency` for monotonic, which is what CPython reads there |

**`malloc_usable_size` was most of that 259.** It is not a filesystem
call or a clock: `string_capacity` reads it so that `+=` can append in
place, so *every program that concatenates two strings* failed to link.
That is the shape of this whole class of defect — one missing name, far
from where it is declared, and a failure count that says nothing about
how many mistakes there were.

Two things are worth keeping from it. First, the shim pass had been
driven by reading `_declare` call sites, and these three were missed
because they are not all spelled that way — `environ` is a
`GlobalVariable` and `malloc_usable_size` chose its name from
`sys.platform` directly rather than through `IS_WINDOWS`. It goes
through `IS_WINDOWS` now, so there is one answer in that file to "is the
target Windows", and a test can ask what a Windows build would name
without being one. That test is what caught the first version of this
very fix still saying `malloc_size`.

Second, the monotonic clock: `counter * 1_000_000_000` overflows a
signed 64-bit integer about **nine seconds after boot** on a 10 MHz
performance counter, so the obvious expression is wrong on every
machine. The shim divides first and scales the remainder.

`tests/test_time.py::test_the_timespec_layout_matches_this_platform` is
skipped on Windows, on two counts that would both have been misleading
rather than informative: `c_long` is 4 bytes there, so the `Timespec` it
builds is 8 bytes and not the platform's, and there is no
`clock_gettime` to call. The shim is that struct's only writer on
Windows, so it and `clock_read` agree by construction and there is no
ABI between them to measure.

### Then the second run: 52, and what they are

Three shims later, **52 failed, 2228 passed**, and no undefined symbols
at all. Most of the remainder was the test harness rather than the
language: 32 tests paste a `tmp_path` straight into Omni source, and
`C:\Users\...` in a string literal is a program full of escape
sequences — *unknown escape sequence `\U`*, which the lexer is right to
say. They spell it with `/` now, which Windows accepts everywhere and
which is not an escape character. The port had already fixed exactly
this in `test_interpreter.py`; M44's new tests reintroduced it.

One was a real defect, and the kind only running finds:
**stdin was left in text mode**. `emit_windows_startup` set stdout and
stderr to binary and stopped there, so a program reading `a\r\nbb\r\n`
from a pipe saw two bytes fewer than `omni run` did — `read_all`
answered 7 where the interpreter said 9. Input and output are the same
rule, and the list now says `(0, 1, 2)`.

Three more are decisions rather than repairs, and are below rather than
fixed here.

### Known and not done

- **`read_line` has no answer yet for `\r\n`.** Putting stdin into
  binary mode fixed the compiled program — it now reads every byte it
  was given — and moved the disagreement to the other runtime: the
  interpreter reads stdin through Python, which on Windows still
  translates `\r\n` to `\n`, so `read_all` answers 9 natively and 7
  interpreted. Underneath that is a question the port cannot settle by
  itself: **does `read_line` strip `\r\n` or only `\n`?** Strip only
  `\n` and every line of a Windows text file ends in a stray `\r`;
  strip both and a program cannot read a file that genuinely contains
  one. CPython chose universal newlines for text and exactness for
  binary, and Omni has one `read_line`. It belongs in spec/09 next to
  `read_file`, with the interpreter made to match whatever it says —
  three `tests/test_llvm_codegen.py` tests are waiting on it.
- **Windows cannot store an empty environment variable.** `_putenv_s(n,
  "")` is how it *removes* one, so `setenv(n, "")` then `getenv(n)`
  answers absent there and `Some("")` everywhere else
  (`test_getenv_distinguishes_absent_from_empty`). This is the
  operating system, not the shim: there is no call that stores an empty
  value. Omni has to choose — say so in spec/09 and let the platforms
  differ, or make `getenv` answer `Some("")` for a name `environ` still
  lists. Not a port detail.
- **`std/os.om`'s `walk` returns `/`-joined paths on Windows**, because
  `std/os/path.om` is POSIX-only by design (see its own note). The
  paths *work* — Windows accepts `/` — but they do not compare equal to
  what `os.path.join` builds, which is what three `test_os.py` tests
  do. Fixing it means deciding what `SEPARATOR` is on Windows, which is
  the same library decision.
- **`opm` writes Windows paths into TOML unescaped** — *mostly fixed,
  and mostly not opm's fault.* The manifest writer goes through
  `_as_manifest_path`, which spells a path with `/` on every platform.
  Seven of the nine failures were never opm's at all: the **test
  harness** built a repository URL as `f"file://{directory}"`, which on
  Windows is `file://C:\Users\...` — not a URL, and a TOML string in
  which `\U` starts an eight-digit unicode escape. `Path.as_uri()` is
  byte-identical on POSIX and correct on Windows. One genuine decision
  is left, below.
- **What `path = "/etc"` means on Windows.** `opm` refuses an absolute
  path dependency, and `/etc` is not absolute there — it has no drive —
  so `test_a_source_that_cannot_be_fetched_safely_is_refused` does not
  raise. Either the refusal tests something other than
  `Path.is_absolute()`, or it accepts that a drive-relative path is a
  different thing from an absolute one. A decision about what `opm`
  guarantees, not a port detail.
- **Whatever the next Windows CI run says.** The first found three
  more missing symbols than reading the code did; the second found that
  `uri_to_path` had never worked there — `file:///c:/x.om` parses to the
  path `/c:/x.om`, and `open()` on that fails, so **every** Windows LSP
  user would have got silence. There is no reason to believe the third
  finds none.
- **`std/os/path.om` is POSIX-only.** Windows accepts `/`, so a path the
  module *builds* opens the right file; a path a Windows user *supplies*
  — `C:\...`, backslashes — is not understood. A second `ntpath`-shaped
  module, or a platform-sensitive one, is a library decision rather than
  a repair.
- **Leaks, AddressSanitizer and the scribbling allocator do not run on
  Windows.** `verify.py` reports them as `n/a`, not `ok`. `alloc == free`
  is the only memory oracle there.
- **The installer is unsigned**, so SmartScreen warns.
- **The wizard has been seen but not clicked through**; the installs
  above were silent ones.
- **`compiler/bootstrap.sh` has not been run on Windows.**
- **Linked with the `gcc` fallback, `args` outside the legacy code page
  are not UTF-8**: the manifest comes with the bundled linker only.
- **`stress/dynamic_and_ffi.om` writes to `/tmp`**, which Windows lacks,
  so its file section checks only that both runtimes fail alike. Two
  `tests/test_export_import.py` tests did the same thing with a fixed
  name — `/tmp/omni_m49_unit.txt` — and use `tmp_path` now; a test that
  writes to a path it shares with every other run of itself was worth
  fixing whatever platform found it.
- **A compiled program leaves the console's output code page at UTF-8.**

### Where the Windows count stands

Measured on `main`, run `53205181011` (2027-01-01): **18 failed, 2863
passed**. Every other job in that run is green, Linux included. The 18
group as:

| group | count | status |
|---|---|---|
| `read_line` and `\r\n` | 3 | a decision, first bullet above |
| `std/os/path.om`'s separator (`walk`, `remove_tree`) | 3 | a decision |
| empty environment variables (`getenv`, `env_or`) | 2 | the operating system |
| `opm`'s repository URLs | 7 | **fixed** — harness bug, `Path.as_uri()` |
| `opm` and `path = "/etc"` | 1 | a decision |
| `uri_to_path` on `file:///c:/…` | 2 | **fixed** — a real bug in the server |

So nine should remain after the fixes above land, all of them decisions
about what Omni means on Windows rather than repairs. That figure is a
**projection from a macOS run**, not a measurement: only the next
Windows CI run settles it, and the bullet above says why that matters.

### What is required before Windows can be called done

Ordered, and each item says what counts as finished. Items 2 and 3 are
the ones that can still change the code; the rest are process.

**0. `main` itself is red, and was before this branch.**
Established rather than assumed, because a red pull request is otherwise
unreadable: `main`'s last four commits have **no CI runs at all**, and
dispatching `ci.yml` on `main`'s own tree fails
`oracles (macos-latest)` — `dynamic_and_ffi.om`, `file_io.om` and
`os_paths.om`, the three programs those commits added — and
`tests (ubuntu-latest, py3.11)`, which **segfaults**: C-stack
exhaustion in the tree-walking interpreter, which `cli.py` raises the
recursion limit for, on a runner with less stack than a developer
machine. Both reproduce without a line of this branch in the tree.
Neither is this branch's to fix, and both have to be fixed before a
green run means anything.

**1. Rerun macOS and Linux. — macOS done.**
This work changed shared code and was tested on one platform at a time.

- macOS, on the merged tree: **2297 passed, 0 failed**, 7 skipped,
  1 xfail, and `verify.py` reports **all 46 programs passing every
  oracle** — output against `omni run`, the optimiser off,
  `alloc == free`, the scribbling allocator, `leaks --atExit` and
  AddressSanitizer.
- Linux: not run by hand. CI's `oracles (ubuntu-latest)` and
  `self-hosting` jobs cover it, so a green pull request closes this.

**2. Rerun Windows on the merged tree. — in progress.**
Three runs so far: **361 → 259 → 52 → 23** failures. What is left is
the four groups under *Known and not done*, each a decision about what
Omni should mean on Windows rather than a repair: `read_line` and
`\r\n`, empty environment variables, `std/os/path.om`'s separator, and
`opm`'s TOML. In `interpreter/`, with `PYTHONUTF8=1`:

```
python -m pytest -q
python verify.py
python stress/regex_sweep.py --native
```

Watch, in this order, because this is the order they will break in:

- **Link failures first.** A missing symbol names itself. The five
  shims above exist precisely so there are none; if one is still
  wrong, `omni build` fails outright and says which.
- **`list_dir`**, against `os.listdir`, over names of several lengths —
  `tests/test_file_io.py` already does this. A wrong `dirent` offset
  reads from the middle of a name, and the empty-name guard catches
  only some of those.
- **`random_bytes`**, which is the only caller of `BCryptGenRandom`.
  Check it answers the right *number* of bytes as well as different
  ones each call.
- **`sleep_ns`** under a millisecond: it must advance `monotonic_ns()`,
  not return instantly.
- **`setenv`/`unsetenv`** round-tripping through `getenv`, including
  removing a variable that is not there.
- **`std/time.om`'s calendar**, which is the heaviest user of the new
  clock, and `std/json.om`, the heaviest user of the new filesystem.

Done when both commands are clean and `regex_sweep --native` reports
zero disagreements, as they were on the pre-merge port.

**3. Click through the installer wizard once**, on Windows, by hand.
Every install verified so far was a silent one (`/S`). Cover: the
components page, the directory page's refusal of a non-empty folder,
the PATH checkbox both on and off, the Start Menu shortcut, the
right-click "Run with Omni" verb, and the uninstaller — which must
leave a file the user saved beside the examples alone and put PATH back
byte for byte.

**4. Watch CI on the pull request.** The `windows` job in `ci.yml` has
never run. Then start `release.yml` by hand (`workflow_dispatch`): it
builds the installer, installs it with only `System32` on PATH, runs
`omni run`, `omni exec` and `opm`, uninstalls, and checks PATH was
restored — all without publishing anything.

**5. Decide on code signing.** The installer is unsigned, so SmartScreen
warns on download. Either buy a certificate and wire it into
`release.yml`, or say plainly in the README that "More info → Run
anyway" is expected. Doing neither is the only wrong answer.

**6. Tag `v0.1.0`.** That publishes the Windows installer, the macOS
`.pkg` and the Linux archives together. Not before 1–4 are green.

Deliberately **not** blocking a release, and tracked above under *Known
and not done*: `compiler/bootstrap.sh` on Windows, `std/os/path.om`
understanding `C:\` and backslashes, and leaks/ASan/scribble, which
have no Windows equivalent and are reported as `n/a` rather than `ok`.

To work on Windows from source: `pip install -e "./interpreter[native]"
pytest`, then `python packaging/windows/build.py --stage-linker`, and set
`PYTHONUTF8=1` before running the tests.

## 82. `omni run` compiles, and the oracle asks for the interpreter by name

`omni run` was the tree-walking reference interpreter. Compiling and
running was a second verb, `omni exec`. ADR #1 is the reason: the two
runtimes are each other's oracle, and nearly every check in this
repository is some form of "run it both ways, compare." Flipping
`omni run` would have pointed both sides of those comparisons at the
native backend, where they would agree with each other on every
program and detect nothing — silently, and for as long as nobody
looked.

So the split was load-bearing. It was also the wrong fix.

### What it cost

The choice between `run` and `exec` is a *performance* choice. A
programmer cannot see it, has no basis to make it, and the obvious
verb was the slow one. Measured on `examples/21_regex.om`:

| | wall clock |
|---|---|
| `omni run` (tree-walker) | 10.8s |
| `omni build` then run the binary | 2.4s + 0.6s |

**Compiling and running wins outright from cold, paying for the
compile, with no cache.** There was never a trade-off to manage — only
a default that was wrong, costing roughly 4x for typing the obvious
thing. A language promising Python's ease at systems speed cannot have
its first command be the slow one.

A prerequisite checked before any of this was written, because the
plan depends on it entirely: every `.om` file in `examples/` and
`interpreter/stress/` — 46 programs — compiles natively today. The
CLI's own help still described `build` as "a minimal subset only",
which had not been true for some time.

### The decision

One flag, not a second verb. `omni run --interpret` is the
tree-walker. `omni exec` is a deprecated alias that prints a note.

What makes this safe is that the flag is **explicit at every oracle
site**, not defaulted: `verify.py`, `tests/two_runtimes.py`,
`compiler/bootstrap.sh` (both the stage-0 compile and the
`compile_and_compare` reference), `benchmarks/run.py` and
`stress/regex_sweep.py` each name `--interpret` with a comment saying
why. `cli.run_backend` is a separate, directly tested function for the
same reason, and `test_run_backend_keeps_the_two_runtimes_apart`
asserts the two answers differ. A differential oracle comparing a
backend against itself passes 100% of the time and catches 0% of bugs;
it had to be impossible to re-break by accident.

`--trace-arc` and `--check-leaks` imply `--interpret`. They are the
tree-walker's own instruments — simulated ARC events and its
`alloc - free` ledger — so asking for either is asking for it.

### Two failure modes, deliberately different

- **No native backend installed.** `llvmlite` is an optional extra, so
  a plain install cannot compile at all. `omni run` says so in one
  line and interprets. A missing toolchain is a fact about the
  machine, not a defect in the program, and making the language's most
  basic command fail on a supported install would be absurd.
- **A program the native backend cannot compile.** Fails loudly;
  `--interpret` is the documented way past it. A quiet fallback here
  would let a codegen regression ship with nothing to show for it but
  a slower CI job — which is exactly the kind of thing nobody
  investigates.

### What was rejected

A concrete syntax tree, at this point. The suggestion was to separate
the semantic AST from a lossless CST (rust-analyzer's green/red trees)
so `omni fmt` and the LSP get byte-exact fidelity without the parser
carrying formatting trivia.

Right eventually, wrong now, and for a reason worth recording: the
motivation given was formatting fidelity, and formatting fidelity is
already solved and pinned by 18 regression tests. Rewriting tested,
working code for tidiness buys nothing. The real argument for a CST is
**error recovery** — the LSP has to parse half-typed code, and this
parser raises and bails — so that is the trigger to build one.

The cost is also higher than it looks from outside: Omni is
self-hosting, `compiler/omnic/parser.om` is a second parser tracking
its own positions, and `bootstrap.sh` requires a byte-identical fixed
point. A green/red tree has to land in both or the fixed point breaks.

### The side tables, and the bug the invariant found

`omni fmt` needs what the AST throws away: redundant parentheses, a
number's base, a string's raw slice, trailing commas, `x += 1` before
it desugars, `T?` before it becomes `Option<T>`, and the lines a
collection's elements were grouped on. The parser records these in
tables keyed by `id()`.

CPython reuses a freed object's `id()`, so a recorded node that is
then discarded leaves a row behind for whatever is allocated at that
address next — and the formatter reads *that* node's source spelling.
The contract that prevents it ("every recorded node outlives the
parse") was true, and unstated, and one speculative parse away from
being false.

It is enforced now. `Parser._key` pins each recorded node, and
`test_every_recorded_node_outlives_the_parse` asserts over all 133
`.om` files that every row still points into the tree.

That test failed on its first run, on three files. `_mark_exported`
rebuilds a declaration rather than mutating it, so `export enum Tag {
A, B }` recorded where its body ended and then threw that node away —
a dead row, and a formatter that could no longer tell the enum had
been written on one line. `Parser._inherit` moves the rows across a
rebuild. The invariant found a live instance immediately, which is the
argument for asserting invariants rather than believing them.

## 83. `test` blocks are functions nobody calls, and `omni test` is its own verb

The roadmap scoped a testing framework as a new `TEST` token reusing
the existing `assert`, with `omni test` discovering blocks in a file
or directory. Two things were open: what a `test` block *is* in the
AST, and whether `omni test` should exist at all given ADR #82 had
just collapsed three verbs into one.

### A test block is a zero-argument function

The obvious shape is a `TestDecl` node. It was written that way first,
and then thrown away: every backend filters statements with
`isinstance(stmt, ast.FunctionDecl)`, so a new node means teaching the
type checker, the interpreter, the IR lowering and the LLVM backend
about a construct that behaves *exactly* like one they already have —
four changes, four chances to make it subtly different, and a test
body that is then checked by different code than the function beside
it.

Instead `Parser._test_decl` produces a real `FunctionDecl` named
`<test 0>` and records the reported name in `Parser.test_names`.
Angle brackets because no Omni identifier can contain one, so a
synthesized name can never collide with a written one — the same
trick `<closure>` already used.

The whole of the rest is then free. Test bodies are type-checked,
lowered and compiled by the same code as any other body, and the
differential oracle (ADR #1) covers them because it covers functions.
Nothing generates a call, so under `omni run` a test block is dead
code rather than something that needs suppressing. The only component
that knows a test exists is `omni fmt`, which reads `test_names` to
print `test "..."` back instead of its lowering — and that is exactly
the side-table mechanism ADR #82 built.

### Each test runs isolated, because a failed assert ends the process

Measured rather than assumed: `assert(1 == 2, "boom")` exits 1 with
the same message in *both* runtimes. Neither can recover in process.

So a single pass over the tests could only ever report up to the first
failure, and "one test failed, the rest unknown" is the least useful
thing a test runner can say. `omni test` compiles the file **once**
into a binary carrying a dispatcher — `if args[0] == "0" { <test 0>()
}` — and then runs that binary once per test. The compile is paid
once; each test costs a process spawn. `--interpret` does the same
in-process, since the tree-walker raises `OmniRuntimeError` on a
failed assertion instead of exiting, so there is nothing to isolate
against.

### Why it is a separate verb, when ADR #82 removed two

ADR #82 collapsed `run`, `exec` and `build` because they all answered
"execute this program" and differed only in how fast — a choice the
programmer cannot see and has no basis to make. The rule that came out
of it is about *intent*: merge verbs that ask the same question,
never verbs that ask different ones.

"What is broken in this tree?" is a different question from "run this
program." The tempting alternative — `omni run` notices a file has
`test` blocks and runs them instead — is implicit mode-switching, and
a file may legitimately have both a program and its tests. Guessing
there is the compiler overreaching rather than resolving: nothing is
actually ambiguous about a `test` block, and nothing needs deciding.

A tree with no tests exits 0 and says so, because a CI step that went
red on a new package with nothing in it yet would be wrong. A path
that does not exist is an error, because a typo'd directory would
otherwise be indistinguishable from a tree with no tests and would
report success.

### Discovery is from the unspliced module, and why that matters

`test_names` is keyed by node identity, and the first version read it
against the spliced `Program`. `parse_program` rebuilds each statement
to scope it to its module, so the `FunctionDecl` in the spliced
program is a different object and the lookup found nothing: **every
test in a file containing an `import` went undiscovered**, and
`omni test` reported "no tests found" and exited 0. Green CI, no
tests run.

That is the same failure ADR #82's `_mark_exported` bug was — a
rebuild stranding a side table — in a second place, which is the
argument for the invariant test existing at all. Discovery now parses
the entry file with `parse_module`, where identity is exact, and
matches the tests into the spliced program by name. Names line up
because `<test N>` is numbered per file and only *imported* modules
get a module prefix, so a file's own tests are found and its
dependencies' are not — which is right, since a directory walk covers
those on their own terms rather than once per importer.

### The self-hosted front end knows it too

`compiler/omnic/lexer.om` has its own keyword table, and `test` is in
it — a **hard** keyword, matching the Python lexer, not a contextual
one like `ref`. That choice is the point: a word that is an identifier
in one of the two front ends and a keyword in the other is a language
fork, and the fork would not show up in the bootstrap, because nothing
omnic compiles uses the word either way.

`parser.om`'s `test_decl` differs from the Python one in exactly one
respect, and it is forced. The Python parser names the function
`<test N>` and keeps the quoted name in a side table keyed by object
identity; omnic's nodes are `Map<String, Any>` with no stable identity,
and a name containing spaces and angle brackets is not something
codegen can emit. So omnic generates `__omni_test_N` and carries the
quoted text in a `test_name` field — the same two facts in one node
rather than two places. Both front ends reject the same malformed
inputs with the same messages, which is what had to hold.

## 84. Separate compilation: a module interface artifact, and where generics live

**Status: designed here, then built in three steps — the interface
extractor, the linkage mode, and per-module lowering with a linker
driver. The first two are described below as decisions; the third has
its own section, because linking four real object files found three
bugs that no IR assertion had caught.** What is not built: per-module
*type checking* (the checker still runs over the flattened program) and
the content-hash cache. `omni build` is untouched and still emits one
object, so the split path is exercised only by tests.

This was written before `compile_to_object` was touched, because the
single fork in the road — where a generic instantiated across a module
boundary gets monomorphized — decides the artifact format, and getting
the artifact wrong means rewriting the cache, the linker driver and the
LSP's cross-file story behind it.

### What is true today

`cmd_build` calls `compile_to_object(program)` with the **whole
flattened program**: `parse_program` splices every import, the checker
runs over all of it, `ir/lower.py` lowers all of it, and one object
file comes out. Touching one line of `std/regex.om` recompiles
everything that imports it, and everything *they* import, every time.

Two pieces of the groundwork already exist and are load-bearing:

- **Symbols are already module-qualified.** `resolve.py` prefixes every
  declaration with its module path joined by `::` (`geo::vec::Point`),
  chosen over `$` precisely because `$` already means monomorphization
  and two schemes sharing a separator makes a symbol ambiguous to take
  apart. Separate translation units therefore cannot collide by
  accident, which is usually the first thing a project has to fix.
- **Monomorphization is a worklist to a fixed point.** `ir/lower.py`
  keeps `_specialized` and `_pending_specializations` and drains them
  jointly with closures, because a generic body can contain a closure
  and a closure can call a generic.

### The fork: where a cross-module instantiation is emitted

`std/json.om` declares `def parse<T>(...)`. `app.om` calls
`parse<Config>`. `Config` does not exist when `json.om` is compiled,
and `parse`'s body does not exist — as a body — when `app.om` is
compiled. Three answers, and the literature agrees on one:

1. **Erase**, and pass a vtable. One object file per module, no
   cross-module duplication, and a guaranteed indirect call in the hot
   path of every generic. This is what Omni's north star rules out:
   "where the proof succeeds, Omni optimizes to Rust-class code."
2. **Emit every instantiation in the defining module**, discovered by a
   whole-program scan. That *is* whole-program compilation wearing a
   different name, and it cannot work at all for a library compiled and
   shipped before its callers exist.
3. **Serialize the generic body into the defining module's interface,
   and monomorphize it in the importing module**, emitting the
   definition with `linkonce_odr` linkage so the linker folds identical
   instantiations across translation units.

**Decision: (3).** It is what Rust does with `#[inline]`/generic MIR in
its `.rmeta`, what C++ does with template instantiation plus COMDAT
folding, and what Swift does with its `.swiftmodule` — three languages
with otherwise unrelated memory models arriving at the same place,
which is the signal worth trusting.

The cost, stated plainly so it is not a surprise later: a generic's
body becomes part of its module's **public interface**, so changing a
generic body is an interface change that rebuilds every importer, while
changing a non-generic body is not. That is the same bargain Rust and
C++ make, and it is the reason the cache key below distinguishes
interface hashes from body hashes.

### The artifact: `.omi`, beside the `.o`

One file per module, emitted next to its object file, holding:

| | what | why it is there |
|---|---|---|
| **format version** | an integer | a stale `.omi` read by a newer compiler is a wrong answer, not a parse error |
| **module id** | the `::` prefix | so a misplaced file is caught rather than silently believed |
| **exported signatures** | name, type, mutability, `export`-ness | what the checker needs to type a call without the body |
| **exported types** | classes, traits, enums, with layout and whether value or `ref` | ADR #66 made this part of the ABI: a value `class` is copied inline, so its *size* crosses the boundary |
| **generic bodies** | typed AST for every exported generic, plus the traits its parameters are bound by | the fork above |
| **`extern` declarations** | library names from `extern def` | `link_flags` has to reach the final link from a module the entry file never names directly |
| **interface hash** | over everything above | the cache key's input, and the thing that decides whether importers rebuild |

Typed AST rather than OmniIR for the generic bodies, deliberately:
OmniIR is already monomorphized and already lowered, so it cannot be
re-specialized for a type it has never seen. The interface has to carry
the template, which is what the checker produced.

### The cache key

A module's `.o` and `.omi` are reused when all of these are unchanged:

1. the module's **own source bytes**;
2. the **compiler version** and the **target triple**;
3. the **optimisation level** and any flag that changes emitted code;
4. the **interface hashes of its imports** — transitively, but as
   *hashes of interfaces*, never hashes of dependency bodies.

Point 4 is the whole point. Editing a private helper in `std/regex.om`
changes its source and its `.o` and nothing else, so nothing that
imports it rebuilds. Editing its exported signature, or the body of an
exported *generic*, changes its interface hash and rebuilds the
importers — correctly, because they inlined or specialized against it.

Two traps worth naming now, because both are easy to get wrong and
neither shows up in a small test:

- **The compiler version must be a real build identity**, not
  `0.1.0`. A developer with an edited `lower.py` and a warm cache gets
  object files from two different compilers linked into one binary.
  Until there is a release process, the hash of the `omnilang` package
  source is the honest answer.
- **`linkonce_odr` makes the linker pick *one* definition among
  identical-looking ones.** If two translation units disagree about
  what `parse$Config` means — different optimisation level, different
  compiler, a changed generic body on one side only — the linker
  silently keeps one and the program is wrong in a way no oracle here
  would see. The cache key is what prevents that, which makes it a
  **correctness** mechanism, not a speed one. It gets tested as such.

### Two edges that bite at implementation time

Both were raised in review, and both were checked against the code
rather than accepted, because each is only a problem under a change
nobody has made yet.

**A private helper reached by a public generic.** `std/json.om`
exports `parse<T>` and `parse<T>` calls a private helper in the same
module. Monomorphized in `app.om`, the specialization emits a
reference to that helper's `::`-qualified symbol — from a translation
unit where it is not defined.

Today this is harmless, and that is the trap: every Omni function gets
default external linkage, and only globals and thunks are `private` or
`internal` (`llvm_from_ir.py`). So the reference resolves and nothing
is wrong. The moment someone makes non-exported functions `internal`
— which is the obvious next optimisation, and the right one for
everything else — every exported generic with a private callee breaks
at link time.

So the rule goes in before the optimisation does: **a function reached
from the body of an exported generic is part of that module's ABI**,
whatever its `export` status. The interface writer computes that set
as a transitive closure over the exported generics' bodies and marks
those symbols externally visible. `.omi` verification rejects an
exported generic whose body reaches a symbol not in the set, so the
failure is a compiler error naming the helper rather than a linker
error naming a mangled symbol.

**A module-private *global* reached by a public generic — and this one
is worse.** The function case above is latent. This one breaks on day
one, and its obvious repair is a silent correctness bug.

Checked by compiling a generic that touches a module-level `var`:

```llvm
@".global.counter" = private global i64 0
define i64 @"tally$Int"(i64 %".1")
  %".3" = load i64, i64* @".global.counter"
  store i64 %".4", i64* @".global.counter"
```

Both specializations **load and store** it. Monomorphized in the
importer, that `store` is emitted into `app.o` against a symbol
`llvm_from_ir.py` marks `private` in `json.o` — not merely unexported
but absent from the symbol table.

The repair that suggests itself is to re-emit the global in the
importing module. **Do not.** `counter` is mutable state: two copies
is a program that links, runs, and quietly counts twice. So the rule
has to distinguish two things that look alike at the IR level:

| | today | under separate compilation |
|---|---|---|
| `.global.*` — a module's `let`/`var` | `private` | **promoted.** State has one home; duplicating it is a wrong answer, not a size cost |
| `omni.argc` / `omni.argv` | `internal` | **promoted**, defined once by the entry module. Two internal copies means `args` reads the one `main` never filled in |
| `omni.sort.thunk.*` | `internal` | **duplicated**, as `linkonce_odr`. It is pure code keyed by element type, it closes over nothing, and a second identical copy is only bytes |

The dividing line is *state versus code*, and it is worth stating
because the IR does not show it: all three are "a symbol the module
kept to itself". Duplicating code is a size decision. Duplicating
state is a correctness failure with no link error to announce it —
and the differential oracle only catches it if some corpus program
has a generic touching a module global across a module boundary,
which is a thin thread to hang it on.

**Correction, and the reason this section was nearly an undercount.**
This ADR first said only globals and thunks are `private`/`internal`
today, citing three sites. That came from grepping `llvm_from_ir.py`
alone. There are **fourteen**, and `llvm_runtime.py` holds the
dangerous ones, because the runtime keeps process-wide state in
module globals:

| symbol | today | why it is state |
|---|---|---|
| `omni.stdin.buffer` / `.filled` / `.cursor` | `internal` | the 64 KiB read buffer and its cursor. Its own docstring says "there is exactly one standard input" |
| `omni.sched.*` | `internal` | the task scheduler's queue |
| `omni.stat.*` | `internal` | the `instrument=True` alloc/free/retain/release counters |

Each is a *distinct* bug under duplication, and none is a link error.
Two stdin buffers over one fd means module A reads a 64 KiB block,
returns its first line, and module B's next read takes the block
*after* it — the rest of A's buffer is silently dropped, so input
goes missing with no diagnostic anywhere. Two scheduler queues means
a task spawned through one module is never run by the other's loop: a
hang, or worse, a task that simply never happens. Two stat counters
means `instrument=True` reports only the entry module's allocations —
which is not a correctness bug in shipped code but is a bug in the
instrument used to *find* them, and this project has already had one
benchmark drift for two milestones behind numbers that looked fine.

So the promote row is `.global.*`, `omni.argc`/`omni.argv`,
`omni.stdin.*`, `omni.sched.*` and `omni.stat.*`. The duplicate row is
every `omni.*` helper function — `omni.panic`, `omni.<slug>.oob`,
`omni.overflow.*`, `omni.string.from_byte.bad`, the arithmetic and ARC
helpers behind `_fns`, and the sort thunks — all pure code closing
over nothing. `.str.N` literals and `omni.str.bytes` stay `private`:
they are immortal data whose only write is a refcount bump that is
harmless per copy. `environ` is already `external`, because it is
libc's.

The general rule this yields, which is what to hold onto when the
fifteenth site appears: **a symbol is promoted unless it is pure code
or immortal data.** Defaulting the other way is what produces the
silent bugs above.

**`extern` libraries are transitive, and the entry file cannot see
them.** `ffi.link_flags(program)` walks `program.statements` for
`ExternFunctionDecl` and collects one `-l` each. It works today
because `parse_program` splices every import, so those statements
*are* the entry program's statements. Under separate compilation they
are not: `std/regex.om`'s `extern def` lives in `regex.omi` and the
entry module never mentions it.

The driver therefore unions `extern` library names over the **full
transitive `.omi` closure**, not the direct imports. Getting this
wrong usually fails loudly with an undefined symbol — but not always,
which is the reason to state it: if another dependency already links
the same library, the build succeeds and the link line is accidentally
correct, until the day that other dependency stops needing it.

### Module initialization order is defined today, and must stay that way

Not covered when this ADR was first written; found by compiling a
module-level `var` with a non-constant initializer and reading the IR.

A constant initializer becomes the global's own `.initializer` and
costs nothing. A non-constant one does not:

```llvm
@".global.lib2::derived" = private global i64 0
; ...and, inside main:
%".6" = call i64 @"lib2::compute_start"()
store i64 %".6", i64* @".global.lib2::derived"
```

The global belongs to `lib2`; **the store that initializes it is
emitted into the entry function.** Under separate compilation those are
two different object files, and there is no longer an obvious place for
the store to live.

What makes this a correctness question rather than a plumbing one is
that Omni's initialization order is currently **defined**: the program
is one unit, so the order is the flattened program's order, which is
dependency order. C++'s static-initialization-order fiasco is precisely
what happens to a language that loses this, and it is a class of bug
that depends on link order and is therefore not reproducible by
reading the source.

**Decision: each module emits an `<prefix>::__init` function** holding
the stores for its own non-constant globals, and the entry module calls
them in topological order of the import graph before running its own
statements. Which is what the flattened program does today — the same
order, made explicit instead of implicit.

This is load-bearing in shipped code rather than a precaution.
`std/crypto.om` declares five globals and **four of them need a runtime
store**:

```llvm
@".global.MASK"            = private global i64 4294967295   ; constant
@".global.K"               = private global %"Array.i64"* null
@".global.H0"              = private global %"Array.i64"* null
@".global.HEX_DIGITS"      = private global i8* null
@".global.BASE64_ALPHABET" = private global i8* null
```

`K` and `H0` are SHA-256's constant tables, written as `Array<Int>`
literals — which allocate, so they cannot be a `.initializer` and are
built by code today emitted into `main`. Counted across the standard
library: `std/regex.om` has 19 top-level declarations, `std/time.om`
seven, `std/crypto.om` five.

At the other end, `std/os.om` has **none** — it is almost entirely
`export import` and functions — so its `__init` is a no-op and its
interface hash is essentially the hashes it re-exports. Both ends of
that range have to work.

**Not `llvm.global_ctors`**, which is the tempting shortcut. It does
not define an order *across* translation units, which is the only
ordering this needs; and `K` above allocates, so a module initializer
runs ARC-managed code rather than filling a constant.

The startup sequence is therefore explicit, and shorter than it
sounds, because there is nothing to initialize first. Checked rather
than assumed: `main` today opens with

```llvm
define i32 @"main"(i32 %"argc", i8** %"argv")
  store i32 %"argc", i32* @"omni.argc"
  store i8** %"argv", i8*** @"omni.argv"
```

and goes straight into the program. There is no runtime-init call to
sequence around — allocation is `malloc`. So: **store `argc`/`argv`,
call each module's `__init` in topological order, then run the entry
module's statements.**

That first step is not decoration. `let first = args` at module level
is legal and compiles to a `load` from `omni.argc`, so a module's
initializer can depend on them — which is also why `omni.argc` and
`omni.argv` are in the *promote* row of the table above rather than
the duplicate row. The entry module writes them; any module's `__init`
may read them; two `internal` copies would give one of those readers
an empty `args`.

Two consequences to build against:

- a module's initializer may call its own functions (`compute_start`
  above), so `__init` is emitted *after* the module's definitions and
  participates in the same monomorphization fixed point;
- the import graph is already acyclic — the loader rejects a cycle —
  so a topological order exists and no dynamic "is it initialized yet"
  flag is needed. If cycles are ever permitted, this decision is the
  thing that breaks, and it should be re-read first.

### A note on symbol prefixes, checked rather than assumed

Promoting `.global.*` out of `private` linkage is only safe if those
names are already module-qualified, since two modules may each declare
`var counter`. They are:

```
@".global.lib::counter"     ; from lib.om
@".global.counter"          ; from the entry module
```

The only unprefixed module is the entry file, by design, and a program
has exactly one — so promotion introduces no collision. The thing to
watch is the corollary: **a module's symbols depend on whether it is
compiled as the entry file or as an import.** A `.omi` is therefore
only valid for the module in its imported role, which is one more
reason the artifact records its own module id and the cache key
includes it.

Checked again, this time over a module with a value class, a `ref
class`, methods, a module global and a generic, because the cases
that matter are the compound names rather than the plain `var`:

```llvm
@".global.shapes::tally"                      ; module global
@".global.p"                                  ; entry module's
define i64 @"shapes::Point.sum"(...)          ; method: module, then class
define i64 @"shapes::bump$Int"(...)           ; monomorphization
define i64 @"shapes::bump$String"(...)
%"Class.shapes::Point"                        ; the type, qualified too
```

Two things follow, and both save work.

**Ownership needs no new IR field.** The module prefix comes first in
every compound name, ahead of the class `.` and the monomorphization
`$`, so the owner of a symbol is `name.split("::")[0]`, or the entry
module when there is no `::`. OmniIR's `Global` has no owning-module
field and its `Module` docstring still reads "a whole compilation
unit"; neither has to change for the driver to know who defines what.
(`Function.origin` looks like it might already carry this. It does
not — it is the AST node, for diagnostics.)

**`linkonce_odr` for monomorphizations is correct, not just thrifty.**
The instantiation is named for the module that *defines* the generic,
not the one that instantiates it: two importers that both use
`bump<Int>` each emit `shapes::bump$Int`. Same name, and — because
the template travelled in `shapes.omi` and both expanded that same
template — genuinely the same function, which is exactly the premise
`linkonce_odr` requires. Had the name been keyed to the instantiating
module instead, the two copies would not collide at all and every
importer would carry its own; had it been keyed to the defining module
*without* the bodies being identical, ODR would pick one and silently
discard a different one. The naming scheme already in place is what
makes the cheap answer the sound one.

### The split is a mode, not a replacement

`private` and `internal` are not an accident to be corrected. They are
what lets LLVM internalize and inline a symbol, and a program that
stays in one object should keep every bit of that. So separate
compilation adds a mode rather than changing what exists:

| role | what it emits |
|---|---|
| `whole` | today's compiler, unchanged: one object, the flattened program |
| `entry` | the entry module's object. **Defines** process-wide runtime state |
| `import` | any other module's object. **Declares** it, defines none |

`entry` and `import` differ in exactly one thing: who owns the state
there is one of per *process*. A declaration is a global with no
initializer — `external global i64`. The promoted *definition* is
`global i64 0` with **no** linkage keyword, because `external` means
"defined elsewhere" and may not carry an initializer; external is
already a global's default in LLVM. `external global i64 0` is not
valid IR at all.

Two details that were nearly got wrong, both recorded because the
mistake would have been invisible:

**The whole-program linkages do not agree with each other, and that is
deliberate.** `.global.*` is `private` — absent from the symbol table
entirely — while the runtime's own state is `internal`, which is local
but named. A first cut had one `state_linkage()` returning `internal`
for both, which would have quietly changed every existing build's IR.
The helper takes the symbol's whole-program linkage as an argument
instead. Verified by emitting LLVM for all 23 examples before and
after: **byte-identical.** A mode gate is only worth having if it is
invisible by default, and that is the check that says so.

**A module's own globals are not covered by the entry-owns rule.** A
`let`/`var` belongs to the module that declares it, not to the entry
module, so `.global.*` is promoted but keeps its initializer in *both*
split roles. Only process-wide runtime state goes through the
entry-defines/imports-declare gate. Which module owns a given global is
already in its name, so splitting definitions from declarations by that
prefix belongs to the driver — the only thing that knows which module
it is emitting.

What this step does *not* yet do, stated so the mode is not mistaken
for a feature: nothing in the shipping build path can select a split
role. `compile_to_object` does not take one, so `omni build` is
bit-for-bit the compiler it was, and an `import`-role module still
lowers the whole flattened program — including a `main` it has no
business having. The roles exist and are pinned by tests; per-module
*content* is the driver's step, and the gate stays out of the build
path until separate compilation passes every oracle.

**The driver's half, which is the same predicate.** Per-module
lowering defines only the `.global.*` whose owner is the module being
emitted, and emits a declaration — `initializer = None`, exactly what
`runtime_state_global` already does — for every `.global.*` owned by
an imported one. Worth stating as a generalization rather than a
second mechanism: both gates ask *do I own this symbol?* and differ
only in how ownership is decided. For process-wide runtime state the
owner is the entry module by definition; for a module's `let`/`var` it
is the `::` prefix. One shape, two predicates, so the driver step adds
a rule rather than a pattern.

The guard against the fifteenth site is a test rather than a
convention: in a split build, **no global may keep module-local
linkage unless it is immortal data**. It enumerates what was emitted
rather than checking a list of known names, so a runtime global added
outside the gate fails at unit-test time instead of surfacing as a
multi-module stdin or scheduler bug. Confirmed by regressing one site
on purpose: three tests fail and the guard names the symbol.

### What the linker found that the IR could not

The mode gate above was verified at the IR level: every role's output
parses, every promoted symbol carries the linkage the table says, and
all 23 examples emit byte-identical IR with the gate off. That is a
real check and it caught nothing, because the bugs in per-module
lowering are not in the linkage of individual symbols. They are in what
happens when a module's code is asked to run somewhere other than
`main`.

The acceptance gate is four modules — a leaf with a module-level
counter, an allocating `Array<Int>` global and an `extern` to `llabs`;
two independent importers of it; and an entry that imports both —
compiled to four objects, linked, and run. It prints four lines, and
all four were wrong at some point.

**A module initializer released the globals it had just stored.** The
first split build printed `table_sum 0` for a three-element array. The
module's `__init` ended with a `load` of its own global followed by
`omni.release` — the module-level scope's exit cleanup. In the
whole-program build those cleanups are emitted into `main`, where they
are program teardown and correct. In a per-module `__init` the scope
exits while the program is still starting, so the array was built,
stored into the global, freed, and read back as length zero. The fix is
narrow on purpose: `_lower_body` takes `release_module_scope`, and only
`__init` passes `False`. A module's globals are released by the entry
module's teardown, as they always were.

**A top-level `var` in a module whose entry function is not named
`main` was lowered as a local.** Before the release bug, the same
program segfaulted. The predicate deciding whether a top-level
declaration is a global or a stack slot was literally
`self.function.name == "main"`. In an import unit the top-level
function is `dep::__init`, so every module global was lowered as a
local, the global was never stored, and the first read from another
module dereferenced null. Replaced with `self._toplevel_symbol`, which
the lowerer is told at construction.

Both of these are the same shape: **code that was only ever correct
because it ran in `main`.** Neither is visible in the IR without
knowing what the IR is supposed to mean, and neither produces a link
error — one is a wrong number, one is a crash. This is the argument for
the gate being an end-to-end link-and-run test rather than a set of
assertions about emitted symbols, which is what the previous step had.

**Two importers of the same generic emitted the same symbol twice.**
`duplicate symbol '_counter::bump$Int'`. Monomorphizations took LLVM's
default external linkage, so both importers defined it. This is the
trap predicted above under `linkonce_odr`, arriving exactly as
described — and the fix is the predicate this ADR already
generalized. A symbol an object emits but does not **own** — owner
being `name.split("::")[0]` — is `linkonce_odr`; a symbol it owns keeps
default linkage. The `.global.*` rule and the monomorphization rule
turn out to be one rule, so the driver has no special case for
generics.

Worth recording how close this came to passing undetected: the fixture
first instantiated `bump<Int>` in one importer and `bump<String>` in
the other, which is the natural way to write a test for "two importers
use the generic". Two different instantiations produce two different
symbols and link cleanly. The collision only happens when both
importers instantiate at the *same* type, so the fixture was changed to
force it. A gate that exercises a mechanism is not the same as a gate
that exercises the mechanism's failure mode.

**And one the tests themselves let through.** `external global i64 0`
does not parse. `external` in LLVM means "defined elsewhere", so it may
not carry an initializer, and a definition other objects can see uses
the *empty* linkage — external is already a global's default. The table
in the mode section above originally had this backwards, and the
separate-compilation tests asserted on `llvmlite`'s object model
without ever serializing and parsing the result, so they passed on
output LLVM rejects outright. There is now a test that runs every
role's emitted module through the real parser and verifier, which is
the only assertion that would have caught it.

### `export import` makes one interface depend on another

Found by extracting an interface from every `std` module: five of the
six work standalone and `std/os.om` does not, because `export import`
(M49) makes a submodule a *member*, so the re-exporting module's own
signatures name types it does not declare.

That is not a defect in the extractor, and it is the first real
constraint on the order the driver has to work in: **an interface
cannot always be produced from one module's source alone.** A module
that re-exports is extracted only after the interface it re-exports
from, which is the same topological order the `__init` decision above
already needs. One traversal, two uses.

It also means a re-exporting module's interface hash must include the
hash of what it re-exports -- otherwise changing `std/os/path.om`'s
signature leaves `std/os.om`'s hash unchanged, and an importer of
`std/os` is not rebuilt against a signature it can see through the
re-export. That is a narrowing of the cache-key rule above, where
imports contribute their interface hashes: for a re-export it is not
an optimisation but a correctness requirement.

### The LSP reads the same artifact

`omni lsp` answers go-to-definition within a file today. Cross-file
needs exactly what the `.omi` holds: exported names, their types, and
where they were declared. So the interface carries a **declaration
site** — module-relative path, line, column — for every exported
symbol, and the language server reads `.omi` rather than growing a
second index with its own staleness rules.

This is the only part of this ADR that adds a field for a consumer that
does not exist yet, and the reason is the one this project keeps
learning: a second source of truth about what a program means disagrees
with the first one eventually, and the disagreement shows up as an
editor that is confidently wrong.

### What this explicitly does not cover

**The `opm` registry is a separate milestone.** It shares a word with
this one — both say "package" — and nothing else: a registry is a
network protocol, a naming policy, and a trust model, and this is a
file format and a cache. Coupling them would mean neither can land
until both are right. The only thing this ADR owes the registry is that
a `.omi` is **content-addressed by its interface hash**, so a future
registry can distribute prebuilt artifacts without inventing a second
identity for them.

Also out of scope, and named so they are not assumed: incremental
compilation *within* a module, parallel compilation of independent
modules (this makes it possible, it does not do it), and any change to
how `omni run --interpret` works — the reference interpreter keeps
reading source, because an oracle that shares a cache with the thing it
checks is not an oracle.

### How it gets verified

The existing oracles carry most of it, and one new property is needed:

- every example and stress program must produce a **byte-identical
  binary** whether built from cold or from a warm cache, and the same
  output either way;
- a **second** build after touching a private body must reuse every
  other module's object file, asserted on the cache, not on wall time,
  because a timing assertion is flaky and a cache assertion is not;
- the same program built as one translation unit and as several must
  produce identical output under every existing oracle;
- a module whose exported generic calls a private helper must link,
  **with non-exported functions set to `internal`** — the optimisation
  that makes the first edge above real, so the test turns it on rather
  than waiting for someone else to;
- a program whose only use of a library is through an imported
  module's `extern def` must link, which is the second edge, and the
  test asserts the flag is on the link line rather than that the build
  succeeded — a build can succeed for the wrong reason;
- **a module-level `var` with a non-constant initializer must hold the
  same value however many translation units the program is split
  into**, and a module whose initializer calls its own generic must
  work — that is the `__init` ordering decision, and it fails as a
  wrong value rather than a link error;
- **a generic that mutates a module-level `var`, instantiated from two
  importing modules, must observe one variable.** This is the test for
  the state/code split: it fails by printing the wrong number, not by
  failing to link, so it is written as an output assertion and belongs
  in the corpus where the differential oracle can also see it;
- and `omnic` must still reach its byte-identical Stage 0/1/2 fixed
  point, which is the hardest of these, because `bootstrap.sh` compiles
  a compiler with itself.

Of those, the ones that depend only on emission and linking are
covered now. `test_separate_link.py` builds the four-module gate as
four objects and asserts the linked program's output equals the
whole-program build's **and** the reference interpreter's: that is the
one-unit-versus-several property, the non-constant `__init` ordering,
the one-variable-across-two-importers property, and the transitive
`extern` flag, which is asserted on the link line rather than on the
build succeeding. `test_units.py` pins the partition itself — every
statement in the corpus lands in exactly one unit, and the entry
module is last — over every `.om` in `examples`, `std`,
`interpreter/stress` and `compiler/omnic`.

The ones that depend on the cache are not, because there is no cache
yet: cold-versus-warm byte-identical binaries, and the assertion that a
second build after touching a private body reuses every other object
file. They are the gate on that step, not this one. `internal`
linkage for non-exported functions is also still off, so the
private-helper edge remains latent and tested only by the rule that
would catch it.
