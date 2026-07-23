# 03 — Types & Inference

Implemented in `../interpreter/omnilang/types.py` and
`../interpreter/omnilang/infer.py` (M6, extended through M6b). Invoked
automatically by `omni run` (before execution) and standalone via `omni
check`.

## Scope of this milestone

M6 is intentionally cut down from the full design goal in
[decisions.md](../docs/decisions.md#6-type-system) to keep it achievable in
one milestone. What's checked:

- Every construct from M1–M5: literals, `let`/`var`, functions, `if`/`while`/`for`,
  arrays, maps, ranges, classes, traits, indexing, member access, calls.
- Built-in generic annotations: `Array<T>`, `Map<K, V>`, and — added in
  later milestones, following the exact same "concrete, hardcoded type
  constructor" shape, not a general generics system — `Result<T, E>`
  (M7), `Task<T>` (M10), `Option<T>` (M11).

What's explicitly **not** in this milestone (tracked as open follow-ups, not
regressions):

- **Trait default-method bodies are not type-checked.** A trait's `self` has
  no fixed field set until a concrete class implements it, and this
  language doesn't have associated-type bounds yet to make that sound. Only
  a *class's own* methods (where `self`'s fields are known) are checked.
- **Whole-program error collection.** The checker fails fast on the first
  error, like the lexer and parser — it doesn't yet collect and report every
  error in one pass.
- **Column-precise diagnostics.** Errors point at the *line and column of
  the statement* containing the problem, not the exact sub-expression. See
  "Diagnostic positions" below.

These are documented here deliberately so they read as scoped-out, not
missed.

## Inference model

Bidirectional, not full Hindley-Milner: types are **synthesized** bottom-up
from literals and known signatures (`synth`), and **checked** against an
expected type where one is available — a `let`/`var` annotation, a function
return type, a class field type, a function parameter type (`check`, via
`assignable`). There is no unification engine or generalization step; a
name's type is fixed the moment it's bound.

An unannotated function parameter (or, transitively, anything computed from
it) gets the type `Any` — assignable to and from everything, with no further
checking applied to operations on it. This is *the* mechanism that makes
annotations optional rather than mandatory (decisions.md #6): omitting a
type isn't an error, it's an explicit request for less checking on that
value.

## Numeric widening

`Int` and `Float` are distinct types, but `Int` widens to `Float` wherever a
`Float` is expected — in assignments, arithmetic, comparisons, and equality.
`Float` never narrows to `Int` implicitly. This matches what the interpreter
already did at runtime before M6 existed (Python's native `int`/`float`
coercion), so no example program needed to change when the checker was
added.

```
let x: Float = 5        // OK — Int widens to Float
let y: Int = 5.0         // error — Float does not narrow to Int
print(1 + 2.5)            // OK — result is Float
```

## `Any` as a spellable type, and String indexing (Phase B)

Two small additions, both surfaced by writing `omnic`'s lexer (see
[10-self-hosting.md](./10-self-hosting.md)) rather than planned ahead of
time:

- **`Any` can now be written explicitly** as a type annotation (it
  resolves to the same `AnyType` every unannotated binding already gets
  implicitly). Needed because a *class field*'s type annotation isn't
  optional the way a `let`/parameter's is — there was previously no way
  to declare a field that can hold more than one type.
- **Strings support single-character indexing** (`s[i]` → a length-1
  `String`, matching Python's own string-indexing semantics — Omni has no
  separate `Char` type). Read-only: no `s[i] = "x"` assignment, no
  slicing. A lexer fundamentally needs character-by-character access,
  and there was previously no way to get one at all (`_read_index` only
  handled `Array`/`Map`).

## User-defined generics (M6b)

`def name<T>(...)` and `class Box<T> { ... }` — a single-bound-optional
type-parameter list, matching the sketch in
[decisions.md](../docs/decisions.md)'s open items.

**Type erasure, not a runtime feature.** The interpreter needs zero changes
for generics — it's already dynamically typed under the hood, so calling a
generic function with different argument types just works. All the real
work is in the type checker: a new `TypeVar(name)` type represents an
unbound type parameter, and a `substitute(type_, bindings)` helper
recursively resolves them once bindings are known.

**Inference only — no explicit call-site instantiation.** `identity(5)`
infers `T = Int` from the argument; there's no `identity<Int>(5)` syntax.
Explicit type arguments only ever appear in **annotation positions**
(`let b: Box<Int> = ...`), which were already unambiguous before M6b
(same as `Array<Int>`). This is a deliberate choice, not an oversight: `<`
and `>` are also comparison operators, and the parser is a plain
commit-as-you-go recursive descent with no backtracking. Declaration-site
type params (right after a function/class name, always followed by `(` or
`{`) are unambiguous to parse; allowing `f<T>(x)` at a *call* site would
require speculative lookahead to distinguish "generic instantiation" from
"a less-than comparison chain" — exactly the class of parsing problem
that forces Rust's turbofish (`::<>`) and gives C++ its "most vexing
parse" reputation. Sidestepping it entirely was worth losing explicit
instantiation for a v1.

**Inference mechanism.** At a call, the checker walks the (TypeVar-
containing) declared parameter types against the actual argument types
recursively — through `Array<T>`, `Map<K,T>`, `Option<T>`, etc, not just a
bare `T` — binding each type var to the first concrete type it matches,
and requiring consistency on repeats:

```
def pair<T>(a: T, b: T) -> Array<T> { return [a, b] }
pair(1, 2)        // OK — T = Int
pair(1, "two")    // error: call to 'pair': expected T to be Int
                  // (inferred earlier), but argument 2 is String
```

The same mechanism infers a generic class's type args from the fields
provided in a class literal, instead of from call arguments.

**Invariant, not variant.** `Box<Int>` is only assignable to `Box<Int>` —
no covariance/contravariance rules. `ClassTypeRef` gained a
`type_args: tuple[Type, ...]` field so `Box<Int>` and `Box<String>` are
distinct types.

**Bounds** (`<T: Trait>`) are checked wherever a type var gets a concrete
binding — inside a bounded generic function's own body (`x.describe()`
where `x: T` and `T: Displayable` resolves by looking up `Displayable`'s
declared method signatures) and at each call site (rejecting a bound
type-argument that doesn't conform). Bound checking is **best-effort**:
only enforced when the type var was bound to a *class*-typed argument
(looked up via that class's own `trait_name`), since traits are class-only
today — a scalar type satisfying a bound isn't checked, and an
unbound/erased type param (one that only appears in the return type, never
in a parameter) is skipped rather than flagged. Not full soundness, but
covers the realistic case.

```
trait Displayable { def describe() -> String {} }
class Widget { id: Int }             // does NOT conform to Displayable
def show<T: Displayable>(x: T) { println(x.describe()) }
show(Widget { id: 1 })
// error: call to 'show': T is bound to 'Displayable', but Widget
// doesn't conform to it
```

**Type params are declaration-level only** — a method inside `class
Box<T>` can use `T` (via `self`, whose type inside the class's own
methods is symbolically `Box<T>`, not a concrete instantiation), but can't
introduce an additional type parameter of its own. Multi-bound type params
(`<T: A + B>`) aren't supported — one optional bound per param, matching
the original sketch.

**Built-in generics are not migrated onto this machinery.** `Array<T>`,
`Map<K,V>`, `Result<T,E>`, `Task<T>`, `Option<T>` stay exactly the
hardcoded, individually-special-cased type constructors they already
were — touching that already-shipped, tested code for a purely internal
consistency win wasn't worth the risk.

## Option<T> sugar (M6b)

Three pieces of syntax, layered on top of the `Option<T>`/`Some`/`none`
that already shipped in M11 (see
[09-standard-library.md](./09-standard-library.md)):

- **`T?`** — sugar for `Option<T>` in a type annotation, desugared
  entirely in the parser (`_type_expr()` wraps a trailing `?` into
  `TypeExpr("Option", (T,))`). Nothing downstream — checker or
  interpreter — ever knows the difference from `Option<T>` spelled out.
- **`.?` optional chaining** — `obj.?field`. `none` short-circuits to
  `none`; `Some(x)` does the ordinary field/method lookup on `x` and
  re-wraps the result in `Some(...)` (chaining stays wrapped, same as
  Swift/Kotlin's `?.`).
- **`??` nil-coalescing** — `left ?? right`. `Some(x)` evaluates to `x`;
  `none` evaluates the right-hand fallback.

**Why `.?` and not the more familiar `?.`.** This is a real collision, not
a stylistic choice: `?` was already the M7 try-operator for `Result<T,E>`
(`result?` unwraps `Ok`/propagates `Err`), and `result?.field` was already
valid, tested syntax meaning "unwrap the Result, then access a field" —
`MemberExpr(TryExpr(result), "field")`. Spelling optional chaining `?.`
would make `foo()?.bar` genuinely ambiguous between that and "optional-
chain `.bar` on `foo()` treated as an Option," for the exact same input.
No mainstream language actually combines both operators on overlapping
syntax: Swift uses `?` *only* for optional chaining (error handling is a
separate `try` keyword); Rust unifies `?` to work on both `Result` and
`Option` with the same propagation semantics (no separate local-chaining
operator). Since Omni's `?` already has real, shipped, non-propagating-
vs-chaining-ambiguous semantics for `Result`, respelling the *new*
operator (`.?`, lexed by looking ahead for `?` right after `.`, symmetric
with how `..` is lexed after `.`) was the lower-risk fix — zero impact on
existing `?` behavior, and `foo()?.bar` still means exactly what it meant
before M6b.

## Class & trait checking

- A class's field types are resolved once, up front (classes are name-
  registered before any field/method type is resolved, so two classes can
  reference each other regardless of declaration order).
- A class literal must supply exactly the declared fields — checked
  structurally by name, independent of field order in the literal, the same
  as the runtime's own check in M5.
- `obj.method(...)` resolves the callable's `FunctionType` the same way the
  interpreter resolves the call target: the class's own method first, then
  its trait's default. If neither has it, that's a checked error, not just
  a runtime one.
- Inside a class's own method, `self` has type `ClassTypeRef(ClassName)`
  (or, for a generic class, `ClassTypeRef(ClassName, (TypeVar("T"), ...))`
  — symbolic, not yet instantiated) with that class's real field types —
  so `self.field` and `self.method()` are fully checked.
- **A method body can see every top-level function and `let`/`var` in the
  file, regardless of declaration order** (Phase B fix — see
  [10-self-hosting.md](./10-self-hosting.md); this had silently never
  worked before, since nothing in M5–M6b's own examples happened to have
  a method call a free top-level function). Class *signatures* (fields,
  method types) are still registered in an early bulk pass so classes can
  forward-reference each other, but method *bodies* are checked in a
  final pass, after every top-level statement — matching what a method
  can actually see at runtime, since it's only ever invoked after the
  whole top-level file has already executed.

## Diagnostic positions

AST nodes don't carry per-expression source spans — only the *statement*
that produced them does. The parser records `id(statement_node) -> (line,
column)` in a side table (`Parser.positions`, keyed by `id()` rather than
the node itself, since structurally-identical statements at different
source locations would otherwise collide in a dict keyed by value-equality).
The type checker threads "the statement currently being checked" through
every `synth`/`check` call and reports errors at that statement's position.
In practice this means an error always points at the right *line*, and at
the *start column of the statement* rather than the exact sub-expression —
a deliberate, documented approximation — unchanged by M6b's generics work
(new diagnostics like a failed type-var unification or bound check still
point at the enclosing statement, not the specific argument). Precise
per-expression spans remain a candidate for a future LSP-oriented pass,
per `errors.py`'s structured-`Diagnostic` groundwork.
