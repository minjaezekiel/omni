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
    AssignExpr,
    BinaryExpr,
    Block,
    BoolLiteral,
    BreakStmt,
    CallExpr,
    ContinueStmt,
    Expr,
    ExprStmt,
    FloatLiteral,
    FunctionDecl,
    Identifier,
    IfStmt,
    InterpolatedStringExpr,
    IntLiteral,
    LetStmt,
    Program,
    ReturnStmt,
    StringLiteral,
    Stmt,
    VarStmt,
    WhileStmt,
)

_I1 = ir.IntType(1)
_I8 = ir.IntType(8)
_I8_PTR = _I8.as_pointer()
_I32 = ir.IntType(32)
_I64 = ir.IntType(64)
_F64 = ir.DoubleType()

_PRINT_BUILTINS = ("print", "println")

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


class LLVMCodegenError(Exception):
    """A construct outside the native backend's currently-supported
    subset was encountered. Distinct from `OmniError`: the source
    program already parsed and type-checked successfully — this is
    strictly a codegen-coverage limitation, not a program error."""


class LLVMCodegen:
    def __init__(self, module_name: str = "omni_module") -> None:
        self.module = ir.Module(name=module_name)
        self.module.triple = llvm_binding.get_process_triple()
        self._puts_fn: ir.Function | None = None
        self._printf_fn: ir.Function | None = None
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

    def compile_program(self, program: Program) -> ir.Module:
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
        main_statements = tuple(stmt for stmt in program.statements if not isinstance(stmt, FunctionDecl))

        self._declare_globals(main_statements)
        for decl in function_decls:
            self._declare_function(decl)
        for decl in function_decls:
            self._define_function(decl)

        main_ty = ir.FunctionType(_I32, [])
        main_fn = ir.Function(self.module, main_ty, name="main")
        block = main_fn.append_basic_block(name="entry")
        self.builder = ir.IRBuilder(block)
        self._scopes = [{}]
        self._loop_stack = []
        self._current_return_type = None

        self._lower_stmts(main_statements)

        if not self.builder.block.is_terminated:
            self.builder.ret(ir.Constant(_I32, 0))
        return self.module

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
        # child Environment) `let`/`var` with a literal initializer
        # (Int/Float/Bool/String) into a real LLVM global, unconditionally
        # — simpler than first checking which ones any function actually
        # references, and an unreferenced global is harmless (a few
        # unused bytes, not a correctness concern). Declared *before*
        # any function body is defined, so a function can already
        # resolve a reference to one while being compiled (see
        # `_lookup_var`'s fallback). A non-literal top-level initializer
        # (e.g. `var x = someCall()`) is a real, narrower, still-open
        # gap — not promoted, so a function referencing it still raises
        # today's "doesn't support this use of X yet," now honestly
        # scoped to exactly that remaining case.
        for stmt in main_statements:
            if not isinstance(stmt, (LetStmt, VarStmt)):
                continue
            const_fn = self._GLOBAL_LITERAL_CONSTANTS.get(type(stmt.value))
            if const_fn is not None:
                initializer = const_fn(stmt.value)
            elif isinstance(stmt.value, StringLiteral):
                initializer = self._string_constant_static(stmt.value.value)
            else:
                continue
            global_var = ir.GlobalVariable(self.module, initializer.type, name=f".global.{stmt.name}")
            global_var.linkage = "private"
            global_var.initializer = initializer
            self._globals[stmt.name] = global_var
            self._promoted_global_stmts.add(id(stmt))

    # -- functions (M23) ------------------------------------------------

    def _resolve_value_type(self, type_expr, context: str) -> ir.Type:
        if type_expr is None:
            raise LLVMCodegenError(f"{context} needs an explicit type — the native backend can't infer it")
        llvm_type = _LLVM_VALUE_TYPES.get(type_expr.name)
        if llvm_type is None or type_expr.args:
            raise LLVMCodegenError(
                f"{context} must be Int, Bool, Float, or String so far — got '{type_expr.name}'"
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
        block = fn.append_basic_block(name="entry")
        self.builder = ir.IRBuilder(block)
        # A fresh top-level scope per function — supersedes the
        # originally-planned "reset a flat self._vars dict" (that plan
        # predates S3's real scope chain; pushing a fresh top-level
        # scope onto the same chain is the natural equivalent now).
        self._scopes = [{}]
        self._loop_stack = []
        self._current_return_type = fn.function_type.return_type

        # Parameters are mutable in Omni (interpreter.py's `call_env
        # .define(param.name, arg, mutable=True)` — no let/var
        # distinction for params), so each gets its own `alloca` slot
        # like `let`/`var` already do, not just a bare SSA value, so a
        # later reassignment inside the body works.
        for param, arg_value in zip(decl.params, fn.args):
            alloca = self.builder.alloca(arg_value.type, name=param.name)
            self.builder.store(arg_value, alloca)
            self._scopes[-1][param.name] = alloca

        self._lower_stmts(decl.body.statements)

        if not self.builder.block.is_terminated:
            if isinstance(self._current_return_type, ir.VoidType):
                self.builder.ret_void()
            else:
                raise LLVMCodegenError(
                    f"function '{decl.name}' must return a value on every path (declared to "
                    f"return {self._current_return_type}, but at least one path falls through "
                    f"without a 'return')"
                )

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
        args = [self._coerce_to(self._lower_expr(arg_expr), param.type) for arg_expr, param in zip(expr.args, fn.args)]
        return self.builder.call(fn, args)

    def _lower_return(self, stmt: ReturnStmt) -> None:
        assert self.builder is not None
        is_void = isinstance(self._current_return_type, ir.VoidType) or self._current_return_type is None
        if stmt.value is None:
            if not is_void:
                raise LLVMCodegenError(
                    f"the native backend doesn't support a bare 'return' from a function "
                    f"declared to return {self._current_return_type} yet"
                )
            self.builder.ret_void()
            return
        if is_void:
            raise LLVMCodegenError(
                "the native backend doesn't support returning a value from a function with "
                "no declared return type yet"
            )
        value = self._lower_expr(stmt.value)
        self.builder.ret(self._coerce_to(value, self._current_return_type))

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
        if isinstance(stmt, BreakStmt):
            self._lower_break()
            return
        if isinstance(stmt, ContinueStmt):
            self._lower_continue()
            return
        if isinstance(stmt, ReturnStmt):
            self._lower_return(stmt)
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
        self._loop_stack.append((cond_block, after_block))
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

    def _lower_break(self) -> None:
        if not self._loop_stack:
            # The parser/type-checker should already rule this out —
            # fail clearly here rather than crash if that assumption
            # is ever wrong.
            raise LLVMCodegenError("'break' outside a loop")
        assert self.builder is not None
        _, break_target = self._loop_stack[-1]
        self.builder.branch(break_target)

    def _lower_continue(self) -> None:
        if not self._loop_stack:
            raise LLVMCodegenError("'continue' outside a loop")
        assert self.builder is not None
        continue_target, _ = self._loop_stack[-1]
        self.builder.branch(continue_target)

    def _lower_let_or_var(self, stmt: LetStmt | VarStmt) -> None:
        # `let` and `var` get identical codegen — both get a stack
        # `alloca` uniformly (see module docstring); the type checker
        # already enforces `let`'s immutability statically, so codegen
        # doesn't need to re-derive it.
        #
        # A directly-top-level `let`/`var` with a literal initializer
        # was already promoted to a real LLVM global by
        # `_declare_globals`, with its value already set via the
        # global's own `.initializer` — nothing left to do here. Checked
        # by the exact statement object (not just its name), so a
        # *nested* `let`/`var` that merely reuses a global's name (a
        # legitimate shadowing declaration) still gets its own real
        # local alloca rather than being silently skipped.
        if id(stmt) in self._promoted_global_stmts:
            return
        assert self.builder is not None
        value = self._lower_expr(stmt.value)
        if isinstance(value.type, ir.VoidType):
            raise LLVMCodegenError(
                f"cannot use the result of a void function to initialize '{stmt.name}' — it has no value"
            )
        alloca = self.builder.alloca(value.type, name=stmt.name)
        self.builder.store(value, alloca)
        self._scopes[-1][stmt.name] = alloca

    def _lookup_var(self, name: str) -> ir.AllocaInstr | ir.GlobalVariable | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return self._globals.get(name)

    # -- expressions ----------------------------------------------------

    def _lower_expr(self, expr: Expr) -> ir.Value:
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
        if isinstance(expr, Identifier):
            return self._lower_identifier(expr)
        if isinstance(expr, BinaryExpr):
            return self._lower_binary(expr)
        if isinstance(expr, AssignExpr):
            return self._lower_assign(expr)
        if isinstance(expr, CallExpr) and isinstance(expr.callee, Identifier):
            if expr.callee.name in _PRINT_BUILTINS:
                return self._lower_print_call(expr)
            if expr.callee.name in self._functions:
                return self._lower_call(expr)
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
        if not isinstance(expr.target, Identifier):
            raise LLVMCodegenError(
                "the native backend only supports assigning to a plain "
                "variable (not an index/member target) so far"
            )
        alloca = self._lookup_var(expr.target.name)
        if alloca is None:
            raise LLVMCodegenError(
                f"the native backend doesn't support this use of '{expr.target.name}' yet"
            )
        assert self.builder is not None
        value = self._lower_expr(expr.value)
        self.builder.store(value, alloca)
        return value

    def _lower_binary(self, expr: BinaryExpr) -> ir.Value:
        op = expr.op
        if op == "&&":
            return self._lower_short_circuit(expr.left, expr.right, is_and=True)
        if op == "||":
            return self._lower_short_circuit(expr.left, expr.right, is_and=False)
        assert self.builder is not None
        left = self._lower_expr(expr.left)
        right = self._lower_expr(expr.right)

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
        # M24a — `+` concatenates (via `malloc`+`strcpy`+`strcat`, since
        # the result length isn't known at compile time); `==`/`!=` do
        # real content comparison via `strcmp`, not `icmp eq i8*, i8*`
        # (which would compare addresses, not the interpreter's actual
        # structural string equality). DELIBERATE, NAMED SCOPE CUT: the
        # concatenated buffer is `malloc`'d and never freed — real
        # memory management for heap-allocated Strings needs a real
        # ownership story, deferred until Classes/ARC land in this
        # backend (a future milestone), not silently assumed away.
        assert self.builder is not None
        if left.type != _I8_PTR or right.type != _I8_PTR:
            raise LLVMCodegenError(f"'{op}' needs two String operands")
        if op == "+":
            return self._concat_strings(left, right)
        if op in ("==", "!="):
            comparison = self.builder.call(self._strcmp(), [left, right])
            return self.builder.icmp_signed(op, comparison, ir.Constant(_I32, 0))
        raise LLVMCodegenError(f"the native backend doesn't support '{op}' on String operands yet")

    def _concat_strings(self, left: ir.Value, right: ir.Value) -> ir.Value:
        # Shared by `+` (M24a) and string interpolation (M24b, which
        # folds an arbitrary number of parts together via repeated
        # pairwise concatenation, reusing this exact primitive rather
        # than a separate multi-part algorithm). Same M24a scope cut
        # applies here too: the buffer is never freed.
        assert self.builder is not None
        left_len = self.builder.call(self._strlen(), [left])
        right_len = self.builder.call(self._strlen(), [right])
        total_len = self.builder.add(self.builder.add(left_len, right_len), ir.Constant(_I64, 1))
        buf = self.builder.call(self._malloc(), [total_len])
        self.builder.call(self._strcpy(), [buf, left])
        self.builder.call(self._strcat(), [buf, right])
        return buf

    def _lower_interpolated_string(self, expr: InterpolatedStringExpr) -> ir.Value:
        # M24b — `parts` alternates literal segments (StringLiteral)
        # and embedded expressions, always odd length, starting/ending
        # with a (possibly empty) literal segment. Each non-String part
        # is stringified first (_stringify_value), then every part is
        # folded together left-to-right via the same `_concat_strings`
        # primitive `+` already uses — no separate multi-part
        # algorithm, and the same "buffer is never freed" scope cut
        # from M24a applies to each intermediate concatenation here too.
        result: ir.Value | None = None
        for part in expr.parts:
            if isinstance(part, StringLiteral):
                part_value = self._string_constant(part.value)
            else:
                part_value = self._stringify_value(self._lower_expr(part))
            result = part_value if result is None else self._concat_strings(result, part_value)
        assert result is not None  # parts is always non-empty (odd length, >= 1)
        return result

    def _stringify_value(self, value: ir.Value) -> ir.Value:
        if value.type == _I64:
            return self._stringify_int(value)
        if value.type == _I1:
            return self._stringify_bool(value)
        if value.type == _F64:
            return self._stringify_float(value)
        if value.type == _I8_PTR:
            return value
        raise LLVMCodegenError(
            "string interpolation only supports String, Int, Bool, and Float values so far"
        )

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
        raise LLVMCodegenError(
            "the native backend's print/println only supports String, Int, "
            "Bool, and Float values so far"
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
        buf = self.builder.alloca(_I8, size=ir.Constant(_I64, 24), name="ibuf")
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
        assert self.builder is not None
        buf = self._stringify_float(value)
        return self.builder.call(self._puts(), [buf])

    def _stringify_float(self, value: ir.Value) -> ir.Value:
        # M24b — the "format into a buffer" half of what used to be
        # `_print_float`'s whole body; `_print_float` above is now a
        # thin wrapper (this buffer + `puts`). Returns the buffer
        # itself (not yet printed) so string interpolation can
        # concatenate it like any other String value.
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

        buf = self.builder.alloca(_I8, size=ir.Constant(_I64, _FLOAT_BUF_SIZE), name="fbuf")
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
        global_var = self._string_constants.get(text)
        if global_var is None:
            data = bytearray(text.encode("utf-8")) + b"\x00"
            arr_ty = ir.ArrayType(_I8, len(data))
            name = f".str.{self._string_counter}"
            self._string_counter += 1
            global_var = ir.GlobalVariable(self.module, arr_ty, name=name)
            global_var.global_constant = True
            global_var.linkage = "private"
            global_var.unnamed_addr = True
            global_var.initializer = ir.Constant(arr_ty, data)
            self._string_constants[text] = global_var
        return global_var

    def _string_constant(self, text: str) -> ir.Value:
        # Instruction form (a real `getelementptr` in the current
        # block) — for use inside a function/`main` body, where a
        # builder position exists.
        assert self.builder is not None
        global_var = self._get_or_create_string_global(text)
        zero = ir.Constant(_I32, 0)
        return self.builder.gep(global_var, [zero, zero], inbounds=True)

    def _string_constant_static(self, text: str) -> ir.Constant:
        # Constant-expression form (no builder/basic block needed) —
        # for use as another global's own `.initializer`, e.g. a
        # top-level `var greeting = "hi"` promoted to a real LLVM
        # global by `_declare_globals`, which runs before any function
        # body (and its builder) exists.
        global_var = self._get_or_create_string_global(text)
        zero = ir.Constant(_I32, 0)
        return global_var.gep([zero, zero])


def compile_to_object(program: Program, module_name: str = "omni_module") -> bytes:
    """AST -> verified LLVM module -> native object-file bytes, all via
    llvmlite's own bundled LLVM. No system LLVM/clang involved for this
    step — only the final link (see cli.py's `cmd_build`) needs one."""
    codegen = LLVMCodegen(module_name)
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
