"""Phase C — the LLVM native-codegen backend.

**What is left here after D2d's cleanup is the half that was never
analysis**: libc declarations, string constants and the ARC header,
entry-block allocas, the `_stringify_*` formatters that make a native
program's output match `omni run` byte for byte, and the container
runtime shared with `llvm_runtime.py`. `llvm_from_ir.IRToLLVM`
subclasses `LLVMCodegen` and inherits all of it.

The other half — the AST tree walk that *decided* things (an
expression's type via `_static_type_of`, which variable a name referred
to, where a scope ended and what it owned, where a retain or release
belonged) — is **deleted**. Those questions are answered in
`ir/lower.py` now and written down in OmniIR. 1,672 lines went, along
with `compile_program`, `_static_type_of` and the `via_ir` switch.

Two things had kept it alive: it was the other half of the differential
harness, and ~115 tests asserted on the LLVM text it returned. Both were
answered rather than waived — the tests were migrated one at a time onto
the shipping path (the real bar, a native binary diffed against
`omni run`, never depended on the tree walk), and the tree walk's own
last-measured behaviour was a 23,200-object leak on `word_frequency`
that the shipping path does not have. Keeping a second, leakier backend
as a *correctness* oracle was backwards.

**It was not deleted quietly.** Routing the tests through the shipping
path found a soundness hole first: the "must return a value on every
path" rule lived only in the tree walk, so when D2d switched backends
`def f(x: Int) -> Int { if x > 0 { return 1 } }` began compiling to a
fall-through marked `unreachable` — undefined behaviour. It is now a
rule of the *language*, in `infer.py`, where `omni run` and `omni build`
both see it. Four diagnostics that had silently degraded to "'Any'
can't be lowered yet" were restored to naming what is actually wrong.

The history below is kept as written: it is the record of how each layer
was checkpointed, and the reasoning does not stop being true because the
tree walk that occasioned it is gone.

Milestones M19 onward lowered Omni's AST (the same `ast_nodes.py` tree
`Parser.parse_program()` and `TypeChecker.check_program()` produce and
validate) to an LLVM module via `llvmlite`'s real IR-builder/verifier
API, structured the same way `interpreter.py`/`infer.py` are: a
tree-walk over that AST, building LLVM IR instead of evaluating or
type-checking.

Each milestone adds one real layer, the same "smallest checkpointable
step" discipline every Phase A/B milestone held to — never all of
arithmetic + control flow + functions + classes at once. Anything
outside the currently-supported subset raises `LLVMCodegenError` naming
the unsupported construct, rather than silently mishandling it — the
same "fail clearly, not silently" standard `compiler/omnic/
{types,codegen}.om` already hold themselves to in Phase B.

- **M19**: string literals + `print`/`println` (-> libc `puts`). The
  checkpoint: `examples/01_hello.om` compiles to a native binary whose
  output matches `omni run`'s exactly.
- **M20**: `let`/`var` (stack-`alloca`-based — both get one, uniformly;
  LLVM's own `mem2reg`-family passes, already enabled via
  `compile_to_object`'s `opt=2`, clean this up in the emitted machine
  code regardless), Int (`i64`) and Bool (`i1`) arithmetic/comparison/
  logical operators (`+ - * % < > <= >= == != && ||` — real short-circuit
  evaluation for `&&`/`||` via basic blocks + `phi`, not eager `and`/
  `or`), and `print`/`println` of Int/Bool values (Int via `printf`
  with libc; Bool via a `select` between "true"/"false" string
  constants). `/` was deliberately excluded at the time (see NOTE
  below — resolved by the stabilization pass's S4); Float was
  deliberately excluded entirely at the time (see NOTE below —
  arithmetic/comparisons resolved by the stabilization pass's S6a;
  printing still isn't, until S6b); `if`/`while`/functions/classes are
  all separate future milestones.
- **M21**: `if`/`else`/`else if` (`else_block: Block | IfStmt | None` —
  `else if` is already a nested `IfStmt`, so lowering it recursively
  falls out for free) and `while` with `break`/`continue` (a small
  stack of `(continue_target, break_target)` block pairs, pushed/popped
  per loop, so nested loops target the right one). Every "bridge to the
  next block" branch checks `builder.block.is_terminated` first (an
  `if`/`while` body can end early via `break`/`continue`, and an LLVM
  basic block can have only one terminator — see `_lower_block`).
  `and`/`or`/`in` (freshly landed in Phase A) need no codegen work
  here: `and`/`or` already lower identically to `&&`/`||` (this module
  dispatches on `expr.op`, not the source spelling); `in` needs
  array/string runtime representations this backend doesn't have yet.
  `for` and functions are still separate future milestones.
- **Stabilization pass, S3**: closed the block-scoping gap M20/M21 left
  open — `self._vars`, a single flat dict, let a `let`/`var` declared
  inside an `if`/`while` body stay visible after the block ended,
  disagreeing with the type checker's own scoping. Replaced with a real
  scope chain (`self._scopes: list[dict[str, ir.AllocaInstr]]`), pushed
  in `_lower_block` for every `{ ... }` and popped on exit (including
  early exit via `break`/`continue`/`return`), looked up innermost-to-
  outermost via `_lookup_var` — mirroring `infer.py`'s own `TypeEnv`.
- **Stabilization pass, S4**: `interpreter.py` now performs real
  C/Rust/Java-style truncating Int/Int division and modulo (see ADR
  #19) instead of the old, unsound Python real-division-for-`/`/
  floor-modulo-for-`%` behavior — which is exactly LLVM's own
  `sdiv`/`srem` convention, so `/` is no longer excluded here (see the
  old NOTE below, now historical) and `_ARITH_OPS` maps `/` to `sdiv`
  directly, same as `%` already mapped to `srem`.
- **Stabilization pass, S6a**: Float landed — literals (`ir.Constant
  (_F64, ...)`), variables (`alloca double`, needing no changes to
  `_lower_let_or_var`/the S3 scope chain, already generic over `value
  .type`), arithmetic (`fadd`/`fsub`/`fmul`/`fdiv`, real division
  always — unrelated to S4's Int-only truncating `/`), and ordered
  comparisons (`fcmp_ordered`, not `icmp_signed`). A mixed Int/Float
  operand widens the Int side via `sitofp`, matching `numeric_result()`
  's Int-widens-to-Float rule. `%` on two Floats is still explicitly
  unsupported (no `frem` yet — a narrow, named scope cut, not an
  oversight). Float *printing* is a separate follow-up, S6b — see the
  old NOTE below, still accurate until then.
- **Stabilization pass, S6b**: Float printing landed — `_print_float`
  picks `%f` or `%e` based on the value's own magnitude (matching
  Python's fixed/scientific threshold, not `%g`'s own precision-driven
  one — see the NOTE below, now historical), then searches increasing
  precision via new `snprintf`/`strtod` externs until the formatted
  string round-trips exactly, appending `.0` when the result has none
  of `.`/`e`/`E`/`n`/`i` (the last two catching `nan`/`inf`/`-inf`,
  which print bare — verified their lowercase spelling matches
  Python's on this platform's libc). Verified against a broad,
  diverse value spread (fixed/scientific boundaries, an irrational
  quotient needing all 17 significant digits, whole numbers, `0.0`,
  `-0.0`, `inf`/`nan`) as a real compiled binary, byte-for-byte
  identical to both Python's own `str(float)` and `omni run` on the
  same source.
- **M23**: user-defined functions + recursion. Two-pass compilation —
  every top-level `FunctionDecl`'s signature is declared first
  (`_declare_function`, populating `self._functions`), *then* every
  body is defined (`_define_function`), so forward references and
  self-/mutual recursion need no special handling: by the time any
  body is lowered, every function it might call already has a real
  `ir.Function` to call. `main` itself compiles last, from whatever
  top-level statements aren't `FunctionDecl`s — a function declaration
  is a hoisted definition, not a statement `main` executes, matching
  how Phase A's own interpreter/type-checker already treat top-level
  `def`. Parameters get their own `alloca` (mutable in Omni — no
  let/var distinction for params — so a later reassignment inside the
  body works, same as `let`/`var`), bound into a *fresh* top-level
  scope per function — the natural evolution of S3's real scope chain,
  superseding the originally-planned "reset a flat dict" approach that
  predated S3. A value-returning function must provably return on
  every path (`self.builder.block.is_terminated` checked once at the
  end of `_define_function` — free, reusing the same tracking `_lower_if`
  /`_lower_while` already maintain); the interpreter is more permissive
  here (falls through to `nil` — confirmed empirically, not assumed,
  during this milestone's planning), a deliberate, documented
  divergence, the same shape as `Int`'s `i64` width or the historical
  `/`-exclusion above. A void function (no `->`) gets an implicit
  `ret void` if it falls through, mirroring `main`'s own long-standing
  "implicit `ret 0`" pattern. Only `Int`/`Bool`/`Float` params/returns
  were supported at the time (`_resolve_value_type`, then still named
  `_resolve_scalar_type` — see M24a below); `async def`, generic
  (`<T>`) functions, and nested (inner) function declarations all
  raise `LLVMCodegenError` cleanly — nested functions in particular
  need real closure-capture semantics this backend has no story for
  yet, a distinct future milestone, not an oversight. `compute(...)`
  modifiers are ignored entirely (zero codegen effect), matching every
  other construct's handling of them project-wide.
- **M24a**: `String` landed as a real, general value — previously it
  could only appear as a *direct literal argument to `print`/
  `println`*, special-cased before general expression lowering ever
  ran. The underlying representation was already right (a literal
  already lowered to an `i8*` into a global constant via
  `_string_constant`); the gap was that nothing else routed through
  it. Added a general `StringLiteral` case to `_lower_expr`, so a
  String literal is now an ordinary value usable in `let`/`var`,
  function params/returns/recursion, anywhere — `print`'s old inline
  special case was removed as redundant, not kept alongside the new
  general path. `_resolve_scalar_type`/`_LLVM_SCALAR_TYPES` were
  renamed to `_resolve_value_type`/`_LLVM_VALUE_TYPES` (a pointer
  isn't a "scalar" in the numeric sense — fixed the naming now rather
  than compounding it once Array/Map join this table later). `+`
  concatenates via new `malloc`/`strcpy`/`strcat` externs (result
  length isn't known at compile time); `==`/`!=` compare via a new
  `strcmp` extern, not `icmp eq i8*, i8*` (which would compare
  addresses, not the interpreter's actual structural equality).
  **Deliberate, named scope cut**: concatenation's `malloc`'d buffer is
  never freed — real memory management for heap-allocated Strings
  needs a real ownership story, deferred until Classes/ARC land in
  this backend (a distinct future milestone), not silently assumed
  away. String interpolation (`"${expr}"`) is a separate follow-up,
  M24b — building a String from a mix of literal and interpolated
  parts needs each non-String part *stringified* first (reusing/
  generalizing `_print_int`/`_print_bool`/`_print_float`'s existing
  "format into a buffer" logic) before concatenating, genuinely new
  machinery, not folded into M24a where it'd be rushed.
- **M24b**: string interpolation landed. `_print_int`/`_print_bool`/
  `_print_float` were each split into a thin "print" wrapper plus a
  new `_stringify_int`/`_stringify_bool`/`_stringify_float` that
  returns the formatted `i8*` buffer instead of calling `puts`/
  `printf` directly — `_stringify_float` in particular reuses the
  *entire* existing round-trip-search machinery unchanged, just
  returning `buf` where the old code called `puts(buf)`. A new
  `_lower_interpolated_string` walks `InterpolatedStringExpr`'s
  alternating literal/expression parts, stringifying each non-String
  part via a new `_stringify_value` dispatcher (by LLVM type — `_I64`/
  `_I1`/`_F64`/`_I8_PTR`) and folding every part together left-to-right
  through a new shared `_concat_strings` (extracted from M24a's `+`,
  which now calls it too, rather than duplicating the concatenation
  logic). Same M24a scope cut applies to each intermediate buffer here.
- **Stress-testing pass (post-M24)**: two real bugs found and fixed by
  actually compiling real programs, not by guessing at edge cases.
  (1) A directly-top-level `let`/`var` with a literal initializer is
  now promoted to a real LLVM global (`_declare_globals`, run before
  any function body is defined) instead of always becoming a `main`-
  local `alloca` — a function referencing a top-level variable used to
  raise "doesn't support this use of X yet" unconditionally, even
  though this is ordinary Omni semantics (every top-level function's
  closure is the global environment, confirmed against
  interpreter.py). `_lookup_var` now falls back to `self._globals`
  after exhausting local scopes; `_lower_let_or_var` skips re-
  declaring a statement already promoted (checked by the *exact
  statement object*, `id(stmt)`, not by name — so a nested
  declaration that merely reuses a global's name still gets its own
  real local shadow, not a silent no-op). A non-literal top-level
  initializer referenced by a function is a narrower, still-open,
  honestly-scoped remainder of this gap, not silently assumed away.
  (2) `_lower_if` always created a `merge_block`; when both the `then`
  and `else` branches terminate (e.g. both `return`), nothing ever
  branches into it, leaving it empty — and an empty block isn't itself
  "terminated," even though it's genuinely unreachable dead code, not
  a real fall-through path. A value-returning function ending in a
  fully-covered `if`/`else if`/`else` chain was wrongly rejected as
  "doesn't return on every path." Fixed by emitting `unreachable` (a
  real LLVM terminator) into `merge_block` exactly when there's an
  `else` and both branches terminated — recurses correctly through
  arbitrarily deep `else if` chains, since a nested `_lower_if` call
  already leaves its own merge block terminated the same way.
- **M24c**: unary operators — `-x` (`neg`/`fneg`) and `!x` (`not_`).
  Absent until now, which is why every negative number across this
  repo's own tests and examples was written `0 - x`, and why
  `examples/14` couldn't compile at all (`!validate(n)`). A `-`
  applied directly to a numeric literal is constant-folded in
  `_constant_initializer`, so `let x = -5` — which parses as a
  `UnaryExpr` wrapping a *positive* literal, the lexer having no
  negative-number token — doesn't silently lose its global promotion.
  `exit(code)` landed alongside it, mapping onto libc's own `exit`
  (declared `noreturn`); the checkpoint was `examples/14` compiling and
  matching `omni run` on stdout *and* exit code.
- **M25**: `Array<T>`, `Map<K, V>`, and `for`. The generated-IR
  helpers all live in the new `llvm_runtime.py` (see its docstring for
  the layering and for the builder save/restore rule every helper has
  to obey); this module keeps only the AST-to-IR lowering.
  * `Array<T>` is `%Array.<T>* = { i64 len, i64 cap, T* data }`, one
    monomorphized struct per element type — elements stored unboxed
    and contiguous, Rust's own `Vec<T>` layout, not Python's
    list-of-pointers. A pointer handle gives the reference semantics
    the interpreter already has (`var b = a` aliases). Recursive, so
    `Array<Array<Int>>` falls out of `_resolve_value_type` for free.
  * `Map<K, V>` is a real insertion-ordered hash table (compact
    ordered `entries` array + open-addressed linear-probed index
    table, CPython-dict/Swift-Dictionary shape), not a linear-scan
    association list: O(1) average lookup *and* the exact iteration
    order the reference interpreter's dicts have. Chosen deliberately
    per this project's standing "pick the faster, safer design"
    directive, even though it is the larger build.
  * Indexing is **bounds-checked** on both reads and writes, and a
    missing Map key panics — being safe out of the box is the point,
    and the checks cost a predicted branch LLVM's own optimizer hoists
    out of loops where it can. Every runtime failure routes through
    `omni.panic`, whose message is built with `build_message` so it
    matches `interpreter.py`'s wording exactly: native *stderr* and
    exit code are diffable against `omni run`, not just stdout.
  * `for` covers `0..n` ranges (end-exclusive, matching
    `_eval_RangeExpr`'s `range(start, end)`), Arrays, and Maps (which
    iterate their keys). An array's length is re-read each iteration,
    matching how CPython's list iterator behaves when the body pushes.
  * `_declare_globals` now promotes *every* directly-top-level
    `let`/`var`, not just constant-initialized ones: a non-constant
    initializer gets a zero-initialized global plus its real store
    emitted in `main`, closing the gap the post-M24 stress-testing
    pass named and left open above. `_static_type_of` works out the
    global's type without lowering it, and is deliberately partial —
    anything it can't type simply isn't promoted, so being
    conservative costs coverage, never correctness.
  * String gained the container operations it was still missing:
    `len(s)`, `s[i]` (a length-1 String — Omni has no Char type), and
    `sub in s` (substring matching via `strstr`, the one case where
    `in` isn't element-wise equality).
  * Checkpoint: `examples/04_collections.om` compiles and matches its
    `.expected` file byte for byte. Native example coverage went from
    3 of 18 to 7 of 18; the remaining 11 all need classes, enums,
    generics, async, FFI, or `Any` — later milestones, each already
    sequenced.
  * Deliberate, named scope cuts: containers are `malloc`'d and never
    freed (the same cut M24a took for concatenated strings, resolved
    at M26 when Classes/ARC gives this backend an ownership story);
    `==` on two containers is *rejected* rather than lowered to a
    pointer compare, which would silently answer a different question
    than the interpreter's structural `equals`; `Array<Any>` needs a
    boxed dynamic value and belongs with generics; `map`/`filter`/
    `reduce` need function values and belong with closures.

- **M26a**: classes, traits, methods, and constructors. A class is
  `%Class.<Name>*` — a pointer to its heap-allocated field struct,
  which is what gives instances the reference semantics spec/05
  requires (`var b = a` names the same instance). Classes and traits
  are hoisted into one flat namespace by `_collect_declarations`,
  including classes nested inside a function body, matching
  `interpreter.py`'s own hoisting. Identified struct types are created
  opaque first and their bodies filled in afterwards, so a field may
  name another class, or its own class (the field is a pointer, so
  that is finite).

  **Method dispatch is fully static** — own method first, then the
  conformed trait's default, resolved at compile time by
  `_resolve_method` (mirroring the interpreter's). Omni composes rather
  than inherits, so there is no subtype whose method could override at
  runtime: every call lowers to a *direct* call and this backend needs
  no vtable at all. A trait default is compiled once per conforming
  class, since `self` has a concrete type there — monomorphization, not
  shared generic code.

  `__init__`'s LLVM signature returns the instance it initialized, so
  `Player(...)` is one call at the use site; a bare early `return`
  inside a constructor therefore has to hand back `self` rather than
  emit `ret void`. `==` on instances is **structural**, generated
  field-by-field per class and recursing into instance-typed fields —
  never a pointer comparison, which `examples/05` would catch
  immediately. `private` needs no codegen work: the type checker
  already enforces the boundary.

  Checkpoints: `examples/05_classes_and_traits.om` and
  `examples/17_encapsulation.om` both compile and match their
  `.expected` files byte for byte. Native example coverage: 7 of 18 ->
  **9 of 18**. Deliberately deferred: generic classes (need
  monomorphization driven by real call sites), `weak`/`unowned` fields
  (need `Option<T>` in this backend first), and ARC — see below.

- **M26b**: real ARC — reference counting and deallocation. Every
  managed heap object (class instance, Array, Map) is allocated by
  `omni.alloc`, which places an `%omni.Header = { i64 refcount,
  void (i8*)* destroy }` immediately *behind* the payload and returns a
  pointer to the payload itself. Putting the header behind rather than
  in front is what made this tractable: every pointer type, every
  `getelementptr` field index, and every libc call keeps working
  untouched, and `%Class.Point` stays exactly the user's own fields.

  `omni.retain`/`omni.release` are type-erased (`i8*`), so the whole
  program shares one pair; all per-type knowledge lives in the header's
  `destroy` pointer — a minimal vtable-for-destruction, and the only
  dynamic dispatch reference counting needs. A class of scalars shares
  `omni.destroy.noop` rather than getting an empty destructor.

  The ownership convention is the simple, provably-correct one, before
  any optimisation: **producers hand back +1** (class/array/map
  literals, constructor calls, function/method results, `pop`,
  `keys`/`values`); **loads hand back +0** (identifier, field, index,
  map get); **every store into a slot retains**, taking the new value
  *before* releasing the old so `x = x` is safe; **every statement
  releases the temporaries it produced** (which is what reclaims
  `println(Point { x: 1, y: 1 })`); **scope exit releases every slot**,
  and nulls it, so a loop body reusing the same slot can't release the
  same value twice; and **`return` hands back at +1**, retaining first
  if the value was borrowed. Arguments are caller-owned, so a callee
  simply retains its parameters into its own slots — no special case.
  `__init__` is the one exception: the caller *transfers* the freshly
  allocated instance's +1 into it and the constructor returns that same
  reference, so its `self` slot is neither retained nor released.

  Refcount updates are **non-atomic** — safe and fastest here, since
  this backend is single-threaded (`async def` and `spawn` are both
  rejected outright). ADR #16 requires them to become atomic before
  native threads exist; routing every change through exactly two
  functions is what keeps that a two-line change. See ADR #29 and
  docs/roadmap.md, where it is recorded as a blocking prerequisite.

  **A pre-existing bug had to be fixed first**: `alloca` was emitted
  into whatever block was being lowered, so one inside a loop body
  allocated a fresh stack slot per iteration. A plain
  `while i < 2000000 { let x = i * 2 ... }` — no classes, no containers
  — segfaulted. Every function now gets an alloca-only `entry` block
  branching into `body` (see `_begin_function_body`), which is standard
  LLVM practice and also what lets mem2reg promote those slots.

  Verified by the only checks that can actually prove this: macOS
  `leaks` reporting **zero** leaked instances/arrays/maps across every
  example and stress program; AddressSanitizer finding no double-free
  or use-after-free; and peak RSS staying flat (614KB -> 676KB) when the
  allocation count grows tenfold.

- **M26b-2 — Strings join the header model.** The last unmanaged heap
  type, and until now the only thing `leaks` still reported anywhere: a
  concatenated or interpolated buffer was `malloc`'d and never freed.

  A String is still exactly one `i8*` at NUL-terminated bytes; what
  changed is that those bytes now always sit immediately after an
  `%omni.Header`, whether they came from `omni.alloc`
  (`RuntimeHelpers.string_alloc`) or from a literal global, which is
  emitted as `{ %omni.Header, [N x i8] }` with the value handed to the
  program pointing at field 1. Every `strlen`, `strcmp`, `strstr`,
  `puts` and `printf("%s")` in this file works on it untouched, which is
  what kept the change contained.

  Literals are born with `IMMORTAL_REFCOUNT` (2^62) rather than a
  checked immortal flag, so retain and release stay branch-free for
  every type — a literal simply cannot be counted down to zero. The
  trade is that literal globals are writable rather than `constant`;
  see `IMMORTAL_REFCOUNT` in llvm_runtime.py for when that should be
  revisited.

  `is_managed` gaining one clause is most of the milestone: the
  container runtime already asked it about element and key/value types,
  so `Array<String>` and `Map<String, V>` retain and release their
  contents with no string-specific path anywhere. What needed writing
  by hand was the string *builders* — `fold_strings` releasing each
  intermediate in `_concat_strings`, `array_str`, `map_str`,
  `repr_value` and `build_message`, each of which abandoned one buffer
  per element it rendered.

  Measured: peak RSS on the string-heavy benchmark fell 68% (1,816KB ->
  576KB) and `leaks` reports zero bytes on both stress programs, all
  nine natively-compiling examples, and both lowering paths.

NOTE — reference *cycles* are not collected, exactly as spec/04
describes: pure refcounting cannot reclaim them. `weak`/`unowned` are
the answer, and M29 landed the `Option<T>` they were blocked on. They
are now **rejected at lowering** rather than silently compiled as strong
fields, which is what they had been doing — see ADR #40, and
docs/roadmap.md M30 for the design that removes the rejection. Until
then a cycle leaks, the same as the reference interpreter, which only
ever detected them.

NOTE — `Int`'s width, a real, documented divergence from the reference
interpreter: `spec/03-types-and-inference.md` (M17) is explicit that
Omni's `Int` is *not* `Int64` — it's the interpreter's unsized,
arbitrary-precision-Python-int-backed default, with no overflow
checking. Native code has no arbitrary-precision integer type without a
bignum runtime library (real, further-out scope). `Int` maps to LLVM's
`i64` here — the practical, conventional choice (matches what Swift's
`Int` actually does at runtime) — which is correct for every value any
current milestone's checkpoint program produces, but is a real gap
versus the interpreter for values beyond `i64`'s range that doesn't
exist there today.

NOTE — division and modulo (HISTORICAL — resolved by the stabilization
pass's S4, see ADR #19): `/` used to be excluded entirely because
`interpreter.py` performed real Python true (float) division for
`Int / Int` despite the static checker calling the result `Int`, and
`%`'s negative-operand sign convention disagreed with LLVM's `srem`
(Python's `%` floors; `srem` truncates toward zero). `interpreter.py`
now performs real truncating division/modulo for Int/Int — matching
`sdiv`/`srem` exactly — so both operators are fully supported here with
no remaining sign-convention or division-semantics mismatch.

NOTE — Float print formatting (HISTORICAL — resolved by the
stabilization pass's S6b, see ADR #19 and `_print_float`'s own
docstring): matching Python's `str()` needed more than a bigger
`printf("%.Ng", ...)` — `%g`'s fixed-vs-scientific choice is driven by
precision vs. exponent, not by the value's actual magnitude the way
Python's own repr is (verified empirically: `%g` at low precision
renders `100.0` as `"1e+02"`, which round-trips but isn't what Python
prints). `_print_float` instead picks `%f` or `%e` based on the
value's own magnitude (matching Python's fixed/scientific threshold),
then searches increasing precision via `snprintf` + `strtod` round-trip
comparison until the shortest exact match — the same "search until a
real round-trip check succeeds" idea as the `%g` attempt, just with a
magnitude-correct format choice made first.

Toolchain: `llvmlite` (a Python package that statically bundles a
specific, pinned LLVM version) rather than hand-written textual IR
shelled out to whatever `clang` happens to be on the host's PATH — the
latter is real version-skew risk (different LLVM majors can disagree
on IR/target-datalayout details) explicitly rejected during M19's
planning. See spec/CHANGELOG.md's M19/M20 entries and docs/roadmap.md's
"Toolchain distribution" section for the full tooling story, including
why a system linker (`cc`) is still needed for the final link step even
though `llvmlite` owns IR generation and optimization end to end.
"""

from __future__ import annotations

import os

import llvmlite.binding as llvm_binding
from llvmlite import ir

from .ast_nodes import (
    ArrayLiteral,
    AssignExpr,
    BinaryExpr,
    Block,
    BoolLiteral,
    BreakStmt,
    CallExpr,
    ClassDecl,
    ClassLiteral,
    ContinueStmt,
    Expr,
    ExprStmt,
    FloatLiteral,
    ForStmt,
    FunctionDecl,
    Identifier,
    IfStmt,
    IndexExpr,
    InterpolatedStringExpr,
    IntLiteral,
    LetStmt,
    MapLiteral,
    MemberExpr,
    Program,
    RangeExpr,
    ReturnStmt,
    StringLiteral,
    Stmt,
    TraitDecl,
    TypeExpr,
    UnaryExpr,
    VarStmt,
    WhileStmt,
)
from .resolve import display_name
from .llvm_runtime import (  # noqa: F401  (LLVMCodegenError is re-exported)
    _MIN_ARRAY_CAPACITY,
    declare_c,
    _F64,
    _I1,
    _I8,
    _I8_PTR,
    _I32,
    _I64,
    IMMORTAL_REFCOUNT,
    IS_WINDOWS,
    LLVMCodegenError,
    RuntimeHelpers,
)

_PRINT_BUILTINS = ("print", "println")

# M25 — stdlib container free functions, mapped to their arity (Omni
# has no `arr.push(x)` method syntax; dot dispatch exists only for
# user-defined classes).
_CONTAINER_BUILTINS = {
    "len": 1,
    "push": 2,
    "pop": 1,
    "has": 2,
    "keys": 1,
    "values": 1,
    "remove": 2,
}

_ARITH_OPS = {"+": "add", "-": "sub", "*": "mul", "/": "sdiv", "%": "srem"}
_FLOAT_ARITH_OPS = {"+": "fadd", "-": "fsub", "*": "fmul", "/": "fdiv"}
_FLOAT_ORDER_OPS = {"<": "olt", ">": "ogt", "<=": "ole", ">=": "oge"}
_FLOAT_EQ_OPS = {"==": "oeq", "!=": "one"}
_ORDER_OPS = frozenset({"<", ">", "<=", ">="})
_EQ_OPS = frozenset({"==", "!="})

# S6b (Float printing) — see LLVMCodegen._print_float. `%f`'s precision
# means digits *after* the decimal point, not significant digits: the
# smallest fixed-range magnitude is 1e-4 (4 leading zeros after the
# point), and a double never needs more than 17 significant digits to
# round-trip, so 4 + 17 = 21 is the real worst case for `%f` mode — 25
# leaves deliberate headroom above that exact number, not a guess.
# `_FLOAT_BUF_SIZE` (40) covers the longest realistic rendered output
# (worst case is a ~21-digit fixed-notation value, plus sign/decimal
# point/null terminator) with room to spare.
_FLOAT_BUF_SIZE = 40
_FLOAT_FORMAT_MAX_PRECISION = 25

# The only param/return/variable types this backend can represent so
# far (M23 added Int/Bool/Float; M24 adds String, represented as a raw
# `i8*` null-terminated C string — see _lower_expr's StringLiteral
# case and _string_constant). Array/Map/class/generic types are all
# rejected with a clear LLVMCodegenError via _resolve_value_type,
# matching every other "not yet supported" construct in this module.
# Named "value" types, not "scalar" types, since a String/`i8*` isn't
# a scalar in the numeric sense — kept accurate now rather than
# compounding the misnomer once Array/Map join this table later.
_LLVM_VALUE_TYPES = {"Int": _I64, "Bool": _I1, "Float": _F64, "String": _I8_PTR}


def target_triple() -> str:
    """The host, which is always the target.

    On Windows LLVM reports the MSVC environment, whose objects expect
    Visual Studio's libraries. Omni links against mingw-w64, which can
    be redistributed inside the installer and Visual Studio's cannot, so
    the environment is named explicitly.
    """
    return llvm_binding.get_process_triple().replace("-windows-msvc", "-windows-gnu")


#: How the unit being emitted will be linked. ADR #84.
#:
#: `"whole"` is today's compiler and stays the default: one object
#: holding the flattened program, where every symbol the program does
#: not export is `private`/`internal`. That is not merely habit -- it
#: is what lets LLVM internalize and inline them, so separate
#: compilation must not take it away from builds that do not need it.
#:
#: The other two split one program across objects, and differ only in
#: who *owns* process-wide runtime state. There is one stdin, one
#: scheduler and one set of counters per process, so exactly one object
#: defines them and the rest declare them:
#:
#:   "entry"  -- the entry module's object. Defines runtime state.
#:   "import"  -- any other module's object. Declares it, defines none.
#:
#: The rule behind the split, for the next symbol that appears: a
#: symbol is promoted unless it is pure code or immortal data.
#: Duplicating code costs bytes; duplicating state is a bug that links
#: cleanly and says nothing.
UNIT_ROLES = ("whole", "entry", "import")


class LLVMCodegen:
    def __init__(
        self,
        module_name: str = "omni_module",
        instrument: bool = False,
        unit_role: str = "whole",
    ) -> None:
        if unit_role not in UNIT_ROLES:
            raise LLVMCodegenError(
                f"unknown unit role {unit_role!r}; expected one of {', '.join(UNIT_ROLES)}"
            )
        #: See `UNIT_ROLES`. Read through the `_*_linkage` helpers and
        #: `defines_runtime_state` rather than compared directly, so a
        #: fourth role does not mean auditing every site again.
        self.unit_role = unit_role
        # D1 — when set, the runtime bumps dynamic counters for
        # allocations, retains, releases and bounds checks, and `main`
        # reports them on *stderr* at exit (stderr so an instrumented
        # binary's stdout still diffs byte-for-byte against `omni run`).
        # Off by default: an ordinary build emits none of it.
        self.instrument = instrument
        # Its own `ir.Context`, not llvmlite's process-global default:
        # identified struct types (`%Array.i64`, …) are interned *per
        # context*, so two LLVMCodegen instances in one process would
        # otherwise collide on the second one's `set_body`.
        self.module = ir.Module(name=module_name, context=ir.Context())
        self.module.triple = target_triple()
        self._puts_fn: ir.Function | None = None
        self._printf_fn: ir.Function | None = None
        # M24c — `exit(code)`; see _lower_exit_call.
        self._exit_fn: ir.Function | None = None
        # M25 (heap containers) externs — see llvm_runtime.py.
        self._realloc_fn: ir.Function | None = None
        self._free_fn: ir.Function | None = None
        self._write_fn: ir.Function | None = None
        # M25 — the generated-IR container runtime (Array/Map helpers).
        self.runtime = RuntimeHelpers(self)
        # S6b (Float print formatting) externs — see _print_float.
        self._snprintf_fn: ir.Function | None = None
        self._strtod_fn: ir.Function | None = None
        self._strpbrk_fn: ir.Function | None = None
        self._strlen_fn: ir.Function | None = None
        self._fabs_fn: ir.Function | None = None
        # M24a (String concatenation/comparison) externs — see
        # _lower_string_binary.
        self._malloc_fn: ir.Function | None = None
        self._strcpy_fn: ir.Function | None = None
        self._strcmp_fn: ir.Function | None = None
        self._strstr_fn: ir.Function | None = None
        # M33 (the String library) externs. Every one of these is a
        # *reader*: none allocates and none mutates its argument, which
        # is the line the milestone draws — `strtok` and `strdup` are
        # deliberately absent, because a buffer allocated by libc has no
        # Omni header and is exactly the leak M26b-2 closed. Allocation
        # goes through `runtime.string_alloc`, always.
        self._memcpy_fn: ir.Function | None = None
        self._memcmp_fn: ir.Function | None = None
        self._string_constants: dict[str, ir.GlobalVariable] = {}
        self._string_counter = 0
        self.builder: ir.IRBuilder | None = None
        # The LLVM return type of whichever function body is currently
        # being defined — `_lower_return` checks/coerces against this.
        # `None` while defining `main` (top-level code can't contain a
        # `return` at all — the type checker already rules this out).
        self._current_return_type: ir.Type | None = None
        # A real, previously-undiscovered gap, found by stress-testing:
        # a function referencing a top-level `let`/`var` (ordinary Omni
        # semantics — every top-level function's closure is the global
        # environment, confirmed against interpreter.py) used to raise
        # "doesn't support this use of X yet," since M23's fresh
        # per-function scope had no way to see anything outside a
        # function's own params/locals. See _declare_globals.
        self._globals: dict[str, ir.GlobalVariable] = {}
        # Tracks *which exact statement objects* (`id(stmt)`, not just
        # names) were promoted to globals, so `_lower_let_or_var` can
        # correctly tell "this is the promoted top-level declaration
        # itself, already initialized" apart from "this is a nested
        # `let`/`var` that merely happens to reuse a global's name" (a
        # legitimate shadowing declaration, which must still get its
        # own real local alloca, not be silently skipped).
        self._promoted_global_stmts: set[int] = set()
        # The promoted globals whose initializer isn't a compile-time
        # constant, so `main` still has to emit the real store (M25).
        self._globals_needing_init: set[int] = set()
        # M26 — classes and traits, hoisted the same way the reference
        # interpreter hoists them (`self.classes`/`self.traits`), so
        # declaration order at module scope doesn't matter and a class
        # may reference a trait declared later. Methods resolve *fully
        # statically* (own method, then trait default — see
        # `_resolve_method`, mirroring interpreter.py's own), so every
        # method call lowers to a direct call: Omni's composition model
        # has no inheritance and therefore needs no vtable.
        self._classes: dict[str, ClassDecl] = {}
        self._traits: dict[str, TraitDecl] = {}
        self._class_types: dict[str, ir.IdentifiedStructType] = {}
        self._methods: dict[tuple[str, str], ir.Function] = {}
        # Set only while a `__init__` body is being compiled: a bare
        # `return` inside a constructor is an early exit that must still
        # hand back the instance, not `ret void`.
        self._init_self_slot: ir.AllocaInstr | None = None
        # Positioned at the top of the function currently being built, so
        # `_alloca` can put every stack slot in the entry block.
        self._entry_builder: ir.IRBuilder | None = None
        self._alloca_builder: ir.IRBuilder | None = None
        self._body_block: ir.Block | None = None

    # -- linkage, per unit role (ADR #84) ----------------------------------
    #
    # Three questions, asked instead of comparing `unit_role` at a site,
    # because the cost of getting one site wrong is a program that links
    # and misbehaves rather than one that fails to build.

    @property
    def separately_compiled(self) -> bool:
        """Is this object one of several making up the program?"""
        return self.unit_role != "whole"

    @property
    def defines_runtime_state(self) -> bool:
        """Does this object *define* process-wide runtime state, as
        opposed to declaring someone else's?

        True for a whole program (there is nobody else) and for the
        entry module; false for an imported module.
        """
        return self.unit_role != "import"

    def state_linkage(self, whole: str = "internal") -> str:
        """For a symbol that has exactly one home per process.

        `.global.*`, `omni.argc`/`omni.argv`, `omni.stdin.*`,
        `omni.sched.*`, `omni.stat.*`. Across objects these have to be
        one address, so they are promoted.

        `whole` is what this particular symbol uses in a whole-program
        build, and it is a parameter rather than one constant because
        the sites do not agree: `.global.*` is `private` (absent from
        the symbol table entirely) while the runtime's own state is
        `internal` (local, but named). Both are correct there and the
        difference is deliberate, so the mode gate preserves each rather
        than flattening them -- a whole-program build must emit exactly
        the IR it emitted before this ADR.

        Split, the answer is the **empty** linkage, not `"external"`.
        LLVM's default for a global already *is* external, and the
        `external` keyword specifically means "declared here, defined
        elsewhere" -- so it may not carry an initializer. `external
        global i64 0` does not parse. A definition that other objects
        can see omits the keyword; a declaration is the separate path
        below. Found by linking, because asserting on linkage strings
        alone cannot see it.
        """
        return whole if self.unit_role == "whole" else ""

    @staticmethod
    def declaration_linkage() -> str:
        """For a symbol another object defines.

        `external` plus no initializer. The pair is the whole
        distinction from `state_linkage` above, and writing one without
        the other produces IR that does not parse.
        """
        return "external"

    def code_linkage(self, whole: str = "internal") -> str:
        """For a helper that is pure code closing over nothing.

        `omni.panic`, `omni.*.oob`, `omni.overflow.*`, the arithmetic
        and ARC helpers, the sort thunks. Emitted on demand, so every
        object that needs one has its own copy; `linkonce_odr` lets the
        linker keep one and drop the rest. Sound rather than merely
        thrifty because these are generated from the same template and
        named for the module that defines it -- see ADR #84 on why the
        naming scheme is what makes ODR safe here.
        """
        return whole if self.unit_role == "whole" else "linkonce_odr"

    def _emit_stat_report(self) -> None:
        """Prints the instrumentation counters to stderr just before
        `main` returns. Only emitted when instrumenting; a program that
        calls `exit()` bypasses it, which is fine — the benchmark
        programs don't.

        Also emitted from `omni.panic`, which is *not* fine to skip: a
        panic abandons what the program was holding, so its live count is
        a real number that the leak gate has to be able to read rather
        than a program it has to exclude. See `runtime.STAT_NAMES`."""
        if not self.instrument:
            return
        assert self.builder is not None
        parts: list[str | ir.Value] = ["[omni-stats]"]
        for name in self.runtime.STAT_NAMES:
            parts.append(f" {name}=")
            parts.append(
                self._stringify_int(self.builder.load(self.runtime.stat_global(name)))
            )
        message = self.build_message(*parts)
        length = self.builder.call(self._strlen(), [message])
        self.builder.call(self._write(), [ir.Constant(_I32, 2), message, length])
        self.builder.call(
            self._write(),
            [ir.Constant(_I32, 2), self._string_constant("\n"), ir.Constant(_I64, 1)],
        )
        # Released even though `main` is about to return: this runs
        # under the same `leaks --atExit` check as everything else, and
        # an instrumented build that reported a leak of its own report
        # would be its own worst false positive.
        self._emit_release(message)

    _GLOBAL_LITERAL_CONSTANTS = {
        IntLiteral: lambda v: ir.Constant(_I64, v.value),
        FloatLiteral: lambda v: ir.Constant(_F64, v.value),
        BoolLiteral: lambda v: ir.Constant(_I1, int(v.value)),
    }

    # -- classes and traits (M26) ---------------------------------------

    def _class_of(self, value_type: ir.Type) -> str | None:
        """The class name if `value_type` is an instance handle, else
        None — the class-side counterpart of `_container_of`."""
        if not isinstance(value_type, ir.PointerType):
            return None
        pointee = value_type.pointee
        if not isinstance(pointee, ir.IdentifiedStructType):
            return None
        if not pointee.name.startswith("Class."):
            return None
        name = pointee.name[len("Class.") :]
        return name if name in self._classes else None

    def _value_class_of(self, storage_type: ir.Type) -> str | None:
        """The class name if `storage_type` is a value class in *storage*
        form — the bare `%Class.X` struct — else None.

        The counterpart of `_class_of`, which answers about the *handle*
        (`%Class.X*`), and the distinction is the whole value-type model:
        a value class is an address while it is a local (SILGen's
        `alloc_stack` model) and a bare struct only where it is stored —
        an array element, a map entry slot, an enum payload, a closure
        capture, a field, a global. `_storage_type` produces that form;
        this recognises it.

        **Always None today**, because nothing produces a bare class
        struct until `_is_ref_class` starts answering False. The branches
        it guards are therefore dead, which is the point of the step that
        introduced them. See docs/value-types.md."""
        if not isinstance(storage_type, ir.IdentifiedStructType):
            return None
        if not storage_type.name.startswith("Class."):
            return None
        name = storage_type.name[len("Class.") :]
        if name not in self._classes or self._is_ref_class(name):
            return None
        return name

    def read_slot(self, builder: ir.IRBuilder, slot: ir.Value, name: str = "") -> ir.Value:
        """The value held in a storage slot, as the rest of the backend
        expects it: a **load** for every reference type, and for a value
        class the slot *address* itself, because the storage is the
        value.

        One implementation, on the base class, because both halves of
        the backend ask it. `IRToLLVM._read_storage` is the form that
        uses the current builder, for the instruction emitters; the
        runtime helpers pass their own builder, because they are
        building a different function. Having had this rule written out
        inline at nine sites once already, the lesson is that a load
        where an address was needed produces a bare struct that fails
        somewhere unrelated — rendering an `Array<Point>`, in the case
        that found it.
        """
        if self._value_class_of(slot.type.pointee) is not None:
            return slot
        return builder.load(slot, name=name) if name else builder.load(slot)

    def _class_field_ref(
        self, builder: ir.IRBuilder, instance: ir.Value, index: int
    ) -> ir.Value:
        """A pointer to field `index` of a class instance.

        One GEP, and the *same* GEP for both kinds of class: a `ref
        class` handle and a value class's address are both `%Class.X*`.
        It is a named seam rather than a bare `struct_field` call because
        what differs is one level further in — a field whose own type is
        a value class is inline storage, so reading it yields this
        pointer instead of a load through it — and every site that
        touches a field has to agree about that. See
        docs/value-types.md."""
        return self.runtime.struct_field(builder, instance, index)

    def _class_field_names(self, class_name: str) -> list[str]:
        """This class's fields, in layout order.

        The one place the per-class helpers below ask what a class's
        fields are called. Factored out so the IR-driven backend can
        answer from an `ir.ClassLayout` instead of from a `ClassDecl`
        without reimplementing `_class_str` and
        `_field_index` alongside it. Field *types* are not asked for
        here: the identified struct's own `elements` already holds them,
        resolved once."""
        return [field.name for field in self._classes[class_name].fields]

    def _field_index(self, class_name: str, field_name: str) -> int:
        names = self._class_field_names(class_name)
        if field_name not in names:
            raise LLVMCodegenError(f"'{class_name}' has no field '{field_name}'")
        return names.index(field_name)

    # -- functions (M23) ------------------------------------------------

    # -- statements ---------------------------------------------------

    # -- expressions ----------------------------------------------------

    # -- Array<T> (M25) ---------------------------------------------------

    def _container_of(self, value: ir.Value):
        """`("array", T)`, `("map", (K, V))`, or None — one place to ask
        what kind of container a lowered value is, so indexing, `in`,
        `for`, printing, and the stdlib builtins all agree."""
        return self._container_of_type(value.type)

    def _container_of_type(self, value_type: ir.Type):
        element_type = self.runtime.array_element_type(value_type)
        if element_type is not None:
            return "array", element_type
        key_value = self.runtime.map_key_value_types(value_type)
        if key_value is not None:
            return "map", key_value
        return None

    # -- classes (M26) ------------------------------------------------

    # -- ARC (M26b) -----------------------------------------------------

    def is_managed(self, value_type: ir.Type) -> bool:
        """Whether a value of this type is an ARC-managed heap object —
        a class instance, an Array, a Map, or (since M26b-2) a String.
        Scalars aren't. One predicate, so every retain/release site
        agrees about what is worth counting.

        This is the single line M26b-2 turned on, and it reaches much
        further than it looks: the container runtime already asks this
        question about its element and key/value types, so flipping it
        made `Array<String>` and `Map<String, V>` retain and release
        their contents with no separate string path anywhere.

        `String` is `i8*` here, and every `i8*` that reaches this
        predicate really is a String — the type-erased `i8*` that
        `omni.retain`/`omni.release` themselves take never flows through
        Omni-level lowering."""
        return (
            value_type == _I8_PTR
            or self._class_of(value_type) is not None
            or self._container_of_type(value_type) is not None
            or self._is_task_type(value_type)
            or self._is_named_pointer(value_type, "Enum.")
            # M35 — a closure box (`%omni.Closure*`) is ARC-managed too.
            or self._is_named_pointer(value_type, "omni.Closure")
            # M38 — and the dynamic box (`%omni.Any*`). Saying so here is
            # what makes a `Map<String, Any>` release its values: the
            # container runtime asks this one predicate about its element
            # and value types, so nothing else had to change.
            or self._is_named_pointer(value_type, "omni.Any")
        )

    def owes_destroy(self, storage_type: ir.Type) -> bool:
        """Whether a value stored in a slot of this type owes anything on
        the way out — a release, or a recursive destroy of what it holds.

        `is_managed` is the whole answer today and stays the fast path
        forever: one pointer, one release. A value class is what makes
        this a separate question. An inline struct is not itself managed
        — there is no header to decrement — but it owes a release for
        every managed field it holds, at every depth, and a class of
        nothing but scalars owes nothing at all and must keep sharing the
        no-op destructor rather than getting an empty one of its own.

        The recursion terminates because a value class cannot
        transitively contain itself by value — that is an infinitely
        sized struct, rejected by M5 in `infer.py`. See
        docs/value-types.md."""
        if self.is_managed(storage_type):
            return True
        if self._value_class_of(storage_type) is None:
            return False
        return any(self.owes_destroy(element) for element in storage_type.elements)

    @staticmethod
    def _is_named_pointer(value_type: ir.Type, prefix: str) -> bool:
        """A pointer to an identified struct whose name starts with
        `prefix` — how the enum types (M29) announce that they are
        ARC-managed heap objects like every other Omni aggregate."""
        return (
            isinstance(value_type, ir.PointerType)
            and isinstance(value_type.pointee, ir.IdentifiedStructType)
            and value_type.pointee.name.startswith(prefix)
        )

    def _is_task_type(self, value_type: ir.Type) -> bool:
        """`%omni.Task*` (M28c). Asked by name rather than by identity so
        this stays a plain structural check like the two beside it.

        Missing it is silent: `_emit_release` simply emits nothing, and
        every spawned task and its coroutine frame leaks. That is how it
        was found — `alloc=7 free=1` from the M27 counter, on the first
        program that spawned anything."""
        return (
            isinstance(value_type, ir.PointerType)
            and isinstance(value_type.pointee, ir.IdentifiedStructType)
            and value_type.pointee.name == "omni.Task"
        )

    def _begin_function_body(self, fn: ir.Function) -> None:
        """Starts a function with two blocks: an `entry` block that holds
        nothing but `alloca`s, branching into the `body` block where all
        real lowering happens.

        Two blocks rather than one because `_alloca` and the ordinary
        lowering both append to their block as they go — sharing one
        block would interleave them, and an alloca could even land after
        a terminator. The entry block's own branch is emitted last, by
        `_finish_function_body`."""
        entry_block = fn.append_basic_block(name="entry")
        body_block = fn.append_basic_block(name="body")
        self._entry_builder = ir.IRBuilder(entry_block)
        # **Where an `alloca` goes, for the whole function.** The same
        # builder as `_entry_builder` for an ordinary function, and *not*
        # the same for a coroutine: a coroutine's entry block ends in the
        # initial suspend's switch rather than a branch, so
        # `_begin_coroutine` clears `_entry_builder` and leaves this one
        # positioned before that switch. Anything that needs frame
        # storage asks for this instead, so "the entry block holds the
        # allocas" stays true in a coroutine too.
        #
        # Not a new limitation that value types introduced -- it is the
        # one they made common. `_alloca_bytes` has always asserted on
        # `_entry_builder`, so a coroutine that interpolated a Float
        # would have hit the same wall; nothing in the corpus did.
        self._alloca_builder = self._entry_builder
        self._body_block = body_block
        self.builder = ir.IRBuilder(body_block)

    def _finish_function_body(self) -> None:
        assert self._body_block is not None
        if self._entry_builder is not None:
            self._entry_builder.branch(self._body_block)
            self._entry_builder = None
        # A coroutine's entry block ends in the initial suspend's switch
        # instead (M28c), and clears `_entry_builder` itself to say so —
        # an LLVM block takes exactly one terminator.
        self._body_block = None

    def _alloca_bytes(self, size: int, name: str = "") -> ir.Value:
        """An entry-block byte buffer — used by the `_stringify_*`
        formatters, which would otherwise grow the stack once per
        iteration when called from inside a loop (see `_alloca`)."""
        assert self._alloca_builder is not None, "no entry block to allocate in"
        return self._alloca_builder.alloca(_I8, size=ir.Constant(_I64, size), name=name)

    def _emit_retain(self, value: ir.Value) -> None:
        if self.is_managed(value.type):
            assert self.builder is not None
            self.runtime.emit_retain(self.builder, value)

    def _emit_release(self, value: ir.Value) -> None:
        if self.is_managed(value.type):
            assert self.builder is not None
            self.runtime.emit_release(self.builder, value)

    def _store_into_slot(self, slot: ir.Value, value: ir.Value, *, initialize: bool) -> None:
        """The one place a value is written into a named slot (a `let`/
        `var`, a parameter, a loop variable, a global). The slot takes
        its own strong reference; on reassignment the new value is
        retained *before* the old one is released, so `x = x` can't free
        the value between the two operations."""
        assert self.builder is not None
        if initialize:
            self.runtime.emit_copy_init(self.builder, slot, value)
        else:
            self.runtime.emit_copy_assign(self.builder, slot, value)

    def _non_owning_field_indices(self, class_name: str) -> set[int]:
        """The `weak`/`unowned` field indices of a class (M30) — overridden
        by `IRToLLVM`, which is the only backend that has the layout with
        that information. Here so `_class_destroy` can ask without
        `llvm_codegen` importing the IR."""
        return set()

    def _is_ref_class(self, class_name: str) -> bool:
        """Whether a class is a `ref class` — reference counted, reached
        through a pointer — rather than a value type stored inline.

        Same seam as `_non_owning_field_indices` above, and for the same
        reason: the answer lives in `ClassLayout`, which only `IRToLLVM`
        has. **True here**, so this base class behaves exactly as it
        always did.

        Returning the wrong answer is a memory-safety bug rather than a
        type error — claiming a value class is a reference type makes
        `is_managed` retain a header that does not exist — which is why
        the default is the conservative one in both this method and
        `ClassLayout.is_ref`. See docs/value-types.md."""
        return True

    def _class_destroy(self, class_name: str) -> ir.Function:
        """The `destroy` a class instance's header points at: releases
        every field it owns. A class whose fields are all scalars shares
        the no-op destructor rather than getting an empty one of its
        own. A `weak`/`unowned` field is *weak*-released instead (M30): it
        never held a strong reference, so it drops the target's weak count,
        which is what finally frees a target this object outlived."""
        struct_type = self._class_types[class_name]
        non_owning = self._non_owning_field_indices(class_name)
        managed = [
            index
            for index, element in enumerate(struct_type.elements)
            if self.owes_destroy(element)
        ]
        if not managed:
            return self.runtime.no_op_destroy()

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            instance = builder.bitcast(payload, struct_type.as_pointer())
            for index in managed:
                field = self._class_field_ref(builder, instance, index)
                if index in non_owning:
                    # Not a destroy: a `weak`/`unowned` field never held
                    # a strong reference, so it drops the target's *weak*
                    # count, which is what finally frees a target this
                    # object outlived (M30).
                    builder.call(
                        self.runtime.weak_release(),
                        [builder.bitcast(builder.load(field), _I8_PTR)],
                    )
                else:
                    self.runtime.emit_destroy(builder, field)
            builder.ret_void()

        return self.runtime.define_helper(
            f"omni.class.destroy.{class_name}",
            ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            build,
        )

    def _class_operand(self, value: ir.Value, context: str) -> str:
        class_name = self._class_of(value.type)
        if class_name is None:
            raise LLVMCodegenError(
                f"the native backend only supports {context} on a class instance so far"
            )
        return class_name

    def _allocate_instance(self, class_name: str) -> ir.Value:
        assert self.builder is not None
        return self.runtime.heap_alloc(
            self.builder,
            self._class_types[class_name].as_pointer(),
            self._class_destroy(class_name),
        )

    def _stack_allocate_instance(self, class_name: str) -> ir.Value:
        """D4 — the same object, in the frame instead of the heap.

        `{ %omni.Header, %Class.X }` as one `alloca`, so the header sits
        immediately behind the payload exactly as `omni.alloc` lays it
        out, and `_header_of`, `retain`, `release`, `field_load` and the
        class destructor all work on the result without knowing where it
        came from. The header is 16 bytes with 8-byte alignment and no
        trailing padding, so the payload starts at offset 16 — which is
        what `_header_of`'s `payload - 1 header` arithmetic assumes.

        **The header is born `{ strong = 1, weak = 1 }`, and the `weak`
        is the whole mechanism.** M30 made `release` run the destructor
        at `strong == 0` and hand the storage back only at
        `strong == 0 && weak == 0`, so that a live `weak` reference can
        outlive its target. A stack object is that situation exactly —
        storage owned by something other than the reference count — so
        its fields are released on time and `free` is never reached.
        Nothing in `retain`, `release`, `weak_retain`, `weak_release` or
        any class destructor changes, and no branch is added to the hot
        path that ADR #32 measured as too expensive to branch in.

        **The `alloca` goes in the entry block**, so a promoted object
        inside a loop is one stack slot reused rather than a frame that
        grows per iteration. Reuse is sound because the object provably
        does not outlive the iteration: a value crossing a loop back
        edge is consumed by the branch, which `ir/opt.py` counts as
        escaping. The header is re-initialised at each execution of the
        `class_new`, which is what makes the slot reusable after a
        previous occupant's count has already reached zero.
        """
        assert self.builder is not None
        assert self._entry_builder is not None, "a stack promotion needs an entry block"
        struct_type = self._class_types[class_name]
        header_type = self.runtime.header_type()
        cell = self._entry_builder.alloca(
            ir.LiteralStructType([header_type, struct_type]),
            name=f"{class_name}.cell",
        )
        cell.align = 8
        header = self.runtime.struct_field(self.builder, cell, 0)
        self.builder.store(ir.Constant(_I32, 1), self.runtime.struct_field(self.builder, header, 0))
        self.builder.store(ir.Constant(_I32, 1), self.runtime.struct_field(self.builder, header, 1))
        self.builder.store(
            self._class_destroy(class_name),
            self.runtime.struct_field(self.builder, header, 2),
        )
        return self.runtime.struct_field(self.builder, cell, 1)

    def _stack_allocate_array(self, elem_type: ir.Type, count: int) -> ir.Value:
        """D4 — a fixed-size array, handle and buffer both in the frame.

        An array is two allocations: the `%Array.<T>` handle, which
        carries the ARC header, and a separately-`malloc`ed data buffer.
        Both become entry-block `alloca`s, so a promoted array literal
        costs zero allocations rather than one fewer. The buffer is
        reserved at the same `max(count, _MIN_ARRAY_CAPACITY)` the heap
        path uses, so `len`, `cap` and `data` hold exactly what
        `omni.array.new` would have written and every array operation
        works on the result unchanged.

        **The destructor is the `.stack` variant**, which releases the
        elements and does not free the buffer. A promoted array of
        managed elements therefore still releases them on time; only the
        storage handling differs, and only because the storage is not
        the allocator's.

        **Why a constant `count` is required** rather than merely
        preferred: a frame cannot hold a size discovered at run time, and
        `array_push` can `realloc`. Both conditions are checked in
        `ir/opt.py` before this is reached — this method asserts the
        first rather than deciding it, because by here it is too late to
        choose the heap.
        """
        assert self.builder is not None
        assert self._entry_builder is not None, "a stack promotion needs an entry block"
        capacity = max(count, _MIN_ARRAY_CAPACITY)
        array_struct = self.runtime.array_type(elem_type)
        header_type = self.runtime.header_type()
        cell = self._entry_builder.alloca(
            ir.LiteralStructType([header_type, array_struct]), name="array.cell"
        )
        cell.align = 8
        buffer = self._entry_builder.alloca(
            ir.ArrayType(elem_type, capacity), name="array.buf"
        )
        buffer.align = 8

        header = self.runtime.struct_field(self.builder, cell, 0)
        self.builder.store(ir.Constant(_I32, 1), self.runtime.struct_field(self.builder, header, 0))
        self.builder.store(ir.Constant(_I32, 1), self.runtime.struct_field(self.builder, header, 1))
        self.builder.store(
            self.runtime.array_destroy(elem_type, free_data=False),
            self.runtime.struct_field(self.builder, header, 2),
        )

        array = self.runtime.struct_field(self.builder, cell, 1)
        data = self.builder.gep(
            buffer, [ir.Constant(_I32, 0), ir.Constant(_I32, 0)], inbounds=True
        )
        self.builder.store(ir.Constant(_I64, count), self.runtime.struct_field(self.builder, array, 0))
        self.builder.store(
            ir.Constant(_I64, capacity), self.runtime.struct_field(self.builder, array, 1)
        )
        self.builder.store(data, self.runtime.struct_field(self.builder, array, 2))
        return array

    def _class_str(self, class_name: str) -> ir.Function:
        """`Player { name: "Aria", health: 100 }` — matching
        `interpreter.py`'s `_stringify`, which renders field values with
        `_repr` (so a nested String is quoted)."""
        field_names = self._class_field_names(class_name)

        def build(fn, builder):
            instance = fn.args[0]
            instance.name = "self"
            # The *source* spelling, folded into a compile-time string
            # constant — so agreeing with `interpreter.py` here costs the
            # generated code nothing at all. `class_name` itself stays
            # the real symbol, which is what `_class_field_names` keys on.
            parts: list[str | ir.Value] = [f"{display_name(class_name)} {{ "]
            for index, field_name in enumerate(field_names):
                if index:
                    parts.append(", ")
                parts.append(f"{field_name}: ")
                parts.append(
                    self.repr_value(
                        self.read_slot(
                            builder, self._class_field_ref(builder, instance, index)
                        )
                    )
                )
            parts.append(" }")
            builder.ret(self.build_message(*parts))

        return self.runtime.define_helper(
            f"omni.class.str.{class_name}",
            ir.FunctionType(_I8_PTR, [self._class_types[class_name].as_pointer()]),
            build,
        )

    def _concat_strings(self, left: ir.Value, right: ir.Value) -> ir.Value:
        """`left + right` as a fresh +1 String, borrowing both operands.

        Shared by `+` (M24a) and string interpolation (M24b, which folds
        an arbitrary number of parts together via repeated pairwise
        concatenation, reusing this exact primitive rather than a
        separate multi-part algorithm).

        M26b-2 changed exactly one line of it — `omni.alloc` instead of
        `malloc` — and that is what closed the leak M24a named as a
        deliberate scope cut. The buffer now carries a header, so
        whoever ends up owning it can release it like any other object.
        """
        assert self.builder is not None
        # M42 — cached lengths. Both operands are String *values*, so
        # both carry the prefix, and concatenation stops rescanning what
        # it is about to copy.
        left_len = self.runtime.string_length(self.builder, left)
        right_len = self.runtime.string_length(self.builder, right)
        joined = self.builder.add(left_len, right_len)
        buf = self.runtime.string_alloc(
            self.builder,
            self.builder.add(joined, ir.Constant(_I64, 1)),
            # **The result's length, written now.** Left lazy, every
            # concatenation leaves its result unmeasured and the *next*
            # one `strlen`s it, which makes `acc = acc + piece` in a loop
            # quadratic -- the same shape M42 removed from `len(s)`. Safe
            # to assert here because `joined` is also what sized the
            # buffer: if it were wrong the allocation would be wrong too,
            # so a mismatch is an out-of-bounds write the sanitizer
            # catches, not a silent truncation. See `string_alloc`.
            known_length=joined,
        )
        # **`memcpy` at known offsets, not `strcpy`/`strcat`.** `strcat`
        # scans the destination to find its end, which is a second O(n)
        # pass over bytes this function just chose the length of -- and
        # both lengths are already in hand. `memcpy` also vectorises,
        # where the library scans cannot.
        self.builder.call(self._memcpy(), [buf, left, left_len])
        self.builder.call(
            self._memcpy(),
            [
                self.builder.gep(buf, [left_len], inbounds=True),
                right,
                # +1 to carry the right operand's NUL, which terminates
                # the result. Every String in this backend is
                # NUL-terminated so that libc calls still work on one.
                self.builder.add(right_len, ir.Constant(_I64, 1)),
            ],
        )
        return buf

    def fold_strings(self, accumulated: ir.Value, piece: ir.Value) -> ir.Value:
        """Concatenate, then release both operands — the step used when
        a string is built up piece by piece.

        Every operand here is either a +1 temporary nobody else holds or
        a literal, and releasing a literal is a no-op by construction
        (its count is immortal), so one rule covers both without the
        caller having to track which is which. Used by `array_str`,
        `map_str`, `repr_value` and `build_message`, each of which used
        to leak one buffer per element it rendered.
        """
        result = self._concat_strings(accumulated, piece)
        self._emit_release(accumulated)
        self._emit_release(piece)
        return result

    def _stringify_value(self, value: ir.Value) -> ir.Value:
        """`value` rendered as a String, always at **+1**.

        Uniform ownership matters more here than saving a retain: these
        results are folded together by `fold_strings`, which releases
        what it consumes, and a mixture of owned and borrowed results
        would mean every caller tracking which branch produced which. A
        String argument is therefore retained rather than passed
        through — the one case that would otherwise be +0.
        """
        if value.type == _I64:
            return self._stringify_int(value)
        if value.type == _I1:
            return self._stringify_bool(value)
        if value.type == _F64:
            return self._stringify_float(value)
        if value.type == _I8_PTR:
            self._emit_retain(value)
            return value
        rendered = self._stringify_dynamic(value)
        if rendered is not None:
            return rendered
        rendered = self._stringify_container(value)
        if rendered is not None:
            return rendered
        if isinstance(value.type, ir.IntType):
            # M40 — a sized integer prints fine on its own, but rendering
            # one *inside a container* (`Array<UInt8>`, `Map<_, Int16>`)
            # would need the element's signedness, which the container
            # renderer is keyed by LLVM type alone and cannot see (`Int8`
            # and `UInt8` are both `i8`). A named native scope cut: `omni
            # run` handles it, so it is a refusal, not a wrong answer. See
            # docs/roadmap.md M40.
            raise LLVMCodegenError(
                "the native backend can't yet render a sized integer inside a "
                "container (Array/Map of Int8..UInt64) — printing a sized value "
                "directly works; see docs/roadmap.md M40"
            )
        raise LLVMCodegenError(
            "string interpolation only supports String, Int, Bool, Float, Array, "
            "and Map values so far"
        )

    def _stringify_container(self, value: ir.Value) -> ir.Value | None:
        rendered = self._stringify_sum(value)
        if rendered is not None:
            return rendered
        container = self._container_of(value)
        if container is None:
            class_name = self._class_of(value.type)
            if class_name is None:
                return None
            assert self.builder is not None
            return self.builder.call(self._class_str(class_name), [value])
        assert self.builder is not None
        kind, types = container
        if kind == "array":
            return self.builder.call(self.runtime.array_str(types), [value])
        key_type, value_type = types
        return self.builder.call(self.runtime.map_str(key_type, value_type), [value])

    def _stringify_dynamic(self, value: ir.Value) -> ir.Value | None:
        """M38 — an `Any` box, rendered by switching on its tag.
        Overridden by `IRToLLVM`, the only backend that builds one; here
        so `_stringify_value` can ask without `llvm_codegen` importing
        the IR (the same seam `_stringify_sum` uses for enums)."""
        return None

    def _repr_dynamic(self, value: ir.Value) -> ir.Value | None:
        """`_stringify_dynamic`, with a boxed String quoted."""
        return None

    def _stringify_sum(self, value: ir.Value) -> ir.Value | None:
        """Overridden by `IRToLLVM`, which is the only backend that knows
        about enums (M29). Here so `_stringify_container` can ask without
        `llvm_codegen` importing the IR."""
        return None

    def repr_value(self, value: ir.Value) -> ir.Value:
        """`_stringify_value`, but with Strings quoted — the display form
        used *inside* a container, mirroring `interpreter.py`'s `_repr`
        (`[1, "two", 3]`, not `[1, two, 3]`). +1, like
        `_stringify_value`."""
        rendered = self._repr_dynamic(value)
        if rendered is not None:
            return rendered
        if value.type == _I8_PTR:
            quote = self._string_constant('"')
            # `value` is a *borrowed* element of the container being
            # rendered, so the opening concatenation may not consume it;
            # only the intermediate may be folded away.
            opened = self._concat_strings(quote, value)
            return self.fold_strings(opened, quote)
        return self._stringify_value(value)

    def emit_retain_for_message(self, builder: ir.IRBuilder, value: ir.Value) -> ir.Value:
        """A borrowed String handed to `build_message`, which consumes
        what it folds. One retain, so the borrow survives the fold."""
        saved, self.builder = self.builder, builder
        try:
            self._emit_retain(value)
        finally:
            self.builder = saved
        return value

    def build_message(self, *parts: str | ir.Value) -> ir.Value:
        """Folds literal text and already-stringified +1 `i8*` values
        into one runtime message, at +1. Used for panic wording, so a
        native program's stderr matches `omni run`'s byte for byte, and
        for `_class_str`."""
        result: ir.Value | None = None
        for part in parts:
            piece = self._string_constant(part) if isinstance(part, str) else part
            result = piece if result is None else self.fold_strings(result, piece)
        assert result is not None
        return result

    def emit_equals(self, left: ir.Value, right: ir.Value) -> ir.Value:
        """Structural equality for one value type, as an `i1` — Strings
        compare by content (`strcmp`), never by address, matching
        `values.equals` in the reference interpreter."""
        assert self.builder is not None
        if left.type != right.type:
            raise LLVMCodegenError(
                f"cannot compare a {left.type} value with a {right.type} value"
            )
        if left.type == _I8_PTR:
            result = self.builder.call(self._strcmp(), [left, right])
            return self.builder.icmp_signed("==", result, ir.Constant(_I32, 0))
        if left.type == _F64:
            return self.builder.fcmp_ordered("oeq", left, right)
        if isinstance(left.type, ir.IntType):
            return self.builder.icmp_signed("==", left, right)
        raise LLVMCodegenError(f"the native backend can't compare {left.type} values yet")

    # -- helpers ----------------------------------------------------------

    def _puts(self) -> ir.Function:
        # `puts` always appends its own trailing newline — matching
        # print/println's shared reference-interpreter implementation
        # (interpreter.py's `_print`, backed by Python's own `print()`),
        # which also always appends exactly one newline for either name.
        if self._puts_fn is None:
            puts_ty = ir.FunctionType(_I32, [_I8_PTR])
            self._puts_fn = declare_c(self.module, "puts", puts_ty)
        return self._puts_fn

    def _exit(self) -> ir.Function:
        if self._exit_fn is None:
            exit_ty = ir.FunctionType(ir.VoidType(), [_I32])
            self._exit_fn = declare_c(self.module, "exit", exit_ty)
            # `exit` never returns; telling LLVM so lets it drop the
            # unreachable code that follows a call to it.
            self._exit_fn.attributes.add("noreturn")
        return self._exit_fn

    def _printf(self) -> ir.Function:
        if self._printf_fn is None:
            printf_ty = ir.FunctionType(_I32, [_I8_PTR], var_arg=True)
            self._printf_fn = declare_c(self.module, "printf", printf_ty)
        return self._printf_fn

    def _snprintf(self) -> ir.Function:
        if self._snprintf_fn is None:
            snprintf_ty = ir.FunctionType(_I32, [_I8_PTR, _I64, _I8_PTR], var_arg=True)
            self._snprintf_fn = declare_c(self.module, "snprintf", snprintf_ty)
        return self._snprintf_fn

    def _strtod(self) -> ir.Function:
        if self._strtod_fn is None:
            strtod_ty = ir.FunctionType(_F64, [_I8_PTR, _I8_PTR.as_pointer()])
            self._strtod_fn = declare_c(self.module, "strtod", strtod_ty)
        return self._strtod_fn

    def _strpbrk(self) -> ir.Function:
        if self._strpbrk_fn is None:
            strpbrk_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strpbrk_fn = declare_c(self.module, "strpbrk", strpbrk_ty)
        return self._strpbrk_fn

    def _strlen(self) -> ir.Function:
        if self._strlen_fn is None:
            strlen_ty = ir.FunctionType(_I64, [_I8_PTR])
            self._strlen_fn = declare_c(self.module, "strlen", strlen_ty)
        return self._strlen_fn

    def _fabs(self) -> ir.Function:
        if self._fabs_fn is None:
            fabs_ty = ir.FunctionType(_F64, [_F64])
            self._fabs_fn = declare_c(self.module, "fabs", fabs_ty)
        return self._fabs_fn

    def _malloc(self) -> ir.Function:
        if self._malloc_fn is None:
            malloc_ty = ir.FunctionType(_I8_PTR, [_I64])
            self._malloc_fn = declare_c(self.module, "malloc", malloc_ty)
        return self._malloc_fn

    def _free(self) -> ir.Function:
        if self._free_fn is None:
            free_ty = ir.FunctionType(ir.VoidType(), [_I8_PTR])
            self._free_fn = declare_c(self.module, "free", free_ty)
        return self._free_fn

    def _realloc(self) -> ir.Function:
        if self._realloc_fn is None:
            realloc_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I64])
            self._realloc_fn = declare_c(self.module, "realloc", realloc_ty)
        return self._realloc_fn

    def _write(self) -> ir.Function:
        # POSIX `write(fd, buf, count)` — used only by the runtime's
        # panic path, to reach fd 2 without needing the platform's
        # `stderr` FILE* global (spelled `__stderrp` on macOS, `stderr`
        # on glibc). See llvm_runtime.RuntimeHelpers.panic.
        if self._write_fn is None and IS_WINDOWS:
            self._write_fn = self.runtime.windows_io("_write")
        if self._write_fn is None:
            write_ty = ir.FunctionType(_I64, [_I32, _I8_PTR, _I64])
            self._write_fn = declare_c(self.module, "write", write_ty)
        return self._write_fn

    def _strcpy(self) -> ir.Function:
        if self._strcpy_fn is None:
            strcpy_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strcpy_fn = declare_c(self.module, "strcpy", strcpy_ty)
        return self._strcpy_fn

    def _strstr(self) -> ir.Function:
        # Backs `sub in s` — substring matching, which is what `in`
        # means for a String (see interpreter.py's `_contains`).
        if self._strstr_fn is None:
            strstr_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strstr_fn = declare_c(self.module, "strstr", strstr_ty)
        return self._strstr_fn

    def _strcmp(self) -> ir.Function:
        if self._strcmp_fn is None:
            strcmp_ty = ir.FunctionType(_I32, [_I8_PTR, _I8_PTR])
            self._strcmp_fn = declare_c(self.module, "strcmp", strcmp_ty)
        return self._strcmp_fn

    def _memcpy(self) -> ir.Function:
        # libc `memcpy`, not the `llvm.memcpy` intrinsic: the intrinsic's
        # signature is spelled differently across LLVM's opaque-pointer
        # transition, and this backend already links libc for `strlen`
        # and friends.
        #
        # **Every caller of *this* copies into a freshly allocated
        # buffer, so the regions never overlap.** That used to be a
        # property of the whole backend; `string_append`'s in-place path
        # writes into a buffer it is also reading from (`s = s + s`), so
        # it calls `_memmove` instead. Said here because this comment
        # previously asserted the invariant for all uses, and an
        # invariant that has quietly acquired an exception is worse than
        # none.
        if self._memcpy_fn is None:
            memcpy_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR, _I64])
            self._memcpy_fn = declare_c(self.module, "memcpy", memcpy_ty)
        return self._memcpy_fn

    def _memmove(self) -> ir.Function:
        """libc `memmove` — defined when source and destination overlap.

        Needed by exactly one caller, `string_append`'s in-place path,
        and for exactly one program shape: `s = s + s`. Appending a
        String to itself reads from the buffer it is writing into, and
        the regions overlap by one byte — the original's NUL sits where
        the copy's first byte goes. `memcpy` is undefined there and
        *happened* to produce the right answer on this libc at this
        size, which is the worst way for a bug to behave.
        """
        return declare_c(
            self.module, "memmove", ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR, _I64])
        )

    def _memcmp(self) -> ir.Function:
        # Backs `starts_with`/`ends_with`. Not `strncmp`: an Omni String
        # is a byte array that may legitimately be compared over a length
        # the caller computed, and `memcmp` says exactly that without
        # also stopping at a NUL.
        if self._memcmp_fn is None:
            memcmp_ty = ir.FunctionType(_I32, [_I8_PTR, _I8_PTR, _I64])
            self._memcmp_fn = declare_c(self.module, "memcmp", memcmp_ty)
        return self._memcmp_fn

    def _print_int(self, value: ir.Value) -> ir.Value:
        assert self.builder is not None
        fmt_ptr = self._string_constant("%lld\n")
        return self.builder.call(self._printf(), [fmt_ptr, value])

    def _print_uint(self, value: ir.Value) -> ir.Value:
        # M40 — an unsigned sized integer prints unsigned: a `UInt64` above
        # 2**63-1 is a positive value, and `%lld` would render it negative.
        # The value has already been zero-extended to i64 by the caller.
        assert self.builder is not None
        fmt_ptr = self._string_constant("%llu\n")
        return self.builder.call(self._printf(), [fmt_ptr, value])

    def _stringify_int(self, value: ir.Value) -> ir.Value:
        # M24b — used by string interpolation, which needs a real `i8*`
        # value to concatenate, not a direct print. `_print_int` itself
        # keeps its own single-`printf`-call fast path (unchanged) since
        # it doesn't need one.
        assert self.builder is not None
        fmt_ptr = self._string_constant("%lld")
        # 24 bytes: an i64's longest possible decimal rendering is 20
        # digits (`-9223372036854775808`) + a null terminator = 21,
        # with headroom.
        # Heap, not stack, since M26b-2: the result is a real String
        # value that flows out of here at +1 and is released by whoever
        # ends up owning it, and releasing a stack pointer would read a
        # header that isn't there. Every one of these was already being
        # copied straight into a `malloc`'d concatenation buffer, so the
        # allocation is a step earlier rather than an extra one.
        buf = self.runtime.string_alloc(self.builder, ir.Constant(_I64, 24))
        self.builder.call(self._snprintf(), [buf, ir.Constant(_I64, 24), fmt_ptr, value])
        return buf

    def _stringify_uint(self, value: ir.Value) -> ir.Value:
        # M40 — the unsigned counterpart of `_stringify_int`, for rendering
        # an unsigned sized integer (already zero-extended to i64) in an
        # overflow message or an interpolation.
        assert self.builder is not None
        fmt_ptr = self._string_constant("%llu")
        buf = self.runtime.string_alloc(self.builder, ir.Constant(_I64, 24))
        self.builder.call(self._snprintf(), [buf, ir.Constant(_I64, 24), fmt_ptr, value])
        return buf

    def _print_bool(self, value: ir.Value) -> ir.Value:
        assert self.builder is not None
        selected = self._stringify_bool(value)
        return self.builder.call(self._puts(), [selected])

    def _stringify_bool(self, value: ir.Value) -> ir.Value:
        # No buffer needed — just picks between the same two constant
        # "true"/"false" globals `_print_bool` already used directly.
        assert self.builder is not None
        true_ptr = self._string_constant("true")
        false_ptr = self._string_constant("false")
        return self.builder.select(value, true_ptr, false_ptr)

    # S6b — Float printing, matching Python's `str(float)` exactly (see
    # the module docstring's NOTE and ADR #19). `printf("%g", ...)`
    # alone can't do this: it doesn't force a trailing `.0` on whole
    # numbers, and its fixed/scientific choice is driven by precision
    # vs. exponent, not by the value's actual magnitude the way Python's
    # own repr is — verified empirically during implementation that this
    # mismatches for values like `100.0` (`%g` at low precision gives
    # `"1e+02"`, which round-trips but isn't what Python prints).
    #
    # Instead: pick a format string based on the value's own magnitude,
    # matching Python's own fixed/scientific threshold (fixed for
    # `0 or 1e-4 <= |value| < 1e16`, scientific otherwise — Python's
    # `%.0e`-style scientific notation already matches C's `%e` output
    # on this platform's libc byte-for-byte, verified empirically:
    # 2-digit-minimum zero-padded exponent, explicit sign, no mantissa
    # trailing zeros). Then search increasing precision (0..
    # `_FLOAT_FORMAT_MAX_PRECISION`) with that one format, calling
    # `strtod` on each attempt and comparing back against the original
    # value via `fcmp oeq`, stopping at the first exact round-trip — 17
    # significant digits is a mathematical guarantee of round-tripping
    # for `f64`, so a generous ceiling (accounting for `%f`'s
    # precision meaning "digits after the point," not "significant
    # digits," which can need a few more for a small-magnitude fixed
    # value near the 1e-4 boundary) always terminates. Finally, if the
    # result has none of `.`, `e`, `E`, `n`, `i` (the last two catch
    # `nan`/`inf`/`-inf`, which must print bare — verified their exact
    # lowercase spelling matches Python's on this platform's libc, and
    # that adding `n`/`i` to the search set is a safe, sufficient
    # discriminator since no ordinary finite `%f`/`%e` output ever
    # contains either letter), append `.0` to match Python's own
    # `str(3.0) == "3.0"`.
    def _print_float(self, value: ir.Value) -> ir.Value:
        # Formats into a *stack* buffer: printing a Float produces no
        # String value, so there is nothing for anyone to own and no
        # reason to pay for an allocation. `_stringify_float` runs the
        # identical formatter into a heap buffer for the case where the
        # result really is a value.
        assert self.builder is not None
        buf = self._format_float(value, self._alloca_bytes(_FLOAT_BUF_SIZE, name="fbuf"))
        return self.builder.call(self._puts(), [buf])

    def _stringify_float(self, value: ir.Value) -> ir.Value:
        # M24b — the "format into a buffer" half of what used to be
        # `_print_float`'s whole body. Returns the buffer itself (not
        # yet printed) so string interpolation can concatenate it like
        # any other String value — which since M26b-2 means it must be a
        # real +1 String with an ARC header, not the stack buffer
        # `_print_float` is content with.
        assert self.builder is not None
        return self._format_float(
            value, self.runtime.string_alloc(self.builder, ir.Constant(_I64, _FLOAT_BUF_SIZE))
        )

    def _format_float(self, value: ir.Value, buf: ir.Value) -> ir.Value:
        assert self.builder is not None

        # **Every `nan` is rendered as a *positive* one**, because the
        # platform's `printf` is not a renderer this language can
        # delegate to. glibc honours a nan's sign bit and prints
        # `-nan`; Darwin's libc prints `nan` either way. x86 produces a
        # *negative* quiet nan for `0.0 / 0.0`, so the same program
        # printed `nan` on macOS and `-nan` on Linux — a two-runtime
        # divergence of exactly the kind ADR #45 exists to prevent,
        # found by building the examples in a Linux container.
        #
        # IEEE 754 leaves a nan's sign unspecified, which is why the
        # *sort* path (`llvm_runtime`'s total order) already folds every
        # nan to one key. This is the same decision for the *printing*
        # path, and the two now agree with each other and with the
        # interpreter, whose Python `repr` prints `nan`.
        #
        # Normalised by bit pattern rather than by `fabs`: `fabs` on a
        # nan is unspecified in the same way, while 0x7FF8000000000000
        # is the canonical positive quiet nan by construction.
        canonical_nan = self.builder.bitcast(
            ir.Constant(_I64, 0x7FF8000000000000), _F64
        )
        is_nan = self.builder.fcmp_unordered("uno", value, value)
        value = self.builder.select(is_nan, canonical_nan, value, name="nan.normalised")

        f_fmt_ptr = self._string_constant("%.*f")
        e_fmt_ptr = self._string_constant("%.*e")
        dot_set_ptr = self._string_constant(".eEni")

        abs_value = self.builder.call(self._fabs(), [value])
        is_zero = self.builder.fcmp_ordered("oeq", abs_value, ir.Constant(_F64, 0.0))
        not_zero = self.builder.not_(is_zero)
        below_lower = self.builder.fcmp_ordered("olt", abs_value, ir.Constant(_F64, 1e-4))
        at_or_above_upper = self.builder.fcmp_ordered("oge", abs_value, ir.Constant(_F64, 1e16))
        out_of_fixed_range = self.builder.or_(below_lower, at_or_above_upper)
        use_scientific = self.builder.and_(not_zero, out_of_fixed_range)
        fmt_ptr = self.builder.select(use_scientific, e_fmt_ptr, f_fmt_ptr)

        buf_size = ir.Constant(_I64, _FLOAT_BUF_SIZE)

        loop_entry_block = self.builder.block
        loop_block = self.builder.append_basic_block(name="ffmt.loop")
        after_block = self.builder.append_basic_block(name="ffmt.after")
        self.builder.branch(loop_block)

        self.builder.position_at_end(loop_block)
        precision = self.builder.phi(_I32, name="precision")
        precision.add_incoming(ir.Constant(_I32, 0), loop_entry_block)

        self.builder.call(self._snprintf(), [buf, buf_size, fmt_ptr, precision, value])
        null_endptr = ir.Constant(_I8_PTR.as_pointer(), None)
        parsed = self.builder.call(self._strtod(), [buf, null_endptr])
        matches = self.builder.fcmp_ordered("oeq", parsed, value)
        reached_max = self.builder.icmp_signed(">=", precision, ir.Constant(_I32, _FLOAT_FORMAT_MAX_PRECISION))
        done = self.builder.or_(matches, reached_max)

        next_precision = self.builder.add(precision, ir.Constant(_I32, 1))
        precision.add_incoming(next_precision, loop_block)

        self.builder.cbranch(done, after_block, loop_block)

        self.builder.position_at_end(after_block)
        found = self.builder.call(self._strpbrk(), [buf, dot_set_ptr])
        needs_dot = self.builder.icmp_unsigned("==", found, ir.Constant(_I8_PTR, None))

        append_block = self.builder.append_basic_block(name="ffmt.append_dot")
        done_block = self.builder.append_basic_block(name="ffmt.done")
        self.builder.cbranch(needs_dot, append_block, done_block)

        self.builder.position_at_end(append_block)
        length = self.builder.call(self._strlen(), [buf])
        dot_pos = self.builder.gep(buf, [length], inbounds=True)
        self.builder.store(ir.Constant(_I8, ord(".")), dot_pos)
        zero_pos = self.builder.gep(buf, [self.builder.add(length, ir.Constant(_I64, 1))], inbounds=True)
        self.builder.store(ir.Constant(_I8, ord("0")), zero_pos)
        nul_pos = self.builder.gep(buf, [self.builder.add(length, ir.Constant(_I64, 2))], inbounds=True)
        self.builder.store(ir.Constant(_I8, 0), nul_pos)
        self.builder.branch(done_block)

        self.builder.position_at_end(done_block)
        return buf

    def _get_or_create_string_global(self, text: str) -> ir.GlobalVariable:
        """The module-level `{ %omni.Header, [N x i8] }` behind a string
        literal (M26b-2).

        A literal carries a real ARC header, laid out exactly as
        `omni.alloc` lays one out — header first, characters immediately
        after — so `omni.retain`/`omni.release` work on a literal without
        knowing it is one. The header is born
        `IMMORTAL_REFCOUNT`-strong, which is what makes that safe: a
        literal can be retained and released as freely as any other
        String and can never be freed.

        Two consequences worth naming. The global is no longer
        `constant`, because release writes to the count — literals move
        from `__TEXT` to `__DATA`. And it is still `unnamed_addr`, so
        LLVM may merge two literals with identical bytes; that is
        harmless precisely because the count is immortal in both.
        """
        global_var = self._string_constants.get(text)
        if global_var is None:
            encoded = text.encode("utf-8")
            data = bytearray(encoded) + b"\x00"
            arr_ty = ir.ArrayType(_I8, len(data))
            header_ty = self.runtime.header_type()
            # M42 — `{ i64 len, header, bytes }`, matching what
            # `string_alloc` lays out. A literal's length is known right
            # here, at compile time, so it is written in rather than
            # left as the "not measured yet" sentinel: `len` on a
            # literal never calls `strlen` at all.
            literal_ty = ir.LiteralStructType([_I64, header_ty, arr_ty])
            name = f".str.{self._string_counter}"
            self._string_counter += 1
            global_var = ir.GlobalVariable(self.module, literal_ty, name=name)
            global_var.linkage = "private"
            global_var.unnamed_addr = True
            global_var.align = 8
            global_var.initializer = ir.Constant(
                literal_ty,
                [
                    ir.Constant(_I64, len(encoded)),
                    ir.Constant(
                        header_ty,
                        [
                            # M30 — { strong = IMMORTAL, weak = 0, destroy }.
                            ir.Constant(_I32, IMMORTAL_REFCOUNT),
                            ir.Constant(_I32, 0),
                            # M42 — the String tag, so the free path
                            # would find the right base. A literal is
                            # immortal and never reaches it; the tag is
                            # written anyway, because a layout and its
                            # tag disagreeing is the one way this design
                            # could corrupt a heap.
                            self.runtime.string_destroy(),
                        ],
                    ),
                    ir.Constant(arr_ty, data),
                ],
            )
            self._string_constants[text] = global_var
        return global_var

    def _string_constant(self, text: str) -> ir.Value:
        """A string literal's payload pointer, as a **constant**.

        Field 2 is the character data; fields 0 and 1 are the cached
        length and the ARC header, neither of which anything outside
        this file names.

        **A constant expression, not a `getelementptr` instruction.** It
        used to be the latter — emitted into whatever block the builder
        happened to be positioned in — and that is only correct while
        the pointer is used in that same block. The moment a literal
        outlives its block the module is malformed, and LLVM says so:

            def f(n: Int) -> String {
                var sign = "a"
                if n < 0 { sign = "b" }
                return sign
            }

        failed to compile with `Instruction does not dominate all
        uses!`, because the GEP for `"a"` was emitted in the entry block
        while the release of the overwritten value sits in the branch.
        A `var` holding a String and conditionally reassigned -- which
        is about as ordinary as code gets -- could not be compiled at
        all, though `omni run` ran it fine. Found by writing
        `std/time.om`, whose `pad()` is exactly that shape.

        A GEP on a global with constant indices *is* a constant: it has
        no position, so it dominates every use by construction, and the
        defect cannot come back in a different shape. It also emits no
        instruction, so this is strictly less code as well as correct
        code -- and it needs no builder, which is what let the two
        former call paths (body and global initialiser) become one.
        """
        global_var = self._get_or_create_string_global(text)
        zero = ir.Constant(_I32, 0)
        return global_var.gep([zero, ir.Constant(_I32, 2), zero])

def compile_to_object(
    program: Program,
    module_name: str = "omni_module",
    instrument: bool = False,
    optimize: bool = True,
) -> bytes:
    """AST -> verified LLVM module -> native object-file bytes, all via
    llvmlite's own bundled LLVM. No system LLVM/clang involved for this
    step — only the final link (see cli.py's `cmd_build`) needs one.

    One path, through OmniIR. The `via_ir` switch and the AST tree walk
    it selected are gone as of D2d's cleanup — see this module's
    docstring for what that deletion cost and what it was worth.
    """
    from .infer import TypeChecker
    from .llvm_from_ir import compile_typed_program

    # A program reaching the backend has normally been type-checked
    # already (`cmd_build` does it), but `compile_to_object` is also
    # called directly, and OmniIR is typed — so the checker runs here
    # rather than the IR guessing.
    typed = TypeChecker().check_program(program, {}, "")
    module = compile_typed_program(typed, module_name, instrument=instrument, optimize=optimize)
    return emit_object(module)


def compile_module_to_object(
    typed,
    module_name: str = "omni_module",
    instrument: bool = False,
    optimize: bool = True,
    unit_role: str = "whole",
    imports=(),
    init_symbol: "str | None" = None,
    init_calls=(),
    unit_prefix: str = "",
) -> bytes:
    """One already-checked module -> object-file bytes. ADR #84.

    The separate-compilation counterpart to `compile_to_object`, and
    deliberately a second entry point rather than more parameters on the
    first: `compile_to_object` takes an unchecked `Program` and runs the
    checker itself, which is exactly what a separately-compiled module
    must *not* do -- it has been checked already, as part of a program,
    and re-checking it here would be a second opinion about its types.
    """
    from .llvm_from_ir import compile_typed_program

    return emit_object(
        compile_typed_program(
            typed,
            module_name,
            instrument=instrument,
            optimize=optimize,
            unit_role=unit_role,
            imports=imports,
            init_symbol=init_symbol,
            init_calls=init_calls,
            unit_prefix=unit_prefix,
        )
    )


def emit_object(module) -> bytes:
    """A verified LLVM module -> native object-file bytes.

    Shared by the whole-program and per-module paths so neither can
    drift from the other on target, relocation model or data layout --
    and the data layout in particular was a miscompile once already
    (see below).
    """
    llvm_binding.initialize_native_target()
    llvm_binding.initialize_native_asmprinter()

    mod_ref = llvm_binding.parse_assembly(str(module))
    mod_ref.verify()

    target = llvm_binding.Target.from_triple(target_triple())
    # `reloc="pic"` is required on macOS — the default relocation model
    # produces object code with text relocations that modern macOS `ld`
    # refuses to link ("Illegal text-relocations"), found by actually
    # linking and running a real binary during M19's setup, not assumed.
    target_machine = target.create_target_machine(reloc="pic", codemodel="small")
    # **Tell LLVM what machine it is compiling for.** Without this the
    # module's data layout is the empty string, and LLVM falls back to
    # defaults that are not this target's — so every size, offset and
    # alignment it computes is a guess.
    #
    # That was a miscompile, not an inefficiency. `_sizeof` gets a type's
    # size with the GEP-one-past-null trick (llvm_runtime.py), which at
    # `speed_level=0` survives as real pointer arithmetic the CPU
    # evaluates correctly at run time. The moment any optimisation runs,
    # `instcombine` folds it to a constant *using the module's data
    # layout* — so with no layout it folded to the wrong size, `malloc`
    # got too few bytes, and the heap was corrupted. It presented as
    # `stress/map_check_then_insert.om` aborting at every level above 0,
    # masked by AddressSanitizer (a different allocator), and
    # size-dependent in a way that looked like a reallocation bug.
    #
    # Set on the parsed module rather than on the `ir.Module`, so the
    # textual IR every codegen test asserts against is unchanged.
    #
    # `clang` compiling the same textual IR was always correct, because
    # it sets the layout from its target. That is the comparison that
    # found this: identical IR, correct under clang, wrong under ours.
    mod_ref.data_layout = str(target_machine.target_data)
    run_pass_pipeline(mod_ref, target_machine)
    return target_machine.emit_object(mod_ref)


#: Optimisation level for the module pass pipeline. **0 on purpose.**
#:
#: Omni's own optimisations live in Phase D and operate on OmniIR, where
#: types and ownership are still visible; LLVM's operate on a form that
#: has forgotten both. Raising this would make every Phase D measurement
#: read a number LLVM had already moved, which is exactly the mistake
#: D2d's benchmark harness was making in the other direction — see
#: ADR #36. It goes up once there is something to compare it against.
#: LLVM's own optimisation level. **2**, which is `clang -O2`.
#:
#: This was 0 for most of the project's life, and ADR #36 justified it on
#: the grounds that the pipeline existed only so `async` coroutines got
#: split. That reasoning was sound and it hid something: raising the
#: level *miscompiled* working programs, so the level could not have been
#: raised even if someone had wanted to. The cause was never in the IR
#: this compiler emits — the module simply never declared a target data
#: layout, so every size and offset LLVM computed was a guess. See
#: `compile_to_object` for the mechanism and ADR #65.
#:
#: **2 rather than 3**, measured rather than assumed: on
#: `benchmarks/crosslang`, level 2 gives `sieve` 48.4 ms against level
#: 3's 49.7 and level 0's 130.4, and `word_frequency` 104.7 against
#: 108.7 and 116.6. Level 3's extra loop transforms cost more than they
#: return on this corpus.
#:
#: Still overridable by `$OMNI_PIPELINE_SPEED_LEVEL`, which is how the
#: cross-language benchmarks time the same programs at two levels in one
#: run, and how `verify.py` can be swept across levels.
_PIPELINE_SPEED_LEVEL = int(os.environ.get("OMNI_PIPELINE_SPEED_LEVEL", "2"))


def run_pass_pipeline(mod_ref, target_machine) -> None:
    """Runs LLVM's own module pipeline over a parsed module, in place.

    **The pipeline exists for one reason: coroutines are not optional.**
    `async def` lowers to an LLVM coroutine (M28, ADR #37), and a
    coroutine is only half-built when it leaves this compiler — the
    `llvm.coro.*` intrinsics are placeholders that LLVM's own
    `CoroSplit` turns into a resume function and a heap frame. Emitting
    an object file without running it produces calls to intrinsics that
    do not exist.

    O0's pipeline includes the coroutine passes (verified, not assumed:
    at `speed_level` 0 and 1 alike, every `llvm.coro` intrinsic is gone
    and `<fn>.resume` is defined), so this stays a near-no-op for
    ordinary code while still being the one thing async needs.
    """
    pto = llvm_binding.create_pipeline_tuning_options(speed_level=_PIPELINE_SPEED_LEVEL)
    pass_builder = llvm_binding.create_pass_builder(target_machine, pto)
    pass_builder.getModulePassManager().run(mod_ref, pass_builder)
