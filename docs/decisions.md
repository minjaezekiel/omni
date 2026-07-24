# Omni — Locked Design Decisions

ADR-style log of the foundational choices made before any code was written.
Each entry is locked unless a later spec section explicitly revises it.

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

---

## Open items (recommended defaults, revisit before the milestone that needs them)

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
