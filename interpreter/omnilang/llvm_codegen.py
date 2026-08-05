"""Phase C — the LLVM native-codegen backend.

Lowers Omni's AST (the same `ast_nodes.py` tree `Parser.parse_program()`
and `TypeChecker.check_program()` already produce and validate — reused
as-is here, no new parsing/checking logic) to an LLVM module, via
`llvmlite`'s real IR-builder/verifier API. Structured the same way
`interpreter.py`/`infer.py` already are: a tree-walk over that AST, just
building LLVM IR instead of evaluating or type-checking.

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
the answer and are Optional-typed, so they are blocked on `Option<T>`
landing in this backend (M26c). Until then a cycle leaks — the same as
the reference interpreter, which only ever detected them.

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
from .llvm_runtime import (  # noqa: F401  (LLVMCodegenError is re-exported)
    _F64,
    _I1,
    _I8,
    _I8_PTR,
    _I32,
    _I64,
    IMMORTAL_REFCOUNT,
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

#: Whether code generation goes through OmniIR (Phase D, D2) rather than
#: the original AST tree walk. Flipped to True once the IR path was
#: verified to produce identical output on every example, every stress
#: program and every benchmark; kept as a switch so the two paths can
#: still be diffed, and so a regression has an obvious first thing to
#: try.
USE_OMNIIR = True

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


class LLVMCodegen:
    def __init__(self, module_name: str = "omni_module", instrument: bool = False) -> None:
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
        self.module.triple = llvm_binding.get_process_triple()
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
        self._strcat_fn: ir.Function | None = None
        self._strcmp_fn: ir.Function | None = None
        self._strstr_fn: ir.Function | None = None
        self._string_constants: dict[str, ir.GlobalVariable] = {}
        self._string_counter = 0
        # A real scope chain (M20/M21 used a single flat dict here,
        # which let a `let`/`var` declared inside an `if`/`while` body
        # stay visible after the block ended — a named, documented gap,
        # closed now: a fresh scope is pushed in `_lower_block` for every
        # `{ ... }` and popped on exit, mirroring how `infer.py`'s own
        # `TypeEnv` already resolves scoped `let`/`var` (innermost to
        # outermost). `self._scopes[0]` is `main`'s own top-level scope —
        # `compile_program`'s body isn't itself wrapped in a `Block` node,
        # so it never gets popped.
        self._scopes: list[dict[str, ir.AllocaInstr]] = [{}]
        # (continue_target, break_target) per enclosing `while`, pushed
        # on entry and popped on exit — lets break/continue reach the
        # right block regardless of nesting depth.
        self._loop_stack: list[tuple[ir.Block, ir.Block]] = []
        self.builder: ir.IRBuilder | None = None
        # M23 — every top-level FunctionDecl's signature, populated by a
        # full declare pass before any body (including `main`'s) is
        # defined, so forward references and self-/mutual recursion work
        # regardless of declaration order — see compile_program.
        self._functions: dict[str, ir.Function] = {}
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
        # M26b (ARC) — the +1 values produced by the statement currently
        # being lowered, released once it finishes. A stack rather than a
        # single list because a runtime helper's body can be built in the
        # middle of lowering a statement (see llvm_runtime's `_building`).
        self._owned_temporaries: list[list[ir.Value]] = [[]]
        # Positioned at the top of the function currently being built, so
        # `_alloca` can put every stack slot in the entry block.
        self._entry_builder: ir.IRBuilder | None = None
        self._body_block: ir.Block | None = None

    def compile_program(self, program: Program) -> ir.Module:
        """AST -> LLVM module, by walking the AST.

        **This is no longer how Omni compiles.** `compile_to_object` —
        the path `omni build` and every produced binary go through — runs
        the front end into OmniIR and lowers that instead (see
        `llvm_from_ir.py`, and `USE_OMNIIR` above). What survives here is
        the older tree walk, kept for two reasons and no others:

        1. It is the other half of the differential test that justified
           the switch-over. `compile_to_object(..., via_ir=False)` still
           reaches it, and being able to compile a program both ways and
           diff the result is worth keeping while the IR is young.
        2. Roughly a hundred tests in `tests/test_llvm_codegen.py` assert
           on the LLVM text this returns.

        Point 2 is the one to fix. Those tests pin details the IR path
        legitimately changed — stack slots that are now SSA values,
        errors the type checker now catches earlier and words better —
        so migrating them is a real pass over each assertion, not a
        rename, and it is recorded as remaining D2d work in
        `docs/roadmap.md` rather than rushed. Until it is done, this
        method must keep behaving exactly as it always did.
        """
        # M23 — two-pass: every top-level FunctionDecl's signature is
        # declared first (so a call can reference a function regardless
        # of textual order — forward references and self-/mutual
        # recursion need nothing more than this), then each function's
        # body is defined, then `main` compiles from whatever top-level
        # statements aren't FunctionDecls (in their original order,
        # unchanged from M19-M21) — a FunctionDecl is a hoisted
        # top-level definition, not a statement `main` itself executes,
        # matching how Phase A's own interpreter/type-checker already
        # treat top-level `def`.
        function_decls = [stmt for stmt in program.statements if isinstance(stmt, FunctionDecl)]
        main_statements = tuple(
            stmt
            for stmt in program.statements
            if not isinstance(stmt, (FunctionDecl, ClassDecl, TraitDecl))
        )

        # M26 — classes and traits first: a function signature, a global,
        # or another class's field may all name a class type, so those
        # types have to exist before anything else is declared.
        self._collect_declarations(program.statements)
        self._declare_class_types()

        # Function signatures are declared before globals so that
        # `_static_type_of` can type a `let total = sum(xs)` from the
        # callee's declared return type; declaring a signature touches
        # no globals, so the two passes stay independent.
        for decl in function_decls:
            self._declare_function(decl)
        self._declare_methods()
        self._declare_globals(main_statements)
        for decl in function_decls:
            self._define_function(decl)
        self._define_methods()

        main_ty = ir.FunctionType(_I32, [])
        main_fn = ir.Function(self.module, main_ty, name="main")
        self._begin_function_body(main_fn)
        self._current_return_type = None

        self._lower_stmts(main_statements)

        if not self.builder.block.is_terminated:
            # `main`'s own locals are released too — the OS would reclaim
            # them anyway, but it keeps a `leaks`/ASan run clean enough
            # that a *real* leak stands out.
            self._release_scopes(0)
            self._release_globals()
            self._emit_stat_report()
            self.builder.ret(ir.Constant(_I32, 0))
        self._finish_function_body()
        return self.module

    def _release_globals(self) -> None:
        """Give back the reference each module-level slot holds, in
        reverse declaration order.

        Without this a program ends holding one live object per managed
        global, which `leaks` does not report — they are reachable from
        real roots — but which makes `alloc - free` nonzero, and a leak
        counter that needs a per-program fudge factor is not a leak
        counter. Reverse order so a later global's destructor can still
        see an earlier one, the same order C++ uses for statics."""
        assert self.builder is not None
        for global_var in reversed(list(self._globals.values())):
            if self.is_managed(global_var.type.pointee):
                self._emit_release(self.builder.load(global_var))

    def _emit_stat_report(self) -> None:
        """Prints the instrumentation counters to stderr just before
        `main` returns. Only emitted when instrumenting; a program that
        calls `exit()` bypasses it, which is fine — the benchmark
        programs don't."""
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

    def _declare_globals(self, main_statements: tuple[Stmt, ...]) -> None:
        # Promotes every *directly* top-level (not nested inside an
        # `if`/`while`/block — matching interpreter.py's own `self
        # .globals`, which likewise only ever holds bindings made
        # directly at the top level, since a nested block gets its own
        # child Environment) `let`/`var` into a real LLVM global,
        # unconditionally — simpler than first checking which ones any
        # function actually references, and an unreferenced global is
        # harmless (a few unused bytes, not a correctness concern).
        # Declared *before* any function body is defined, so a function
        # can already resolve a reference to one while being compiled
        # (see `_lookup_var`'s fallback).
        #
        # A compile-time-constant initializer becomes the global's own
        # `.initializer` and is done. Anything else (`var xs = [1, 2, 3]`,
        # `let n = compute()`) gets a zero-initialized global plus its
        # real initializing store emitted in `main`, in original program
        # order — closing the "non-literal top-level initializer" gap
        # M24's own stress-testing pass named and left open. Such a
        # global holds zero until `main` reaches its declaration, so a
        # function that reads it *before* then sees zero rather than the
        # reference interpreter's "undefined variable" error — a
        # divergence that only shows up in an already-broken program.
        for stmt in main_statements:
            if not isinstance(stmt, (LetStmt, VarStmt)):
                continue
            initializer = self._constant_initializer(stmt.value)
            if initializer is not None:
                global_type: ir.Type = initializer.type
            else:
                global_type = self._annotation_type(stmt) or self._static_type_of(stmt.value)
                if global_type is None or isinstance(global_type, ir.VoidType):
                    # Not typeable ahead of `main` — left as a local
                    # alloca, so a function referencing it still fails
                    # clearly rather than reading an untyped slot.
                    continue
                initializer = ir.Constant(global_type, None)
                self._globals_needing_init.add(id(stmt))
            global_var = ir.GlobalVariable(self.module, global_type, name=f".global.{stmt.name}")
            global_var.linkage = "private"
            global_var.initializer = initializer
            self._globals[stmt.name] = global_var
            self._promoted_global_stmts.add(id(stmt))

    def _static_type_of(self, expr: Expr) -> ir.Type | None:
        """The LLVM type an expression will lower to, worked out *without*
        lowering it — needed only by `_declare_globals`, which has to
        declare a global's type before `main` exists to evaluate its
        initializer in. Deliberately partial: anything it can't type
        returns None and simply isn't promoted, so being conservative
        here costs coverage, never correctness."""
        if isinstance(expr, (IntLiteral, FloatLiteral, BoolLiteral, StringLiteral)):
            constant = self._constant_initializer(expr)
            return constant.type if constant is not None else None
        if isinstance(expr, InterpolatedStringExpr):
            return _I8_PTR
        if isinstance(expr, UnaryExpr):
            return _I1 if expr.op == "!" else self._static_type_of(expr.operand)
        if isinstance(expr, ArrayLiteral):
            if not expr.elements:
                return None
            element_types = [self._static_type_of(element) for element in expr.elements]
            if any(t is None for t in element_types):
                return None
            element_type = _F64 if _F64 in element_types else element_types[0]
            return self.runtime.array_ptr_type(element_type)
        if isinstance(expr, MapLiteral):
            if not expr.pairs:
                return None
            key_types = [self._static_type_of(key) for key, _ in expr.pairs]
            value_types = [self._static_type_of(value) for _, value in expr.pairs]
            if any(t is None for t in key_types + value_types):
                return None
            return self.runtime.map_ptr_type(
                _F64 if _F64 in key_types else key_types[0],
                _F64 if _F64 in value_types else value_types[0],
            )
        if isinstance(expr, IndexExpr):
            container = self._static_type_of(expr.object)
            if container is None:
                return None
            element_type = self.runtime.array_element_type(container)
            if element_type is not None:
                return element_type
            key_value = self.runtime.map_key_value_types(container)
            return None if key_value is None else key_value[1]
        if isinstance(expr, Identifier):
            existing = self._globals.get(expr.name)
            return None if existing is None else existing.type.pointee
        if isinstance(expr, BinaryExpr):
            if expr.op in _EQ_OPS or expr.op in _ORDER_OPS or expr.op in ("&&", "||", "in"):
                return _I1
            left = self._static_type_of(expr.left)
            right = self._static_type_of(expr.right)
            if left is None or right is None:
                return None
            return _F64 if _F64 in (left, right) else left
        if isinstance(expr, ClassLiteral):
            class_type = self._class_types.get(expr.class_name)
            return None if class_type is None else class_type.as_pointer()
        if isinstance(expr, MemberExpr):
            receiver = self._static_type_of(expr.object)
            if receiver is None:
                return None
            class_name = self._class_of(receiver)
            if class_name is None:
                return None
            try:
                index = self._field_index(class_name, expr.name)
            except LLVMCodegenError:
                return None
            return self._class_types[class_name].elements[index]
        if isinstance(expr, CallExpr) and isinstance(expr.callee, MemberExpr):
            receiver = self._static_type_of(expr.callee.object)
            if receiver is None:
                return None
            class_name = self._class_of(receiver)
            method = (
                None if class_name is None else self._methods.get((class_name, expr.callee.name))
            )
            return None if method is None else method.function_type.return_type
        if isinstance(expr, CallExpr) and isinstance(expr.callee, Identifier):
            constructor = self._methods.get((expr.callee.name, "__init__"))
            if constructor is not None:
                return constructor.function_type.return_type
            fn = self._functions.get(expr.callee.name)
            if fn is not None:
                return fn.function_type.return_type
            if expr.callee.name == "len":
                return _I64
        return None

    def _constant_initializer(self, expr: Expr) -> ir.Constant | None:
        """The LLVM constant a top-level initializer folds to, or None
        if it isn't a compile-time constant (and so can't be promoted
        to a global by `_declare_globals`)."""
        const_fn = self._GLOBAL_LITERAL_CONSTANTS.get(type(expr))
        if const_fn is not None:
            return const_fn(expr)
        if isinstance(expr, StringLiteral):
            return self._string_constant_static(expr.value)
        if isinstance(expr, UnaryExpr) and expr.op == "-":
            # M24c — the lexer has no negative-number token, so `let x =
            # -5` parses as a UnaryExpr wrapping a *positive* literal.
            # Folded here so writing a negative constant doesn't
            # silently cost the variable its global promotion.
            if isinstance(expr.operand, IntLiteral):
                return ir.Constant(_I64, -expr.operand.value)
            if isinstance(expr.operand, FloatLiteral):
                return ir.Constant(_F64, -expr.operand.value)
        return None

    # -- classes and traits (M26) ---------------------------------------

    def _collect_declarations(self, statements) -> None:
        """Hoists every `class`/`trait` in the program — including ones
        nested inside a function body — into one flat namespace, exactly
        as the reference interpreter does (`self.classes`/`self.traits`,
        and see spec/03's "Nested classes": they share the same flat
        namespace top-level classes use)."""
        for stmt in statements:
            if isinstance(stmt, ClassDecl):
                self._classes[stmt.name] = stmt
                for method in stmt.methods:
                    self._collect_declarations(method.body.statements)
            elif isinstance(stmt, TraitDecl):
                self._traits[stmt.name] = stmt
            elif isinstance(stmt, FunctionDecl):
                self._collect_declarations(stmt.body.statements)
            elif isinstance(stmt, Block):
                self._collect_declarations(stmt.statements)
            elif isinstance(stmt, IfStmt):
                self._collect_declarations(stmt.then_block.statements)
                if isinstance(stmt.else_block, Block):
                    self._collect_declarations(stmt.else_block.statements)
                elif isinstance(stmt.else_block, IfStmt):
                    self._collect_declarations((stmt.else_block,))
            elif isinstance(stmt, (WhileStmt, ForStmt)):
                self._collect_declarations(stmt.body.statements)

    def _declare_class_types(self) -> None:
        # Two sub-passes: every identified struct is created opaque
        # first, then bodies are filled in. A class field can name
        # another class (or its own class — the field is a pointer, so
        # that's finite), and mutual references would be unresolvable
        # in a single pass.
        for name in self._classes:
            self._class_types[name] = self.module.context.get_identified_type(f"Class.{name}")
        for name, decl in self._classes.items():
            if decl.type_params:
                # Generic classes need monomorphization driven by real
                # call sites; a named, deferred gap, not an oversight.
                continue
            self._class_types[name].set_body(
                *(
                    self._resolve_value_type(field.type_annotation, f"field '{name}.{field.name}'")
                    for field in decl.fields
                )
            )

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

    def _class_field_names(self, class_name: str) -> list[str]:
        """This class's fields, in layout order.

        The one place the per-class helpers below ask what a class's
        fields are called. Factored out so the IR-driven backend can
        answer from an `ir.ClassLayout` instead of from a `ClassDecl`
        without reimplementing `_class_str`, `_class_equals` and
        `_field_index` alongside it. Field *types* are not asked for
        here: the identified struct's own `elements` already holds them,
        resolved once."""
        return [field.name for field in self._classes[class_name].fields]

    def _field_index(self, class_name: str, field_name: str) -> int:
        names = self._class_field_names(class_name)
        if field_name not in names:
            raise LLVMCodegenError(f"'{class_name}' has no field '{field_name}'")
        return names.index(field_name)

    def _resolve_method(self, class_name: str, method_name: str) -> FunctionDecl | None:
        """Own method first, then the conformed trait's default — the
        same order `interpreter.py`'s `_resolve_method` uses. Resolvable
        entirely at compile time because Omni composes rather than
        inherits: there is no subtype whose method could override this
        one at runtime, so no vtable is needed."""
        decl = self._classes.get(class_name)
        if decl is None:
            return None
        for method in decl.methods:
            if method.name == method_name:
                return method
        if decl.trait_name is not None:
            trait = self._traits.get(decl.trait_name)
            if trait is not None:
                for method in trait.methods:
                    if method.name == method_name:
                        return method
        return None

    def _method_names(self, class_name: str) -> list[str]:
        decl = self._classes[class_name]
        names = [method.name for method in decl.methods]
        if decl.trait_name is not None:
            trait = self._traits.get(decl.trait_name)
            if trait is not None:
                names += [m.name for m in trait.methods if m.name not in names]
        return names

    def _declare_methods(self) -> None:
        for class_name, decl in self._classes.items():
            if decl.type_params:
                continue
            self_type = self._class_types[class_name].as_pointer()
            for method_name in self._method_names(class_name):
                method = self._resolve_method(class_name, method_name)
                assert method is not None
                if method.is_async:
                    raise LLVMCodegenError(
                        f"the native backend doesn't support 'async def' yet "
                        f"('{class_name}.{method_name}')"
                    )
                if method.type_params:
                    raise LLVMCodegenError(
                        f"the native backend doesn't support generic methods yet "
                        f"('{class_name}.{method_name}')"
                    )
                param_types = [self_type] + [
                    self._resolve_value_type(
                        p.type_annotation, f"parameter '{p.name}' of '{class_name}.{method_name}'"
                    )
                    for p in method.params
                ]
                if method.name == "__init__":
                    # A constructor's LLVM signature returns the instance
                    # it initialized, so `Player(...)` is a single call
                    # at the use site rather than an allocate-then-call
                    # dance repeated everywhere.
                    return_type: ir.Type = self_type
                elif method.return_type is None:
                    return_type = ir.VoidType()
                else:
                    return_type = self._resolve_value_type(
                        method.return_type, f"the return type of '{class_name}.{method_name}'"
                    )
                fn_type = ir.FunctionType(return_type, param_types)
                # A trait default method is compiled once *per conforming
                # class*, since `self` has a concrete type there —
                # monomorphization, not shared generic code, so the call
                # stays direct.
                self._methods[(class_name, method_name)] = ir.Function(
                    self.module, fn_type, name=f"{class_name}.{method_name}"
                )

    def _define_methods(self) -> None:
        for class_name, decl in self._classes.items():
            if decl.type_params:
                continue
            for method_name in self._method_names(class_name):
                method = self._resolve_method(class_name, method_name)
                assert method is not None
                self._define_method(class_name, method_name, method)

    def _define_method(self, class_name: str, method_name: str, method: FunctionDecl) -> None:
        fn = self._methods[(class_name, method_name)]
        self._begin_function_body(fn)
        is_init = method_name == "__init__"
        # `__init__` returns `self`, but its *body* returns nothing —
        # a bare `return` inside it is a plain early exit, so the body
        # is compiled against a void return type and the real `ret self`
        # is emitted here.
        self._current_return_type = None if is_init else fn.function_type.return_type

        for index, (param, arg_value) in enumerate(
            zip((None,) + tuple(method.params), fn.args)
        ):
            name = "self" if param is None else param.name
            alloca = self._alloca(arg_value.type, name=name)
            if is_init and index == 0:
                # `__init__` is the one exception to "a slot takes its
                # own strong reference": the caller *transfers* the
                # freshly allocated instance's +1 into it, and the
                # constructor hands that same reference straight back
                # out (see `_lower_construct`). So this slot is neither
                # retained here nor released at exit —
                # `_release_scopes` skips it via `_init_self_slot`.
                self.builder.store(arg_value, alloca)
            else:
                self._store_into_slot(alloca, arg_value, initialize=False)
            self._scopes[-1][name] = alloca

        init_slot = self._scopes[0]["self"] if is_init else None
        self._init_self_slot = init_slot
        try:
            self._lower_stmts(method.body.statements)

            if not self.builder.block.is_terminated:
                self._release_scopes(0)
                if is_init:
                    self.builder.ret(self.builder.load(init_slot))
                elif isinstance(self._current_return_type, ir.VoidType):
                    self.builder.ret_void()
                else:
                    raise LLVMCodegenError(
                        f"method '{class_name}.{method_name}' must return a value on every "
                        f"path (declared to return {self._current_return_type}, but at least "
                        f"one path falls through without a 'return')"
                    )
        finally:
            self._init_self_slot = None
            self._finish_function_body()

    # -- functions (M23) ------------------------------------------------

    def _resolve_value_type(self, type_expr, context: str) -> ir.Type:
        if type_expr is None:
            raise LLVMCodegenError(f"{context} needs an explicit type — the native backend can't infer it")
        if not isinstance(type_expr, TypeExpr):
            # A function-typed annotation (`(Int) -> Int`) is a
            # FunctionTypeExpr, a different AST shape with no `.name` —
            # function values need closure support this backend has no
            # story for yet.
            raise LLVMCodegenError(f"{context} can't be a function type yet")
        if type_expr.name == "Array":
            # M25 — `Array<T>` is a real value: a pointer to a
            # heap-allocated `{ len, cap, T* }` header. Recursive, so a
            # nested `Array<Array<Int>>` falls out with no extra work.
            if len(type_expr.args) != 1:
                raise LLVMCodegenError(f"{context} — 'Array' takes exactly one type argument")
            element_type = self._resolve_value_type(type_expr.args[0], f"{context} (Array element)")
            return self.runtime.array_ptr_type(element_type)
        if type_expr.name == "Map":
            if len(type_expr.args) != 2:
                raise LLVMCodegenError(f"{context} — 'Map' takes exactly two type arguments")
            key_type = self._resolve_value_type(type_expr.args[0], f"{context} (Map key)")
            value_type = self._resolve_value_type(type_expr.args[1], f"{context} (Map value)")
            return self.runtime.map_ptr_type(key_type, value_type)
        if type_expr.name in self._class_types and not type_expr.args:
            # M26 — a class instance is a pointer to its heap-allocated
            # field struct, which is what gives classes the reference
            # semantics spec/05 requires (`var b = a` names the same
            # instance).
            return self._class_types[type_expr.name].as_pointer()
        llvm_type = _LLVM_VALUE_TYPES.get(type_expr.name)
        if llvm_type is None or type_expr.args:
            raise LLVMCodegenError(
                f"{context} must be Int, Bool, Float, String, Array, Map, or a class so far "
                f"— got '{type_expr.name}'"
            )
        return llvm_type

    def _declare_function(self, decl: FunctionDecl) -> None:
        if decl.is_async:
            raise LLVMCodegenError(f"the native backend doesn't support 'async def' yet ('{decl.name}')")
        if decl.type_params:
            raise LLVMCodegenError(f"the native backend doesn't support generic functions yet ('{decl.name}')")
        param_types = [
            self._resolve_value_type(p.type_annotation, f"parameter '{p.name}' of '{decl.name}'")
            for p in decl.params
        ]
        if decl.return_type is None:
            # No `-> T` at all: a genuinely void LLVM function, not a
            # defaulted value — native code has no way to represent the
            # interpreter's more permissive "returns nil if you don't
            # return anything" behavior (see _lower_return).
            return_type: ir.Type = ir.VoidType()
        else:
            return_type = self._resolve_value_type(decl.return_type, f"the return type of '{decl.name}'")
        fn_type = ir.FunctionType(return_type, param_types)
        self._functions[decl.name] = ir.Function(self.module, fn_type, name=decl.name)

    def _define_function(self, decl: FunctionDecl) -> None:
        fn = self._functions[decl.name]
        # A fresh top-level scope per function — supersedes the
        # originally-planned "reset a flat self._vars dict" (that plan
        # predates S3's real scope chain; pushing a fresh top-level
        # scope onto the same chain is the natural equivalent now).
        self._begin_function_body(fn)
        self._current_return_type = fn.function_type.return_type

        # Parameters are mutable in Omni (interpreter.py's `call_env
        # .define(param.name, arg, mutable=True)` — no let/var
        # distinction for params), so each gets its own `alloca` slot
        # like `let`/`var` already do, not just a bare SSA value, so a
        # later reassignment inside the body works.
        for param, arg_value in zip(decl.params, fn.args):
            alloca = self._alloca(arg_value.type, name=param.name)
            # Arguments arrive borrowed (+0); the slot takes its own
            # strong reference, released again at every exit.
            self._store_into_slot(alloca, arg_value, initialize=False)
            self._scopes[-1][param.name] = alloca

        self._lower_stmts(decl.body.statements)

        if not self.builder.block.is_terminated:
            self._release_scopes(0)
            if isinstance(self._current_return_type, ir.VoidType):
                self.builder.ret_void()
            else:
                raise LLVMCodegenError(
                    f"function '{decl.name}' must return a value on every path (declared to "
                    f"return {self._current_return_type}, but at least one path falls through "
                    f"without a 'return')"
                )
        self._finish_function_body()

    def _coerce_to(self, value: ir.Value, target_type: ir.Type) -> ir.Value:
        # Shared by call-argument passing and `return` — the one
        # implicit widening the type checker allows for a scalar type
        # mismatch (Int -> Float, matching numeric_result()'s rule).
        # Anything else reaching here is a real mismatch that shouldn't
        # be possible past a type-checked program — fail clearly rather
        # than emit invalid IR.
        if value.type == target_type:
            return value
        if value.type == _I64 and target_type == _F64:
            assert self.builder is not None
            return self.builder.sitofp(value, _F64)
        raise LLVMCodegenError(f"cannot use a {value.type} value where {target_type} is expected")

    def _lower_call(self, expr: CallExpr) -> ir.Value:
        assert self.builder is not None
        assert isinstance(expr.callee, Identifier)
        fn = self._functions[expr.callee.name]
        if len(expr.args) != len(fn.args):
            raise LLVMCodegenError(
                f"'{expr.callee.name}' expects {len(fn.args)} argument(s), got {len(expr.args)}"
            )
        args = [
            self._coerce_to(self._lower_expr(arg_expr, param.type), param.type)
            for arg_expr, param in zip(expr.args, fn.args)
        ]
        # Arguments are caller-owned (+0 to the callee, which retains
        # them into its own slots); a managed *result* arrives at +1,
        # per the "+1 returned, no release" convention spec/04 names.
        return self._own_temporary(self.builder.call(fn, args))

    def _lower_return(self, stmt: ReturnStmt) -> None:
        assert self.builder is not None
        if stmt.value is None and self._init_self_slot is not None:
            # A bare early `return` inside `__init__` — the constructor's
            # LLVM signature hands back the instance, so `ret void` here
            # would be invalid IR.
            instance = self.builder.load(self._init_self_slot)
            self._release_temporaries()
            self._release_scopes(0)
            self.builder.ret(instance)
            return
        is_void = isinstance(self._current_return_type, ir.VoidType) or self._current_return_type is None
        if stmt.value is None:
            if not is_void:
                raise LLVMCodegenError(
                    f"the native backend doesn't support a bare 'return' from a function "
                    f"declared to return {self._current_return_type} yet"
                )
            self._release_temporaries()
            self._release_scopes(0)
            self.builder.ret_void()
            return
        if is_void:
            raise LLVMCodegenError(
                "the native backend doesn't support returning a value from a function with "
                "no declared return type yet"
            )
        value = self._coerce_to(
            self._lower_expr(stmt.value, self._current_return_type),
            self._current_return_type,
        )
        # A function hands its result back at +1 — the "+1 returned, no
        # release" convention spec/04 names for Phase C. A value that was
        # already an owned temporary keeps that reference (it is simply
        # not released below); a borrowed one, such as a local read back
        # out of its slot, is retained here so it survives the scope
        # releases that follow.
        owned = any(value is temp for temp in self._owned_temporaries[-1])
        if not owned:
            self._emit_retain(value)
        self._release_temporaries(keeping=value)
        self._release_scopes(0)
        self.builder.ret(value)

    # -- statements ---------------------------------------------------

    def _lower_stmts(self, statements: tuple[Stmt, ...]) -> None:
        assert self.builder is not None
        for stmt in statements:
            if self.builder.block.is_terminated:
                # Dead code after `break`/`continue` in this same
                # block — nothing left to lower; appending more
                # instructions after a terminator would be invalid IR.
                break
            self._lower_stmt(stmt)
            # M26b — every +1 value this statement produced and nothing
            # took ownership of is released here. An early exit
            # (`return`/`break`/`continue`) already drained the list
            # before terminating, so this is a no-op in that case.
            if not self.builder.block.is_terminated:
                self._release_temporaries()

    def _lower_stmt(self, stmt: Stmt) -> None:
        if isinstance(stmt, ExprStmt):
            self._lower_expr(stmt.expr)
            return
        if isinstance(stmt, (LetStmt, VarStmt)):
            self._lower_let_or_var(stmt)
            return
        if isinstance(stmt, Block):
            self._lower_block(stmt)
            return
        if isinstance(stmt, IfStmt):
            self._lower_if(stmt)
            return
        if isinstance(stmt, WhileStmt):
            self._lower_while(stmt)
            return
        if isinstance(stmt, ForStmt):
            self._lower_for(stmt)
            return
        if isinstance(stmt, BreakStmt):
            self._lower_break()
            return
        if isinstance(stmt, ContinueStmt):
            self._lower_continue()
            return
        if isinstance(stmt, ReturnStmt):
            self._lower_return(stmt)
            return
        if isinstance(stmt, (ClassDecl, TraitDecl)):
            # A declaration, not an executable statement — already
            # hoisted by `_collect_declarations`. A *nested* class (one
            # declared inside a function body, see spec/03) reaches
            # here, and lowering it is correctly a no-op.
            return
        raise LLVMCodegenError(
            f"the native backend doesn't support '{type(stmt).__name__}' yet"
        )

    def _lower_block(self, block: Block) -> None:
        # A fresh scope per `{ ... }` — see the `self._scopes` note in
        # `__init__`. Pushed/popped around the whole block so a `let`/
        # `var` declared here is invisible once the block ends, even if
        # the block exits early via `break`/`continue`/`return`.
        self._scopes.append({})
        try:
            self._lower_stmts(block.statements)
            # Only on the fall-through path: an early exit already
            # released this scope on its way out (see `_lower_return`,
            # `_lower_break`, `_lower_continue`).
            assert self.builder is not None
            if not self.builder.block.is_terminated:
                self._release_scopes(len(self._scopes) - 1)
        finally:
            self._scopes.pop()

    def _lower_if(self, stmt: IfStmt) -> None:
        assert self.builder is not None
        condition = self._lower_expr(stmt.condition)
        if condition.type != _I1:
            raise LLVMCodegenError("'if' condition must be Bool")

        then_block = self.builder.append_basic_block(name="if.then")
        merge_block = self.builder.append_basic_block(name="if.merge")

        if stmt.else_block is not None:
            else_block = self.builder.append_basic_block(name="if.else")
            self.builder.cbranch(condition, then_block, else_block)
        else:
            else_block = None
            self.builder.cbranch(condition, then_block, merge_block)

        self.builder.position_at_end(then_block)
        self._lower_stmt(stmt.then_block)
        then_terminated = self.builder.block.is_terminated
        if not then_terminated:
            self.builder.branch(merge_block)

        else_terminated = False
        if else_block is not None:
            # `else_block` is `Block | IfStmt` — both are handled by
            # `_lower_stmt` already, so `else if` (a nested IfStmt)
            # recurses here for free, chaining its own merge block
            # into this one below.
            self.builder.position_at_end(else_block)
            self._lower_stmt(stmt.else_block)
            else_terminated = self.builder.block.is_terminated
            if not else_terminated:
                self.builder.branch(merge_block)

        self.builder.position_at_end(merge_block)
        # A real bug, found (not assumed) while compiling a real example
        # program (examples/03_functions_and_control_flow.om's `classify`,
        # an if/else-if/else where every branch returns): if there's an
        # `else` and *both* branches terminated (e.g. both `return`),
        # nothing ever branches into `merge_block` — it's genuinely
        # unreachable, not a real fall-through path. Left empty, an empty
        # block isn't itself "terminated," so a value-returning function
        # ending in a fully-covered if/else-if/else would wrongly appear
        # to fall through in `_define_function`'s "must return on every
        # path" check. `unreachable` is a real LLVM terminator, so
        # marking it here makes that check correctly see through to the
        # if/else's own already-verified exhaustiveness — recurses
        # correctly for arbitrarily deep `else if` chains too, since a
        # nested `_lower_if` call already leaves its own merge block
        # terminated the same way before returning here.
        if else_block is not None and then_terminated and else_terminated:
            self.builder.unreachable()

    def _lower_while(self, stmt: WhileStmt) -> None:
        assert self.builder is not None
        cond_block = self.builder.append_basic_block(name="while.cond")
        body_block = self.builder.append_basic_block(name="while.body")
        after_block = self.builder.append_basic_block(name="while.after")

        self.builder.branch(cond_block)

        self.builder.position_at_end(cond_block)
        condition = self._lower_expr(stmt.condition)
        if condition.type != _I1:
            raise LLVMCodegenError("'while' condition must be Bool")
        self.builder.cbranch(condition, body_block, after_block)

        self.builder.position_at_end(body_block)
        self._loop_stack.append((cond_block, after_block, len(self._scopes)))
        try:
            self._lower_stmt(stmt.body)
        finally:
            self._loop_stack.pop()
        if not self.builder.block.is_terminated:
            # A `while` loop's own `continue` re-enters the condition
            # check, not the top of the body — confirmed against
            # interpreter.py's `_exec_WhileStmt` (Python's own
            # `continue` inside `while _truthy(...)` does exactly
            # this), not assumed.
            self.builder.branch(cond_block)

        self.builder.position_at_end(after_block)

    def _lower_for(self, stmt: ForStmt) -> None:
        # M25 — `for x in 0..n` and `for x in someArray`. Both are the
        # same counted loop over an `i64` induction variable; only what
        # the bound is and what the loop variable gets bound to differ.
        assert self.builder is not None
        # Whatever this loop has to keep alive for its own duration: the
        # iterable when it is a +1 temporary, and the key snapshot when
        # iterating a Map. Given a scope of its own, entered here and
        # left at `for.after`, so that a `return` out of the loop body —
        # which never reaches `for.after` — still releases it, because
        # `return` already unwinds every scope. A `break` releases
        # nothing extra: it jumps *to* `for.after`, which does it.
        iterable_scope: dict[str, ir.Value] = {}
        if isinstance(stmt.iterable, RangeExpr):
            # `0..5` is end-*exclusive* — `_eval_RangeExpr` builds a
            # Python `range(start, end)`. Both bounds are evaluated once,
            # up front, exactly as `range()` snapshots them.
            start = self._lower_expr(stmt.iterable.start)
            end = self._lower_expr(stmt.iterable.end)
            if start.type != _I64 or end.type != _I64:
                raise LLVMCodegenError("a range's bounds must be Int")
            array = None
            element_type = _I64
        else:
            start = ir.Constant(_I64, 0)
            end = None
            array = self._lower_expr(stmt.iterable)
            # `for x in [1, 2, 3]` — the iterable is a +1 temporary owned
            # by the enclosing *statement*, and the first statement in
            # the loop body drains that list. The array would be freed
            # after one iteration, and the next `array_len` would read
            # freed memory. Claimed here and released at `for.after`
            # instead, so the loop owns it for exactly as long as it
            # iterates it.
            #
            # Never surfaced before because every `for` in the examples
            # and benchmarks iterates a *variable* or a range; a stress
            # test that wrote `for w in ["a", "b", "c"]` found it
            # immediately. The IR backend has always got this right —
            # see `ir/lower.py`'s `_lower_for`.
            if self._claim_temporary(array):
                self._own_in_scope(iterable_scope, "for.seq", array)
            kind, types = self._container_operand(array, "'for'")
            if kind == "map":
                # Iterating a Map yields its keys, matching `_iterate`'s
                # `list(value.keys())`. Snapshotting them into an Array
                # up front also matches: `list(...)` is a copy, so a body
                # that mutates the map doesn't disturb the iteration.
                # That snapshot is a fresh +1 nobody else names, so the
                # loop owns it too.
                key_type, value_type = types
                array = self.builder.call(
                    self.runtime.map_keys(key_type, value_type), [array]
                )
                self._own_in_scope(iterable_scope, "for.keys", array)
                types = key_type
            element_type = types

        iterable_depth = len(self._scopes)
        self._scopes.append(iterable_scope)

        index_slot = self._alloca(_I64, name="for.index")
        self.builder.store(start, index_slot)
        # `_alloca` zero-initializes a managed slot, so the very first
        # iteration's "release the previous value" is a no-op on null.
        # The loop variable is released once at `for.after` rather than
        # per iteration, so `continue` — which jumps straight to the step
        # block — can't release it twice.
        loop_var = self._alloca(element_type, name=stmt.var_name)

        cond_block = self.builder.append_basic_block(name="for.cond")
        body_block = self.builder.append_basic_block(name="for.body")
        step_block = self.builder.append_basic_block(name="for.step")
        after_block = self.builder.append_basic_block(name="for.after")

        self.builder.branch(cond_block)

        self.builder.position_at_end(cond_block)
        index = self.builder.load(index_slot)
        # An array's length is re-read every iteration rather than
        # snapshotted, matching how the reference interpreter iterates a
        # live Python list (CPython's own list iterator re-checks the
        # length each step), so a body that pushes or pops sees the same
        # behavior natively as it does under `omni run`.
        limit = end if end is not None else self.runtime.array_len(self.builder, array)
        self.builder.cbranch(self.builder.icmp_signed("<", index, limit), body_block, after_block)

        self.builder.position_at_end(body_block)
        if array is None:
            element: ir.Value = index
        else:
            # No bounds check here: `index < len` is exactly what this
            # loop's own condition just established, and the data
            # pointer is re-loaded per iteration so a `push` that
            # reallocates mid-loop is still seen correctly.
            data = self.runtime.array_data(self.builder, array)
            element = self.builder.load(self.builder.gep(data, [index], inbounds=True))
        self._store_into_slot(loop_var, element, initialize=False)

        # The loop variable lives in its own scope, so it's invisible
        # after the loop and can shadow an outer name — matching the
        # fresh `Environment` interpreter.py builds per iteration. One
        # reused `alloca` is equivalent here because this backend has no
        # closures to capture a per-iteration binding.
        self._scopes.append({stmt.var_name: loop_var})
        # The recorded depth deliberately *excludes* the loop-variable
        # scope just pushed: `break`/`continue` must not release it, since
        # it is released exactly once at `for.after` below.
        self._loop_stack.append((step_block, after_block, len(self._scopes)))
        try:
            self._lower_stmt(stmt.body)
        finally:
            self._loop_stack.pop()
            self._scopes.pop()
        if not self.builder.block.is_terminated:
            self.builder.branch(step_block)

        # `continue` targets the step block, not the condition — skipping
        # the increment would spin forever.
        self.builder.position_at_end(step_block)
        self.builder.store(
            self.builder.add(self.builder.load(index_slot), ir.Constant(_I64, 1)), index_slot
        )
        self.builder.branch(cond_block)

        self.builder.position_at_end(after_block)
        self._release_scopes(iterable_depth)
        self._scopes.pop()
        if self.is_managed(element_type):
            self._emit_release(self.builder.load(loop_var))

    def _lower_break(self) -> None:
        if not self._loop_stack:
            # The parser/type-checker should already rule this out —
            # fail clearly here rather than crash if that assumption
            # is ever wrong.
            raise LLVMCodegenError("'break' outside a loop")
        assert self.builder is not None
        _, break_target, scope_depth = self._loop_stack[-1]
        self._release_temporaries()
        self._release_scopes(scope_depth)
        self.builder.branch(break_target)

    def _lower_continue(self) -> None:
        if not self._loop_stack:
            raise LLVMCodegenError("'continue' outside a loop")
        assert self.builder is not None
        continue_target, _, scope_depth = self._loop_stack[-1]
        self._release_temporaries()
        self._release_scopes(scope_depth)
        self.builder.branch(continue_target)

    def _lower_let_or_var(self, stmt: LetStmt | VarStmt) -> None:
        # `let` and `var` get identical codegen — both get a stack
        # `alloca` uniformly (see module docstring); the type checker
        # already enforces `let`'s immutability statically, so codegen
        # doesn't need to re-derive it.
        #
        # A directly-top-level `let`/`var` was already promoted to a real
        # LLVM global by `_declare_globals`. Checked by the exact
        # statement object (not just its name), so a *nested* `let`/`var`
        # that merely reuses a global's name (a legitimate shadowing
        # declaration) still gets its own real local alloca rather than
        # being silently skipped.
        assert self.builder is not None
        if id(stmt) in self._promoted_global_stmts:
            global_var = self._globals[stmt.name]
            if id(stmt) not in self._globals_needing_init:
                # A compile-time constant — already set via the global's
                # own `.initializer`, so there is nothing to emit.
                return
            slot_type = global_var.type.pointee
            value = self._coerce_to(self._lower_expr(stmt.value, slot_type), slot_type)
            # A global is initialized exactly once, and then holds its
            # +1 for the rest of the process — never released.
            self._store_into_slot(global_var, value, initialize=False)
            return
        annotated = self._annotation_type(stmt)
        value = self._lower_expr(stmt.value, annotated)
        if isinstance(value.type, ir.VoidType):
            raise LLVMCodegenError(
                f"cannot use the result of a void function to initialize '{stmt.name}' — it has no value"
            )
        if annotated is not None:
            value = self._coerce_to(value, annotated)
        alloca = self._alloca(value.type, name=stmt.name)
        self._store_into_slot(alloca, value, initialize=False)
        self._scopes[-1][stmt.name] = alloca

    def _annotation_type(self, stmt: LetStmt | VarStmt) -> ir.Type | None:
        """The declared type of a `let`/`var`, when it has one and this
        backend can represent it. An annotation this backend can't
        represent isn't an error by itself — the initializer may still
        lower fine — so this returns None rather than raising, and the
        real diagnostic comes from whatever actually needs the type."""
        if stmt.type_annotation is None:
            return None
        try:
            return self._resolve_value_type(stmt.type_annotation, f"'{stmt.name}'")
        except LLVMCodegenError:
            return None

    def _lookup_var(self, name: str) -> ir.AllocaInstr | ir.GlobalVariable | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return self._globals.get(name)

    # -- expressions ----------------------------------------------------

    def _lower_expr(self, expr: Expr, expected: ir.Type | None = None) -> ir.Value:
        # `expected` is the type this expression is being lowered *into*
        # (a declared annotation, a parameter type, the enclosing
        # function's return type, or an assignment target's type), when
        # the call site knows one. Only container literals consult it,
        # and for the same reason `infer.py`'s S5 bidirectional
        # container-literal synthesis exists: `[]` carries no element
        # type of its own, and `let xs: Array<Float> = [1, 2]` has to
        # widen its Int elements. Every other expression ignores it —
        # `_coerce_to` at the call site still handles scalar widening.
        if isinstance(expr, IntLiteral):
            return ir.Constant(_I64, expr.value)
        if isinstance(expr, FloatLiteral):
            return ir.Constant(_F64, expr.value)
        if isinstance(expr, BoolLiteral):
            return ir.Constant(_I1, int(expr.value))
        if isinstance(expr, StringLiteral):
            # M24 — a String literal is now a real, general value (an
            # `i8*` into a global constant, exactly what
            # `_string_constant` already produced for `print`'s own
            # inline-literal special case) usable anywhere, not just as
            # `print`'s direct argument.
            return self._string_constant(expr.value)
        if isinstance(expr, InterpolatedStringExpr):
            return self._lower_interpolated_string(expr)
        if isinstance(expr, ArrayLiteral):
            return self._lower_array_literal(expr, expected)
        if isinstance(expr, MapLiteral):
            return self._lower_map_literal(expr, expected)
        if isinstance(expr, ClassLiteral):
            return self._lower_class_literal(expr)
        if isinstance(expr, MemberExpr):
            return self._lower_member(expr)
        if isinstance(expr, IndexExpr):
            return self._lower_index(expr)
        if isinstance(expr, Identifier):
            return self._lower_identifier(expr)
        if isinstance(expr, UnaryExpr):
            return self._lower_unary(expr)
        if isinstance(expr, BinaryExpr):
            return self._lower_binary(expr)
        if isinstance(expr, AssignExpr):
            return self._lower_assign(expr)
        if isinstance(expr, CallExpr) and isinstance(expr.callee, MemberExpr):
            return self._lower_method_call(expr)
        if isinstance(expr, CallExpr) and isinstance(expr.callee, Identifier):
            name = expr.callee.name
            if name in self._classes:
                return self._lower_construct(expr)
            if name in _PRINT_BUILTINS:
                return self._lower_print_call(expr)
            # A user-defined function wins over a same-named builtin —
            # a top-level `def len(...)` shadows the builtin in the
            # reference interpreter's globals environment too.
            if name in self._functions:
                return self._lower_call(expr)
            if name == "exit":
                return self._lower_exit_call(expr)
            if name in _CONTAINER_BUILTINS:
                return self._lower_container_builtin(expr)
            # Naming the callee beats "doesn't support 'CallExpr' yet",
            # which says nothing about *which* call couldn't be lowered.
            raise LLVMCodegenError(
                f"the native backend doesn't support calling '{name}' yet"
            )
        raise LLVMCodegenError(
            f"the native backend doesn't support '{type(expr).__name__}' yet"
        )

    def _lower_identifier(self, expr: Identifier) -> ir.Value:
        alloca = self._lookup_var(expr.name)
        if alloca is None:
            raise LLVMCodegenError(
                f"the native backend doesn't support this use of '{expr.name}' yet"
            )
        assert self.builder is not None
        return self.builder.load(alloca)

    def _lower_assign(self, expr: AssignExpr) -> ir.Value:
        assert self.builder is not None
        if isinstance(expr.target, IndexExpr):
            return self._lower_index_assign(expr.target, expr.value)
        if isinstance(expr.target, MemberExpr):
            return self._lower_member_assign(expr.target, expr.value)
        if not isinstance(expr.target, Identifier):
            raise LLVMCodegenError(
                "the native backend only supports assigning to a plain "
                "variable, an index target, or a field so far"
            )
        alloca = self._lookup_var(expr.target.name)
        if alloca is None:
            raise LLVMCodegenError(
                f"the native backend doesn't support this use of '{expr.target.name}' yet"
            )
        slot_type = alloca.type.pointee
        value = self._coerce_to(self._lower_expr(expr.value, slot_type), slot_type)
        self._store_into_slot(alloca, value, initialize=False)
        return value

    # -- Array<T> (M25) ---------------------------------------------------

    def _lower_array_literal(self, expr: ArrayLiteral, expected: ir.Type | None) -> ir.Value:
        assert self.builder is not None
        element_type = (
            self.runtime.array_element_type(expected) if expected is not None else None
        )
        if element_type is None:
            if not expr.elements:
                raise LLVMCodegenError(
                    "the native backend needs a type annotation to compile an empty array "
                    "literal (e.g. `let xs: Array<Int> = []`)"
                )
            values = [self._lower_expr(element) for element in expr.elements]
            # A mixed Int/Float literal unifies to Float, matching
            # `numeric_result()`'s Int-widens-to-Float rule.
            element_type = _F64 if any(v.type == _F64 for v in values) else values[0].type
            values = [self._coerce_to(value, element_type) for value in values]
        else:
            values = [
                self._coerce_to(self._lower_expr(element, element_type), element_type)
                for element in expr.elements
            ]

        array = self.builder.call(
            self.runtime.array_new(element_type), [ir.Constant(_I64, len(values))]
        )
        # `array_new` leaves the elements uninitialized on purpose, so a
        # literal costs one allocation plus N stores — no per-element
        # push, growth check, or bounds check.
        data = self.runtime.array_data(self.builder, array)
        for index, value in enumerate(values):
            slot = self.builder.gep(data, [ir.Constant(_I64, index)], inbounds=True)
            # Written directly rather than through `array_set`, so the
            # array's own strong reference has to be taken here.
            self._emit_retain(value)
            self.builder.store(value, slot)
        return self._own_temporary(array)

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

    def _array_operand(self, value: ir.Value, context: str) -> ir.Type:
        element_type = self.runtime.array_element_type(value.type)
        if element_type is None:
            raise LLVMCodegenError(f"the native backend only supports {context} on an Array so far")
        return element_type

    def _container_operand(self, value: ir.Value, context: str):
        container = self._container_of(value)
        if container is None:
            raise LLVMCodegenError(
                f"the native backend only supports {context} on an Array or Map so far"
            )
        return container

    def _lower_map_literal(self, expr: MapLiteral, expected: ir.Type | None) -> ir.Value:
        assert self.builder is not None
        key_value = (
            self.runtime.map_key_value_types(expected) if expected is not None else None
        )
        if key_value is None:
            if not expr.pairs:
                raise LLVMCodegenError(
                    "the native backend needs a type annotation to compile an empty map "
                    "literal (e.g. `let m: Map<String, Int> = {}`)"
                )
            # Lowered pair-by-pair, in source order, so side-effecting
            # key/value expressions run in the same order they do under
            # `omni run`.
            pairs = [
                (self._lower_expr(key), self._lower_expr(value)) for key, value in expr.pairs
            ]
            key_type = _F64 if any(k.type == _F64 for k, _ in pairs) else pairs[0][0].type
            value_type = _F64 if any(v.type == _F64 for _, v in pairs) else pairs[0][1].type
            pairs = [
                (self._coerce_to(key, key_type), self._coerce_to(value, value_type))
                for key, value in pairs
            ]
        else:
            key_type, value_type = key_value
            pairs = [
                (
                    self._coerce_to(self._lower_expr(key, key_type), key_type),
                    self._coerce_to(self._lower_expr(value, value_type), value_type),
                )
                for key, value in expr.pairs
            ]

        mapping = self.builder.call(self.runtime.map_new(key_type, value_type), [])
        setter = self.runtime.map_set(key_type, value_type)
        for key, value in pairs:
            self.builder.call(setter, [mapping, key, value])
        return self._own_temporary(mapping)

    def _lower_index(self, expr: IndexExpr) -> ir.Value:
        assert self.builder is not None
        container = self._lower_expr(expr.object)
        if container.type == _I8_PTR:
            # Read-only character access, matching `_read_index`: a
            # length-1 String, since Omni has no separate Char type.
            index = self._lower_expr(expr.index)
            if index.type != _I64:
                raise LLVMCodegenError("a String index must be an Int")
            # Freshly allocated, so unlike every other index read this
            # one hands back +1.
            return self._own_temporary(
                self.builder.call(self.runtime.string_char_at(), [container, index])
            )
        kind, types = self._container_operand(container, "indexing")
        if kind == "array":
            index = self._lower_expr(expr.index)
            if index.type != _I64:
                raise LLVMCodegenError("an Array index must be an Int")
            return self.builder.call(self.runtime.array_get(types), [container, index])
        key_type, value_type = types
        key = self._coerce_to(self._lower_expr(expr.index, key_type), key_type)
        return self.builder.call(self.runtime.map_get(key_type, value_type), [container, key])

    def _lower_index_assign(self, target: IndexExpr, value_expr: Expr) -> ir.Value:
        assert self.builder is not None
        container = self._lower_expr(target.object)
        kind, types = self._container_operand(container, "indexed assignment")
        if kind == "array":
            index = self._lower_expr(target.index)
            if index.type != _I64:
                raise LLVMCodegenError("an Array index must be an Int")
            value = self._coerce_to(self._lower_expr(value_expr, types), types)
            self.builder.call(self.runtime.array_set(types), [container, index, value])
            return value
        # `m[k] = v` on a Map inserts a new key rather than failing,
        # matching `_assign_index` in the reference interpreter.
        key_type, value_type = types
        key = self._coerce_to(self._lower_expr(target.index, key_type), key_type)
        value = self._coerce_to(self._lower_expr(value_expr, value_type), value_type)
        self.builder.call(self.runtime.map_set(key_type, value_type), [container, key, value])
        return value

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
        self._body_block = body_block
        self.builder = ir.IRBuilder(body_block)
        self._scopes = [{}]
        self._loop_stack = []

    def _finish_function_body(self) -> None:
        assert self._entry_builder is not None and self._body_block is not None
        self._entry_builder.branch(self._body_block)
        self._entry_builder = None
        self._body_block = None

    def _alloca(self, value_type: ir.Type, name: str = "") -> ir.Value:
        """Every stack slot is allocated in its function's **entry
        block**, never in the block being lowered.

        This is standard LLVM practice for a reason: an `alloca` executes
        each time control reaches it, so one emitted inside a loop body
        grows the stack by a slot per iteration until the process dies.
        That was a real, latent bug from M20 until M26b — a plain
        `while i < 2000000 { let x = i * 2 ... }`, with no classes or
        containers anywhere, segfaulted. Entry-block allocas execute
        exactly once and are also what lets LLVM's own mem2reg promote
        them to registers.

        A managed slot is zero-initialized here too, so the very first
        "release whatever was here before" is a harmless no-op on null
        rather than a read of uninitialized stack."""
        assert self._entry_builder is not None
        slot = self._entry_builder.alloca(value_type, name=name)
        if self.is_managed(value_type):
            self._entry_builder.store(ir.Constant(value_type, None), slot)
        return slot

    def _alloca_bytes(self, size: int, name: str = "") -> ir.Value:
        """An entry-block byte buffer — used by the `_stringify_*`
        formatters, which would otherwise grow the stack once per
        iteration when called from inside a loop (see `_alloca`)."""
        assert self._entry_builder is not None
        return self._entry_builder.alloca(_I8, size=ir.Constant(_I64, size), name=name)

    def _emit_retain(self, value: ir.Value) -> None:
        if self.is_managed(value.type):
            assert self.builder is not None
            self.runtime.emit_retain(self.builder, value)

    def _emit_release(self, value: ir.Value) -> None:
        if self.is_managed(value.type):
            assert self.builder is not None
            self.runtime.emit_release(self.builder, value)

    def _own_in_scope(
        self, scope: dict[str, ir.Value], name: str, value: ir.Value
    ) -> None:
        """Park an already-owned (+1) value in a slot belonging to
        `scope`, so that scope's exit releases it on every path.

        Stored, not `_store_into_slot`d: the +1 is already in hand and
        retaining it again would be a leak. The key carries a leading
        space so it can never collide with a source-level identifier —
        this binding is the compiler's, not the program's.
        """
        assert self.builder is not None
        slot = self._alloca(value.type, name=name)
        self.builder.store(value, slot)
        scope[f" {name}"] = slot

    def _claim_temporary(self, value: ir.Value) -> bool:
        """Take a pending +1 temporary out of the statement's release
        list, so the caller becomes responsible for releasing it."""
        for pending in self._owned_temporaries:
            for index, existing in enumerate(pending):
                if existing is value:
                    del pending[index]
                    return True
        return False

    def _own_temporary(self, value: ir.Value) -> ir.Value:
        """Records a freshly *produced* (+1) value as owned by the
        statement currently being lowered. Producers hand back +1;
        loads hand back +0. Whatever is still owned when the statement
        ends is released — that is what reclaims
        `println(Point { x: 1, y: 1 })`, whose result is bound to
        nothing at all."""
        if self.is_managed(value.type):
            self._owned_temporaries[-1].append(value)
        return value

    def _release_temporaries(self, keeping: ir.Value | None = None) -> None:
        assert self.builder is not None
        for value in self._owned_temporaries[-1]:
            if keeping is not None and value is keeping:
                continue
            self._emit_release(value)
        self._owned_temporaries[-1].clear()

    def _release_scopes(self, down_to: int) -> None:
        """Releases every slot bound in the scopes above `down_to`,
        innermost first. Used both by ordinary scope exit and by the
        early exits (`return`/`break`/`continue`), which leave several
        scopes at once."""
        assert self.builder is not None
        for scope in reversed(self._scopes[down_to:]):
            for slot in scope.values():
                if slot is self._init_self_slot:
                    # Ownership was transferred in and is handed straight
                    # back out — see `_define_method`.
                    continue
                if self.is_managed(slot.type.pointee):
                    self._emit_release(self.builder.load(slot))
                    # Cleared, so re-entering this scope — a loop body
                    # reuses the very same entry-block slot every
                    # iteration — releases null next time rather than a
                    # value it already gave up.
                    self.builder.store(ir.Constant(slot.type.pointee, None), slot)

    def _store_into_slot(self, slot: ir.Value, value: ir.Value, *, initialize: bool) -> None:
        """The one place a value is written into a named slot (a `let`/
        `var`, a parameter, a loop variable, a global). The slot takes
        its own strong reference; on reassignment the new value is
        retained *before* the old one is released, so `x = x` can't free
        the value between the two operations."""
        assert self.builder is not None
        if not self.is_managed(value.type):
            self.builder.store(value, slot)
            return
        self._emit_retain(value)
        if initialize:
            self.builder.store(value, slot)
            return
        previous = self.builder.load(slot)
        self.builder.store(value, slot)
        self._emit_release(previous)

    def _class_destroy(self, class_name: str) -> ir.Function:
        """The `destroy` a class instance's header points at: releases
        every field it owns. A class whose fields are all scalars shares
        the no-op destructor rather than getting an empty one of its
        own."""
        struct_type = self._class_types[class_name]
        managed = [
            index
            for index, element in enumerate(struct_type.elements)
            if self.is_managed(element)
        ]
        if not managed:
            return self.runtime.no_op_destroy()

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            instance = builder.bitcast(payload, struct_type.as_pointer())
            for index in managed:
                self.runtime.emit_release(
                    builder, builder.load(self.runtime.struct_field(builder, instance, index))
                )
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

    def _lower_class_literal(self, expr: ClassLiteral) -> ir.Value:
        assert self.builder is not None
        if expr.class_name not in self._classes:
            raise LLVMCodegenError(f"unknown class '{expr.class_name}'")
        instance = self._allocate_instance(expr.class_name)
        # Every declared field must be provided (the type checker and
        # `_eval_ClassLiteral` both enforce it), so the struct is fully
        # initialized here and there is no uninitialized-field case to
        # represent.
        provided = {name: value for name, value in expr.fields}
        for index, field in enumerate(self._classes[expr.class_name].fields):
            if field.name not in provided:
                raise LLVMCodegenError(
                    f"missing field '{field.name}' in class literal for '{expr.class_name}'"
                )
            slot = self.runtime.struct_field(self.builder, instance, index)
            field_type = slot.type.pointee
            value = self._coerce_to(
                self._lower_expr(provided[field.name], field_type), field_type
            )
            # `initialize=True`: the field is being written for the first
            # time, so there is no previous value to release.
            self._store_into_slot(slot, value, initialize=True)
        return self._own_temporary(instance)

    def _lower_construct(self, call: CallExpr) -> ir.Value:
        assert self.builder is not None
        assert isinstance(call.callee, Identifier)
        class_name = call.callee.name
        constructor = self._methods.get((class_name, "__init__"))
        if constructor is None:
            raise LLVMCodegenError(
                f"'{class_name}' has no constructor — use "
                f"'{class_name} {{ field: value, ... }}' instead"
            )
        # One argument shorter than the LLVM signature: `self` is the
        # freshly allocated instance, which the constructor initializes
        # and hands back.
        if len(call.args) != len(constructor.args) - 1:
            raise LLVMCodegenError(
                f"'{class_name}' constructor expects {len(constructor.args) - 1} argument(s), "
                f"got {len(call.args)}"
            )
        instance = self._allocate_instance(class_name)
        args = [instance] + [
            self._coerce_to(self._lower_expr(arg_expr, param.type), param.type)
            for arg_expr, param in zip(call.args, list(constructor.args)[1:])
        ]
        # `_allocate_instance` already produced +1, and `__init__`
        # *consumes* that reference and returns it (its `self` slot is
        # neither retained on entry nor released at exit — see
        # `_define_method`). So only the call's result is registered as
        # an owned temporary; registering the allocation too would
        # double-count the same reference.
        return self._own_temporary(self.builder.call(constructor, args))

    def _lower_member(self, expr: MemberExpr) -> ir.Value:
        assert self.builder is not None
        receiver = self._lower_expr(expr.object)
        class_name = self._class_operand(receiver, f"'.{expr.name}'")
        index = self._field_index(class_name, expr.name)
        return self.builder.load(self.runtime.struct_field(self.builder, receiver, index))

    def _lower_member_assign(self, target: MemberExpr, value_expr: Expr) -> ir.Value:
        assert self.builder is not None
        receiver = self._lower_expr(target.object)
        class_name = self._class_operand(receiver, f"'.{target.name}'")
        index = self._field_index(class_name, target.name)
        slot = self.runtime.struct_field(self.builder, receiver, index)
        field_type = slot.type.pointee
        value = self._coerce_to(self._lower_expr(value_expr, field_type), field_type)
        self._store_into_slot(slot, value, initialize=False)
        return value

    def _lower_method_call(self, call: CallExpr) -> ir.Value:
        assert self.builder is not None
        assert isinstance(call.callee, MemberExpr)
        receiver = self._lower_expr(call.callee.object)
        class_name = self._class_operand(receiver, f"'.{call.callee.name}()'")
        method = self._methods.get((class_name, call.callee.name))
        if method is None:
            raise LLVMCodegenError(
                f"'{class_name}' has no method '{call.callee.name}'"
            )
        if len(call.args) != len(method.args) - 1:
            raise LLVMCodegenError(
                f"'{class_name}.{call.callee.name}' expects {len(method.args) - 1} "
                f"argument(s), got {len(call.args)}"
            )
        args = [receiver] + [
            self._coerce_to(self._lower_expr(arg_expr, param.type), param.type)
            for arg_expr, param in zip(call.args, list(method.args)[1:])
        ]
        return self._own_temporary(self.builder.call(method, args))

    def _class_str(self, class_name: str) -> ir.Function:
        """`Player { name: "Aria", health: 100 }` — matching
        `interpreter.py`'s `_stringify`, which renders field values with
        `_repr` (so a nested String is quoted)."""
        field_names = self._class_field_names(class_name)

        def build(fn, builder):
            instance = fn.args[0]
            instance.name = "self"
            parts: list[str | ir.Value] = [f"{class_name} {{ "]
            for index, field_name in enumerate(field_names):
                if index:
                    parts.append(", ")
                parts.append(f"{field_name}: ")
                parts.append(
                    self.repr_value(
                        builder.load(self.runtime.struct_field(builder, instance, index))
                    )
                )
            parts.append(" }")
            builder.ret(self.build_message(*parts))

        return self.runtime.define_helper(
            f"omni.class.str.{class_name}",
            ir.FunctionType(_I8_PTR, [self._class_types[class_name].as_pointer()]),
            build,
        )

    def _class_equals(self, class_name: str) -> ir.Function:
        """Structural, field-by-field equality — matching `values.equals`,
        which compares `class_name` and then the whole field mapping.
        Never a pointer comparison: two separately built instances with
        equal fields are equal, and `examples/05` checks exactly that."""
        field_names = self._class_field_names(class_name)
        # Field types come from the identified struct, which already
        # holds them resolved — re-resolving the annotation here would be
        # a second answer free to disagree with the first.
        for field_name, field_type in zip(field_names, self._class_types[class_name].elements):
            if self._container_of_type(field_type) is not None:
                raise LLVMCodegenError(
                    f"the native backend can't compare '{class_name}' instances yet — "
                    f"field '{field_name}' is a container, and container equality isn't "
                    f"supported yet"
                )

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"
            unequal_block = fn.append_basic_block(name="unequal")
            for index in range(len(field_names)):
                left_value = builder.load(self.runtime.struct_field(builder, left, index))
                right_value = builder.load(self.runtime.struct_field(builder, right, index))
                nested = self._class_of(left_value.type)
                if nested is not None:
                    same = builder.call(self._class_equals(nested), [left_value, right_value])
                else:
                    same = self.emit_equals(left_value, right_value)
                next_block = fn.append_basic_block(name=f"field{index}.ok")
                builder.cbranch(same, next_block, unequal_block)
                builder.position_at_end(next_block)
            builder.ret(ir.Constant(_I1, 1))
            builder.position_at_end(unequal_block)
            builder.ret(ir.Constant(_I1, 0))

        return self.runtime.define_helper(
            f"omni.class.eq.{class_name}",
            ir.FunctionType(
                _I1,
                [self._class_types[class_name].as_pointer()] * 2,
            ),
            build,
        )

    def _lower_container_builtin(self, call: CallExpr) -> ir.Value:
        assert self.builder is not None
        assert isinstance(call.callee, Identifier)
        name = call.callee.name
        arity = _CONTAINER_BUILTINS[name]
        if len(call.args) != arity:
            raise LLVMCodegenError(f"'{name}' takes exactly {arity} argument(s)")
        container = self._lower_expr(call.args[0])
        if name == "len" and container.type == _I8_PTR:
            # `len` works on Arrays, Maps, and Strings alike (builtins.py's
            # own `_len`).
            return self.builder.call(self._strlen(), [container])
        kind, types = self._container_operand(container, f"'{name}'")

        if kind == "array":
            if name == "len":
                return self.runtime.array_len(self.builder, container)
            if name == "pop":
                # Ownership transfers out of the array to the caller.
                return self._own_temporary(
                    self.builder.call(self.runtime.array_pop(types), [container])
                )
            if name == "push":
                value = self._coerce_to(self._lower_expr(call.args[1], types), types)
                return self.builder.call(self.runtime.array_push(types), [container, value])
            raise LLVMCodegenError(f"'{name}' expects a Map, got an Array")

        key_type, value_type = types
        if name == "len":
            return self.runtime.map_len(self.builder, container)
        if name == "keys":
            return self._own_temporary(
                self.builder.call(self.runtime.map_keys(key_type, value_type), [container])
            )
        if name == "values":
            return self._own_temporary(
                self.builder.call(self.runtime.map_values(key_type, value_type), [container])
            )
        if name in ("has", "remove"):
            key = self._coerce_to(self._lower_expr(call.args[1], key_type), key_type)
            helper = (
                self.runtime.map_has if name == "has" else self.runtime.map_remove
            )(key_type, value_type)
            return self.builder.call(helper, [container, key])
        raise LLVMCodegenError(f"'{name}' expects an Array, got a Map")

    def _lower_unary(self, expr: UnaryExpr) -> ir.Value:
        # M24c — `-x` and `!x`. Absent until now, which is why every
        # negative number across this repo's own tests and examples was
        # written as `0 - x`; `examples/14` couldn't compile at all
        # because of `!validate(n)`.
        assert self.builder is not None
        operand = self._lower_expr(expr.operand)
        if expr.op == "-":
            if operand.type == _I64:
                return self.builder.neg(operand)
            if operand.type == _F64:
                return self.builder.fneg(operand)
            raise LLVMCodegenError("unary '-' only supports Int and Float operands")
        if expr.op == "!":
            # Omni's `!` is defined on Bool (interpreter.py's `_truthy`
            # accepts only Bool); anything else is already a type error
            # the checker rejects before codegen ever runs.
            if operand.type == _I1:
                return self.builder.not_(operand)
            raise LLVMCodegenError("unary '!' only supports Bool operands")
        raise LLVMCodegenError(f"the native backend doesn't support unary '{expr.op}' yet")

    def _lower_binary(self, expr: BinaryExpr) -> ir.Value:
        op = expr.op
        if op == "&&":
            return self._lower_short_circuit(expr.left, expr.right, is_and=True)
        if op == "||":
            return self._lower_short_circuit(expr.left, expr.right, is_and=False)
        assert self.builder is not None
        left = self._lower_expr(expr.left)
        right = self._lower_expr(expr.right)

        if op == "in":
            # `x in container` — checked before the type-based dispatch
            # below, since it's the container (the *right* operand) that
            # decides how this lowers, not the element. On a Map this is
            # key membership, exactly as `_contains` delegates to
            # `_map_has` in the reference interpreter.
            if right.type == _I8_PTR:
                # Substring matching, not element-wise equality — the
                # one case where `in` means something different, exactly
                # as `_contains` documents.
                if left.type != _I8_PTR:
                    raise LLVMCodegenError(
                        "'in' expects a String on the left when testing membership in a String"
                    )
                found = self.builder.call(self._strstr(), [right, left])
                return self.builder.icmp_unsigned(
                    "!=", found, ir.Constant(_I8_PTR, None)
                )
            kind, types = self._container_operand(right, "'in'")
            if kind == "array":
                return self.builder.call(
                    self.runtime.array_contains(types),
                    [right, self._coerce_to(left, types)],
                )
            key_type, value_type = types
            return self.builder.call(
                self.runtime.map_has(key_type, value_type),
                [right, self._coerce_to(left, key_type)],
            )

        class_name = self._class_of(left.type)
        if class_name is not None and left.type == right.type:
            # Structural, field-by-field equality — never a pointer
            # compare. `examples/05` prints `hero == Player { ... }`
            # expecting a *field* comparison, not identity.
            if op not in _EQ_OPS:
                raise LLVMCodegenError(
                    f"the native backend doesn't support '{op}' on class instances"
                )
            same = self.builder.call(self._class_equals(class_name), [left, right])
            return same if op == "==" else self.builder.not_(same)

        if self._container_of(left) is not None or self._container_of(right) is not None:
            # An Array handle is a pointer, so `icmp eq` on two of them
            # would compare *addresses* — silently answering a different
            # question than the reference interpreter's structural
            # `equals`. Rejected outright rather than lowered wrong; a
            # narrow, named gap, same shape as M24a's own `==`-on-String
            # fix (which is why String comparison goes through `strcmp`).
            raise LLVMCodegenError(
                f"the native backend doesn't support '{op}' on Array or Map operands yet"
            )

        if left.type == _F64 or right.type == _F64:
            return self._lower_float_binary(op, left, right)

        if left.type == _I8_PTR or right.type == _I8_PTR:
            return self._lower_string_binary(op, left, right)

        if op in _ARITH_OPS:
            if left.type != _I64 or right.type != _I64:
                raise LLVMCodegenError(f"'{op}' only supports Int operands so far")
            return getattr(self.builder, _ARITH_OPS[op])(left, right)
        if op in _ORDER_OPS:
            if left.type != _I64 or right.type != _I64:
                raise LLVMCodegenError(f"'{op}' only supports Int operands so far")
            return self.builder.icmp_signed(op, left, right)
        if op in _EQ_OPS:
            if left.type != right.type:
                raise LLVMCodegenError(f"'{op}' needs two operands of the same type")
            return self.builder.icmp_signed(op, left, right)
        raise LLVMCodegenError(f"the native backend doesn't support operator '{op}' yet")

    def _lower_float_binary(self, op: str, left: ir.Value, right: ir.Value) -> ir.Value:
        # Reached whenever either operand is already `_F64` — an Int
        # operand mixed with a Float one widens via `sitofp`, matching
        # `numeric_result()`'s Int-widens-to-Float rule (types.py).
        # Float `/` is always true division here — unrelated to S4's
        # Int-only truncating-division fix, which only applies when
        # *both* operands are Int (handled above, before this method is
        # ever reached). `%` isn't included in `_FLOAT_ARITH_OPS` (no
        # `frem` yet) — falls through to the same "unsupported operator"
        # error as any other not-yet-implemented case.
        assert self.builder is not None
        if left.type not in (_I64, _F64) or right.type not in (_I64, _F64):
            raise LLVMCodegenError(f"'{op}' only supports Int/Float operands so far")
        if left.type == _I64:
            left = self.builder.sitofp(left, _F64)
        if right.type == _I64:
            right = self.builder.sitofp(right, _F64)
        if op in _FLOAT_ARITH_OPS:
            return getattr(self.builder, _FLOAT_ARITH_OPS[op])(left, right)
        if op in _FLOAT_ORDER_OPS:
            return self.builder.fcmp_ordered(_FLOAT_ORDER_OPS[op], left, right)
        if op in _FLOAT_EQ_OPS:
            return self.builder.fcmp_ordered(_FLOAT_EQ_OPS[op], left, right)
        raise LLVMCodegenError(f"the native backend doesn't support '{op}' on Float operands yet")

    def _lower_string_binary(self, op: str, left: ir.Value, right: ir.Value) -> ir.Value:
        # M24a — `+` concatenates (since the result length isn't known
        # at compile time); `==`/`!=` do real content comparison via
        # `strcmp`, not `icmp eq i8*, i8*` (which would compare
        # addresses, not the interpreter's actual structural string
        # equality). M24a's named scope cut — the concatenated buffer
        # was never freed — was closed by M26b-2: the result is a +1
        # String owned by the current statement.
        assert self.builder is not None
        if left.type != _I8_PTR or right.type != _I8_PTR:
            raise LLVMCodegenError(f"'{op}' needs two String operands")
        if op == "+":
            return self._own_temporary(self._concat_strings(left, right))
        if op in _EQ_OPS or op in _ORDER_OPS:
            # `strcmp` is three-way, so ordering comes out of the same
            # call equality already used.
            comparison = self.builder.call(self._strcmp(), [left, right])
            return self.builder.icmp_signed(op, comparison, ir.Constant(_I32, 0))
        raise LLVMCodegenError(f"the native backend doesn't support '{op}' on String operands yet")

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
        left_len = self.builder.call(self._strlen(), [left])
        right_len = self.builder.call(self._strlen(), [right])
        total_len = self.builder.add(self.builder.add(left_len, right_len), ir.Constant(_I64, 1))
        buf = self.runtime.string_alloc(self.builder, total_len)
        self.builder.call(self._strcpy(), [buf, left])
        self.builder.call(self._strcat(), [buf, right])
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

    def _lower_interpolated_string(self, expr: InterpolatedStringExpr) -> ir.Value:
        # M24b — `parts` alternates literal segments (StringLiteral)
        # and embedded expressions, always odd length, starting/ending
        # with a (possibly empty) literal segment. Each non-String part
        # is stringified first (_stringify_value), then every part is
        # folded together left-to-right via the same `_concat_strings`
        # primitive `+` already uses — no separate multi-part
        # algorithm. Since M26b-2 each intermediate is released as it is
        # folded away (`fold_strings`), so an interpolation costs one
        # surviving buffer rather than one per part.
        result: ir.Value | None = None
        for part in expr.parts:
            if isinstance(part, StringLiteral):
                part_value = self._string_constant(part.value)
            else:
                part_value = self._stringify_value(self._lower_expr(part))
            result = part_value if result is None else self.fold_strings(result, part_value)
        assert result is not None  # parts is always non-empty (odd length, >= 1)
        return self._own_temporary(result)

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
        rendered = self._stringify_container(value)
        if rendered is not None:
            return rendered
        raise LLVMCodegenError(
            "string interpolation only supports String, Int, Bool, Float, Array, "
            "and Map values so far"
        )

    def _stringify_container(self, value: ir.Value) -> ir.Value | None:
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

    def repr_value(self, value: ir.Value) -> ir.Value:
        """`_stringify_value`, but with Strings quoted — the display form
        used *inside* a container, mirroring `interpreter.py`'s `_repr`
        (`[1, "two", 3]`, not `[1, two, 3]`). +1, like
        `_stringify_value`."""
        if value.type == _I8_PTR:
            quote = self._string_constant('"')
            # `value` is a *borrowed* element of the container being
            # rendered, so the opening concatenation may not consume it;
            # only the intermediate may be folded away.
            opened = self._concat_strings(quote, value)
            return self.fold_strings(opened, quote)
        return self._stringify_value(value)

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

    def _lower_short_circuit(self, left_expr: Expr, right_expr: Expr, is_and: bool) -> ir.Value:
        # Real short-circuit evaluation (basic blocks + a final `phi`),
        # not eager `and`/`or` on both sides — matches the reference
        # interpreter's actual semantics and is the correct pattern once
        # side-effecting operands (function calls) exist in a later
        # milestone, not a shortcut that would need redoing then.
        assert self.builder is not None
        left = self._lower_expr(left_expr)
        if left.type != _I1:
            raise LLVMCodegenError("'&&'/'||' operands must be Bool")

        start_block = self.builder.block
        rhs_block = self.builder.append_basic_block(name="sc.rhs")
        merge_block = self.builder.append_basic_block(name="sc.merge")

        if is_and:
            self.builder.cbranch(left, rhs_block, merge_block)
        else:
            self.builder.cbranch(left, merge_block, rhs_block)

        self.builder.position_at_end(rhs_block)
        right = self._lower_expr(right_expr)
        if right.type != _I1:
            raise LLVMCodegenError("'&&'/'||' operands must be Bool")
        rhs_end_block = self.builder.block
        self.builder.branch(merge_block)

        self.builder.position_at_end(merge_block)
        phi = self.builder.phi(_I1)
        short_circuit_value = ir.Constant(_I1, 0 if is_and else 1)
        phi.add_incoming(short_circuit_value, start_block)
        phi.add_incoming(right, rhs_end_block)
        return phi

    def _lower_exit_call(self, call: CallExpr) -> ir.Value:
        # M24c — `exit(code)` is a clean, deliberate stop with a real
        # process exit code (spec/07; distinct from `panic`), and maps
        # exactly onto libc's own `exit`. Omni's Int is i64 and libc's
        # exit takes an int, so the code is truncated to i32 — the same
        # width a process exit status actually has on every supported
        # platform anyway.
        if len(call.args) != 1:
            raise LLVMCodegenError("'exit' takes exactly one argument (the exit code)")
        assert self.builder is not None
        code = self._lower_expr(call.args[0])
        if code.type != _I64:
            raise LLVMCodegenError("'exit' expects an Int exit code")
        return self.builder.call(self._exit(), [self.builder.trunc(code, _I32)])

    def _lower_print_call(self, call: CallExpr) -> ir.Value:
        if len(call.args) != 1:
            raise LLVMCodegenError(
                "the native backend's print/println only supports a single argument so far"
            )
        assert self.builder is not None
        # M24 — String is now a real value (see _lower_expr's
        # StringLiteral case), so the old "print's own direct-literal
        # special case, checked before general lowering" is gone: a
        # literal argument and a String-typed variable/param/call-
        # result now print identically, through the same `value.type
        # == _I8_PTR` check below.
        value = self._lower_expr(call.args[0])
        if value.type == _I64:
            return self._print_int(value)
        if value.type == _I1:
            return self._print_bool(value)
        if value.type == _F64:
            return self._print_float(value)
        if value.type == _I8_PTR:
            return self.builder.call(self._puts(), [value])
        rendered = self._stringify_container(value)
        if rendered is not None:
            printed = self.builder.call(self._puts(), [rendered])
            self._emit_release(rendered)
            return printed
        raise LLVMCodegenError(
            "the native backend's print/println only supports String, Int, "
            "Bool, Float, Array, and Map values so far"
        )

    # -- helpers ----------------------------------------------------------

    def _puts(self) -> ir.Function:
        # `puts` always appends its own trailing newline — matching
        # print/println's shared reference-interpreter implementation
        # (interpreter.py's `_print`, backed by Python's own `print()`),
        # which also always appends exactly one newline for either name.
        if self._puts_fn is None:
            puts_ty = ir.FunctionType(_I32, [_I8_PTR])
            self._puts_fn = ir.Function(self.module, puts_ty, name="puts")
        return self._puts_fn

    def _exit(self) -> ir.Function:
        if self._exit_fn is None:
            exit_ty = ir.FunctionType(ir.VoidType(), [_I32])
            self._exit_fn = ir.Function(self.module, exit_ty, name="exit")
            # `exit` never returns; telling LLVM so lets it drop the
            # unreachable code that follows a call to it.
            self._exit_fn.attributes.add("noreturn")
        return self._exit_fn

    def _printf(self) -> ir.Function:
        if self._printf_fn is None:
            printf_ty = ir.FunctionType(_I32, [_I8_PTR], var_arg=True)
            self._printf_fn = ir.Function(self.module, printf_ty, name="printf")
        return self._printf_fn

    def _snprintf(self) -> ir.Function:
        if self._snprintf_fn is None:
            snprintf_ty = ir.FunctionType(_I32, [_I8_PTR, _I64, _I8_PTR], var_arg=True)
            self._snprintf_fn = ir.Function(self.module, snprintf_ty, name="snprintf")
        return self._snprintf_fn

    def _strtod(self) -> ir.Function:
        if self._strtod_fn is None:
            strtod_ty = ir.FunctionType(_F64, [_I8_PTR, _I8_PTR.as_pointer()])
            self._strtod_fn = ir.Function(self.module, strtod_ty, name="strtod")
        return self._strtod_fn

    def _strpbrk(self) -> ir.Function:
        if self._strpbrk_fn is None:
            strpbrk_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strpbrk_fn = ir.Function(self.module, strpbrk_ty, name="strpbrk")
        return self._strpbrk_fn

    def _strlen(self) -> ir.Function:
        if self._strlen_fn is None:
            strlen_ty = ir.FunctionType(_I64, [_I8_PTR])
            self._strlen_fn = ir.Function(self.module, strlen_ty, name="strlen")
        return self._strlen_fn

    def _fabs(self) -> ir.Function:
        if self._fabs_fn is None:
            fabs_ty = ir.FunctionType(_F64, [_F64])
            self._fabs_fn = ir.Function(self.module, fabs_ty, name="fabs")
        return self._fabs_fn

    def _malloc(self) -> ir.Function:
        if self._malloc_fn is None:
            malloc_ty = ir.FunctionType(_I8_PTR, [_I64])
            self._malloc_fn = ir.Function(self.module, malloc_ty, name="malloc")
        return self._malloc_fn

    def _free(self) -> ir.Function:
        if self._free_fn is None:
            free_ty = ir.FunctionType(ir.VoidType(), [_I8_PTR])
            self._free_fn = ir.Function(self.module, free_ty, name="free")
        return self._free_fn

    def _realloc(self) -> ir.Function:
        if self._realloc_fn is None:
            realloc_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I64])
            self._realloc_fn = ir.Function(self.module, realloc_ty, name="realloc")
        return self._realloc_fn

    def _write(self) -> ir.Function:
        # POSIX `write(fd, buf, count)` — used only by the runtime's
        # panic path, to reach fd 2 without needing the platform's
        # `stderr` FILE* global (spelled `__stderrp` on macOS, `stderr`
        # on glibc). See llvm_runtime.RuntimeHelpers.panic.
        if self._write_fn is None:
            write_ty = ir.FunctionType(_I64, [_I32, _I8_PTR, _I64])
            self._write_fn = ir.Function(self.module, write_ty, name="write")
        return self._write_fn

    def _strcpy(self) -> ir.Function:
        if self._strcpy_fn is None:
            strcpy_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strcpy_fn = ir.Function(self.module, strcpy_ty, name="strcpy")
        return self._strcpy_fn

    def _strcat(self) -> ir.Function:
        if self._strcat_fn is None:
            strcat_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strcat_fn = ir.Function(self.module, strcat_ty, name="strcat")
        return self._strcat_fn

    def _strstr(self) -> ir.Function:
        # Backs `sub in s` — substring matching, which is what `in`
        # means for a String (see interpreter.py's `_contains`).
        if self._strstr_fn is None:
            strstr_ty = ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR])
            self._strstr_fn = ir.Function(self.module, strstr_ty, name="strstr")
        return self._strstr_fn

    def _strcmp(self) -> ir.Function:
        if self._strcmp_fn is None:
            strcmp_ty = ir.FunctionType(_I32, [_I8_PTR, _I8_PTR])
            self._strcmp_fn = ir.Function(self.module, strcmp_ty, name="strcmp")
        return self._strcmp_fn

    def _print_int(self, value: ir.Value) -> ir.Value:
        assert self.builder is not None
        fmt_ptr = self._string_constant("%lld\n")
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
            data = bytearray(text.encode("utf-8")) + b"\x00"
            arr_ty = ir.ArrayType(_I8, len(data))
            header_ty = self.runtime.header_type()
            literal_ty = ir.LiteralStructType([header_ty, arr_ty])
            name = f".str.{self._string_counter}"
            self._string_counter += 1
            global_var = ir.GlobalVariable(self.module, literal_ty, name=name)
            global_var.linkage = "private"
            global_var.unnamed_addr = True
            global_var.align = 8
            global_var.initializer = ir.Constant(
                literal_ty,
                [
                    ir.Constant(
                        header_ty,
                        [
                            ir.Constant(_I64, IMMORTAL_REFCOUNT),
                            self.runtime.no_op_destroy(),
                        ],
                    ),
                    ir.Constant(arr_ty, data),
                ],
            )
            self._string_constants[text] = global_var
        return global_var

    def _string_constant(self, text: str) -> ir.Value:
        # Instruction form (a real `getelementptr` in the current
        # block) — for use inside a function/`main` body, where a
        # builder position exists. Field 1 is the character data; field
        # 0 is the ARC header nothing outside retain/release ever names.
        assert self.builder is not None
        global_var = self._get_or_create_string_global(text)
        zero = ir.Constant(_I32, 0)
        return self.builder.gep(
            global_var, [zero, ir.Constant(_I32, 1), zero], inbounds=True
        )

    def _string_constant_static(self, text: str) -> ir.Constant:
        # Constant-expression form (no builder/basic block needed) —
        # for use as another global's own `.initializer`, e.g. a
        # top-level `var greeting = "hi"` promoted to a real LLVM
        # global by `_declare_globals`, which runs before any function
        # body (and its builder) exists.
        global_var = self._get_or_create_string_global(text)
        zero = ir.Constant(_I32, 0)
        return global_var.gep([zero, ir.Constant(_I32, 1), zero])


def compile_to_object(
    program: Program,
    module_name: str = "omni_module",
    instrument: bool = False,
    via_ir: bool | None = None,
) -> bytes:
    """AST -> verified LLVM module -> native object-file bytes, all via
    llvmlite's own bundled LLVM. No system LLVM/clang involved for this
    step — only the final link (see cli.py's `cmd_build`) needs one.

    `via_ir` selects the path from source to LLVM: through OmniIR (Phase
    D, D2) or through the original AST tree walk. It exists so the two
    can be diffed against each other on real programs — the switch-over's
    entire verification argument is that they produce identical output —
    and defaults to `USE_OMNIIR` below.
    """
    if via_ir is None:
        via_ir = USE_OMNIIR
    if via_ir:
        from .infer import TypeChecker
        from .llvm_from_ir import compile_typed_program

        # A program reaching the backend has normally been type-checked
        # already (`cmd_build` does it), but `compile_to_object` is also
        # called directly, and OmniIR is typed — so the checker runs here
        # rather than the IR guessing.
        typed = TypeChecker().check_program(program, {}, "")
        module = compile_typed_program(typed, module_name, instrument=instrument)
    else:
        codegen = LLVMCodegen(module_name, instrument=instrument)
        module = codegen.compile_program(program)

    llvm_binding.initialize_native_target()
    llvm_binding.initialize_native_asmprinter()

    mod_ref = llvm_binding.parse_assembly(str(module))
    mod_ref.verify()

    target = llvm_binding.Target.from_triple(llvm_binding.get_process_triple())
    # `reloc="pic"` is required on macOS — the default relocation model
    # produces object code with text relocations that modern macOS `ld`
    # refuses to link ("Illegal text-relocations"), found by actually
    # linking and running a real binary during M19's setup, not assumed.
    target_machine = target.create_target_machine(reloc="pic", codemodel="small")
    return target_machine.emit_object(mod_ref)
