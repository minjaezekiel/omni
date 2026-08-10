# 03 — Types & Inference

Implemented in `../interpreter/omnilang/types.py` and
`../interpreter/omnilang/infer.py` (M6, extended through M6b, M13, and
M17; M14 is parser-only, see "Modules" below — no types.py/infer.py
changes). Invoked automatically by `omni run` (before execution) and
standalone via `omni check`. M18 (`extern` declarations) is a thin
extension too — signature hoisting reuses the exact same `FunctionType`
machinery a plain function does; see
[11-ffi.md](./11-ffi.md) for the full writeup, kept as its own spec file
rather than a section here since FFI is conceptually its own subsystem.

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
`Float` never narrows to `Int` implicitly. Arithmetic widening (`1 + 2.5`)
matches what the interpreter already did at runtime before M6 existed
(Python's native `int`/`float` coercion inside the operator itself), so no
example program needed to change when the checker was added.

A *bare* assignment into a declared-`Float` slot (a `let`/`var` annotation, a
function parameter, a return value) is different: no arithmetic operator is
involved, so nothing coerced the value automatically — until a real bug
(found while building M23's native-codegen function support, see ADR #20)
was fixed: `let x: Float = 5` used to silently keep `x` holding the `Int`
value `5`, not `5.0`, despite type-checking as `Float`. The interpreter now
performs the actual runtime conversion at these sites, matching what the
static type promises.

```
let x: Float = 5        // OK — Int widens to Float, x really holds 5.0
let y: Int = 5.0         // error — Float does not narrow to Int
print(1 + 2.5)            // OK — result is Float
```

`Array<Float>` elements, `Map<_, Float>` values, and class `Float` fields
(both at construction and later reassignment) had the same underlying gap —
also fixed, immediately after M23 (see ADR #21): `let xs: Array<Float> =
[1, 2, 3]` really holds `[1.0, 2.0, 3.0]`, not a mix of Int/Float values.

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

## Enums & pattern matching (M13)

`enum Shape { Circle(Float), Square(Float), Empty }` — user-defined sum
types with positional (tuple-style), payload-carrying variants, or a
bare payload-less variant. Chosen over other spellings specifically
because it's the single most-adopted convention across mainstream
languages (Rust, Swift, TypeScript, Kotlin) — see
[decisions.md](../docs/decisions.md) ADR #11.

**Deliberate scope cuts:**

- **Non-generic.** `enum Box<T> { Full(T), Empty }` isn't legal —
  `_resolve_type` rejects type arguments on an enum name outright. This
  mirrors decisions.md's existing precedent for built-ins
  (`Array`/`Map`/`Result`/`Task`/`Option` are hardcoded, not migrated onto
  the M6b generics machinery either); revisit if a real need for generic
  user enums shows up once Phase B's `types.om` needs one.
- **Positional payloads only.** `Circle(Float)`, not `Circle { radius:
  Float }` — no named/struct-style variant fields in v1.
- **Recursive enums work.** `enum Tree { Leaf, Node(Int, Tree, Tree) }` is
  legal — enum *names* are registered (alongside class names, in the same
  early pass, so the two can also forward/mutually reference each other)
  before any variant's payload types are resolved.
- **One shared global namespace for variant constructors.** A
  payload-carrying variant becomes a callable in global scope with type
  `(fields...) -> EnumTypeRef(EnumName)` — `Circle(2.0)` type-checks
  through the exact same `CallExpr`/`FunctionType` path an ordinary
  function call does, zero special-casing needed. A payload-less variant
  (`Empty`) is bound directly as a value of the enum's own type, the same
  way `none` already is. The consequence: variant names, top-level
  function names, and each other all share one namespace and can't
  collide — declaring `def Circle(...)` after `enum Shape { Circle(Float)
  }` is a checked error ("'Circle' is already in use"), not silent
  shadowing. There's no qualified `Shape.Circle` spelling to disambiguate
  with, since Omni has no module/namespace system yet (see decisions.md
  ADR #12) — a real cost of the "one flat namespace" simplicity, accepted
  for v1 as a mainly-cosmetic one-in-practice-rare collision.

**`match` is a statement, not an expression**, in v1 — it doesn't yield a
value; each arm's body is executed for effect (typically ending in
`return` or a mutation). `match subject { case Variant(bindings) => ...
else => ... }`:

- The subject's type determines what a `case` pattern can name: an
  `EnumTypeRef`'s own variants, or — with no separate syntax needed —
  `Some`/`none` for an `OptionType` subject and `Ok`/`Err` for a
  `ResultType` subject. Each binding in a pattern (`case Circle(r)`) is
  typed from the matched variant's declared payload type(s) — `r: Float`
  inside that arm's own scope, nowhere else.
- **Exhaustiveness is checked.** A `match` that doesn't cover every one of
  the subject type's variants, and has no `else` arm, is a compile error
  naming exactly which variant(s) are missing — not a stretch goal cut
  from scope, but a core part of why this feature is meant to be
  beginner-friendly (the compiler tells you what you forgot, the same way
  Rust/Swift do). `else` reuses the *existing* keyword as the wildcard/
  default arm rather than introducing new wildcard punctuation (Rust's
  `_`).
- A `match` over a subject whose type is still `AnyType` (fully
  unannotated code) skips both the per-arm variant validation and the
  exhaustiveness check — consistent with `AnyType`'s role everywhere else
  in the checker as the gradual-typing escape hatch. At runtime this is
  the one way a `match` can fall through every arm with no `else`; that
  raises a plain runtime error rather than silently doing nothing.
- Diagnostics for pattern-level problems (unknown variant, wrong binding
  count, non-exhaustive) all report at the `match` statement's own
  position — `MatchArm`/`Pattern` nodes aren't separately position-
  tracked, consistent with the existing statement-level (not
  sub-expression-precise) diagnostic granularity — see "Diagnostic
  positions" below.

## Modules: `export` / `from...import` (M14)

Entirely parser-level (`parser.py`) — **zero changes to `types.py`/
`infer.py`/`interpreter.py`**. The type checker and interpreter only ever
see one flat `Program` of spliced-together `Stmt`s, exactly as before
M14; they never consult a declaration's `exported` field. See
[decisions.md](../docs/decisions.md) ADR #12.

- **`export`** marks a top-level `let`/`var`/`def`/`class`/`trait`/`enum`
  declaration's `exported: bool` field `True`. That's the *entire* effect
  — it doesn't change how the declaration type-checks, runs, or is
  visible to the rest of *this* file.
- **`from "./math.om" import add, subtract`** still splices the *whole*
  target file's declarations into the importing program, using the exact
  same textual-include machinery (and the same shared `import_stack`
  diamond-dedup) as plain `import "./math.om"` — see
  [10-self-hosting.md](./10-self-hosting.md) for that mechanism's
  original design. The one real difference: every name listed after
  `import` must be a declaration the target file marked `export`ed, or
  it's a parse error (`'X' is not exported from '...' `, or `'X' is not
  declared in '...'` if it doesn't exist at all there).
- **This means `from...import` does not actually hide anything.** A
  target file's *non*-exported declarations are still spliced in and
  still callable from the importing file's top-level scope — `export`
  only gates what you're allowed to *explicitly name* in a
  `from...import` line. Real per-symbol visibility enforcement (hiding a
  private helper from importers entirely) needs a real module/namespace
  system, which Omni still doesn't have — this is a deliberate, honest
  scope cut consistent with decisions.md's "textual include, not a real
  module system" framing, not an oversight. Read `from...import` as
  self-documenting and *checked* ("this is the public surface I depend
  on"), not as an enforced boundary.
- **One flat global namespace.** A payload-carrying `enum` variant (M13)
  already established the pattern of a declaration becoming an ordinary
  global name; `export`ed declarations follow the same rule — there's no
  qualified `math.add` spelling, so a function/variant/class named `add`
  in two different files that both end up spliced into the same program
  (via any combination of `import`/`from...import`) collide exactly the
  same way two same-named top-level functions in one file always would.
  Not new to M14 (plain `import` already had this property), but worth
  restating: it's the direct cost of "textual splice" being the whole
  mechanism.
- **Circular `from...import` between exactly two files** (each naming an
  export the other is still in the middle of parsing) is a parse error
  ("circular 'from' import...") rather than infinite recursion — tracked
  via a `parsing_stack` (files whose `parse_program()` call is currently
  in progress), separate from `import_stack` (files already fully
  spliced). A plain `import` cycle was already handled correctly before
  M14 (`import_stack`'s existing mark-before-recursing dedup); this adds
  the equivalent guard for the new `from...import` path specifically,
  since it — uniquely — needs to inspect a target's declarations even
  when that target is *already* fully spliced (to validate the requested
  names), which means re-parsing it independently of the splice-dedup
  decision.
- **No trailing comma** in a `from...import` name list — see
  [02-syntax-grammar.md](./02-syntax-grammar.md) for why (no closing
  delimiter to detect one against safely).
- **Package imports are reserved, not silently accepted.** `import http`
  (a bare, unquoted identifier) is a specific parse error ("package
  imports aren't supported yet") rather than either working or failing
  with a confusing "expected a string literal" message — forward-compat
  syntax space for the (not-yet-built, non-gating) package manager
  tracked in `docs/roadmap.md`.

## Sized integers (M17)

`Int8`/`Int16`/`Int32`/`Int64`/`UInt8`/`UInt16`/`UInt32`/`UInt64` —
`SizedIntType(bits, signed)` in `types.py`.

**`Int` is deliberately *not* an alias for `Int64`**, despite that being
the roadmap's original one-line sketch. Making them the same type would
mean overflow-checking *every* existing arithmetic operation in the
language (since `Int` is used everywhere today), a sweeping, high-risk
change to already-shipped, heavily-tested code, disproportionate to what
"sized integers" was actually meant to deliver: explicit-width types for
when you need them (FFI signatures — see M18 — systems code, matching an
external format's exact width). `Int` stays exactly what it always was:
Omni's ordinary, ergonomic, unsized default, with no width tracking and
no overflow checking, unaffected by this milestone.

**Type-erased at runtime — the same established pattern M6b's
user-defined generics already use.** A `SizedIntType` value is a plain
Python `int` underneath, identical in representation to a plain `Int`
value; zero `interpreter.py` changes were needed. This has one real,
honestly-documented consequence: **runtime arithmetic overflow is not
checked.** `let x: UInt8 = 200; let y: UInt8 = 100; println(x + y)`
prints `300`, not a panic — genuinely catching that would require sized
ints to carry their width at *runtime* (a new wrapped value
representation touched by arithmetic, comparison, and stringify alike),
a much larger change than this milestone's actual scope.

This is now the **one** place Omni's integer arithmetic is unchecked.
M39 made `+`, `-`, `*` and unary `-` on a plain `Int` panic on overflow
rather than wrap (see
[09-standard-library.md](./09-standard-library.md)); sized ints keep the
older behaviour because giving them the same rule needs the reference
interpreter to know static types at an arithmetic site, and it is handed
the AST with the checker's results discarded by design. It is also the
one corner where the two runtimes can still disagree — a `UInt64` above
`2**63-1` wraps natively and is refused by `omni run` — which is
recorded rather than hidden.

**`M40` is the milestone that closes both**, and it closes them together
because they need the same missing fact: sized-int *printing* is blocked
on the interpreter knowing static types for exactly the same reason
sized-int *overflow* is. `TypedProgram` already exists and the native
backend already consumes it. After M40, no Omni integer arithmetic is
unchecked and the two runtimes have no known disagreement left. See
`docs/roadmap.md` M40 and `docs/decisions.md` ADR #46.

What **is** checked, both statically:

- **An out-of-range integer literal assigned directly to a sized-int-typed
  `let`/`var`** — the one case where the actual value is known at compile
  time (`_check_literal_fits_sized_int`, called from `_check_LetStmt`/
  `_check_VarStmt`; handles a negated literal too, since `-100` parses as
  `UnaryExpr("-", IntLiteral(100))`, never a negative `IntLiteral`
  directly). `let x: Int8 = 300` is a compile-time error naming the exact
  range. Not wired into class-literal fields, call arguments, or `return`
  — a deliberate, narrower scope than "everywhere a value could flow into
  a sized-int slot," since those are individually less common than a
  direct `let`/`var` and adding the check to every one of them was
  judged not worth the extra surface for v1.
- **Two *different* sized types never implicitly mix in arithmetic** —
  `Int8 + Int16`, or `Int8 + Int`, or `Int8 * Float` are all compile-time
  errors (`numeric_result()` in `types.py` returns `None` for any
  sized-type mismatch, reusing the exact same "cannot add"/"expects
  numbers" error paths plain `Int`/`Float` mismatches already use — no
  new error strings needed there). No implicit widening/narrowing
  between distinct sized types, matching Rust's strictness.
- **Comparisons are more lenient than arithmetic on purpose**: a sized
  int compared against the *ordinary* unsized `Int` (`x < 0`, `x == 5` —
  a bare literal always synthesizes as plain `IntType`, with no
  surrounding context to push it into a sized type) is allowed, since a
  comparison's result is always `Bool` regardless of operand types — no
  result-type ambiguity to protect against, unlike arithmetic. Two
  *different* sized types still can't compare against each other.
- **`assignable()`**: a sized int always flows into a plain `Int`
  slot, and a plain `Int`-typed value (most commonly a literal) always
  flows into a sized-int slot — bidirectional, since they're
  representationally identical at runtime. This is also what makes `let
  x: Int8 = 5` possible at all: `5` synthesizes as plain `IntType`
  (`_synth_IntLiteral` doesn't know it's being assigned into an `Int8`
  slot), and it's this widening rule — not some literal-specific
  mechanism — that lets it through; the *range* check above is a
  separate, additional pass specifically for literals.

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

## Real encapsulation: `private` and `__init__` (M22)

Public by default, unchanged from every earlier milestone — everything
below is opt-in, and a class with no `private` field/method and no
`__init__` behaves exactly as it always has.

**`private` (class fields and methods).** Prefix a field or method
declared directly inside a `class { }` body:

```
class Player {
    private health: Int
    name: String

    def show() { print(self.health) }        // fine — inside Player
    def sameHealth(other: Player) -> Bool {
        return self.health == other.health   // fine — other is a Player too
    }
}
```

The boundary is **the class, not the instance** — matching Java, not a
looser "only via `self`" rule. A method can read a *different* instance
of the same class's private members (as `sameHealth` does above), but
no code outside `Player`'s own method bodies can. This is enforced
statically only, the same standard every other "real, not cosmetic"
guarantee in Omni already holds to (sized-integer overflow,
`compute(pure)`) — and it's exactly how Java's own `private` works too:
there's no runtime check there either.

`private` inside a `trait { }` body means something narrower (Java 9's
interface-private-method pattern): usable only from that trait's own
other default methods, never part of the public contract a conforming
class exposes:

```
trait Greeter {
    private def prefix() -> String { return "Hello, " }
    def greet(name: String) -> String { return self.prefix() + name }
}
```

Calling `.prefix()` on a `Greeter`-conforming instance from outside the
trait is a checked error (`.greet(...)` is the only thing that's public).

**No `protected`.** It means "visible to subclasses" everywhere it
exists in other languages, and Omni has no subclasses — composition
over inheritance is unchanged by any of this. Adding `protected` would
be borrowing a term with no real boundary behind it to encode.

**`__init__` constructors.** The only way to build an instance is
otherwise class-literal syntax (`Player { health: 100, name: "Aria" }`),
which needs every field supplied by name — a private field removes the
only way external code had to supply it. Defining `__init__` solves
this and, as a direct consequence, **disables class-literal
construction for that class from outside it** (one construction path,
not two that could quietly disagree):

```
class Player {
    private health: Int
    private name: String

    def __init__(name: String, health: Int) {
        self.name = name
        self.health = health
    }
}

let p = Player("Aria", 100)   // calls __init__
let bad = Player { name: "x", health: 1 }   // checked error from outside Player
```

Two things deliberately don't match Python's `__init__`, adapted to
Omni's own conventions instead of copied verbatim:
- **No explicit `self` parameter** — `self` is already implicit inside
  every Omni method body; `__init__` isn't special here.
- **Positional-only arguments** — matching every other call site in the
  language (there's no named-argument calling convention anywhere else
  to be inconsistent with).

**Definite assignment.** Making `__init__` actually safe (not Python's
version, which enforces nothing — a forgotten `self.x = ...` there just
means `x` doesn't exist until it's read and crashes) means every
declared field must be provably assigned on every path through
`__init__` before it returns — checked at compile time. This is
**conservative** (sound, not maximally precise), the same standard
Java's own definite-assignment rules hold to in their own edge cases:

- An `if`/`else` with both branches present contributes the
  *intersection* of what each branch assigns — unless a branch
  unconditionally `panic`s, `return`s, or `exit`s, in which case it's
  excluded from the intersection (it never falls through, so it needs
  nothing assigned).
- `while`/`for`/`match` bodies contribute **nothing** toward the
  assigned-set after them, even if a field is clearly assigned there in
  every practical run — proving a loop runs at least once, or that a
  `match` covers every case in a way that guarantees assignment, isn't
  attempted. Assign a placeholder before the loop, or restructure.

```
class Player {
    private health: Int
    def __init__(h: Int) {
        if h < 0 {
            panic("negative health")
        } else {
            self.health = h        // fine: the panic branch is excluded
        }
    }
}
```

`__init__` itself can only run via `Player(...)` construction syntax —
calling `self.__init__(...)` again later is a checked error (it isn't
merged into the class's ordinary method table at all).

## Nested classes (M22)

A `class { }` declared inside a function or method body now works (it
previously parsed but failed at type-check time with "unknown class" —
a real, pre-existing bug, not a designed scope cut). Two deliberate,
narrower limitations, both worth knowing:

- **Order-sensitive, not hoisted.** Unlike top-level classes (which can
  forward-reference each other regardless of declaration order), a
  nested class must be declared *before* it's used within its enclosing
  function — matching how the class actually becomes real at runtime
  (when its own statement executes), not before.
- **Flat, global namespace.** A nested class shares the same namespace
  top-level classes do — two same-named nested classes in unrelated
  functions collide, exactly like two top-level classes sharing a name
  already do.

These are "static nested classes" (no implicit reference to an
enclosing instance, unlike Java's non-static inner classes) — a
standalone, independently-constructed class that merely happens to be
name-scoped to where it's declared.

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
