"""AST -> OmniIR.

Phase D, D2. This is the pass that turns Omni's tree-shaped, scoped,
mutable-variable AST into typed SSA with ownership written down.

Three jobs, and they are worth naming separately because each replaces
something the old backend did implicitly:

1. **Types come from the type checker.** `llvm_codegen._static_type_of`
   re-derived types from LLVM values, which meant it could only recover
   what survived the trip to machine types — `Array<Int>` and
   `Array<Any>` look the same once both are a pointer. Here every
   expression's type is read from `TypedProgram`, the record the checker
   already produced. (`_static_type_of` was deleted in D2d's cleanup.)

2. **Control flow becomes a real CFG.** `if`, `while`, `for`, `break`,
   `continue` and short-circuit `&&`/`||` all become blocks and branches,
   and mutable locals become SSA values via `build.py`'s SSA
   construction. Nothing lives in a stack slot.

3. **Ownership becomes explicit `dup`/`drop`.** The rules are M26b's,
   unchanged — producers hand back +1, loads are +0, storing into a slot
   takes ownership, a scope exit releases what it declared. What changes
   is that they are now *instructions in the IR* rather than emissions
   buried in the backend, which is the whole precondition for D3 being
   able to remove them.

The scope cuts are deliberately identical to the existing backend's: an
unsupported construct raises with the same wording it always did, so a
program that could not be compiled natively before still cannot be, and
says so the same way.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from .. import ast_nodes as ast
from ..infer import TypedProgram
from ..freevars import free_names
from ..types import (
    AnyType,
    ArrayType,
    BoolType,
    ClassTypeRef,
    EnumTypeRef,
    FloatType,
    FunctionType,
    IntType,
    MapType,
    NoneType,
    OptionType,
    ResultType,
    SizedIntType,
    StringType,
    TaskType,
    Type,
    TypeVar,
    substitute,
)
from .build import IRBuilder
from .core import (
    VOID,
    IRError,
    Block,
    ClassLayout,
    ClosureLayout,
    ExternFunction,
    EnumLayout,
    Const,
    FuncRef,
    Function,
    Global,
    GlobalRef,
    Module,
    Ownership,
    Param,
    Value,
    is_managed,
)

INT = IntType()
FLOAT = FloatType()
BOOL = BoolType()
STRING = StringType()
#: The unit type. One always-zero bit as an enum payload; `void` in a
#: return position (`_return_type_of`). M49.
NONE = NoneType()
ANY = AnyType()

PRINT_BUILTINS = ("print", "println")
#: M38 — `read_file`/`write_file`, each one opcode.
FILE_BUILTINS = {
    "read_file": 1,
    "write_file": 2,
    # M44 — each returns a `Result`, so each goes through the same
    # path: the checker gives the result type and the enum layout
    # is registered before the emitter asks for it.
    "file_size": 1,
    "mkdir": 1,
    "append_file": 2,
    "list_dir": 1,
}
#: `exists`/`is_dir` — a `Bool`, so no enum layout to register.
PATH_PREDICATES = ("exists", "is_dir")
#: Standard input. Zero operands, like `args`: the stream is a property
#: of the process, not a value anything was passed.
STDIN_BUILTINS = ("read_line", "read_all")
#: M46 — the clocks, by operand count. `sleep_ns` is here rather than
#: with the file builtins because it returns nothing: there is no
#: `Result` to unwrap, since a sleep that is interrupted has still
#: slept, and the caller that cares re-reads the clock.
CLOCK_BUILTINS = {"now_ns": 0, "monotonic_ns": 0, "sleep_ns": 1}
#: M47 — the process and its environment, by operand count. Every one
#: of these returns a value, so they all go through the same path as
#: `FILE_BUILTINS`: whatever enum the checker gave the result (`Option`
#: for `getenv`, `Result` for the rest) is registered before the emitter
#: asks for it. `pid` returns a plain `Int` and `environ` a `Map`.
PROCESS_BUILTINS = {
    "getenv": 1,
    "setenv": 2,
    "unsetenv": 1,
    "environ": 0,
    "cwd": 0,
    "chdir": 1,
    "remove_file": 1,
    "rmdir": 1,
    "rename": 2,
    "pid": 0,
}


def _contains_assignment(node: object) -> bool:
    """Is there an `AssignExpr` anywhere under `node`?

    Walked over dataclass fields rather than over a list of node types,
    so a node kind this function has never been taught about is still
    searched. The only caller uses it to *decline* an optimisation, so
    the safe answer when in doubt is True — and a generic walk cannot
    accidentally answer False by not knowing about something.
    """
    import dataclasses

    if isinstance(node, ast.AssignExpr):
        return True
    if isinstance(node, (list, tuple)):
        return any(_contains_assignment(item) for item in node)
    if not dataclasses.is_dataclass(node):
        return False
    return any(
        _contains_assignment(getattr(node, field.name))
        for field in dataclasses.fields(node)
    )


def _contains_any(type_: Type) -> bool:
    """Whether `Any` appears anywhere in a type.

    M38 gave `Any` a machine representation (a tagged heap box, ADR
    #52), so this no longer means "cannot be lowered" — it is now only
    asked where a *bare* `Any` really is the checker's "I had nothing to
    infer from" answer rather than a type the program asked for. See
    `_reject_unlowerable_let`.
    """
    if isinstance(type_, AnyType):
        return True
    if isinstance(type_, ArrayType):
        return _contains_any(type_.element)
    if isinstance(type_, MapType):
        return _contains_any(type_.key) or _contains_any(type_.value)
    return False

#: Container free functions. Omni has no `arr.push(x)` method syntax —
#: dot dispatch exists only for user-defined classes.
CONTAINER_BUILTINS = {"len": 1, "push": 2, "pop": 1, "has": 2, "keys": 1, "values": 1, "remove": 2}

#: The failure model (M31). Neither is lowered as a call: `panic` *is* a
#: terminator, and `assert` *is* a branch. That is what lets the verifier
#: see that nothing after a panic runs, and what makes a passing assert
#: cost one compare and one not-taken branch — the price Rust and C++
#: pay, and the reason the message is built in the failing block only.
PANIC_BUILTINS = {"panic": 1, "assert": 2}

#: `Option`/`Result` inspection (M32). After M29 each of these is a tag
#: compare or a payload read against an enum that already exists, so
#: none of them allocates and none of them calls.
OPTION_BUILTINS = {
    "is_some": 1,
    "is_none": 1,
    "is_ok": 1,
    "is_err": 1,
    "unwrap": 1,
    "unwrap_err": 1,
}

#: The String library (M33), as name -> (opcode, attrs). Only the
#: functions whose result *is* the opcode's result live here; `find`,
#: `to_int` and `to_float` build an `Option` around theirs and are
#: handled separately, and `to_string` is the `to_str` the interpolation
#: path has always used.
#: name -> (opcode, attrs, parameter types, result type). The types are
#: written out rather than read back from the checker so that this table
#: and spec/09's are one diff apart; `_lower_expr` gets the expected
#: type for each argument, which is what coerces an `Int` literal into
#: `repeat`'s count without a special case.
STRING_BUILTINS = {
    "split": ("str_split", None, (STRING, STRING), ArrayType(STRING)),
    "join": ("str_join", None, (ArrayType(STRING), STRING), STRING),
    "trim": ("str_trim", {"side": "both"}, (STRING,), STRING),
    "trim_start": ("str_trim", {"side": "start"}, (STRING,), STRING),
    "trim_end": ("str_trim", {"side": "end"}, (STRING,), STRING),
    "upper": ("str_case", {"case": "upper"}, (STRING,), STRING),
    "lower": ("str_case", {"case": "lower"}, (STRING,), STRING),
    "replace": ("str_replace", None, (STRING, STRING, STRING), STRING),
    "repeat": ("str_repeat", None, (STRING, INT), STRING),
    "starts_with": ("str_starts_with", None, (STRING, STRING), BOOL),
    "ends_with": ("str_ends_with", None, (STRING, STRING), BOOL),
    "substring": ("str_substring", None, (STRING, INT, INT), STRING),
    "chars": ("str_chars", None, (STRING,), ArrayType(STRING)),
}

#: The three that hand back an `Option`, as name -> (test opcode, read
#: opcode, parameter types, payload type). `find`'s "test" is a compare
#: against its own -1 sentinel rather than a separate instruction, which
#: is why its test entry is None.
OPTION_STRING_BUILTINS = {
    "find": (None, "str_find", (STRING, STRING), INT),
    "to_int": ("str_is_int", "str_to_int", (STRING,), INT),
    "to_float": ("str_is_float", "str_to_float", (STRING,), FLOAT),
}

#: The numeric library (M34). `abs`/`min`/`max` are polymorphic over
#: `Int` and `Float` and so carry no fixed types here; the rest take
#: Floats and are listed with what they hand back.
NUMERIC_BUILTINS = {"abs", "min", "max", "sqrt", "pow", "floor", "ceil", "round"}

#: M41 — modular arithmetic. Plain LLVM `add`/`sub`/`mul` with no
#: overflow flags, which is precisely what wrapping means.
WRAPPING_BUILTINS = {"wrapping_add": "wadd", "wrapping_sub": "wsub", "wrapping_mul": "wmul"}

#: `sort`/`reverse` mutate in place and return nil, like `push`.
ARRAY_ORDER_BUILTINS = {"sort": "array_sort", "reverse": "array_reverse"}

#: The higher-order Array builtins — each takes a function value and is
#: lowered to a counted loop that `closure_call`s it per element (M35),
#: rather than to a runtime helper, so it works for any element/result
#: type with no per-type C code and reuses the array ops and ARC the
#: backend already has.
MAP_HOF_BUILTINS = {"map", "filter", "reduce"}

#: The four predicates, as (does it want an Option?, which variant).
#: `is_none` asks about `none` rather than negating `is_some` because
#: both spellings are one `icmp` and the positive one reads as what it
#: is; `Option` has exactly two variants, so they agree by construction.
_TAG_TESTS = {
    "is_some": (True, "Some"),
    "is_none": (True, "none"),
    "is_ok": (False, "Ok"),
    "is_err": (False, "Err"),
}

ARITH_OPS = {"+": "iadd", "-": "isub", "*": "imul", "/": "idiv", "%": "imod"}
# M41 — bitwise. Kept separate from ARITH_OPS because the two answer
# `_wider_int` differently: a shift's result takes the *left* operand's
# type, never a common one, since the count is not a second value of the
# same kind.
BIT_OPS = {"&": "band", "|": "bor", "^": "bxor"}
SHIFT_OPS = {"<<": "shl", ">>": "shr"}
#: `%` on Floats is `frem`, which truncates like C's `fmod` — the
#: remainder takes the sign of the *dividend*, matching the rule Int
#: `%` already follows. Added in M34; before that it was a native
#: scope cut while `omni run` computed it.
FLOAT_ARITH_OPS = {"+": "fadd", "-": "fsub", "*": "fmul", "/": "fdiv", "%": "frem"}
ORDER_OPS = frozenset({"<", ">", "<=", ">="})
EQ_OPS = frozenset({"==", "!="})


def _is_composite(type_: Type) -> bool:
    """Whether `==` on this type means a structural walk.

    Every one of these is a pointer at runtime, which is exactly why the
    list matters: lowering `==` to a pointer compare for any of them
    would compile, run, and answer the wrong question silently.
    """
    return isinstance(
        type_,
        (
            ClassTypeRef,
            EnumTypeRef,
            OptionType,
            ResultType,
            ArrayType,
            MapType,
            # `Any` is a tagged box, so `==` on it is a tag comparison
            # and then a payload comparison *as that tag's type* -- not
            # a comparison of the raw payload words, in which an `Int` 1
            # and a `Bool` true are the same bits.
            AnyType,
        ),
    )


class LoweringError(Exception):
    """A construct the native pipeline does not support.

    Deliberately message-compatible with the errors `llvm_codegen` has
    always raised: the backend re-raises these unchanged, so the user
    sees the same sentence for the same gap regardless of which stage
    noticed it.
    """


class _Local:
    """One declared local variable: its SSA key, its declared type, and
    whether it may be reassigned."""

    __slots__ = ("key", "type", "mutable")

    def __init__(self, key: str, type_: Type, mutable: bool) -> None:
        self.key = key
        self.type = type_
        self.mutable = mutable


class _Cleanup:
    """One pending `drop`, on the single stack every exit path unwinds.

    Three flavours, and the difference is only *what to drop*:

    - a **temporary** holds a specific SSA value, the +1 result of an
      expression that nothing has claimed;
    - a **local** cleanup holds a variable key and reads it at emit time,
      because a local's current value is whatever the last assignment or
      the loop's block argument made it, not what it was when the
      variable was declared;
    - a **global** cleanup holds a `GlobalRef` and loads it at emit time,
      releasing the reference the module-level slot holds. Registered on
      `main`'s stack at its outermost depth, so falling off the end of
      `main` and returning from it both tear globals down — for free,
      through the same unwind every other exit path uses.

    `active` is how ownership transfer is expressed. Claiming a value
    marks its cleanup dead rather than removing it, so a stack depth
    handed out earlier stays valid — the mistake that made `_claim`'s
    old search-and-delete the site of an aliasing bug.
    """

    __slots__ = ("key", "value", "global_ref", "active")

    def __init__(
        self,
        *,
        key: str | None = None,
        value: Value | None = None,
        global_ref: GlobalRef | None = None,
    ) -> None:
        self.key = key
        self.value = value
        self.global_ref = global_ref
        self.active = True

    @property
    def is_temporary(self) -> bool:
        """Whether this cleanup dies at the end of the statement that
        made it. Locals and globals outlive their statement; a `let`
        inside a statement must not be released when it ends."""
        return self.value is not None


#: Marks an arithmetic instruction whose overflow check the compiler has
#: **proved** redundant. The semantics are unchanged -- it is still the
#: same addition -- so this is not an `unsafe` escape hatch and there is
#: no flag that turns it on. Omni's README promises "the compiler does the
#: proving"; this is the attribute that records one.
#:
#: Used so far for a counted loop's own induction variable, where the
#: proof is short and total. The loop is
#:
#:     index = start
#:     header: if index < limit goto body else after
#:     step:   index = index + 1; goto header
#:
#: so the increment runs only when `index < limit` held, which gives
#: `index + 1 <= limit`. `limit` is an `Int`, so `index + 1` is
#: representable and the addition cannot overflow. `index` is a
#: compiler-generated SSA variable (`_fresh`) written only at the
#: initialisation and the step, so no user code can invalidate the
#: premise -- that is the load-bearing part, and it is why this applies
#: to the loop's own counter and not to a counter a program maintains by
#: hand.
#:
#: **What it buys**, and the reason it is the first item in Phase D's
#: check-elimination work: a call to a checked-arithmetic helper is
#: opaque to LLVM, so the trip count of every `for` loop in Omni was
#: *not computable* -- which `-Rpass-analysis=loop-vectorize` reports as
#: "could not determine number of loop iterations", and which costs
#: unrolling, LICM of the bound load, and vectorisation eligibility all
#: at once. See docs/performance.md.
_NO_OVERFLOW = {"no_overflow": True}


class ASTToIR:
    def __init__(
        self,
        typed: TypedProgram,
        module_name: str = "omni_module",
        imports: "Sequence[object]" = (),
        init_symbol: "str | None" = None,
        init_calls: "Sequence[str]" = (),
    ) -> None:
        self.typed = typed
        self.module = Module(module_name)
        #: When set, this module is *not* the program's entry: its
        #: top-level statements become this function instead of `main`,
        #: and the driver calls it in topological order before the entry
        #: module runs (ADR #84). `main` belongs to exactly one object,
        #: and a module's initializer cannot live in another object's.
        self._init_symbol = init_symbol
        #: The module initializers `main` calls before running the
        #: entry module's own statements, **in topological order**
        #: (ADR #84). Whole-program builds need none: the splice already
        #: interleaved every module's top-level code in that same order,
        #: and this is that order made explicit once the modules are
        #: separate objects.
        self._init_calls = tuple(init_calls)
        #: The function this module's top-level statements lower into.
        #: `main` for the entry module and for every whole-program
        #: build; `<prefix>::__init` for a module compiled on its own.
        #:
        #: Asked by name because that is how "am I at module level?" was
        #: already decided, and getting it wrong is silent: a top-level
        #: `var` in a function that is not recognised as the top level
        #: becomes a *local*, the global is never stored, and the
        #: program segfaults on first use rather than failing to build.
        #: Which is exactly what it did (ADR #84).
        self._toplevel_symbol = init_symbol if init_symbol is not None else "main"
        #: The interfaces of the modules this one imports -- ADR #84's
        #: `.omi`, as `ModuleInterface` objects. Empty for a whole-program
        #: build, which is every build today.
        #:
        #: Deliberately the *only* route by which another module's
        #: declarations reach this lowering. The partition this currently
        #: runs against shares one `TypedProgram` across every module, so
        #: reaching into `typed` for an imported signature would work and
        #: would still be wrong: it is a path that cannot exist once each
        #: module is checked on its own, and a front end swapped in
        #: underneath would then fail here rather than being drop-in.
        self._imports = tuple(imports)
        #: Imported signatures, read out of those interfaces. Consulted
        #: ahead of the checker's table by `_signature_of`.
        self._imported_signatures: dict[str, object] = {}

        self.class_decls: dict[str, ast.ClassDecl] = {}
        self.enum_decls: dict[str, ast.EnumDecl] = {}
        self.trait_decls: dict[str, ast.TraitDecl] = {}
        self.function_decls: dict[str, ast.FunctionDecl] = {}
        self.function_types: dict[str, tuple[tuple[Type, ...], Type]] = {}

        # Per-function state, reset by `_in_function`.
        self.builder: IRBuilder | None = None
        self.function: Function | None = None
        self._scopes: list[dict[str, _Local]] = []
        #: The cleanup stack (D2e). One stack for scope-owned locals and
        #: statement temporaries alike, because every exit path has to
        #: unwind both and keeping them apart is what let a `return`
        #: skip an enclosing statement's temporaries for five milestones.
        self._cleanups: list[_Cleanup] = []
        #: Cleanup depth at each scope's entry — the `CleanupsDepth` of
        #: Swift's SILGen, naming "everything above point N" so an exit
        #: path can unwind to a level rather than enumerate what to drop.
        self._scope_marks: list[int] = []
        self._loop_stack: list[tuple[Block, Block, int]] = []
        self._return_type: Type = VOID
        self._counter = 0

        # M35 — closures lowered while a body is in flight can't be
        # *defined* there (the lowering has one builder/scope stack), so
        # each records a job here and they are drained as a worklist after
        # every ordinary function, method and `main` is done. A closure
        # whose body contains another closure appends to this list while
        # being defined, so the loop runs to a fixed point.
        self._pending_closures: list[
            tuple[str, "ast.FunctionExpr | str", tuple[tuple[str, Type], ...], dict[str, Type]]
        ] = []
        #: One reusable thunk per top-level function used as a *value*
        #: (`map(xs, double)`), keyed by function name.
        self._function_value_closures: dict[str, str] = {}

        # M36 — monomorphization. A generic body is lowered once per
        # concrete instantiation; `_subst` maps the type parameters to the
        # concrete types *for the specialization currently being lowered*,
        # and is applied to every type read out of the checker (which
        # recorded the body's types with `TypeVar`s in them). Empty while
        # lowering ordinary, non-generic code. `_specialized` remembers
        # which (name, type-tuple) specializations already exist, and
        # `_pending_specializations` is the worklist that lets one generic
        # instantiate another to a fixed point.
        self._subst: dict[str, Type] = {}
        self._specialized: dict[str, str] = {}
        self._pending_specializations: list[tuple[str, ast.FunctionDecl, dict[str, Type]]] = []

    # -- entry point ------------------------------------------------------

    def lower(self) -> Module:
        program = self.typed.program
        statements = program.statements

        # Before this module's own declarations, so its own win on a
        # name clash -- which is what a local `def` shadowing an
        # imported one already means everywhere else.
        self._absorb_imports()
        self._collect_declarations(statements)
        self._declare_classes()
        self._declare_enums()

        # A generic function is a *template*, not a function: it has no
        # single machine form, so it is declared/defined once per concrete
        # instantiation from its call sites (M36), never here. It stays in
        # `self.function_decls` for `_specialize_function` to find.
        function_decls = [
            s for s in statements if isinstance(s, ast.FunctionDecl) and not s.type_params
        ]
        main_statements = tuple(
            s
            for s in statements
            if not isinstance(
                s, (ast.FunctionDecl, ast.ClassDecl, ast.TraitDecl, ast.ExternFunctionDecl)
            )
        )

        self._declare_externs(statements)
        for decl in function_decls:
            self._declare_function(decl)
        self._declare_methods()
        self._declare_globals(main_statements)

        for decl in function_decls:
            self._define_function(decl)
        self._define_methods()
        if self._init_symbol is None:
            self._define_main(main_statements)
        else:
            self._define_init(main_statements)
        # Closures and specializations can each spawn the other (a generic
        # body can contain a closure; a closure can call a generic), so
        # drain both to a joint fixed point.
        while self._pending_closures or self._pending_specializations:
            self._define_pending_closures()
            self._drain_specializations()
        return self.module

    # -- declarations -------------------------------------------------------

    def _declare_externs(self, statements: Iterable[ast.Stmt]) -> None:
        """M38 — a foreign signature, recorded so calls lower as ordinary
        direct calls. There is nothing else to do: the checker has
        already refused any type that can't cross the boundary (ADR #51),
        so by the time lowering sees one, every parameter and the return
        are register-passed scalars."""
        for stmt in statements:
            if not isinstance(stmt, ast.ExternFunctionDecl):
                continue
            signature = self.typed.function_types[stmt.name]
            return_type = VOID if stmt.return_type is None else signature.ret
            # Keyed by the Omni name (which may be module-qualified)
            # while `ExternFunction.name` is the C symbol — the two are
            # deliberately separate from here down.
            self.module.externs[stmt.name] = ExternFunction(
                stmt.symbol, tuple(signature.params), return_type, stmt.lib
            )
            self.function_types[stmt.name] = (tuple(signature.params), return_type)

    def _absorb_imports(self) -> None:
        """Register what the imported modules declare. ADR #84.

        Two shapes, and the difference is the whole reason `.omi`
        carries what it carries:

        * an ordinary function is **declared** -- this module calls it,
          another object defines it, so it gets a signature and no body;
        * a *generic* is registered as a **template**, body and all,
          because monomorphization happens in the importer. `bump<Int>`
          does not exist until somebody asks for it, and the asking
          happens here.

        Types, traits and enums come across as declarations too: this
        module cannot be lowered without the layout of a class it
        names.
        """
        for interface in self._imports:
            for declared in getattr(interface, "declarations", ()):
                node = declared.node
                if isinstance(node, ast.FunctionDecl):
                    self._absorb_function(node, declared)
                elif isinstance(node, ast.ClassDecl):
                    self.class_decls.setdefault(node.name, node)
                elif isinstance(node, ast.EnumDecl):
                    self.enum_decls.setdefault(node.name, node)
                elif isinstance(node, ast.TraitDecl):
                    self.trait_decls.setdefault(node.name, node)
                elif isinstance(node, (ast.LetStmt, ast.VarStmt)):
                    self._absorb_global(node, declared)
                elif isinstance(node, ast.ExternFunctionDecl):
                    self._absorb_extern(node, declared)

    def _absorb_function(self, node: ast.FunctionDecl, declared) -> None:
        if node.name in self.function_decls:
            return
        self.function_decls[node.name] = node
        signature = getattr(declared, "resolved_type", None)
        if signature is not None:
            self._imported_signatures[node.name] = signature
        if node.type_params:
            # A template. It has no machine form until instantiated, so
            # there is nothing to declare -- `_specialize_function` will
            # emit `counter::bump$Int` into *this* object, and the
            # linker folds it against every other importer's copy
            # (`linkonce_odr`, sound here because the template travelled
            # in the interface and the name is keyed to the module that
            # defines it).
            return
        if signature is None:
            raise LoweringError(
                f"the interface for '{node.name}' carries no resolved signature, "
                f"so it cannot be declared"
            )
        params = [
            Param(param_type, index, param.name)
            for index, (param, param_type) in enumerate(
                zip(node.params, signature.params)
            )
        ]
        self.module.add_function(
            Function(
                node.name, params, signature.ret, origin=node, is_declaration=True
            )
        )
        self.function_types[node.name] = (tuple(p.type for p in params), signature.ret)

    def _absorb_global(self, node, declared) -> None:
        """A module-level `let`/`var` that another object defines.

        Declared, never laid out: `counter::tally` has one home, and a
        second definition would link cleanly and count twice. The
        interface carries the *type* and deliberately not the value --
        an initializer is the defining module's business, and dropping
        it also keeps a private helper called from it out of the hash.
        """
        if node.name in self.module.globals:
            return
        declared_type = getattr(declared, "resolved_type", None)
        if declared_type is None:
            raise LoweringError(
                f"the interface for global '{node.name}' carries no resolved type"
            )
        self.module.globals[node.name] = Global(
            node.name,
            declared_type,
            initializer=None,
            mutable=isinstance(node, ast.VarStmt),
            is_declaration=True,
        )

    def _absorb_extern(self, node: ast.ExternFunctionDecl, declared) -> None:
        """An `extern` reached through an import.

        The C symbol is this module's to call, and its library is the
        driver's to put on the link line -- unioned over the whole
        transitive closure, since the entry file never mentions it (ADR
        #84).
        """
        if node.name in self.module.externs:
            return
        signature = getattr(declared, "resolved_type", None)
        if signature is None:
            raise LoweringError(
                f"the interface for extern '{node.name}' carries no resolved signature"
            )
        return_type = VOID if node.return_type is None else signature.ret
        self.module.externs[node.name] = ExternFunction(
            node.symbol, tuple(signature.params), return_type, node.lib
        )
        self.function_types[node.name] = (tuple(signature.params), return_type)

    def _signature_of(self, name: str):
        """A function's resolved signature.

        Imported ones come from the interface that brought them, never
        from `self.typed` -- see `_imports` for why that distinction is
        worth a method rather than a lookup.
        """
        imported = self._imported_signatures.get(name)
        if imported is not None:
            return imported
        return self.typed.function_types[name]

    def _collect_declarations(self, statements: Iterable[ast.Stmt]) -> None:
        # Nested declarations count too: a class declared inside a
        # function body is a top-level *type* (see spec/03 — "static
        # nested class"), so it has to be registered before anything that
        # names it is lowered.
        for stmt in statements:
            if isinstance(stmt, ast.ClassDecl):
                self.class_decls[stmt.name] = stmt
            elif isinstance(stmt, ast.TraitDecl):
                self.trait_decls[stmt.name] = stmt
            elif isinstance(stmt, ast.EnumDecl):
                self.enum_decls[stmt.name] = stmt
            elif isinstance(stmt, ast.FunctionDecl):
                self.function_decls[stmt.name] = stmt
                self._collect_declarations(stmt.body.statements)
            elif isinstance(stmt, ast.Block):
                self._collect_declarations(stmt.statements)
            elif isinstance(stmt, ast.IfStmt):
                self._collect_declarations(stmt.then_block.statements)
                if stmt.else_block is not None:
                    self._collect_declarations(self._statements_of(stmt.else_block))
            elif isinstance(stmt, (ast.WhileStmt, ast.ForStmt)):
                self._collect_declarations(stmt.body.statements)

    @staticmethod
    def _statements_of(node) -> tuple[ast.Stmt, ...]:
        if isinstance(node, ast.Block):
            return node.statements
        return (node,)

    def _declare_classes(self) -> None:
        for name, decl in self.class_decls.items():
            if decl.type_params:
                continue  # a generic class is a template — specialized on use (M36)
            resolved = self.typed.class_fields.get(name, {})
            # Order from the declaration, types from the checker: the
            # order is a layout decision (D9 will change it), the types
            # are already-resolved work that must not be redone.
            #
            # M30 — a `weak`/`unowned` field's *storage* is a raw pointer to
            # its target: the checker types `weak parent: Node?` as
            # `Option<Node>`, but the field holds a `Node*` and builds the
            # `Option` on read, so the layout records the target type and
            # marks the field non-owning.
            fields: list[tuple[str, Type]] = []
            weak: set[str] = set()
            unowned: set[str] = set()
            for field in decl.fields:
                if field.name not in resolved:
                    continue
                field_type = resolved[field.name]
                if field.weak:
                    weak.add(field.name)
                    assert isinstance(field_type, OptionType)
                    field_type = field_type.some  # Option<Node> -> Node
                elif field.unowned:
                    unowned.add(field.name)  # already the target ClassTypeRef
                fields.append((field.name, field_type))
            self.module.classes[name] = ClassLayout(
                name,
                tuple(fields),
                self._method_names(decl),
                frozenset(weak),
                frozenset(unowned),
                is_ref=decl.is_ref,
            )
            # The checker and the AST must agree about this, because a
            # disagreement is a use-after-free rather than a type error:
            # a layout that wrongly claims to be a reference type makes
            # the backend retain a header that does not exist. Cheaper to
            # crash the compiler here than to debug that.
            assert self.typed.class_is_ref.get(name, decl.is_ref) == decl.is_ref, (
                f"'{name}': the checker and the AST disagree about ref-ness"
            )

    def _declare_enums(self) -> None:
        for name, decl in self.enum_decls.items():
            resolved = self.typed.enum_variants.get(name, {})
            # Declaration order, because the order *is* the discriminant.
            variants = tuple(
                (variant.name, resolved.get(variant.name, ()))
                for variant in decl.variants
            )
            self.module.enums[name] = EnumLayout(name, variants)

    def _method_names(self, decl: ast.ClassDecl) -> tuple[str, ...]:
        names = [m.name for m in decl.methods if m.name != "__init__"]
        # A trait default the class doesn't override is monomorphized
        # into the class, exactly as M26a does it — composition, so there
        # is no vtable and no shared body to dispatch through.
        trait = self.trait_decls.get(decl.trait_name) if decl.trait_name else None
        if trait is not None:
            for method in trait.methods:
                if method.body is not None and method.name not in names:
                    names.append(method.name)
        return tuple(names)

    def _resolve_method(self, class_name: str, method_name: str) -> ast.FunctionDecl | None:
        decl = self.class_decls.get(class_name)
        if decl is None:
            return None
        for method in decl.methods:
            if method.name == method_name:
                return method
        trait = self.trait_decls.get(decl.trait_name) if decl.trait_name else None
        if trait is not None:
            for method in trait.methods:
                if method.name == method_name and method.body is not None:
                    return method
        return None

    @staticmethod
    def method_symbol(class_name: str, method_name: str) -> str:
        return f"{class_name}.{method_name}"

    @staticmethod
    def _reject_unsupported_function_form(decl: ast.FunctionDecl) -> None:
        """The whole-function scope cut, named at the declaration.

        This used to be reported here by the AST tree walk. Through
        OmniIR it surfaced instead as whatever the body happened to trip
        over first — "doesn't support the type T yet" — which does not
        tell a developer that the *feature* is what is unsupported.
        Restored in D2d's cleanup.

        `async def` was the other one, until M28b made it a coroutine.
        """
        if decl.type_params:
            raise LoweringError(
                f"the native backend doesn't support generic functions yet — "
                f"'{decl.name}' is generic over "
                f"{', '.join(p.name for p in decl.type_params)}, and monomorphization "
                f"isn't implemented"
            )

    # -- generics: monomorphization (M36) --------------------------------------

    _SPECIALIZATION_DEPTH_LIMIT = 200

    def _unify_bindings(
        self, param_types: tuple[Type, ...], arg_types: tuple[Type, ...]
    ) -> dict[str, Type]:
        """The concrete type each type parameter takes at a call site,
        read off by matching the generic parameter types (which contain
        `TypeVar`s) against the actual argument types structurally. The
        checker already proved these unify — this only needs to *recover*
        the binding, not validate it."""
        bindings: dict[str, Type] = {}

        def unify(param: Type, arg: Type) -> None:
            if isinstance(param, TypeVar):
                bindings.setdefault(param.name, arg)
            elif isinstance(param, ArrayType) and isinstance(arg, ArrayType):
                unify(param.element, arg.element)
            elif isinstance(param, MapType) and isinstance(arg, MapType):
                unify(param.key, arg.key)
                unify(param.value, arg.value)
            elif isinstance(param, OptionType) and isinstance(arg, OptionType):
                unify(param.some, arg.some)
            elif isinstance(param, ResultType) and isinstance(arg, ResultType):
                unify(param.ok, arg.ok)
                unify(param.err, arg.err)
            elif isinstance(param, FunctionType) and isinstance(arg, FunctionType):
                for p, a in zip(param.params, arg.params):
                    unify(p, a)
                unify(param.ret, arg.ret)
            elif isinstance(param, ClassTypeRef) and isinstance(arg, ClassTypeRef):
                for p, a in zip(param.type_args, arg.type_args):
                    unify(p, a)

        for param, arg in zip(param_types, arg_types):
            unify(param, arg)
        return bindings

    @staticmethod
    def _mangle(name: str, type_args: tuple[Type, ...]) -> str:
        """A stable, unique symbol for one instantiation — `identity$Int`,
        `pair$String`, `Box$Int$$get`. `str(Type)` is the discriminant,
        the same total spelling the checker prints, so two instantiations
        collide only if they are genuinely the same type tuple."""
        return f"{name}${'$'.join(str(t) for t in type_args)}"

    def _concretize_with(self, type_: Type, bindings: dict[str, Type]) -> Type:
        """`type_` with `bindings` applied and generic class refs mangled —
        the specialization-signature counterpart of `_concretize`, which
        reads the *current* `_subst` rather than a passed one. A generic
        function whose parameter or return is itself a generic type
        (`def make<T>(x: T) -> Box<T>`) needs the `Box<T>` in its own
        signature turned into `Box$Int`, not left as an unmangled ref the
        backend has no layout for."""
        return self._monomorphize_type(substitute(type_, bindings))

    def _specialize_function(self, decl: ast.FunctionDecl, bindings: dict[str, Type]) -> str:
        """Return the symbol of the monomorphized `decl` for `bindings`,
        declaring it and queueing its body the first time it is asked for.
        The signature is made concrete now (so callers can be emitted
        immediately); the body is lowered later, off the worklist."""
        type_args = tuple(bindings.get(tp.name, AnyType()) for tp in decl.type_params)
        symbol = self._mangle(decl.name, type_args)
        if symbol in self._specialized:
            return symbol
        if len(self._specialized) > self._SPECIALIZATION_DEPTH_LIMIT:
            raise LoweringError(
                f"generic instantiation of '{decl.name}' did not terminate — over "
                f"{self._SPECIALIZATION_DEPTH_LIMIT} specializations (a generic that "
                f"instantiates itself at an ever-larger type?)"
            )
        self._specialized[symbol] = symbol
        generic_sig = self._signature_of(decl.name)
        params = [
            Param(self._concretize_with(pt, bindings), index, p.name)
            for index, (p, pt) in enumerate(zip(decl.params, generic_sig.params))
        ]
        return_type = self._return_type_of(decl, self._concretize_with(generic_sig.ret, bindings))
        self.module.add_function(Function(symbol, params, return_type, origin=decl))
        self.function_types[symbol] = (tuple(p.type for p in params), return_type)
        self._pending_specializations.append((symbol, decl, bindings))
        return symbol

    def _drain_specializations(self) -> None:
        while self._pending_specializations:
            symbol, decl, bindings = self._pending_specializations.pop()
            function = self.module.functions[symbol]
            outer = self._subst
            self._subst = bindings
            try:
                with self._in_function(function):
                    for param in function.params:
                        self._bind_param(param)
                    self._lower_body(decl.body.statements)
            finally:
                self._subst = outer

    def _specialize_class(self, base_name: str, type_args: tuple[Type, ...]) -> str:
        """A generic class instantiated at concrete types — `Box<Int>` ->
        the layout `Box$Int` (M36). Declares the layout and each method's
        signature now (so callers and `_llvm_type` can see them), and
        queues the method bodies on the same worklist as free functions,
        because a method body cannot be lowered while another function's
        lowering owns the builder."""
        mangled = self._mangle(base_name, type_args)
        if mangled in self.module.classes:
            return mangled
        decl = self.class_decls.get(base_name)
        if decl is None or not decl.type_params:
            return base_name  # not actually generic — nothing to specialize
        bindings = {tp.name: type_args[i] for i, tp in enumerate(decl.type_params)}
        # A placeholder first, so a field or method that names this same
        # class (a recursive generic like `Node<T> { next: Node<T>? }`)
        # finds it already registered and does not recurse forever.
        self.module.classes[mangled] = ClassLayout(
            mangled, (), self._method_names(decl), is_ref=decl.is_ref
        )
        generic_fields = self.typed.class_fields.get(base_name, {})
        outer = self._subst
        self._subst = bindings
        try:
            fields = tuple(
                (field.name, self._concretize(generic_fields[field.name]))
                for field in decl.fields
                if field.name in generic_fields
            )
            # A specialization inherits its ref-ness from the generic
            # declaration: `Box<Int>` is a value type exactly when `Box`
            # is, and the type argument has no say in it.
            self.module.classes[mangled] = ClassLayout(
                mangled, fields, self._method_names(decl), is_ref=decl.is_ref
            )
            self_type = ClassTypeRef(mangled)
            signatures = self.typed.class_methods.get(base_name, {})
            for method in decl.methods:
                sig = signatures.get(method.name)
                if sig is None or method.body is None:
                    continue
                symbol = self.method_symbol(mangled, method.name)
                params = [Param(self_type, 0, "self")]
                for index, (p, pt) in enumerate(zip(method.params, sig.params), start=1):
                    params.append(Param(self._concretize(pt), index, p.name))
                return_type = self._return_type_of(method, self._concretize(sig.ret))
                self.module.add_function(
                    Function(symbol, params, return_type, is_method=True, origin=method)
                )
                self.function_types[symbol] = (tuple(pm.type for pm in params), return_type)
                self._pending_specializations.append((symbol, method, bindings))
        finally:
            self._subst = outer
        return mangled

    def _lower_generic_call(self, decl: ast.FunctionDecl, expr: ast.CallExpr) -> Value:
        """A call to a generic function: recover the instantiation from the
        argument types, specialize, and emit a direct call to it."""
        generic_sig = self._signature_of(decl.name)
        # Unify against the *unmangled* argument types: a `Box<String>`
        # argument recovers `T = String` only while it still carries its
        # type argument. `_type_of` would have mangled it to `Box$String`
        # (no type args), so the enclosing `_subst` is applied but the
        # class rewrite is not — that happens inside `_specialize_function`.
        arg_types = tuple(
            substitute(self.typed.type_of(arg) or AnyType(), self._subst)
            for arg in expr.args
        )
        bindings = self._unify_bindings(generic_sig.params, arg_types)
        symbol = self._specialize_function(decl, bindings)
        return self._lower_direct_call(symbol, expr.args, expr)

    def _declare_function(self, decl: ast.FunctionDecl) -> Function:
        self._reject_unsupported_function_form(decl)
        signature = self.typed.function_types.get(decl.name)
        if signature is None:
            raise LoweringError(
                f"the native backend has no signature for '{decl.name}'"
            )
        params = [
            Param(param_type, index, p.name)
            for index, (p, param_type) in enumerate(zip(decl.params, signature.params))
        ]
        return_type = self._return_type_of(decl, signature.ret)
        function = Function(
            decl.name, params, return_type, is_coroutine=decl.is_async, origin=decl
        )
        self.function_types[decl.name] = (tuple(signature.params), return_type)
        return self.module.add_function(function)

    @staticmethod
    def _return_type_of(decl: ast.FunctionDecl, declared: Type) -> Type:
        """A function with no `-> T` returns nothing.

        The checker types an unannotated return as `Any` — deliberately,
        since it is checking assignability and `Any` accepts everything.
        `Any` has no machine representation, so at the IR boundary the
        absence of an annotation has to mean void rather than "some type
        to be determined."

        An `async def` is declared `-> T` and typed `Task<T>` by the
        checker, because `Task<T>` is what a *caller* sees and is what
        makes "forgot to await" an ordinary assignability error. OmniIR
        records what the function computes, so the wrapping comes back
        off here — the coroutine shape that carries it is code
        generation's concern (M28b).
        """
        if decl.return_type is None:
            return VOID
        unwrapped = declared.inner if isinstance(declared, TaskType) else declared
        if isinstance(unwrapped, NoneType):
            # M49 — `-> None` written out means exactly what writing no
            # annotation means, so it has to lower to the same thing.
            # Without this the two spellings diverged: an unannotated
            # function returned `void` while `-> None` returned the
            # `i1` that `NoneType` uses as an enum payload, and a bare
            # `return` was then refused by the backend while `omni run`
            # accepted it.
            #
            # Only in the *return* position. Inside a type --
            # `Result<None, String>`, which is what `write_file`
            # answers -- `None` stays the one-bit unit payload, because
            # an enum variant's arity cannot differ between the checker
            # and the layout.
            return VOID
        return unwrapped

    def _declare_methods(self) -> None:
        for class_name, layout in self.module.classes.items():
            self_type = ClassTypeRef(class_name)
            signatures = self.typed.class_methods.get(class_name, {})
            class_decl = self.class_decls[class_name]
            trait_signatures = self.typed.trait_method_types.get(class_decl.trait_name or "", {})
            for method_name in layout.methods:
                decl = self._resolve_method(class_name, method_name)
                # A trait-*private* default is absent from `class_methods`
                # by design (it is not part of what the class exposes),
                # but it is still monomorphized into the class, so its
                # signature comes from the trait's own table.
                signature = signatures.get(method_name) or trait_signatures.get(method_name)
                if decl is None or signature is None:
                    continue
                self._declare_method(
                    class_name,
                    self_type,
                    decl,
                    tuple(signature.params),
                    self._return_type_of(decl, signature.ret),
                )
            init_decl = self._resolve_method(class_name, "__init__")
            init_signature = self.typed.class_init.get(class_name)
            if init_decl is not None and init_signature is not None:
                # `__init__` hands back the instance it initialized, so a
                # constructor call is one instruction rather than an
                # allocation plus a separate initialization step. M26a's
                # convention, kept.
                self._declare_method(
                    class_name, self_type, init_decl, tuple(init_signature.params), self_type
                )

    def _declare_method(
        self,
        class_name: str,
        self_type: Type,
        decl: ast.FunctionDecl,
        param_types: tuple[Type, ...],
        return_type: Type,
    ) -> None:
        symbol = self.method_symbol(class_name, decl.name)
        if symbol in self.module.functions:
            return
        self._reject_unsupported_function_form(decl)
        params = [Param(self_type, 0, "self")]
        for index, (p, param_type) in enumerate(zip(decl.params, param_types), start=1):
            params.append(Param(param_type, index, p.name))
        self.function_types[symbol] = (tuple(p.type for p in params), return_type)
        self.module.add_function(
            Function(
                symbol,
                params,
                return_type,
                is_method=True,
                is_coroutine=decl.is_async,
                origin=decl,
            )
        )

    def _declare_globals(self, main_statements: tuple[ast.Stmt, ...]) -> None:
        # Only *directly* top-level bindings, matching what the reference
        # interpreter puts in its own globals environment — one nested
        # inside an `if` or a block belongs to that block's scope.
        for stmt in main_statements:
            if not isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
                continue
            declared = self._declared_type(stmt)
            if declared is None:
                continue
            self.module.globals[stmt.name] = Global(
                stmt.name,
                declared,
                # A scalar literal can be the LLVM global's own static
                # initializer; a managed slot can't — its object has to be
                # built by `main` and stored (M38 made `Any` one of
                # those, so a `let x: Any = 1` is a box, not an `i64`).
                initializer=None if is_managed(declared) else self._constant_of(stmt.value),
                mutable=isinstance(stmt, ast.VarStmt),
            )

    def _type_of(self, expr: ast.Expr) -> Type | None:
        """The checker's type for `expr`, made concrete for the backend
        (M36): the current specialization's `TypeVar` bindings applied, and
        every generic class instantiation (`Box<Int>`) rewritten to its
        monomorphic layout (`Box$Int`). Non-generic code with no generic
        types passing through is unaffected."""
        return self._concretize(self.typed.type_of(expr))

    def _declared_type(self, stmt: ast.LetStmt | ast.VarStmt) -> Type | None:
        """The type of the slot this declaration introduces — the checker's
        own answer, made concrete the same way `_type_of` is."""
        return self._concretize(self.typed.stmt_types.get(id(stmt)))

    def _concretize(self, type_: Type | None) -> Type | None:
        """Apply the current `_subst` (type-parameter bindings for the
        specialization being lowered), then rewrite generic class refs to
        their monomorphic layouts. One pass, used at every type-read
        chokepoint, so the rest of the backend only ever sees concrete
        machine types."""
        if type_ is None:
            return None
        if self._subst:
            type_ = substitute(type_, self._subst)
        return self._monomorphize_type(type_)

    def _monomorphize_type(self, type_: Type) -> Type:
        """Rewrite `Box<Int>` -> `Box$Int` (a registered monomorphic
        layout), recursively, leaving everything else untouched. A generic
        class is the only `ClassTypeRef` that carries `type_args`."""
        if isinstance(type_, ClassTypeRef) and type_.type_args:
            args = tuple(self._monomorphize_type(a) for a in type_.type_args)
            return ClassTypeRef(self._specialize_class(type_.name, args))
        if isinstance(type_, ArrayType):
            return ArrayType(self._monomorphize_type(type_.element))
        if isinstance(type_, MapType):
            return MapType(
                self._monomorphize_type(type_.key), self._monomorphize_type(type_.value)
            )
        if isinstance(type_, OptionType):
            return OptionType(self._monomorphize_type(type_.some))
        if isinstance(type_, ResultType):
            return ResultType(
                self._monomorphize_type(type_.ok), self._monomorphize_type(type_.err)
            )
        if isinstance(type_, TaskType):
            return TaskType(self._monomorphize_type(type_.inner))
        if isinstance(type_, FunctionType):
            return FunctionType(
                tuple(self._monomorphize_type(p) for p in type_.params),
                self._monomorphize_type(type_.ret),
            )
        return type_

    @staticmethod
    def _constant_of(expr: ast.Expr) -> object | None:
        if isinstance(expr, (ast.IntLiteral, ast.FloatLiteral, ast.BoolLiteral)):
            return expr.value
        if isinstance(expr, ast.UnaryExpr) and expr.op == "-":
            inner = ASTToIR._constant_of(expr.operand)
            return -inner if isinstance(inner, (int, float)) and not isinstance(inner, bool) else None
        return None

    # -- function bodies ------------------------------------------------------

    def _define_function(self, decl: ast.FunctionDecl) -> None:
        function = self.module.functions[decl.name]
        with self._in_function(function):
            for param in function.params:
                self._bind_param(param)
            self._lower_body(decl.body.statements)

    def _define_methods(self) -> None:
        for class_name, layout in self.module.classes.items():
            names = list(layout.methods)
            if self._resolve_method(class_name, "__init__") is not None:
                names.append("__init__")
            for method_name in names:
                decl = self._resolve_method(class_name, method_name)
                symbol = self.method_symbol(class_name, method_name)
                function = self.module.functions.get(symbol)
                if decl is None or function is None or function.blocks:
                    continue
                with self._in_function(function):
                    for param in function.params:
                        self._bind_param(param)
                    self._lower_body(decl.body.statements, init_self=method_name == "__init__")

    #: C's `main` returns `int`, which is 32 bits — not Omni's `Int`,
    #: which is 64. Getting this wrong is invisible on x86-64, where the
    #: exit status is taken from the low half of the register anyway, so
    #: it is stated here rather than left to a differential test that
    #: cannot see it.
    MAIN_RETURN_TYPE = SizedIntType(32, True)

    def _define_main(self, main_statements: tuple[ast.Stmt, ...]) -> None:
        main = self.module.add_function(Function("main", [], self.MAIN_RETURN_TYPE))
        with self._in_function(main):
            self._call_module_initializers()
            self._lower_body(
                main_statements, implicit_return=Const(self.MAIN_RETURN_TYPE, 0)
            )

    def _call_module_initializers(self) -> None:
        """Each imported module's `__init`, in topological order.

        Before the entry module's own statements, and after the
        `argc`/`argv` stores the backend already emits at the top of
        `main` -- a module-level `let first = args` is legal, so an
        initializer can read them.

        Deliberately explicit calls rather than `llvm.global_ctors`,
        whose order across translation units is undefined. That is the
        one ordering this needs, and an initializer here can allocate
        (`std/crypto.om`'s tables are `Array<Int>` literals), so it runs
        ARC-managed code rather than filling a constant.
        """
        assert self.builder is not None
        for symbol in self._init_calls:
            if symbol not in self.module.functions:
                self.module.add_function(
                    Function(symbol, [], VOID, is_declaration=True)
                )
                self.function_types[symbol] = ((), VOID)
            self.builder.emit("call", (FuncRef(VOID, symbol),), VOID)

    def _define_init(self, init_statements: tuple[ast.Stmt, ...]) -> None:
        """This module's top-level statements, as its own initializer.

        In a whole-program build these are spliced into `main` in
        dependency order. Split across objects they cannot be: the
        stores belong to this module's globals and `main` belongs to
        another object. So each module gets one of these and the entry
        module calls them in topological order -- the same order the
        splice used, made explicit instead of implicit.

        Returns nothing: it is called for its stores, not its value.
        """
        assert self._init_symbol is not None
        init = self.module.add_function(Function(self._init_symbol, [], VOID))
        with self._in_function(init):
            self._lower_body(init_statements, release_module_scope=False)

    def _bind_param(self, param: Param) -> None:
        assert self.builder is not None
        key = self._fresh(param.name)
        self._scopes[-1][param.name] = _Local(key, param.type, mutable=False)
        self.builder.write_variable(key, param, display=param.name)
        # Parameters are borrowed (see `core.Param`), so they are *not*
        # registered for a scope-exit drop: the caller still owns them.

    def _lower_body(
        self,
        statements: tuple[ast.Stmt, ...],
        *,
        init_self: bool = False,
        implicit_return: Value | None = None,
        release_module_scope: bool = True,
    ) -> None:
        assert self.builder is not None and self.function is not None
        self._lower_statements(statements)
        if self.builder.block is not None and not self.builder.block.is_terminated:
            # `release_module_scope=False` for a module initializer: the
            # globals it just stored outlive it. In a whole-program
            # build these same statements are `main`'s, where releasing
            # at the end is program teardown and correct -- so the
            # difference is real and not a special case (ADR #84).
            #
            # Found by running, not by reading: the initializer stored
            # the array, then released it on the way out, and the
            # program printed a length of 0 for a three-element array.
            # The link succeeded and no IR assertion could see it.
            if release_module_scope:
                self._emit_cleanups(0)
            if init_self:
                self.builder.ret(self._read_self_at_plus_one())
            elif implicit_return is not None:
                self.builder.ret(implicit_return)
            elif isinstance(self.function.return_type, VOID.__class__):
                self.builder.ret()
            else:
                # A non-void function that can fall off its end. The type
                # checker rejects this, so it marks a path it proved
                # unreachable rather than a program that could run here.
                self.builder.emit("unreachable")

    def _read_self_at_plus_one(self) -> Value:
        assert self.builder is not None and self.function is not None
        return self.builder.emit("dup", (self.function.params[0],), self.function.params[0].type)

    class _FunctionContext:
        def __init__(self, lowering: "ASTToIR", function: Function) -> None:
            self.lowering = lowering
            self.function = function

        def __enter__(self) -> None:
            low = self.lowering
            low.function = self.function
            low.builder = IRBuilder(self.function)
            entry = low.builder.new_block("entry")
            low.builder.seal(entry)
            low.builder.position_at(entry)
            low._scopes = [{}]
            low._cleanups = []
            low._scope_marks = [0]
            low._loop_stack = []
            low._return_type = self.function.return_type

        def __exit__(self, *exc) -> None:
            low = self.lowering
            low.builder = None
            low.function = None

    def _in_function(self, function: Function) -> "_FunctionContext":
        return ASTToIR._FunctionContext(self, function)

    def _fresh(self, name: str) -> str:
        self._counter += 1
        return f"{name}#{self._counter}"

    # -- scopes and ownership --------------------------------------------------

    # -- the cleanup stack (D2e) -----------------------------------------------
    #
    # Modelled on Swift SILGen's `CleanupManager` (lib/SILGen/Cleanup.h),
    # for a reason the bug history makes plain: before this existed, five
    # separate leaks were five rediscoveries of the same principle, each
    # found by `leaks` on a program large enough to expose it. Scope
    # exits, `return`, `break` and `continue` each carried their own idea
    # of what to release, and the one that had to enumerate two different
    # lists in the right order got it wrong every time.
    #
    # There is now exactly one stack, one depth type, and one primitive
    # that unwinds to a depth. No statement emits a `drop` of its own.

    def _mark(self) -> int:
        """The current cleanup depth — everything pushed after this point
        is "above" it and is released by unwinding to it."""
        return len(self._cleanups)

    def _emit_cleanups(
        self,
        depth: int,
        *,
        keeping: Value | None = None,
        temporaries_only: bool = False,
    ) -> None:
        """Emit a `drop` for every active cleanup above `depth`, innermost
        first, **without popping the stack**.

        Not popping is the point, and it is what `emitBranchAndCleanups`
        does in SILGen: an early exit unwinds the scopes it is leaving,
        but the code that follows it on the *other* path still needs
        those cleanups to be there. Truncation belongs to scope exit
        alone (`_pop_scope`).

        `temporaries_only` marks the one boundary that is not a lexical
        scope: the end of a statement. `let p = Point { ... }` registers
        a temporary for the `class_new` *and*, once the value is moved
        into the variable, a scope cleanup for `p` — and `p` outlives the
        statement that declared it. SILGen draws the same line between a
        full-expression and a lexical scope.
        """
        assert self.builder is not None
        if self.builder.block is None or self.builder.block.is_terminated:
            return
        for cleanup in reversed(self._cleanups[depth:]):
            if not cleanup.active:
                continue
            if cleanup.is_temporary:
                if cleanup.value is not keeping:
                    self.builder.emit("drop", (cleanup.value,))
            elif temporaries_only:
                continue
            elif cleanup.global_ref is not None:
                loaded = self.builder.emit(
                    "global_load", (cleanup.global_ref,), cleanup.global_ref.type
                )
                self.builder.emit("drop", (loaded,))
            else:
                assert cleanup.key is not None
                self.builder.emit("drop", (self.builder.read_variable(cleanup.key),))

    def _end_temporaries(self, mark: int) -> None:
        """Close a *temporary* scope: drop everything unclaimed above
        `mark` and retire it, leaving scope cleanups alone.

        Three places need this, and they are exactly the three regions
        that can execute a different number of times than the statement
        containing them: the end of a statement, a `while` condition
        (re-evaluated per iteration), and a short-circuit's right operand
        (evaluated conditionally). Anywhere a temporary outlives the
        region that made it, it is either leaked or dropped in a block
        its definition does not dominate.
        """
        self._emit_cleanups(mark, temporaries_only=True)
        self._cleanups[mark:] = [c for c in self._cleanups[mark:] if not c.is_temporary]

    def _push_scope(self) -> None:
        self._scopes.append({})
        self._scope_marks.append(self._mark())

    def _pop_scope(self) -> None:
        self._emit_cleanups(self._scope_marks[-1])
        del self._cleanups[self._scope_marks[-1] :]
        self._scopes.pop()
        self._scope_marks.pop()

    def _lookup(self, name: str) -> _Local | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def _own_temporary(self, value: Value) -> Value:
        """Register a freshly produced +1 value on the cleanup stack. If
        nothing claims it before its statement ends, it is dropped
        there — and if an exit path leaves first, that path drops it."""
        if is_managed(value.type):
            self._cleanups.append(_Cleanup(value=value))
        return value

    def _own_local(self, key: str) -> None:
        """Register a named local for release when its scope is left, by
        any path. Reads the variable at emit time, so a reassigned or
        loop-carried local releases whatever it currently holds."""
        self._cleanups.append(_Cleanup(key=key))

    def _own_in_scope(self, value: Value, name: str) -> None:
        """Move an unclaimed +1 temporary into the current scope, so that
        scope's exit — and every `return` that unwinds through it —
        drops it. A no-op for anything the current statement does not
        own, which is the common `for x in someVariable` case: the
        variable keeps its own reference and the loop borrows it."""
        assert self.builder is not None
        if not self._claim(value):
            return
        key = self._fresh(name)
        self.builder.write_variable(key, value, display=name)
        self._own_local(key)

    def _own_global(self, slot: GlobalRef) -> None:
        """Register a module-level slot for release at `main`'s exit.

        A global's +1 has to go back somewhere, or every program ends
        holding one live object per managed global — which is exactly
        what `alloc - free` reported before this existed, and it would
        have made the leak counter need a per-program fudge factor
        instead of the flat `live == 0` it now has. Released in reverse
        declaration order, so a later global's destructor can still see
        an earlier one, the same order C++ uses for statics.
        """
        self._cleanups.append(_Cleanup(global_ref=slot))

    def _claim(self, value: Value) -> bool:
        """Take an unclaimed temporary's +1, if this value is one.

        Marks the cleanup **dead** rather than removing it, so every
        depth handed out so far keeps meaning what it meant. That is
        SILGen's rule, and it is not cosmetic: the previous version
        searched a list of lists and deleted, which is how a claimed
        value could be matched against a stale entry.
        """
        for cleanup in reversed(self._cleanups):
            if cleanup.active and cleanup.is_temporary and cleanup.value is value:
                cleanup.active = False
                return True
        return False

    def _as_owned(self, value: Value) -> Value:
        """A +1 reference to `value`, for storing into a slot.

        A fresh temporary already carries the +1 and is simply claimed —
        this is the move. Anything else (a variable's value, a loaded
        field, a borrowed parameter) is still owned by somebody, so a
        `dup` is needed. Every one of those `dup`s is a candidate for D3
        to prove unnecessary; the point of D2 is that they are now
        written down where a pass can see them.

        A trivial value of a *managed* type is the one case worth
        naming: that is a string literal, which is immortal, so a `dup`
        of it would be a retain on something that can never die.
        """
        assert self.builder is not None
        if not is_managed(value.type) or value.ownership is Ownership.TRIVIAL:
            return value
        if self._claim(value):
            return value
        return self.builder.emit("dup", (value,), value.type)

    # -- statements -------------------------------------------------------------

    def _lower_statements(self, statements: Iterable[ast.Stmt]) -> None:
        assert self.builder is not None
        for stmt in statements:
            if self.builder.block is None or self.builder.block.is_terminated:
                # Dead code after a `return`/`break`/`continue`.
                break
            mark = self._mark()
            self._lower_stmt(stmt)
            # Only the *temporaries* this statement made are retired: a
            # `let` inside it registered a scope cleanup, which belongs
            # to the enclosing scope and outlives the statement.
            self._end_temporaries(mark)

    def _lower_stmt(self, stmt: ast.Stmt) -> None:
        if isinstance(stmt, ast.ExprStmt):
            self._lower_expr(stmt.expr)
        elif isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
            self._lower_let_or_var(stmt)
        elif isinstance(stmt, ast.Block):
            self._push_scope()
            self._lower_statements(stmt.statements)
            self._pop_scope()
        elif isinstance(stmt, ast.IfStmt):
            self._lower_if(stmt)
        elif isinstance(stmt, ast.WhileStmt):
            self._lower_while(stmt)
        elif isinstance(stmt, ast.ForStmt):
            self._lower_for(stmt)
        elif isinstance(stmt, ast.BreakStmt):
            self._lower_break_or_continue(is_break=True)
        elif isinstance(stmt, ast.ContinueStmt):
            self._lower_break_or_continue(is_break=False)
        elif isinstance(stmt, ast.ReturnStmt):
            self._lower_return(stmt)
        elif isinstance(stmt, ast.MatchStmt):
            self._lower_match(stmt)
        elif isinstance(stmt, (ast.ClassDecl, ast.TraitDecl, ast.FunctionDecl, ast.EnumDecl)):
            # Declarations, already hoisted. A *nested* one reaches here
            # and lowering it is correctly a no-op.
            return
        else:
            raise LoweringError(
                f"the native backend doesn't support '{type(stmt).__name__}' yet"
            )

    def _lower_let_or_var(self, stmt: ast.LetStmt | ast.VarStmt) -> None:
        assert self.builder is not None
        declared = self._declared_type(stmt)
        if declared is None:
            raise LoweringError(
                f"the native backend can't work out the type of '{stmt.name}' yet — "
                f"add a type annotation"
            )
        self._reject_untypable_declaration(stmt, declared)
        value = self._coerce(self._lower_expr(stmt.value, declared), declared)

        is_global = (
            len(self._scopes) == 1
            and self.function is not None
            and self.function.name == self._toplevel_symbol
        )
        if is_global and stmt.name in self.module.globals:
            if self.module.globals[stmt.name].initializer is not None:
                # Folded into the global's own initializer — no store,
                # and no code at all for `let LIMIT = 5`.
                self._scopes[-1][stmt.name] = _Local(
                    f"@{stmt.name}", declared, isinstance(stmt, ast.VarStmt)
                )
                return
            slot = GlobalRef(declared, stmt.name)
            self.builder.emit("global_store", (slot, value))
            self._scopes[-1][stmt.name] = _Local(f"@{stmt.name}", declared, isinstance(stmt, ast.VarStmt))
            if is_managed(declared):
                self._own_global(slot)
            return

        key = self._fresh(stmt.name)
        self.builder.write_variable(key, self._as_owned(value), display=stmt.name)
        self._scopes[-1][stmt.name] = _Local(key, declared, isinstance(stmt, ast.VarStmt))
        if is_managed(declared):
            self._own_local(key)

    def _reject_untypable_declaration(
        self, stmt: ast.LetStmt | ast.VarStmt, declared: Type
    ) -> None:
        """An `Any` the *checker* fell back to, rather than one the
        program asked for.

        Before M38 this was simply "`Any` has no machine
        representation". It has one now (a tagged heap box, ADR #52), so
        an annotated `Map<String, Any>` lowers like any other map. What
        is still worth refusing is an `Any` that arrived because there
        was nothing to infer from — an empty literal with no annotation,
        or a void call used as a value. Those are not requests for a
        dynamic value; they are a missing annotation, and saying so is
        far more useful than silently building a box of nothing.

        Reported *here*, naming the expression that produced it, rather
        than left to `_llvm_type` — which only ever sees the bare `Any`
        and can say nothing about where it came from.
        """
        if stmt.type_annotation is not None or not _contains_any(declared):
            return  # the annotation, or inference, already answered
        if isinstance(stmt.value, ast.CallExpr):
            # **Checked after the annotation, not before.** `None` is a
            # spellable type as of M49, so `let x: None = f()` says
            # exactly what it means and is allowed; it was refused here
            # only because this ran first and never looked at the
            # annotation. Without an annotation there is still nothing
            # to infer, and saying so beats building a box of nothing.
            callee = stmt.value.callee
            name = callee.name if isinstance(callee, ast.Identifier) else "this call"
            if self.function_types.get(name, (None, None))[1] is VOID or (
                name in self.module.functions
                and isinstance(self.module.functions[name].return_type, type(VOID))
            ):
                raise LoweringError(
                    f"'{name}' is a void function — it returns no value, so it can't "
                    f"initialize '{stmt.name}'"
                )
        if isinstance(stmt.value, ast.ArrayLiteral) and not stmt.value.elements:
            raise LoweringError(
                f"an empty array literal needs a type annotation to say what it holds — "
                f"e.g. 'let {stmt.name}: Array<Int> = []'"
            )
        if isinstance(stmt.value, ast.MapLiteral) and not stmt.value.pairs:
            raise LoweringError(
                f"an empty map literal needs a type annotation to say what it holds — "
                f"e.g. 'let {stmt.name}: Map<String, Int> = {{}}'"
            )

    # -- M29: sum types ------------------------------------------------------

    def _enum_of(self, type_: Type) -> "tuple[str, EnumLayout] | None":
        """The layout describing `type_`, for a user enum, an `Option` or
        a `Result` alike.

        The built-ins are lowered as ordinary enums, built on demand per
        concrete instantiation. `Option<T>` really is
        `enum { none, Some(T) }`, and giving it a second representation
        would mean a second `match`, a second destructor and a second set
        of bugs.
        """
        if isinstance(type_, EnumTypeRef):
            layout = self.module.enums.get(type_.name)
            return (type_.name, layout) if layout is not None else None
        if isinstance(type_, OptionType):
            return self._builtin_enum("Option", (("none", ()), ("Some", (type_.some,))))
        if isinstance(type_, ResultType):
            return self._builtin_enum(
                "Result", (("Ok", (type_.ok,)), ("Err", (type_.err,)))
            )
        return None

    def _builtin_enum(
        self, base: str, variants: tuple[tuple[str, tuple[Type, ...]], ...]
    ) -> tuple[str, EnumLayout]:
        name = base + "".join(
            "." + str(t).replace("<", "_").replace(">", "").replace(", ", "_").replace(" ", "")
            for _, payload in variants
            for t in payload
        )
        layout = self.module.enums.get(name)
        if layout is None:
            layout = EnumLayout(name, variants)
            self.module.enums[name] = layout
        return name, layout

    def _lower_enum_construct(
        self, type_: Type, variant: str, args: tuple[ast.Expr, ...]
    ) -> Value:
        assert self.builder is not None
        found = self._enum_of(type_)
        if found is None:
            raise LoweringError(f"the native backend can't work out this enum's type yet")
        name, layout = found
        payload = layout.payload_of(variant)
        if len(args) != len(payload):
            raise LoweringError(
                f"'{variant}' takes {len(payload)} payload value(s), got {len(args)}"
            )
        operands = [
            self._as_owned(self._coerce(self._lower_expr(arg, field), field))
            for arg, field in zip(args, payload)
        ]
        return self._own_temporary(
            self.builder.emit(
                "enum_new", tuple(operands), type_, {"enum": name, "variant": variant}
            )
        )

    def _lower_try(self, expr: ast.TryExpr) -> Value:
        """`expr?` — unwrap `Ok(v)` to `v`, or return `Err(e)` from here.

        The same `switch` a `match` uses, with the `Err` arm returning
        instead of joining. The payload is retained *before* the original
        `Result` is dropped: on the error path it moves into a freshly
        built `Err` at this function's own return type, and on the Ok
        path it becomes this expression's value — either way it must
        outlive the value it came out of.
        """
        assert self.builder is not None and self.function is not None
        subject = self._lower_expr(expr.expr)
        found = self._enum_of(subject.type)
        if found is None or not isinstance(subject.type, ResultType):
            raise LoweringError(f"'?' expects a Result, got {subject.type}")
        name, layout = found

        return_type = self._return_type
        if not isinstance(return_type, ResultType):
            raise LoweringError(
                f"'?' propagates an error, so the enclosing function must return a "
                f"Result — this one returns {return_type}"
            )

        ok_block = self.builder.new_block("try.ok")
        err_block = self.builder.new_block("try.err")
        self.builder.switch(
            self.builder.emit("enum_tag", (subject,), INT, {"enum": name}),
            err_block,
            ((layout.tag_of("Ok"), ok_block),),
        )
        self.builder.seal(ok_block)
        self.builder.seal(err_block)

        self.builder.position_at(err_block)
        error = self._as_owned(
            self.builder.emit(
                "enum_payload",
                (subject,),
                subject.type.err,
                {"enum": name, "variant": "Err", "index": 0},
            )
        )
        # Deliberately *not* registered as a statement temporary: it is
        # returned on the next instruction, so nothing downstream should
        # ever try to drop it — and the block that would emit that drop
        # is a different one, which the verifier catches as a use of a
        # value that does not dominate it.
        propagated = self.builder.emit(
            "enum_new",
            (error,),
            return_type,
            {"enum": self._enum_of(return_type)[0], "variant": "Err"},
        )
        self._emit_cleanups(0, keeping=propagated)
        self.builder.ret(propagated)

        self.builder.position_at(ok_block)
        # Registered as a statement temporary, unlike the `Err` payload
        # above: this one is handed back to whatever contains the `?`,
        # and if nothing claims it — `len(f()?)`, where the caller only
        # borrows — the statement's end has to drop it. Without this,
        # `let s = f()?` with a *managed* payload took two `dup`s and
        # released neither; `Result<Int, _>` hid it, because an Int has
        # no release to skip.
        return self._own_temporary(
            self._as_owned(
                self.builder.emit(
                    "enum_payload",
                    (subject,),
                    subject.type.ok,
                    {"enum": name, "variant": "Ok", "index": 0},
                )
            )
        )

    def _lower_nil_coalesce(
        self, expr: ast.NilCoalesceExpr, expected: Type | None
    ) -> Value:
        """`a ?? b` — the same `switch` a two-arm `match` would build.

        The fallback gets a cleanup scope of its own for the reason
        `&&`/`||`'s right operand does (D2e): it runs on one path and not
        the other, so a `drop` left for the end of the statement would
        sit in a block its definition does not dominate.
        """
        assert self.builder is not None
        subject = self._lower_expr(expr.left)
        found = self._enum_of(subject.type)
        if found is None or not isinstance(subject.type, OptionType):
            raise LoweringError(f"'??' expects an Option, got {subject.type}")
        name, layout = found
        result_type = self._type_of(expr) or subject.type.some

        some_block = self.builder.new_block("nc.some")
        none_block = self.builder.new_block("nc.none")
        join = self.builder.new_block("nc.join")
        self.builder.switch(
            self.builder.emit("enum_tag", (subject,), INT, {"enum": name}),
            none_block,
            ((layout.tag_of("Some"), some_block),),
        )
        self.builder.seal(some_block)
        self.builder.seal(none_block)

        self.builder.position_at(some_block)
        payload = self.builder.emit(
            "enum_payload",
            (subject,),
            subject.type.some,
            {"enum": name, "variant": "Some", "index": 0},
        )
        self.builder.br(join, (self._as_owned(self._coerce(payload, result_type)),))

        self.builder.position_at(none_block)
        fallback_mark = self._mark()
        fallback = self._as_owned(
            self._coerce(self._lower_expr(expr.right, result_type), result_type)
        )
        self._end_temporaries(fallback_mark)
        self.builder.br(join, (fallback,))

        result = join.add_arg(result_type, "nc")
        self.builder.seal(join)
        self.builder.position_at(join)
        return self._own_temporary(result)

    def _lower_optional_chain(self, expr: ast.OptionalChainExpr) -> Value:
        """`o.?field` — `Some(o.field)` when `o` is `Some`, `none` when it
        isn't. An `Option` in and an `Option` out, so both arms build one."""
        assert self.builder is not None
        subject = self._lower_expr(expr.object)
        found = self._enum_of(subject.type)
        if found is None or not isinstance(subject.type, OptionType):
            raise LoweringError(f"'.?' expects an Option, got {subject.type}")
        name, layout = found
        inner = subject.type.some
        if not isinstance(inner, ClassTypeRef):
            raise LoweringError(f"the native backend can't read '.{expr.name}' on a {inner} yet")
        field_type = self.module.classes[inner.name].field_type(expr.name)
        result_type = OptionType(field_type)
        out_name, _ = self._enum_of(result_type)

        some_block = self.builder.new_block("oc.some")
        none_block = self.builder.new_block("oc.none")
        join = self.builder.new_block("oc.join")
        self.builder.switch(
            self.builder.emit("enum_tag", (subject,), INT, {"enum": name}),
            none_block,
            ((layout.tag_of("Some"), some_block),),
        )
        self.builder.seal(some_block)
        self.builder.seal(none_block)

        self.builder.position_at(some_block)
        boxed = self.builder.emit(
            "enum_payload", (subject,), inner, {"enum": name, "variant": "Some", "index": 0}
        )
        field = self._as_owned(
            self.builder.emit("field_load", (boxed,), field_type, {"field": expr.name})
        )
        self.builder.br(
            join,
            (
                self.builder.emit(
                    "enum_new", (field,), result_type, {"enum": out_name, "variant": "Some"}
                ),
            ),
        )

        self.builder.position_at(none_block)
        self.builder.br(
            join,
            (
                self.builder.emit(
                    "enum_new", (), result_type, {"enum": out_name, "variant": "none"}
                ),
            ),
        )

        result = join.add_arg(result_type, "oc")
        self.builder.seal(join)
        self.builder.position_at(join)
        return self._own_temporary(result)

    def _lower_match(self, stmt: ast.MatchStmt) -> None:
        """`match` becomes a `switch` on the discriminant.

        Each arm reads its own payload out of the subject rather than
        receiving it on the edge, which is why the `switch` carries no
        block arguments: the subject is already a value in scope, and the
        tag has been proved by the time the arm runs.
        """
        assert self.builder is not None
        subject = self._lower_expr(stmt.subject)
        found = self._enum_of(subject.type)
        if found is None:
            raise LoweringError(
                f"the native backend can't 'match' on a {subject.type} yet"
            )
        name, layout = found

        join = self.builder.new_block("match.join")
        default = None
        cases: list[tuple[int, Block]] = []
        arms: list[tuple[Block, ast.MatchArm]] = []
        for arm in stmt.arms:
            if isinstance(arm.pattern, ast.ElsePattern):
                default = self.builder.new_block("match.else")
                arms.append((default, arm))
                continue
            block = self.builder.new_block(f"match.{arm.pattern.variant_name}")
            cases.append((layout.tag_of(arm.pattern.variant_name), block))
            arms.append((block, arm))

        if default is None:
            # Exhaustive — `_check_MatchStmt` has already rejected a
            # `match` that misses a variant and has no `else`, so the
            # default is genuinely unreachable rather than a fall-through.
            default = self.builder.new_block("match.unreachable")

        tag = self.builder.emit("enum_tag", (subject,), INT, {"enum": name})
        self.builder.switch(tag, default, tuple(cases))
        for block, _ in arms:
            self.builder.seal(block)
        self.builder.seal(default)
        self.builder.seal(join)

        for block, arm in arms:
            self.builder.position_at(block)
            self._push_scope()
            if not isinstance(arm.pattern, ast.ElsePattern):
                payload = layout.payload_of(arm.pattern.variant_name)
                for index, binding in enumerate(arm.pattern.bindings):
                    value = self.builder.emit(
                        "enum_payload",
                        (subject,),
                        payload[index],
                        {
                            "enum": name,
                            "variant": arm.pattern.variant_name,
                            "index": index,
                        },
                    )
                    key = self._fresh(binding)
                    # A payload read is borrowed (+0), so the binding takes
                    # its own reference exactly as a `let` would.
                    self.builder.write_variable(key, self._as_owned(value), display=binding)
                    self._scopes[-1][binding] = _Local(key, payload[index], mutable=False)
                    if is_managed(payload[index]):
                        self._own_local(key)
            self._lower_statements(self._statements_of(arm.body))
            self._pop_scope()
            if not self.builder.block.is_terminated:
                self.builder.br(join)

        if not any(block is default for block, _ in arms):
            self.builder.position_at(default)
            self.builder.emit("unreachable")

        self.builder.position_at(join)
        if not join.preds:
            # Every arm returned or panicked.
            self.builder.emit("unreachable")

    def _lower_if(self, stmt: ast.IfStmt) -> None:
        assert self.builder is not None
        condition = self._as_bool(self._lower_expr(stmt.condition))
        then_block = self.builder.new_block("if.then")
        else_block = self.builder.new_block("if.else")
        join = self.builder.new_block("if.merge")

        self.builder.cond_br(condition, then_block, else_block)
        self.builder.seal(then_block)
        self.builder.seal(else_block)

        for block, body in (
            (then_block, stmt.then_block.statements),
            (else_block, self._statements_of(stmt.else_block) if stmt.else_block else ()),
        ):
            self.builder.position_at(block)
            self._push_scope()
            self._lower_statements(body)
            self._pop_scope()
            if not self.builder.block.is_terminated:
                self.builder.br(join)

        self.builder.seal(join)
        self.builder.position_at(join)
        if not join.preds:
            # Both arms returned. Nothing reaches the join, but the
            # builder still needs somewhere to put whatever follows, and
            # an empty block is not valid IR.
            self.builder.emit("unreachable")

    def _lower_while(self, stmt: ast.WhileStmt) -> None:
        assert self.builder is not None
        header = self.builder.new_block("while.cond")
        body = self.builder.new_block("while.body")
        after = self.builder.new_block("while.after")

        self.builder.br(header)
        # The header stays unsealed until the back edge exists — the
        # reason SSA construction defers, and the case `build.py`'s
        # incomplete-argument machinery is for.
        self.builder.position_at(header)
        # The condition gets a cleanup scope of its own, closed *inside
        # the header* before the branch.
        #
        # Everywhere else a statement's temporaries can wait until the
        # statement ends, because the statement runs once. A `while`
        # condition is the exception: the header re-executes every
        # iteration while the statement ends only once, so
        # `while len(evens(4)) > i { ... }` allocated an array per
        # iteration and released exactly one of them. Closing the scope
        # here is correct because the condition's result is a Bool, which
        # is never managed — nothing the condition produced is still
        # needed once it has been computed.
        condition_mark = self._mark()
        condition = self._as_bool(self._lower_expr(stmt.condition))
        self._end_temporaries(condition_mark)
        self.builder.cond_br(condition, body, after)

        self.builder.seal(body)
        self.builder.position_at(body)
        self._loop_stack.append((header, after, self._mark()))
        self._push_scope()
        self._lower_statements(stmt.body.statements)
        self._pop_scope()
        self._loop_stack.pop()
        if not self.builder.block.is_terminated:
            self.builder.br(header)
        self.builder.seal(header)

        self.builder.seal(after)
        self.builder.position_at(after)

    def _lower_for(self, stmt: ast.ForStmt) -> None:
        # (see `_NO_OVERFLOW` for why this loop's own `+ 1` is unchecked)
        """`for x in 0..n`, `for x in someArray`, `for k in someMap`.

        All three are the same counted loop over an Int induction
        variable; only the bound and what the loop variable is bound to
        differ. A range is end-exclusive, and a Map iterates its keys —
        both matching the reference interpreter exactly.
        """
        assert self.builder is not None
        iterable_is_range = isinstance(stmt.iterable, ast.RangeExpr)

        # Everything the loop has to keep alive gets a scope of its own,
        # entered before the loop and left at `for.after`.
        #
        # None of it can stay a statement temporary: those are drained
        # only at the end of the statement that made them, and a `return`
        # inside the loop body never reaches that point. `for node in
        # self.bfs(a) { if node == b { return true } }` then leaks the
        # array `bfs` built — which is exactly how this was found. Making
        # it scope-owned means every exit path releases it, because
        # `return` already unwinds every scope.
        #
        # Iterating a Map produces *two* such values, which is the part
        # that was missed the first time: the map itself, and the key
        # snapshot taken from it. Owning only the snapshot left the map
        # to a statement end the `return` never saw.
        self._push_scope()

        if iterable_is_range:
            start = self._lower_expr(stmt.iterable.start)
            limit_value = self._lower_expr(stmt.iterable.end)
            if not self._is_int(start.type) or not self._is_int(limit_value.type):
                raise LoweringError("a range's bounds must be Int")
            sequence = None
            element_type: Type = INT
        else:
            start = Const(INT, 0)
            limit_value = None
            sequence = self._lower_expr(stmt.iterable)
            sequence_type = self._type_of(stmt.iterable)
            if isinstance(sequence_type, MapType):
                # Snapshotting the keys into an Array up front matches
                # `_iterate`'s `list(value.keys())` — a copy, so a body
                # that mutates the map doesn't disturb the iteration.
                self._own_in_scope(sequence, "for.map")
                sequence = self._own_temporary(
                    self.builder.emit("map_keys", (sequence,), ArrayType(sequence_type.key))
                )
                element_type = sequence_type.key
            elif isinstance(sequence_type, ArrayType):
                element_type = sequence_type.element
            else:
                raise LoweringError(
                    f"the native backend doesn't support iterating a "
                    f"{sequence_type} yet"
                )
            self._own_in_scope(sequence, "for.seq")

        index_key = self._fresh("for.index")
        self.builder.write_variable(index_key, start, display="for.index")

        header = self.builder.new_block("for.cond")
        body = self.builder.new_block("for.body")
        step = self.builder.new_block("for.step")
        after = self.builder.new_block("for.after")

        self.builder.br(header)
        self.builder.position_at(header)
        index = self.builder.read_variable(index_key)
        # An array's length is re-read every iteration rather than
        # snapshotted, matching how the interpreter iterates a live
        # Python list, so a body that pushes or pops behaves identically
        # under both backends.
        limit = (
            limit_value
            if limit_value is not None
            else self.builder.emit("array_len", (sequence,), INT)
        )
        self.builder.cond_br(
            self.builder.emit("icmp", (index, limit), BOOL, {"pred": "<"}), body, after
        )

        self.builder.seal(body)
        self.builder.position_at(body)
        self._push_scope()
        if sequence is None:
            element: Value = index
        else:
            # Unchecked: the loop condition immediately above is
            # exactly `index < len`, so a bounds check here would
            # re-prove what the branch just proved. The data pointer is
            # re-read each iteration, so a `push` that reallocates
            # mid-loop is still seen correctly.
            element = self._as_owned(
                self.builder.emit("array_at", (sequence, index), element_type)
            )
        var_key = self._fresh(stmt.var_name)
        self.builder.write_variable(var_key, element, display=stmt.var_name)
        self._scopes[-1][stmt.var_name] = _Local(var_key, element_type, mutable=False)
        if is_managed(element_type):
            self._own_local(var_key)

        # `break`/`continue` unwind down to the loop-variable scope, not
        # to the iterable's: `for.after` releases the iterable once, on
        # every path that reaches it.
        self._loop_stack.append((step, after, self._scope_marks[-1]))
        self._lower_statements(stmt.body.statements)
        self._loop_stack.pop()
        self._pop_scope()
        if not self.builder.block.is_terminated:
            self.builder.br(step)

        self.builder.seal(step)
        self.builder.position_at(step)
        self.builder.write_variable(
            index_key,
            self.builder.emit(
                "iadd",
                (self.builder.read_variable(index_key), Const(INT, 1)),
                INT,
                _NO_OVERFLOW,
            ),
        )
        self.builder.br(header)
        self.builder.seal(header)

        self.builder.seal(after)
        self.builder.position_at(after)
        self._pop_scope()

    def _lower_break_or_continue(self, *, is_break: bool) -> None:
        assert self.builder is not None
        if not self._loop_stack:
            raise LoweringError(
                f"'{'break' if is_break else 'continue'}' outside of a loop"
            )
        continue_target, break_target, depth = self._loop_stack[-1]
        # Everything the loop body owns — locals *and* the temporaries of
        # whatever statement this `break` sits inside — is released
        # before jumping out. One unwind to one depth; there is nothing
        # here that knows what a temporary is.
        self._emit_cleanups(depth)
        self.builder.br(break_target if is_break else continue_target)

    def _lower_return(self, stmt: ast.ReturnStmt) -> None:
        assert self.builder is not None and self.function is not None
        is_init = self.function.is_method and self.function.name.endswith(".__init__")

        if stmt.value is None:
            if is_init:
                # A bare early `return` inside `__init__`. The
                # constructor's signature hands back the instance, so a
                # value-less return would be invalid.
                instance = self._read_self_at_plus_one()
                self._emit_cleanups(0)
                self.builder.ret(instance)
                return
            if not isinstance(self._return_type, VOID.__class__):
                raise LoweringError(
                    f"the native backend doesn't support a bare 'return' from a function "
                    f"declared to return {self._return_type} yet"
                )
            self._emit_cleanups(0)
            self.builder.ret()
            return

        value = self._coerce(self._lower_expr(stmt.value, self._return_type), self._return_type)
        # A managed result leaves at +1, per the convention spec/04
        # names. Taking the `dup` *before* the scope drops is what makes
        # `return localVariable` correct: the local's own release still
        # happens, and the caller gets a reference that outlives it.
        value = self._as_owned(value)
        # Unwinds the *whole* stack, not just the innermost statement's
        # temporaries. That distinction is the bug this milestone was
        # named for: `if target in evens(n) { return true }` leaked the
        # array `evens` built, because the `if` statement's temporary
        # lived in a frame the `return` never looked at.
        self._emit_cleanups(0, keeping=value)
        self.builder.ret(value)

    # -- expressions -----------------------------------------------------------

    def _lower_expr(self, expr: ast.Expr, expected: Type | None = None) -> Value:
        assert self.builder is not None
        if isinstance(expr, ast.IntLiteral):
            if isinstance(expected, FloatType):
                return Const(FLOAT, float(expr.value))
            return Const(expected if isinstance(expected, SizedIntType) else INT, expr.value)
        if isinstance(expr, ast.FloatLiteral):
            return Const(FLOAT, expr.value)
        if isinstance(expr, ast.BoolLiteral):
            return Const(BOOL, expr.value)
        if isinstance(expr, ast.StringLiteral):
            return Const(STRING, expr.value)
        if isinstance(expr, ast.InterpolatedStringExpr):
            return self._lower_interpolation(expr)
        if isinstance(expr, ast.Identifier):
            return self._lower_identifier(expr, expected)
        if isinstance(expr, ast.UnaryExpr):
            return self._lower_unary(expr)
        if isinstance(expr, ast.BinaryExpr):
            return self._lower_binary(expr)
        if isinstance(expr, ast.AssignExpr):
            return self._lower_assign(expr)
        if isinstance(expr, ast.ArrayLiteral):
            return self._lower_array_literal(expr, expected)
        if isinstance(expr, ast.MapLiteral):
            return self._lower_map_literal(expr, expected)
        if isinstance(expr, ast.ClassLiteral):
            return self._lower_class_literal(expr)
        if isinstance(expr, ast.MemberExpr):
            return self._lower_member(expr)
        if isinstance(expr, ast.IndexExpr):
            return self._lower_index(expr)
        if isinstance(expr, ast.FunctionExpr):
            return self._lower_function_expr(expr)
        if isinstance(expr, ast.CallExpr):
            return self._lower_call(expr, expected)
        if isinstance(expr, ast.TryExpr):
            return self._lower_try(expr)
        if isinstance(expr, ast.NilCoalesceExpr):
            return self._lower_nil_coalesce(expr, expected)
        if isinstance(expr, ast.OptionalChainExpr):
            return self._lower_optional_chain(expr)
        if isinstance(expr, ast.AwaitExpr):
            return self._lower_await(expr, expected)
        if isinstance(expr, ast.SpawnExpr):
            return self._lower_spawn(expr)
        raise LoweringError(f"the native backend doesn't support '{type(expr).__name__}' yet")

    def _lower_await(self, expr: ast.AwaitExpr, expected: Type | None) -> Value:
        """Two shapes, and spec/06 draws the line between them.

        `await <direct call>` runs the call and hands back its value: a
        tree-walker has no mid-expression suspension, so a directly
        called async function has already finished by the time `await`
        sees it, and *real concurrency only comes from `spawn`*.

        `await <task>` is the one that genuinely suspends. The awaiting
        coroutine parks itself in the task's waiter slot and yields; the
        scheduler resumes it once the task finishes.
        """
        assert self.builder is not None
        if isinstance(expr.expr, ast.CallExpr):
            # `await f()` / `await obj.m()` — spec/06's pass-through. The
            # call itself already produces the value; a coroutine callee
            # is driven to completion by `_emit_call`.
            return self._lower_expr(expr.expr, expected)
        task = self._lower_expr(expr.expr)
        if not isinstance(task.type, TaskType):
            raise LoweringError(
                f"'await' expects a task, got {task.type}"
            )
        if self.function is None or not self.function.is_coroutine:
            raise LoweringError("'await' can only be used inside an async function")
        result = self.builder.emit("await", (task,), task.type.inner)
        return self._own_temporary(result) if is_managed(task.type.inner) else result

    def _lower_spawn(self, expr: ast.SpawnExpr) -> Value:
        """`spawn f(args)` — a task that has not run a single instruction
        of `f` yet.

        That is `asyncio.create_task`, which schedules rather than
        starts, and it is why every coroutine carries an initial
        suspend: the call returns at that suspend, and the handle goes
        on the ready queue for the scheduler to pick up.
        """
        assert self.builder is not None
        if self.function is None or not self.function.is_coroutine:
            raise LoweringError("'spawn' can only be used inside an async function")
        call = expr.expr
        if not isinstance(call, ast.CallExpr) or not isinstance(call.callee, ast.Identifier):
            raise LoweringError(
                "the native backend only supports 'spawn' on a call to a named async "
                "function so far"
            )
        symbol = call.callee.name
        target = self.module.functions.get(symbol)
        if target is None or not target.is_coroutine:
            raise LoweringError(f"'spawn' expects a call to an async function, got '{symbol}'")
        # Same operand shape as `call` — the difference is entirely in
        # what happens to the handle it produces, so the argument
        # lowering is shared rather than mirrored.
        operands = self._call_operands(symbol, call.args)
        return self._own_temporary(
            self.builder.emit(
                "spawn", tuple(operands), TaskType(target.return_type), origin=call
            )
        )

    def _lower_identifier(self, expr: ast.Identifier, expected: Type | None = None) -> Value:
        assert self.builder is not None
        local = self._lookup(expr.name)
        if local is None:
            global_ = self.module.globals.get(expr.name)
            if global_ is None:
                # A top-level function used as a *value* rather than called
                # — `map(xs, double)`. Wrapped in a zero-capture closure so
                # a function value is always a box (M35).
                if expr.name in self.module.functions:
                    return self._closure_for_function(expr.name)
                if expr.name == "args":
                    # M38 — the process's own arguments. A builtin
                    # *binding* rather than a call, exactly as the
                    # interpreter defines it, so it is resolved here
                    # after the program's own names have had their turn:
                    # a user `let args = ...` shadows it, in both
                    # runtimes, by reaching one of the branches above.
                    return self._own_temporary(
                        self.builder.emit("args", (), ArrayType(STRING), origin=expr)
                    )
                if expr.name == "None":
                    # M49 -- the unit value, as a constant. One
                    # always-zero bit, which is the representation
                    # `Result<None, String>`'s `Ok` payload has always
                    # had (`llvm_from_ir._llvm_type`), so constructing
                    # one here and forwarding `write_file`'s produce the
                    # identical enum. Resolved after the program's own
                    # names, like `args` above, so a user binding
                    # shadows it in both runtimes.
                    return Const(NONE, 0)
                # A payload-less variant used as a value: `Empty`, or the
                # built-in `none`. The checker hoists these as ordinary
                # bindings of the enum's own type, so the type it
                # recorded is all that is needed to build one.
                variant = self._payload_less_variant(expr, expected)
                if variant is not None:
                    return variant
                raise LoweringError(
                    f"the native backend doesn't support this use of '{expr.name}' yet"
                )
            return self.builder.emit(
                "global_load", (GlobalRef(global_.type, expr.name),), global_.type
            )
        if local.key.startswith("@"):
            global_ = self.module.globals[expr.name]
            return self.builder.emit(
                "global_load", (GlobalRef(global_.type, expr.name),), global_.type
            )
        return self.builder.read_variable(local.key)

    @staticmethod
    def _enum_target(expected: Type | None, inferred: Type | None) -> Type | None:
        if expected is not None and not _contains_any(expected):
            if isinstance(expected, (EnumTypeRef, OptionType, ResultType)):
                return expected
        return inferred

    def _payload_less_variant(
        self, expr: ast.Identifier, expected: Type | None = None
    ) -> Value | None:
        type_ = self._enum_target(expected, self._type_of(expr))
        if type_ is None:
            return None
        found = self._enum_of(type_)
        if found is None:
            return None
        _, layout = found
        try:
            if layout.payload_of(expr.name):
                return None
        except IRError:
            return None
        return self._lower_enum_construct(type_, expr.name, ())

    def _lower_unary(self, expr: ast.UnaryExpr) -> Value:
        assert self.builder is not None
        operand = self._lower_expr(expr.operand)
        if expr.op == "!":
            return self.builder.emit("not", (self._as_bool(operand),), BOOL)
        if expr.op == "~":
            if not self._is_int(operand.type):
                raise LoweringError(f"'~' only supports integer operands, got {operand.type}")
            return self.builder.emit("bnot", (operand,), operand.type)
        if expr.op != "-":
            raise LoweringError(f"the native backend doesn't support unary '{expr.op}' yet")
        if isinstance(operand.type, FloatType):
            return self.builder.emit("fneg", (operand,), FLOAT)
        if self._is_int(operand.type):
            if isinstance(operand, Const):
                # Folded so that `let x = -5` stays a compile-time
                # constant and keeps its promotion to a real global.
                return Const(operand.type, -operand.value)
            return self.builder.emit("ineg", (operand,), operand.type)
        raise LoweringError(f"operator '-' expects a number, got {operand.type}")

    def _lower_binary(self, expr: ast.BinaryExpr) -> Value:
        assert self.builder is not None
        if expr.op in ("&&", "||"):
            return self._lower_short_circuit(expr)

        if expr.op == "in":
            return self._lower_membership(expr)

        left = self._lower_expr(expr.left)
        right = self._lower_expr(expr.right)
        op = expr.op

        if _is_composite(left.type) or _is_composite(right.type):
            # Structural equality — never a pointer compare. An Array
            # handle, a class instance and an enum box are all pointers,
            # so comparing the pointers would answer a different
            # question than the reference interpreter's `values.equals`.
            # `examples/05` prints `hero == Player { ... }` expecting
            # fields to be compared, not identity.
            if op not in EQ_OPS:
                raise LoweringError(
                    f"the native backend doesn't support '{op}' on {left.type} "
                    "operands — only '==' and '!='"
                )
            if left.type != right.type:
                raise LoweringError(
                    f"cannot compare {left.type} and {right.type} — different types"
                )
            same = self.builder.emit("value_eq", (left, right), BOOL)
            return same if op == "==" else self.builder.emit("not", (same,), BOOL)

        if isinstance(left.type, NoneType) and isinstance(right.type, NoneType):
            # M49 — the unit type has exactly one value, so `None ==
            # None` is `true`. It is still emitted as the `icmp` a Bool
            # gets rather than folded to a constant: the operands are
            # `i1 0` by construction, so the comparison is provably the
            # same answer, and an `icmp` would expose a payload that
            # somehow was not zeroed instead of hiding it.
            #
            # This is the Bool divergence below, found the same way: the
            # interpreter compared two Nones happily and the native
            # backend refused to compile, because `_is_int` says no to
            # an `i1`. Needed for more than `None == None` directly —
            # comparing two `Result<None, String>`s structurally has to
            # compare their payloads.
            if op not in EQ_OPS:
                raise LoweringError(
                    f"the native backend doesn't support '{op}' on None operands "
                    "— only '==' and '!='"
                )
            return self.builder.emit("icmp", (left, right), BOOL, {"pred": op})

        if isinstance(left.type, BoolType) and isinstance(right.type, BoolType):
            # A Bool is an `i1`, so `==` is the same single `icmp` an Int
            # gets. It reached the Int-only refusal below purely because
            # `_is_int` says no to it, which made `a == b` on two Bools a
            # compile error in the native backend while the interpreter
            # compared them happily — a two-runtime divergence over the
            # most ordinary expression there is.
            if op not in EQ_OPS:
                raise LoweringError(
                    f"the native backend doesn't support '{op}' on Bool operands "
                    "— only '==' and '!='"
                )
            return self.builder.emit("icmp", (left, right), BOOL, {"pred": op})

        if isinstance(left.type, StringType) or isinstance(right.type, StringType):
            return self._lower_string_binary(op, left, right)
        if isinstance(left.type, FloatType) or isinstance(right.type, FloatType):
            return self._lower_float_binary(op, left, right)

        if not (self._is_int(left.type) and self._is_int(right.type)):
            raise LoweringError(f"'{op}' only supports Int operands so far")
        if op in ARITH_OPS or op in BIT_OPS:
            # The checker has already let an integer *literal* adopt the
            # other side's sized type (M41), so the two agree on width —
            # but the literal still lowers as a plain `Int` until it is
            # coerced here, and LLVM will not add an `i8` to an `i64`.
            # `_coerce` narrows a constant without emitting anything.
            width = self._wider_int(left.type, right.type)
            table = ARITH_OPS if op in ARITH_OPS else BIT_OPS
            return self.builder.emit(
                table[op], (self._coerce(left, width), self._coerce(right, width)), width
            )
        if op in SHIFT_OPS:
            # The result is the *value*'s type, not a type shared with
            # the count: `someUInt8 << 1` is a UInt8 however the `1` was
            # written.
            return self.builder.emit(SHIFT_OPS[op], (left, right), left.type)
        if op in ORDER_OPS or op in EQ_OPS:
            return self.builder.emit("icmp", (left, right), BOOL, {"pred": op})
        raise LoweringError(f"the native backend doesn't support operator '{op}' yet")

    def _lower_float_binary(self, op: str, left: Value, right: Value) -> Value:
        assert self.builder is not None
        left, right = self._to_float(left), self._to_float(right)
        if op in FLOAT_ARITH_OPS:
            return self.builder.emit(FLOAT_ARITH_OPS[op], (left, right), FLOAT)
        if op in ORDER_OPS or op in EQ_OPS:
            return self.builder.emit("fcmp", (left, right), BOOL, {"pred": op})
        raise LoweringError(f"the native backend doesn't support '{op}' on Float operands yet")

    def _lower_string_binary(self, op: str, left: Value, right: Value) -> Value:
        assert self.builder is not None
        if not isinstance(left.type, StringType) or not isinstance(right.type, StringType):
            raise LoweringError(f"'{op}' needs two String operands")
        if op == "+":
            return self._own_temporary(self.builder.emit("str_concat", (left, right), STRING))
        if op in EQ_OPS or op in ORDER_OPS:
            return self.builder.emit("str_cmp", (left, right), BOOL, {"pred": op})
        raise LoweringError(f"the native backend doesn't support '{op}' on String operands yet")

    def _lower_short_circuit(self, expr: ast.BinaryExpr) -> Value:
        """`&&`/`||` as real control flow.

        The right operand genuinely must not be evaluated when the left
        already decides the answer, so this is a branch and a join, not
        a bitwise operation. In SSA the result is the join block's
        argument, which is what a phi would have been.

        **The right operand also gets a cleanup scope of its own** (D2e),
        closed inside `sc.rhs` before the branch to the join. It is
        conditionally executed, so anything it allocates exists on one
        path and not the other, and a `drop` waiting at the end of the
        statement would sit in a block the definition does not dominate.
        `a && (2 in evens(n))` did not compile before this — it failed
        the verifier's SSA-dominance check — which is a capability gained
        rather than only a leak closed.
        """
        assert self.builder is not None
        is_and = expr.op == "&&"
        left = self._as_bool(self._lower_expr(expr.left))
        rhs_block = self.builder.new_block("sc.rhs")
        join = self.builder.new_block("sc.merge")
        short = self.builder.new_block("sc.short")

        if is_and:
            self.builder.cond_br(left, rhs_block, short)
        else:
            self.builder.cond_br(left, short, rhs_block)

        self.builder.seal(short)
        self.builder.position_at(short)
        self.builder.br(join, (Const(BOOL, not is_and),))

        self.builder.seal(rhs_block)
        self.builder.position_at(rhs_block)
        rhs_mark = self._mark()
        right = self._as_bool(self._lower_expr(expr.right))
        self._end_temporaries(rhs_mark)
        self.builder.br(join, (right,))

        result = join.add_arg(BOOL, "sc")
        self.builder.seal(join)
        self.builder.position_at(join)
        return result

    def _lower_membership(self, expr: ast.BinaryExpr) -> Value:
        """`x in container` — the container on the *right* decides how
        this lowers, not the element."""
        assert self.builder is not None
        element = self._lower_expr(expr.left)
        container = self._lower_expr(expr.right)
        container_type = container.type

        if isinstance(container_type, StringType):
            # Substring matching, not element-wise equality — the one
            # case where `in` means something different.
            if not isinstance(element.type, StringType):
                raise LoweringError(
                    "'in' expects a String on the left when testing membership in a String"
                )
            return self.builder.emit("str_contains", (container, element), BOOL)
        if isinstance(container_type, ArrayType):
            return self.builder.emit(
                "array_contains", (container, self._coerce(element, container_type.element)), BOOL
            )
        if isinstance(container_type, MapType):
            return self.builder.emit(
                "map_has", (container, self._coerce(element, container_type.key)), BOOL
            )
        raise LoweringError(f"the native backend doesn't support 'in' on a {container_type} yet")

    def _lower_interpolation(self, expr: ast.InterpolatedStringExpr) -> Value:
        """`"a $b c"` — folded left to right by repeated concatenation.

        Every intermediate is a +1 temporary registered with the current
        statement, so an interpolation inside a loop reclaims each
        partial result rather than accumulating one buffer per part per
        iteration. That was the largest single leak the DSA stress
        programs exposed, and it is fixed by ownership tracking that was
        already here rather than by anything string-specific.
        """
        assert self.builder is not None
        result: Value | None = None
        for part in expr.parts:
            piece = self._lower_expr(part)
            if not isinstance(piece.type, StringType):
                piece = self._own_temporary(self.builder.emit("to_str", (piece,), STRING))
            result = piece if result is None else self._own_temporary(
                self.builder.emit("str_concat", (result, piece), STRING)
            )
        return result if result is not None else Const(STRING, "")

    # -- assignment ---------------------------------------------------------------

    def _lower_assign(self, expr: ast.AssignExpr) -> Value:
        assert self.builder is not None
        target = expr.target

        if isinstance(target, ast.Identifier):
            return self._lower_variable_assign(target, expr.value)
        if isinstance(target, ast.MemberExpr):
            return self._lower_field_assign(target, expr.value)
        if isinstance(target, ast.IndexExpr):
            return self._lower_index_assign(target, expr.value)
        raise LoweringError("invalid assignment target")

    def _lower_variable_assign(self, target: ast.Identifier, value_expr: ast.Expr) -> Value:
        assert self.builder is not None
        local = self._lookup(target.name)
        global_ = self.module.globals.get(target.name)
        declared = local.type if local is not None else (global_.type if global_ else None)
        if declared is None:
            raise LoweringError(
                f"the native backend doesn't support this use of '{target.name}' yet"
            )
        appended = self._try_string_append(target, value_expr, declared, local)
        if appended is not None:
            return appended
        value = self._coerce(self._lower_expr(value_expr, declared), declared)

        if local is not None and not local.key.startswith("@"):
            # A local is an SSA value, not a slot, so there is no store
            # instruction to hide the convention inside: the +1 has to be
            # taken here, and the previous value released here. A global
            # goes through `global_store`, which does both itself.
            owned = self._as_owned(value)
            if is_managed(declared):
                # The slot's previous occupant loses its owner. Released
                # *after* the new value is at +1, so `p = p` — or
                # anything else that aliases — can't free the object out
                # from under itself.
                self.builder.emit("drop", (self.builder.read_variable(local.key),))
            self.builder.write_variable(local.key, owned, display=target.name)
        else:
            self.builder.emit("global_store", (GlobalRef(declared, target.name), value))
        return value

    def _try_string_append(
        self, target: ast.Identifier, value_expr: ast.Expr, declared: Type, local
    ) -> "Value | None":
        """`s = s + piece` as one consuming `str_append`, or None.

        The pattern is worth recognising because it is how every program
        builds a string, and because the ordinary lowering makes it
        O(n²): `str_concat` allocates a new buffer and copies the whole
        accumulator into it, every time round the loop. Handing the
        accumulator's `+1` to the runtime instead lets it append in
        place when nothing else refers to the buffer — see
        `llvm_runtime.string_append` for the two runtime checks that
        make that safe.

        Returns None, and changes nothing, unless all of this holds:

        - the variable is a `String`;
        - it is an **SSA local**, not a slot. A `@`-keyed local or a
          global can be reached from somewhere this function cannot see,
          and `read_variable` would not be the only reference;
        - the right-hand side is `<this same variable> + <something>`;
        - that something contains no assignment. `s = s + (s = x)` would
          make "the value the variable holds" differ before and after
          the right operand is evaluated, and then the `+1` being
          consumed is not the one the old code released. Rare to the
          point of being hypothetical, and cheaper to exclude than to
          reason about.
        """
        assert self.builder is not None
        if not isinstance(declared, StringType):
            return None
        if local is None or local.key.startswith("@"):
            return None
        if not isinstance(value_expr, ast.BinaryExpr) or value_expr.op != "+":
            return None
        left = value_expr.left
        if not isinstance(left, ast.Identifier) or left.name != target.name:
            return None
        if _contains_assignment(value_expr.right):
            return None
        right = self._lower_expr(value_expr.right, declared)
        if not isinstance(right.type, StringType):
            # `s + 3` is an interpolation-shaped error elsewhere; leave
            # the ordinary path to report it the way it always has.
            return None
        # **The `+1` in the variable is what gets consumed**, which is
        # exactly the one the general path releases with `drop` two
        # lines below. So no `drop` is emitted here: `consumes=(0,)` on
        # the opcode means dropping it again would be a double free, and
        # the verifier says so.
        result = self.builder.emit(
            "str_append",
            (self.builder.read_variable(local.key), right),
            STRING,
        )
        # Registered as a temporary and immediately claimed, which is
        # the move into the variable — the same two steps the general
        # path takes (`_own_temporary` inside `_lower_expr`, then
        # `_as_owned` here). Without the claim the cleanup stack would
        # drop it at the end of the statement *as well as* the variable
        # owning it, and the verifier calls that what it is.
        owned = self._as_owned(self._own_temporary(result))
        self.builder.write_variable(local.key, owned, display=target.name)
        return owned

    def _lower_field_assign(self, target: ast.MemberExpr, value_expr: ast.Expr) -> Value:
        assert self.builder is not None
        obj = self._lower_expr(target.object)
        if not isinstance(obj.type, ClassTypeRef):
            raise LoweringError(f"cannot assign a field on a {obj.type} value")
        layout = self.module.classes[obj.type.name]
        kind = self._field_kind(layout, target.name)
        if kind is not None:
            # M30 — assign a non-owning reference. The value has the read
            # type (`Option<T>` for weak, `T` for unowned); `weak_store`
            # takes the target out, weak-retains it, and consumes the +1 the
            # value carried so the field never holds a strong reference.
            read_type = self._field_read_type(layout, target.name)
            value = self._as_owned(self._coerce(self._lower_expr(value_expr, read_type), read_type))
            self.builder.emit(
                "weak_store", (obj, value), VOID, {"field": target.name, "kind": kind}
            )
            return value
        field_type = layout.field_type(target.name)
        value = self._coerce(self._lower_expr(value_expr, field_type), field_type)
        self.builder.emit("field_store", (obj, value), VOID, {"field": target.name})
        return value

    def _lower_index_assign(self, target: ast.IndexExpr, value_expr: ast.Expr) -> Value:
        assert self.builder is not None
        container = self._lower_expr(target.object)
        container_type = container.type
        if isinstance(container_type, ArrayType):
            index = self._lower_expr(target.index)
            if not self._is_int(index.type):
                raise LoweringError("an Array index must be an Int")
            value = self._coerce(
                self._lower_expr(value_expr, container_type.element), container_type.element
            )
            self.builder.emit("array_set", (container, index, value))
            return value
        if isinstance(container_type, MapType):
            key = self._coerce(
                self._lower_expr(target.index, container_type.key), container_type.key
            )
            value = self._coerce(
                self._lower_expr(value_expr, container_type.value), container_type.value
            )
            self.builder.emit("map_set", (container, key, value))
            return value
        raise LoweringError(f"the native backend doesn't support indexed assignment on {container_type}")

    # -- containers and objects ------------------------------------------------------

    def _lower_array_literal(self, expr: ast.ArrayLiteral, expected: Type | None) -> Value:
        assert self.builder is not None
        array_type = expected if isinstance(expected, ArrayType) else self._type_of(expr)
        if not isinstance(array_type, ArrayType):
            raise LoweringError(
                "the native backend can't work out this array literal's element type yet"
            )
        element_type = array_type.element
        # One allocation at the literal's exact length, with the elements
        # left uninitialized for the stores below — no per-element push,
        # growth check or bounds check.
        array = self._own_temporary(
            self.builder.emit(
                "array_new", (Const(INT, len(expr.elements)),), array_type, {"element": element_type}
            )
        )
        for index, element in enumerate(expr.elements):
            value = self._coerce(self._lower_expr(element, element_type), element_type)
            self.builder.emit("array_init", (array, Const(INT, index), self._as_owned(value)))
        return array

    def _lower_map_literal(self, expr: ast.MapLiteral, expected: Type | None) -> Value:
        assert self.builder is not None
        map_type = expected if isinstance(expected, MapType) else self._type_of(expr)
        if not isinstance(map_type, MapType):
            raise LoweringError(
                "the native backend can't work out this map literal's key/value types yet"
            )
        map_value = self._own_temporary(
            self.builder.emit(
                "map_new", (), map_type, {"key": map_type.key, "value": map_type.value}
            )
        )
        for key_expr, value_expr in expr.pairs:
            key = self._coerce(self._lower_expr(key_expr, map_type.key), map_type.key)
            value = self._coerce(self._lower_expr(value_expr, map_type.value), map_type.value)
            self.builder.emit("map_set", (map_value, key, value))
        return map_value

    def _lower_class_literal(self, expr: ast.ClassLiteral) -> Value:
        assert self.builder is not None
        # For a generic class the layout name is the monomorphic one
        # (`Box$Int`), which the value's own concretized type carries; a
        # plain class is its own name. M36.
        class_type = self._type_of(expr)
        class_name = class_type.name if isinstance(class_type, ClassTypeRef) else expr.class_name
        layout = self.module.classes.get(class_name)
        if layout is None:
            raise LoweringError(f"the native backend doesn't know the class '{expr.class_name}' yet")
        provided = {name: value for name, value in expr.fields}
        operands: list[Value] = []
        for field_name, field_type in layout.fields:
            if field_name not in provided:
                raise LoweringError(
                    f"'{expr.class_name}' literal is missing field '{field_name}'"
                )
            if self._field_kind(layout, field_name) is not None:
                # M30 — a weak/unowned field starts null and is filled by a
                # `weak_store` after construction, so its initializer never
                # counts as a strong reference. `class_new` still needs an
                # operand per field, in order.
                operands.append(Const(field_type, None))
                continue
            value = self._coerce(self._lower_expr(provided[field_name], field_type), field_type)
            operands.append(self._as_owned(value))
        instance = self._own_temporary(
            self.builder.emit(
                "class_new", tuple(operands), ClassTypeRef(class_name), {"class": class_name}
            )
        )
        for field_name, _ in layout.fields:
            kind = self._field_kind(layout, field_name)
            if kind is None:
                continue
            read_type = self._field_read_type(layout, field_name)
            value = self._as_owned(
                self._coerce(self._lower_expr(provided[field_name], read_type), read_type)
            )
            self.builder.emit(
                "weak_store", (instance, value), VOID, {"field": field_name, "kind": kind}
            )
        return instance

    @staticmethod
    def _field_kind(layout: ClassLayout, field_name: str) -> str | None:
        """"weak", "unowned", or None (an ordinary strong field). M30."""
        if field_name in layout.weak_fields:
            return "weak"
        if field_name in layout.unowned_fields:
            return "unowned"
        return None

    def _field_read_type(self, layout: ClassLayout, field_name: str) -> Type:
        """The type a *read* of this field yields — `Option<T>` for a weak
        field (which auto-nils to `none`), the target `T` for unowned and
        for a plain strong field."""
        target = layout.field_type(field_name)
        return OptionType(target) if field_name in layout.weak_fields else target

    def _lower_member(self, expr: ast.MemberExpr) -> Value:
        assert self.builder is not None
        obj = self._lower_expr(expr.object)
        if not isinstance(obj.type, ClassTypeRef):
            raise LoweringError(
                f"the native backend doesn't support reading '{expr.name}' on a {obj.type} yet"
            )
        layout = self.module.classes[obj.type.name]
        kind = self._field_kind(layout, expr.name)
        if kind is not None:
            # M30 — a weak read is `strong == 0 ? none : Some(retain(p))`;
            # an unowned read panics where a weak read is `none`. Either way
            # the result is a fresh +1 the reader owns.
            read_type = self._field_read_type(layout, expr.name)
            return self._own_temporary(
                self.builder.emit(
                    "weak_load", (obj,), read_type, {"field": expr.name, "kind": kind}
                )
            )
        field_type = layout.field_type(expr.name)
        return self.builder.emit("field_load", (obj,), field_type, {"field": expr.name})

    def _lower_index(self, expr: ast.IndexExpr) -> Value:
        assert self.builder is not None
        container = self._lower_expr(expr.object)
        container_type = container.type
        if isinstance(container_type, StringType):
            # Read-only character access: a length-1 String, since Omni
            # has no separate Char type. Freshly allocated, so unlike
            # every other index read this one hands back +1.
            index = self._lower_expr(expr.index)
            if not self._is_int(index.type):
                raise LoweringError("a String index must be an Int")
            return self._own_temporary(
                self.builder.emit("str_index", (container, index), STRING)
            )
        if isinstance(container_type, ArrayType):
            index = self._lower_expr(expr.index)
            if not self._is_int(index.type):
                raise LoweringError("an Array index must be an Int")
            return self.builder.emit("array_get", (container, index), container_type.element)
        if isinstance(container_type, MapType):
            key = self._coerce(self._lower_expr(expr.index, container_type.key), container_type.key)
            return self.builder.emit("map_get", (container, key), container_type.value)
        raise LoweringError(f"the native backend doesn't support indexing a {container_type} yet")

    # -- calls --------------------------------------------------------------------------

    def _lower_call(self, expr: ast.CallExpr, expected: Type | None = None) -> Value:
        assert self.builder is not None
        if isinstance(expr.callee, ast.MemberExpr):
            return self._lower_method_call(expr)
        # A value of function type, called through an *indirect* call:
        # `f(x)` for a closure variable/parameter, `make_adder(5)(10)`,
        # `fns[i](x)`. Any callee whose type is a FunctionType lands here,
        # except a bare top-level function name — that stays a direct call
        # (a user `def f` and a `let f = def (...)` never share a name, so
        # the module-function check is an unambiguous split). M35.
        if self._is_function_value(expr.callee):
            return self._lower_closure_call(expr)
        if not isinstance(expr.callee, ast.Identifier):
            raise LoweringError("the native backend doesn't support this call yet")

        name = expr.callee.name
        if name in MAP_HOF_BUILTINS and name not in self.module.functions:
            return self._lower_hof_builtin(name, expr)
        # A generic function, instantiated for this call's argument types
        # (M36). Not in `module.functions` — it is a template, monomorphized
        # on demand — so it is dispatched from the AST decl before the
        # direct-call path below.
        generic = self.function_decls.get(name)
        if generic is not None and generic.type_params:
            return self._lower_generic_call(generic, expr)
        if name in self.class_decls:
            return self._lower_construct(expr)
        # A variant constructor: `Circle(2)`, `Some(x)`, `Ok(v)`,
        # `Err(e)`. Typed by the checker, so the enum it belongs to comes
        # from the call's own type rather than from a name lookup.
        # The *expected* type wins over the inferred one. `none` and a
        # payload-less `Err` synthesize as `Option<Any>`/`Result<_, Any>`
        # — the checker has nothing to infer from — and `Any` has no
        # machine representation. The annotation or return type at the
        # use site does, and that is the type the value must be built at.
        constructed = self._enum_target(expected, self._type_of(expr))
        if constructed is not None and self._enum_of(constructed) is not None:
            _, layout = self._enum_of(constructed)
            try:
                layout.tag_of(name)
            except IRError:
                pass
            else:
                return self._lower_enum_construct(constructed, name, expr.args)
        if name in PATH_PREDICATES:
            if len(expr.args) != 1:
                raise LoweringError(
                    f"'{name}' expects 1 argument, got {len(expr.args)}"
                )
            path = self._coerce(self._lower_expr(expr.args[0], STRING), STRING)
            return self.builder.emit(name, (path,), BOOL, origin=expr)
        if name == "byte_at":
            if len(expr.args) != 2:
                raise LoweringError(
                    f"'byte_at' expects 2 arguments, got {len(expr.args)}"
                )
            text = self._coerce(self._lower_expr(expr.args[0], STRING), STRING)
            index = self._coerce(self._lower_expr(expr.args[1], INT), INT)
            return self.builder.emit("byte_at", (text, index), INT, origin=expr)
        if name == "from_byte":
            if len(expr.args) != 1:
                raise LoweringError(
                    f"'from_byte' expects 1 argument, got {len(expr.args)}"
                )
            value = self._coerce(self._lower_expr(expr.args[0], INT), INT)
            return self._own_temporary(
                self.builder.emit("from_byte", (value,), STRING, origin=expr)
            )
        if name == "sort_with":
            return self._lower_sort_with(expr)
        if name in STDIN_BUILTINS:
            return self._lower_stdin_builtin(name, expr)
        if name in CLOCK_BUILTINS:
            return self._lower_clock_builtin(name, expr)
        if name in PROCESS_BUILTINS:
            return self._lower_process_builtin(name, expr)
        if name == "random_bytes":
            if len(expr.args) != 1:
                raise LoweringError(
                    f"'random_bytes' expects 1 argument, got {len(expr.args)}"
                )
            count = self._coerce(self._lower_expr(expr.args[0], INT), INT)
            result_type = self._type_of(expr)
            self._enum_of(result_type)
            return self._own_temporary(
                self.builder.emit("random_bytes", (count,), result_type, origin=expr)
            )
        if name in FILE_BUILTINS:
            return self._lower_file_builtin(name, expr)
        if name in PRINT_BUILTINS:
            return self._lower_print(expr, newline=name == "println")
        # A user-defined function wins over a same-named builtin, exactly
        # as a top-level `def len(...)` shadows the builtin in the
        # interpreter's globals.
        if name in self.module.functions or name in self.module.externs:
            return self._lower_direct_call(name, expr.args, expr)
        if name == "exit":
            return self._lower_exit(expr)
        if name in PANIC_BUILTINS:
            return self._lower_panic_builtin(name, expr)
        if name in OPTION_BUILTINS:
            return self._lower_option_builtin(name, expr)
        if name == "to_string":
            return self._lower_to_string(expr)
        if name in STRING_BUILTINS:
            return self._lower_string_builtin(name, expr)
        if name in OPTION_STRING_BUILTINS:
            return self._lower_option_string_builtin(name, expr)
        if name in WRAPPING_BUILTINS:
            return self._lower_wrapping_builtin(name, expr)
        if name in NUMERIC_BUILTINS:
            return self._lower_numeric_builtin(name, expr)
        if name in ARRAY_ORDER_BUILTINS:
            return self._lower_array_order_builtin(name, expr)
        if name in CONTAINER_BUILTINS:
            return self._lower_container_builtin(name, expr)
        raise LoweringError(f"the native backend doesn't support calling '{name}' yet")

    def _call_operands(self, symbol: str, args: tuple[ast.Expr, ...]) -> list[Value]:
        param_types, return_type = self.function_types[symbol]
        if len(args) != len(param_types):
            raise LoweringError(
                f"'{symbol}' expects {len(param_types)} argument(s), got {len(args)}"
            )
        operands: list[Value] = [FuncRef(return_type, symbol)]
        for arg, param_type in zip(args, param_types):
            operands.append(self._coerce(self._lower_expr(arg, param_type), param_type))
        return operands

    def _lower_wrapping_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        if len(expr.args) != 2:
            raise LoweringError(f"'{name}' expects 2 argument(s), got {len(expr.args)}")
        left = self._lower_expr(expr.args[0])
        right = self._lower_expr(expr.args[1])
        if not (self._is_int(left.type) and self._is_int(right.type)):
            raise LoweringError(f"'{name}' only supports integer operands")
        return self.builder.emit(WRAPPING_BUILTINS[name], (left, right), left.type)

    def _lower_file_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """M38 — `read_file`/`write_file`. The result type comes from the
        checker (`Result<String, String>` / `Result<None, String>`), so
        the enum layout it needs is registered here before the emitter
        asks for it."""
        assert self.builder is not None
        arity = FILE_BUILTINS[name]
        if len(expr.args) != arity:
            raise LoweringError(f"'{name}' expects {arity} argument(s), got {len(expr.args)}")
        result_type = self._type_of(expr)
        if not isinstance(result_type, ResultType):
            raise LoweringError(f"the native backend can't type the result of '{name}'")
        self._enum_of(result_type)  # registers the layout
        operands = tuple(self._coerce(self._lower_expr(arg, STRING), STRING) for arg in expr.args)
        return self._own_temporary(
            self.builder.emit(name, operands, result_type, origin=expr)
        )

    def _lower_process_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`getenv` / `setenv` / `cwd` / `rename` / ... — M47.

        All String arguments, and the result is whatever the checker
        said: an `Option` for `getenv`, a `Result` for every mutation, a
        `Map` for `environ`, a plain `Int` for `pid`. The enum layout is
        registered here so the emitter can find it, the same thing
        `_lower_file_builtin` does.
        """
        assert self.builder is not None
        arity = PROCESS_BUILTINS[name]
        if len(expr.args) != arity:
            raise LoweringError(
                f"'{name}' expects {arity} argument(s), got {len(expr.args)}"
            )
        operands = tuple(
            self._coerce(self._lower_expr(arg, STRING), STRING) for arg in expr.args
        )
        result_type = self._type_of(expr)
        if isinstance(result_type, (OptionType, ResultType)):
            self._enum_of(result_type)
        value = self.builder.emit(name, operands, result_type, origin=expr)
        if isinstance(result_type, IntType):
            # A number owns nothing, so there is no temporary to track.
            return value
        return self._own_temporary(value)

    def _lower_clock_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`now_ns()` / `monotonic_ns()` / `sleep_ns(n)`.

        Nothing is owned either way: a clock reading is an `Int` and
        `sleep_ns` hands back nothing, so none of the three needs a
        temporary registered.
        """
        assert self.builder is not None
        arity = CLOCK_BUILTINS[name]
        if len(expr.args) != arity:
            raise LoweringError(
                f"'{name}' expects {arity} argument(s), got {len(expr.args)}"
            )
        if arity == 0:
            return self.builder.emit(name, (), INT, origin=expr)
        amount = self._coerce(self._lower_expr(expr.args[0], INT), INT)
        return self.builder.emit(name, (amount,), VOID, origin=expr)

    def _lower_stdin_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`read_line()` / `read_all()` — no operands.

        `read_line`'s result is `Option<String>`, so its enum layout is
        registered here before the emitter asks for it, exactly as
        `_lower_file_builtin` does for `Result`.
        """
        assert self.builder is not None
        if expr.args:
            raise LoweringError(f"'{name}' takes no arguments, got {len(expr.args)}")
        result_type = self._type_of(expr)
        if isinstance(result_type, OptionType):
            self._enum_of(result_type)
        elif not isinstance(result_type, StringType):
            raise LoweringError(f"the native backend can't type the result of '{name}'")
        return self._own_temporary(
            self.builder.emit(name, (), result_type, origin=expr)
        )

    def _lower_direct_call(self, symbol: str, args: tuple[ast.Expr, ...], expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        _, return_type = self.function_types[symbol]
        operands = self._call_operands(symbol, args)
        # Arguments are passed +0; a managed *result* arrives at +1.
        return self._own_temporary(
            self.builder.emit("call", tuple(operands), return_type, origin=expr)
        )

    # -- closures (M35) --------------------------------------------------------

    def _is_function_value(self, callee: ast.Expr) -> bool:
        """Whether `callee` is an expression of function type that must be
        called indirectly — a closure variable, parameter or capture, or
        the result of another call/index.

        A bare *name* is one only when it resolves to a value binding: a
        local (`_lookup`) or a module global of function type. A top-level
        function, an enum-variant constructor (`Circle`, `Some`, `Ok`) and
        a class name are all typed as functions by the checker but are not
        values here — each has its own direct lowering — so they are
        excluded by asking the environment rather than the checker."""
        if isinstance(callee, ast.Identifier):
            local = self._lookup(callee.name)
            if local is not None:
                return isinstance(local.type, FunctionType)
            global_ = self.module.globals.get(callee.name)
            return global_ is not None and isinstance(global_.type, FunctionType)
        return isinstance(self._type_of(callee), FunctionType)

    def _lower_closure_call(self, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        fn_type = self._type_of(expr.callee)
        assert isinstance(fn_type, FunctionType), fn_type
        closure = self._lower_expr(expr.callee)
        if len(expr.args) != len(fn_type.params):
            raise LoweringError(
                f"this function value expects {len(fn_type.params)} argument(s), "
                f"got {len(expr.args)}"
            )
        return_type = self._closure_return_type(fn_type)
        operands: list[Value] = [closure]
        for arg, param_type in zip(expr.args, fn_type.params):
            operands.append(self._coerce(self._lower_expr(arg, param_type), param_type))
        # Same convention as `call`: arguments borrowed, a managed result
        # arrives owned. The closure box itself is borrowed — whoever holds
        # the value still owes its drop.
        return self._own_temporary(
            self.builder.emit("closure_call", tuple(operands), return_type, origin=expr)
        )

    @staticmethod
    def _closure_return_type(fn_type: FunctionType) -> Type:
        """A closure with no `-> T` returns nothing. The checker types that
        as `Any` (assignability accepts everything); at the IR boundary the
        absence of a return has to become void, exactly as it does for a
        named function in `_return_type_of`."""
        ret = fn_type.ret
        return VOID if isinstance(ret, AnyType) else ret

    def _lower_function_expr(self, expr: ast.FunctionExpr) -> Value:
        """A `def (...) { ... }` literal — build the closure box, capturing
        the enclosing locals its body reads by value, right now (M35)."""
        assert self.builder is not None
        fn_type = self._type_of(expr)
        assert isinstance(fn_type, FunctionType), fn_type

        captures: list[tuple[str, Type, Value]] = []
        for cap_name in free_names(expr):
            local = self._lookup(cap_name)
            if local is None or local.key.startswith("@"):
                continue  # a global/builtin/top-level function — not captured
            captures.append((cap_name, local.type, self.builder.read_variable(local.key)))

        symbol = self._register_closure(expr, fn_type, tuple((n, t) for n, t, _ in captures))
        # `make_closure` initializes, so it takes the +1 of each capture:
        # hand it owned values, exactly as `class_new`/`enum_new` do.
        operands = tuple(self._as_owned(value) for _, _, value in captures)
        return self._own_temporary(
            self.builder.emit("make_closure", operands, fn_type, {"closure": symbol})
        )

    def _register_closure(
        self, expr: ast.FunctionExpr, fn_type: FunctionType, captures: tuple[tuple[str, Type], ...]
    ) -> str:
        """Assign the closure a symbol, declare its impl function (a `self`
        box parameter followed by the source parameters), and record the
        job that defines its body once the current one is finished."""
        self._counter += 1
        symbol = f"closure${self._counter}"
        impl = f"{symbol}$impl"
        return_type = self._closure_return_type(fn_type)
        params = [Param(fn_type, 0, "self")]
        for index, (p, param_type) in enumerate(zip(expr.params, fn_type.params), start=1):
            params.append(Param(param_type, index, p.name))
        self.module.add_function(Function(impl, params, return_type, origin=expr))
        self.function_types[impl] = (tuple(pm.type for pm in params), return_type)
        self.module.closures[symbol] = ClosureLayout(symbol, impl, tuple(t for _, t in captures))
        self._pending_closures.append((symbol, expr, captures, dict(self._subst)))
        return symbol

    def _closure_for_function(self, name: str) -> Value:
        """A bare top-level function used as a value — `map(xs, double)`.
        Wrapped once in a zero-capture closure whose impl is a thunk that
        forwards to the real function, so a function value is *always* a
        box and the calling convention never has to special-case one."""
        assert self.builder is not None
        param_types, return_type = self.function_types[name]
        fn_type = self.typed.function_types[name]
        symbol = self._function_value_closures.get(name)
        if symbol is None:
            self._counter += 1
            symbol = f"closure$fn${name}${self._counter}"
            impl = f"{symbol}$impl"
            params = [Param(fn_type, 0, "self")]
            for index, param_type in enumerate(param_types, start=1):
                params.append(Param(param_type, index, f"a{index}"))
            self.module.add_function(Function(impl, params, return_type, origin=None))
            self.function_types[impl] = (tuple(pm.type for pm in params), return_type)
            self.module.closures[symbol] = ClosureLayout(symbol, impl, ())
            self._pending_closures.append((symbol, name, (), {}))  # a str body marks a thunk
            self._function_value_closures[name] = symbol
        return self._own_temporary(
            self.builder.emit("make_closure", (), fn_type, {"closure": symbol})
        )

    def _define_pending_closures(self) -> None:
        while self._pending_closures:
            symbol, body, captures, subst = self._pending_closures.pop()
            # Restore the type-parameter bindings that were active where the
            # closure was written: a closure inside a generic function can
            # reference the enclosing `T` in its own body, and it is lowered
            # here, long after that specialization's `_subst` was restored.
            outer = self._subst
            self._subst = subst
            try:
                if isinstance(body, str):
                    self._define_function_thunk(symbol, body)
                else:
                    self._define_closure_impl(symbol, body, captures)
            finally:
                self._subst = outer

    def _define_closure_impl(
        self, symbol: str, expr: ast.FunctionExpr, captures: tuple[tuple[str, Type], ...]
    ) -> None:
        layout = self.module.closures[symbol]
        function = self.module.functions[layout.impl]
        with self._in_function(function):
            self_param = function.params[0]
            # Each capture is read out of the box, borrowed (the box owns
            # the +1), and bound like a parameter — so the body resolves a
            # captured name with the ordinary identifier path.
            for index, (cap_name, cap_type) in enumerate(captures):
                loaded = self.builder.emit(
                    "closure_capture", (self_param,), cap_type,
                    {"closure": symbol, "index": index},
                )
                key = self._fresh(cap_name)
                self.builder.write_variable(key, loaded, display=cap_name)
                self._scopes[-1][cap_name] = _Local(key, cap_type, mutable=False)
            for param in function.params[1:]:
                self._bind_param(param)
            self._lower_body(expr.body.statements)

    def _define_function_thunk(self, symbol: str, target: str) -> None:
        """The body of a function-value thunk: forward every parameter to
        the wrapped top-level function and return its result."""
        layout = self.module.closures[symbol]
        function = self.module.functions[layout.impl]
        _, return_type = self.function_types[target]
        with self._in_function(function):
            forwarded = tuple(function.params[1:])
            operands: list[Value] = [FuncRef(return_type, target), *forwarded]
            result = self.builder.emit("call", tuple(operands), return_type)
            if isinstance(return_type, VOID.__class__):
                self.builder.ret()
            else:
                # `call` already produced a fresh +1; `ret` consumes it.
                self.builder.ret(result)

    def _emit_closure_call(
        self, fn: Value, fn_type: FunctionType, arg_values: tuple[Value, ...]
    ) -> Value:
        assert self.builder is not None
        return_type = self._closure_return_type(fn_type)
        return self._own_temporary(
            self.builder.emit("closure_call", (fn, *arg_values), return_type)
        )

    # -- higher-order Array builtins (M35) -------------------------------------

    def _lower_hof_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        if name == "map":
            return self._lower_map(expr)
        if name == "filter":
            return self._lower_filter(expr)
        return self._lower_reduce(expr)

    def _hof_source(self, expr: ast.CallExpr) -> tuple[Value, Type, Value, FunctionType]:
        """Shared prologue: lower the array and the function value, and
        report the element and function types the loop needs."""
        source = self._lower_expr(expr.args[0])
        if not isinstance(source.type, ArrayType):
            raise LoweringError(f"'{expr.callee.name}' expects an Array, got {source.type}")
        fn = self._lower_expr(expr.args[1])
        fn_type = self._type_of(expr.args[1])
        if not isinstance(fn_type, FunctionType):
            raise LoweringError(f"'{expr.callee.name}' expects a function, got {fn_type}")
        return source, source.type.element, fn, fn_type

    def _hof_loop(self, source: Value, element_type: Type, on_element) -> None:
        """A counted loop over `source`, calling `on_element(elem)` in the
        body block with `elem` borrowed. `on_element` may branch, as long
        as it leaves the builder at a non-terminated block. Modelled on
        `_lower_for` — the same index/header/body/step/after shape and the
        same seal ordering."""
        b = self.builder
        assert b is not None
        index_key = self._fresh("hof.index")
        b.write_variable(index_key, Const(INT, 0), display="hof.index")
        header = b.new_block("hof.cond")
        body = b.new_block("hof.body")
        step = b.new_block("hof.step")
        after = b.new_block("hof.after")

        b.br(header)
        b.position_at(header)
        index = b.read_variable(index_key)
        length = b.emit("array_len", (source,), INT)
        b.cond_br(b.emit("icmp", (index, length), BOOL, {"pred": "<"}), body, after)

        b.seal(body)
        b.position_at(body)
        mark = self._mark()
        # Unchecked read: the condition just above is exactly `index < len`.
        element = b.emit("array_at", (source, index), element_type)
        on_element(element)
        self._end_temporaries(mark)
        if not b.block.is_terminated:
            b.br(step)

        b.seal(step)
        b.position_at(step)
        b.write_variable(
            index_key,
            b.emit("iadd", (b.read_variable(index_key), Const(INT, 1)), INT, _NO_OVERFLOW),
        )
        b.br(header)
        b.seal(header)

        b.seal(after)
        b.position_at(after)

    def _lower_map(self, expr: ast.CallExpr) -> Value:
        """`map(arr, f)` — a fresh Array of `f` applied to each element.
        The pushed value is passed borrowed and the runtime retains it,
        exactly as `push` does, so the result Array owns its elements and
        the per-iteration temporary is dropped at the body's end."""
        b = self.builder
        assert b is not None
        source, element_type, fn, fn_type = self._hof_source(expr)
        result_element = self._closure_return_type(fn_type)
        result = self._own_temporary(
            b.emit("array_new", (Const(INT, 0),), ArrayType(result_element), {"element": result_element})
        )

        def on_element(elem: Value) -> None:
            arg = self._coerce(elem, fn_type.params[0])
            mapped = self._emit_closure_call(fn, fn_type, (arg,))
            b.emit("array_push", (result, mapped))

        self._hof_loop(source, element_type, on_element)
        return result

    def _lower_filter(self, expr: ast.CallExpr) -> Value:
        """`filter(arr, pred)` — a fresh Array of the elements `pred` keeps."""
        b = self.builder
        assert b is not None
        source, element_type, fn, fn_type = self._hof_source(expr)
        result = self._own_temporary(
            b.emit("array_new", (Const(INT, 0),), ArrayType(element_type), {"element": element_type})
        )

        def on_element(elem: Value) -> None:
            keep = self._emit_closure_call(fn, fn_type, (self._coerce(elem, fn_type.params[0]),))
            kept = b.new_block("hof.keep")
            skip = b.new_block("hof.skip")
            b.cond_br(keep, kept, skip)
            b.seal(kept)
            b.position_at(kept)
            b.emit("array_push", (result, elem))
            b.br(skip)
            b.seal(skip)
            b.position_at(skip)

        self._hof_loop(source, element_type, on_element)
        return result

    def _lower_reduce(self, expr: ast.CallExpr) -> Value:
        """`reduce(arr, f, init)` — thread an accumulator left to right.

        The accumulator lives in one SSA variable. Each step computes a
        fresh +1 (the closure's `ret` dups), so the previous accumulator's
        reference is released before the new one is stored — a managed
        accumulator (a String being built up) neither leaks nor is used
        after free. A trivial `Int` accumulator (example/09) releases
        nothing."""
        b = self.builder
        assert b is not None
        if len(expr.args) != 3:
            raise LoweringError(f"'reduce' expects 3 arguments, got {len(expr.args)}")
        source = self._lower_expr(expr.args[0])
        if not isinstance(source.type, ArrayType):
            raise LoweringError(f"'reduce' expects an Array, got {source.type}")
        element_type = source.type.element
        fn = self._lower_expr(expr.args[1])
        fn_type = self._type_of(expr.args[1])
        assert isinstance(fn_type, FunctionType), fn_type
        acc_type = fn_type.ret
        init = self._coerce(self._lower_expr(expr.args[2], acc_type), acc_type)
        acc_key = self._fresh("reduce.acc")
        b.write_variable(acc_key, self._as_owned(init), display="reduce.acc")

        def on_element(elem: Value) -> None:
            old = b.read_variable(acc_key)
            new = self._emit_closure_call(
                fn, fn_type, (old, self._coerce(elem, fn_type.params[1]))
            )
            if is_managed(acc_type):
                b.emit("drop", (old,))
            b.write_variable(acc_key, self._as_owned(new), display="reduce.acc")

        self._hof_loop(source, element_type, on_element)
        return self._own_temporary(b.read_variable(acc_key))

    def _lower_method_call(self, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        callee = expr.callee
        assert isinstance(callee, ast.MemberExpr)
        receiver = self._lower_expr(callee.object)
        if not isinstance(receiver.type, ClassTypeRef):
            raise LoweringError(
                f"the native backend doesn't support calling '{callee.name}' on a "
                f"{receiver.type} yet"
            )
        symbol = self.method_symbol(receiver.type.name, callee.name)
        if symbol not in self.module.functions:
            raise LoweringError(
                f"'{receiver.type.name}' has no method '{callee.name}' the native backend can call"
            )
        param_types, return_type = self.function_types[symbol]
        if len(expr.args) != len(param_types) - 1:
            raise LoweringError(
                f"'{callee.name}' expects {len(param_types) - 1} argument(s), got {len(expr.args)}"
            )
        operands: list[Value] = [FuncRef(return_type, symbol), receiver]
        for arg, param_type in zip(expr.args, param_types[1:]):
            operands.append(self._coerce(self._lower_expr(arg, param_type), param_type))
        return self._own_temporary(
            self.builder.emit("call", tuple(operands), return_type, origin=expr)
        )

    def _lower_construct(self, expr: ast.CallExpr) -> Value:
        """`Point(1, 2)` — allocate, then run `__init__`, which hands the
        instance back."""
        assert self.builder is not None
        assert isinstance(expr.callee, ast.Identifier)
        class_name = expr.callee.name
        symbol = self.method_symbol(class_name, "__init__")
        if symbol not in self.module.functions:
            raise LoweringError(
                f"'{class_name}' has no '__init__' the native backend can call"
            )
        layout = self.module.classes[class_name]
        class_type = ClassTypeRef(class_name)
        # Fields start zeroed; `__init__` is what gives them values, and
        # the type checker's definite-assignment check guarantees it does.
        blank = self._own_temporary(
            self.builder.emit("class_new", (), class_type, {"class": class_name})
        )
        param_types, _ = self.function_types[symbol]
        if len(expr.args) != len(param_types) - 1:
            raise LoweringError(
                f"'{class_name}' expects {len(param_types) - 1} argument(s), got {len(expr.args)}"
            )
        operands: list[Value] = [FuncRef(class_type, symbol), blank]
        for arg, param_type in zip(expr.args, param_types[1:]):
            operands.append(self._coerce(self._lower_expr(arg, param_type), param_type))
        result = self.builder.emit("call", tuple(operands), class_type, origin=expr)
        # `__init__` returns the same object at +1, so the blank
        # allocation's own +1 is now the returned value's.
        self._claim(blank)
        self.builder.emit("drop", (blank,))
        return self._own_temporary(result)

    def _lower_print(self, expr: ast.CallExpr, *, newline: bool) -> Value:
        assert self.builder is not None
        operands = tuple(self._lower_expr(arg) for arg in expr.args)
        self.builder.emit("print", operands, VOID, {"newline": newline})
        return Const(VOID, None)

    def _lower_exit(self, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        if len(expr.args) != 1:
            raise LoweringError(f"'exit' expects 1 argument, got {len(expr.args)}")
        code = self._lower_expr(expr.args[0])
        if not self._is_int(code.type):
            raise LoweringError("'exit' expects an Int status code")
        self.builder.emit("exit", (code,))
        return Const(VOID, None)

    # -- M31: the failure model ----------------------------------------------

    def _panic_message(self, prefix: str, value: Value | None = None) -> Value:
        """One String carrying a panic's wording, at +1.

        Built out of `to_str`/`str_concat` — the same two instructions
        string interpolation uses — rather than in the backend, so the
        text a native binary prints and the text `omni run` prints are
        decided in exactly one place. Every panic message in this file is
        a literal prefix plus at most one rendered value, which is all
        `interpreter.py` ever produces for these.
        """
        assert self.builder is not None
        text: Value = Const(STRING, prefix)
        if value is None:
            return text
        piece = value
        if not isinstance(piece.type, StringType):
            piece = self._own_temporary(self.builder.emit("to_str", (piece,), STRING))
        return self._own_temporary(
            self.builder.emit("str_concat", (text, piece), STRING)
        )

    def _panic_with(self, mark: int, message: Value) -> None:
        """Terminate the current block with a `panic` carrying `message`.

        The `panic` consumes the message, so it is claimed first; every
        other temporary built above `mark` — the operand that was
        rendered, the `to_str` of it, the pieces a `+` folded together —
        is dropped here, before the terminator. Abandoning them would
        cost nothing at runtime (the process is about to end) but it
        would put compiler-made noise into `alloc - free`, and the leak
        oracle is only worth having if the number it reports is the
        program's own.
        """
        assert self.builder is not None
        self._claim(message)
        self._end_temporaries(mark)
        self.builder.emit("panic", (message,))

    def _lower_panic_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        arity = PANIC_BUILTINS[name]
        if len(expr.args) != arity:
            raise LoweringError(f"'{name}' expects {arity} argument(s), got {len(expr.args)}")
        if name == "panic":
            return self._lower_panic(expr)
        return self._lower_assert(expr)

    def _lower_panic(self, expr: ast.CallExpr) -> Value:
        """`panic(msg)` — a terminator, not a call.

        Nothing after it runs and nothing is unwound: spec/07 makes a
        panic unconditional and unrecoverable, so the managed values a
        panicking function was holding are abandoned rather than
        released. That is deliberate. Releasing them would mean running
        destructors on the way out of a process nobody is going to
        observe, and it is why `verify.py` stops its coverage walk at a
        `panic` instead of reporting one leak per live value.
        """
        assert self.builder is not None
        mark = self._mark()
        self._panic_with(
            mark, self._panic_message("error: panic: ", self._lower_expr(expr.args[0]))
        )
        return Const(VOID, None)

    def _lower_assert(self, expr: ast.CallExpr) -> Value:
        """`assert(cond, msg)` — a `cond_br`, not a call.

        Two consequences, and both are the reason it is lowered here
        rather than as a library function. A passing assert costs one
        compare and one branch that is never taken, so an assert in a hot
        loop is affordable; and the branch is *visible*, so a later
        D-phase pass can prove a condition redundant and delete it, which
        it could never do through an opaque call.

        The message is evaluated **only in the failing block**, which is
        what makes `assert(i < n, "index ${i} out of range")` free on the
        passing path instead of allocating a string per call.
        `interpreter.py` evaluates it lazily too — one rule, both
        implementations (ADR #42).
        """
        assert self.builder is not None
        condition = self._lower_expr(expr.args[0])
        if not isinstance(condition.type, BoolType):
            raise LoweringError(f"'assert' expects a Bool condition, got {condition.type}")

        fail_block = self.builder.new_block("assert.fail")
        ok_block = self.builder.new_block("assert.ok")
        self.builder.cond_br(condition, ok_block, fail_block)
        self.builder.seal(fail_block)
        self.builder.seal(ok_block)

        self.builder.position_at(fail_block)
        # Its own temporary scope, for the reason `??`'s fallback has
        # one: this region runs on one path and not the other, so a drop
        # left for the end of the statement would sit in a block the
        # message's definition does not dominate.
        mark = self._mark()
        self._panic_with(
            mark,
            self._panic_message("error: assertion failed: ", self._lower_expr(expr.args[1])),
        )

        self.builder.position_at(ok_block)
        return Const(VOID, None)

    # -- M32: Option/Result inspection ---------------------------------------

    def _lower_option_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`is_some` `is_none` `is_ok` `is_err` `unwrap` `unwrap_err`.

        `unwrap` is one lowering over both `Option` and `Result`, not two
        similarly-named ones, because it is one function in spec/09 and
        in the interpreter: dispatch is on the argument's type, so a
        rename or a third wrapper type changes one table here.
        """
        assert self.builder is not None
        if len(expr.args) != 1:
            raise LoweringError(f"'{name}' expects 1 argument, got {len(expr.args)}")
        subject = self._lower_expr(expr.args[0])
        found = self._enum_of(subject.type)
        is_option = isinstance(subject.type, OptionType)
        if found is None or not isinstance(subject.type, (OptionType, ResultType)):
            raise LoweringError(f"'{name}' expects {self._wants(name)}, got {subject.type}")
        enum_name, layout = found

        if name in _TAG_TESTS:
            wants_option, variant = _TAG_TESTS[name]
            if wants_option != is_option:
                raise LoweringError(f"'{name}' expects {self._wants(name)}, got {subject.type}")
            tag = self.builder.emit("enum_tag", (subject,), INT, {"enum": enum_name})
            # No branch and no allocation: the whole predicate is the
            # discriminant compared against a constant the layout knows.
            return self.builder.emit(
                "icmp", (tag, Const(INT, layout.tag_of(variant))), BOOL, {"pred": "=="}
            )

        if name == "unwrap":
            variant = "Some" if is_option else "Ok"
            payload_type = subject.type.some if is_option else subject.type.ok
        else:
            if is_option:
                raise LoweringError(f"'unwrap_err' expects a Result value, got {subject.type}")
            variant = "Err"
            payload_type = subject.type.err

        good_block = self.builder.new_block(f"{name}.ok")
        bad_block = self.builder.new_block(f"{name}.bad")
        self.builder.switch(
            self.builder.emit("enum_tag", (subject,), INT, {"enum": enum_name}),
            bad_block,
            ((layout.tag_of(variant), good_block),),
        )
        self.builder.seal(good_block)
        self.builder.seal(bad_block)

        self.builder.position_at(bad_block)
        mark = self._mark()
        self._panic_with(mark, self._unwrap_message(name, subject, enum_name))

        self.builder.position_at(good_block)
        # `enum_payload` is borrowed, and this hands the value out to
        # whatever contains the call, so it is retained and registered
        # with the statement — the exact pair `?` got wrong (ADR #40
        # finding 2), where `Result<Int, _>` hid it because an Int has no
        # release to skip.
        return self._own_temporary(
            self._as_owned(
                self.builder.emit(
                    "enum_payload",
                    (subject,),
                    payload_type,
                    {"enum": enum_name, "variant": variant, "index": 0},
                )
            )
        )

    def _unwrap_message(self, name: str, subject: Value, enum_name: str) -> Value:
        """The wording `builtins.py` produces for the same failure, built
        in the block that is about to panic."""
        assert self.builder is not None
        if name == "unwrap_err":
            return self._panic_message("error: called 'unwrap_err' on an 'Ok' value")
        if isinstance(subject.type, OptionType):
            return self._panic_message("error: called 'unwrap' on a 'none' value")
        error = self.builder.emit(
            "enum_payload",
            (subject,),
            subject.type.err,
            {"enum": enum_name, "variant": "Err", "index": 0},
        )
        return self._panic_message("error: called 'unwrap' on an Err value: ", error)

    @staticmethod
    def _wants(name: str) -> str:
        if name == "unwrap":
            return "an Option or Result value"
        if name in ("is_some", "is_none"):
            return "an Option value"
        return "a Result value"

    # -- M34: numbers and Array ordering --------------------------------------

    def _lower_numeric_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`abs` `min` `max` `sqrt` `pow` `floor` `ceil` `round`.

        None of these calls anything and none allocates. `min`/`max` on
        `Int` are a compare and a `select` — branchless. On `Float` they
        are `fmin`/`fmax`, which is IEEE 754-2019 `minimum`/`maximum`:
        the compare-and-select form is *asymmetric* on `nan`
        (`min(nan, 1.0)` and `min(1.0, nan)` disagree, and `min` and
        `max` of the same pair both answer `1.0`), which is why no
        language ships it as its library `min`. ADR #45.
        """
        assert self.builder is not None
        arity = 2 if name in ("min", "max", "pow") else 1
        if len(expr.args) != arity:
            raise LoweringError(f"'{name}' expects {arity} argument(s), got {len(expr.args)}")

        if name in ("min", "max"):
            left = self._lower_expr(expr.args[0])
            right = self._lower_expr(expr.args[1])
            # Mixed operands widen the way `+` does, so one of the two
            # may need a `sitofp` before the compare.
            floating = isinstance(left.type, FloatType) or isinstance(right.type, FloatType)
            result_type = FLOAT if floating else INT
            left = self._coerce(left, result_type)
            right = self._coerce(right, result_type)
            if floating:
                return self.builder.emit(
                    "fmin" if name == "min" else "fmax", (left, right), FLOAT
                )
            predicate = "<" if name == "min" else ">"
            condition = self.builder.emit("icmp", (left, right), BOOL, {"pred": predicate})
            return self.builder.emit("select", (condition, left, right), result_type)

        if name == "abs":
            value = self._lower_expr(expr.args[0])
            if isinstance(value.type, FloatType):
                return self.builder.emit("fabs", (value,), FLOAT)
            if not self._is_int(value.type):
                raise LoweringError(f"'abs' expects an Int or Float, got {value.type}")
            return self.builder.emit("iabs", (value,), INT)

        operands = tuple(
            self._coerce(self._lower_expr(arg, FLOAT), FLOAT) for arg in expr.args
        )
        if name == "sqrt":
            return self.builder.emit("fsqrt", operands, FLOAT)
        if name == "pow":
            return self.builder.emit("fpow", operands, FLOAT)
        # floor/ceil/round: round the Float, then narrow to Int with the
        # range check that keeps `fptosi` from producing poison.
        return self.builder.emit("f_to_int", operands, INT, {"mode": name})

    def _lower_sort_with(self, expr: ast.CallExpr) -> Value:
        """`sort_with(arr, less)` — one opcode, in place.

        The comparator is lowered as an ordinary function value, so a
        named function, a literal and a closure over locals all reach
        the same indirect call. Unlike `sort`, nothing here depends on
        the element type having a built-in ordering — the element only
        has to be something the comparator accepts, which the checker
        has already established.
        """
        assert self.builder is not None
        if len(expr.args) != 2:
            raise LoweringError(
                f"'sort_with' expects 2 arguments, got {len(expr.args)}"
            )
        array = self._lower_expr(expr.args[0])
        if not isinstance(array.type, ArrayType):
            raise LoweringError(f"'sort_with' expects an Array, got {array.type}")
        comparator = self._lower_expr(expr.args[1])
        if not isinstance(comparator.type, FunctionType):
            raise LoweringError(
                f"'sort_with' expects a comparator function, got {comparator.type}"
            )
        self.builder.emit("array_sort_with", (array, comparator), VOID)
        return Const(VOID, None)

    def _lower_array_order_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`sort(arr)` and `reverse(arr)` — in place, like `push`."""
        assert self.builder is not None
        if len(expr.args) != 1:
            raise LoweringError(f"'{name}' expects 1 argument, got {len(expr.args)}")
        array = self._lower_expr(expr.args[0])
        if not isinstance(array.type, ArrayType):
            raise LoweringError(f"'{name}' expects an Array, got {array.type}")

        if name == "reverse":
            self.builder.emit("array_reverse", (array,))
            return Const(VOID, None)

        element = array.type.element
        if self._is_int(element):
            order = "int"
        elif isinstance(element, FloatType):
            # Not `<`: totalOrder, so an array containing `nan` or
            # `-0.0` has a single correct sorted form and the two
            # runtimes cannot both be right and different. See spec/09.
            order = "float"
        elif isinstance(element, StringType):
            order = "string"
        else:
            raise LoweringError(
                f"'sort' has no built-in ordering for {element} — use "
                f"`sort_with(arr, less)` and say how two of them compare"
            )
        self.builder.emit("array_sort", (array,), VOID, {"order": order})
        return Const(VOID, None)

    # -- M33: the String library ---------------------------------------------

    def _string_operands(
        self, name: str, expr: ast.CallExpr, params: tuple[Type, ...]
    ) -> tuple[Value, ...]:
        if len(expr.args) != len(params):
            raise LoweringError(
                f"'{name}' expects {len(params)} argument(s), got {len(expr.args)}"
            )
        return tuple(
            self._coerce(self._lower_expr(arg, param), param)
            for arg, param in zip(expr.args, params)
        )

    def _lower_string_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """The thirteen whose result is the instruction's result.

        Operands are passed **borrowed**, like every other call in this
        backend: a String is immutable, so a helper that reads one has no
        reason to hold a reference to it. The result is a fresh +1 when
        it is managed, and `_own_temporary` is what makes the statement
        that produced it responsible for it — `len(split(s, ","))`
        allocates an Array nothing names, and the end of the statement is
        where it goes back.
        """
        assert self.builder is not None
        op, attrs, params, result = STRING_BUILTINS[name]
        operands = self._string_operands(name, expr, params)
        produced = self.builder.emit(op, operands, result, attrs, origin=expr)
        return self._own_temporary(produced) if is_managed(result) else produced

    def _lower_to_string(self, expr: ast.CallExpr) -> Value:
        """`to_string(x)` is `to_str`, the instruction `"${x}"` already
        lowers to. One renderer, so a value cannot print two ways
        depending on how it was asked."""
        assert self.builder is not None
        if len(expr.args) != 1:
            raise LoweringError(f"'to_string' expects 1 argument, got {len(expr.args)}")
        value = self._lower_expr(expr.args[0])
        if isinstance(value.type, StringType):
            # Already a String: `to_string(s) == s`, and returning it
            # borrowed keeps that a no-op rather than a copy.
            return value
        return self._own_temporary(self.builder.emit("to_str", (value,), STRING))

    def _lower_option_string_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        """`find`, `to_int`, `to_float` — the three that answer with an
        `Option`.

        The runtime helper never builds one. It answers the question in
        the machine's own terms — a byte offset or a `-1`, a "does this
        parse?" — and the `Option` is constructed here, where the enum
        layout is already known and where `_enum_of` can reuse M29's
        `Option.Int` rather than teaching the runtime a second
        representation of the same type.

        The read runs only on the arm where it means something. For
        `to_int` that is the point: a string that does not parse is
        scanned once, by the test, and never parsed at all.
        """
        assert self.builder is not None
        test_op, read_op, params, payload = OPTION_STRING_BUILTINS[name]
        operands = self._string_operands(name, expr, params)
        result_type = OptionType(payload)
        enum_name, _ = self._enum_of(result_type)

        if test_op is None:
            # `find`: the answer and the test are the same instruction.
            found = self.builder.emit(read_op, operands, payload)
            condition = self.builder.emit(
                "icmp", (found, Const(INT, -1)), BOOL, {"pred": "!="}
            )
        else:
            found = None
            condition = self.builder.emit(test_op, operands, BOOL)

        some_block = self.builder.new_block(f"{name}.some")
        none_block = self.builder.new_block(f"{name}.none")
        join = self.builder.new_block(f"{name}.join")
        self.builder.cond_br(condition, some_block, none_block)
        self.builder.seal(some_block)
        self.builder.seal(none_block)

        self.builder.position_at(some_block)
        value = found if found is not None else self.builder.emit(read_op, operands, payload)
        self.builder.br(
            join,
            (
                self.builder.emit(
                    "enum_new", (value,), result_type, {"enum": enum_name, "variant": "Some"}
                ),
            ),
        )

        self.builder.position_at(none_block)
        self.builder.br(
            join,
            (
                self.builder.emit(
                    "enum_new", (), result_type, {"enum": enum_name, "variant": "none"}
                ),
            ),
        )

        result = join.add_arg(result_type, name)
        self.builder.seal(join)
        self.builder.position_at(join)
        return self._own_temporary(result)

    def _lower_container_builtin(self, name: str, expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        arity = CONTAINER_BUILTINS[name]
        if len(expr.args) != arity:
            raise LoweringError(f"'{name}' expects {arity} argument(s), got {len(expr.args)}")
        container = self._lower_expr(expr.args[0])
        container_type = container.type

        if name == "len":
            if isinstance(container_type, StringType):
                return self.builder.emit("str_len", (container,), INT)
            if isinstance(container_type, ArrayType):
                return self.builder.emit("array_len", (container,), INT)
            if isinstance(container_type, MapType):
                return self.builder.emit("map_len", (container,), INT)
            raise LoweringError(f"'len' doesn't support a {container_type} yet")

        if isinstance(container_type, ArrayType):
            element = container_type.element
            if name == "push":
                value = self._coerce(self._lower_expr(expr.args[1], element), element)
                self.builder.emit("array_push", (container, value))
                return Const(VOID, None)
            if name == "pop":
                return self._own_temporary(self.builder.emit("array_pop", (container,), element))
            raise LoweringError(f"'{name}' doesn't support an Array yet")

        if isinstance(container_type, MapType):
            if name == "has":
                key = self._coerce(self._lower_expr(expr.args[1], container_type.key), container_type.key)
                return self.builder.emit("map_has", (container, key), BOOL)
            if name == "remove":
                key = self._coerce(self._lower_expr(expr.args[1], container_type.key), container_type.key)
                self.builder.emit("map_remove", (container, key))
                return Const(VOID, None)
            if name == "keys":
                return self._own_temporary(
                    self.builder.emit("map_keys", (container,), ArrayType(container_type.key))
                )
            if name == "values":
                return self._own_temporary(
                    self.builder.emit("map_values", (container,), ArrayType(container_type.value))
                )
            raise LoweringError(f"'{name}' doesn't support a Map yet")

        raise LoweringError(f"'{name}' doesn't support a {container_type} yet")

    # -- types --------------------------------------------------------------------------

    @staticmethod
    def _is_int(type_: Type) -> bool:
        return isinstance(type_, (IntType, SizedIntType))

    @staticmethod
    def _wider_int(left: Type, right: Type) -> Type:
        # A sized operand keeps its width; two plain Ints stay Int. The
        # type checker has already rejected mixing two *different* sized
        # types, so whichever is sized is the answer.
        return left if isinstance(left, SizedIntType) else right

    def _to_float(self, value: Value) -> Value:
        assert self.builder is not None
        if isinstance(value.type, FloatType):
            return value
        if isinstance(value, Const):
            return Const(FLOAT, float(value.value))
        return self.builder.emit("sitofp", (value,), FLOAT)

    def _as_bool(self, value: Value) -> Value:
        if isinstance(value.type, (BoolType, AnyType)):
            return value
        raise LoweringError(f"a condition must be a Bool, got {value.type}")

    #: M38 — the tags `any_box`/`any_unbox` carry. One per concrete type
    #: that fits the box's single `i64` payload slot; everything else is
    #: refused at the boxing site rather than silently mis-tagged. The
    #: names are the Omni spellings, so a mismatch panic can say
    #: "expected Int, found String" without a second table. ADR #52.
    _ANY_TAGS: dict[type, str] = {
        NoneType: "None",
        IntType: "Int",
        FloatType: "Float",
        BoolType: "Bool",
        StringType: "String",
    }

    def _any_tag(self, type_: Type) -> str:
        tag = self._ANY_TAGS.get(type(type_))
        if tag is None:
            raise LoweringError(
                f"the native backend can't put a {type_} value into an 'Any' yet — "
                f"the dynamic box holds Int, Float, Bool, String and None. "
                f"`omni run` handles the rest, so this is a refusal rather than a "
                f"wrong answer; see docs/roadmap.md M38"
            )
        return tag

    def _coerce(self, value: Value, target: Type) -> Value:
        """The one implicit widening the type checker allows for a scalar
        mismatch: Int -> Float, matching `numeric_result()`. Anything else
        reaching here is a real mismatch that a type-checked program
        should not be able to produce.

        M38 — and the two directions of the dynamic box. `Any` is
        assignable both ways in the checker (it is the "accepts
        everything" answer), so this funnel is exactly where a value
        becomes dynamic and exactly where it stops being: every
        argument, element, field and return already passes through it.
        """
        if value.type == target:
            return value
        if isinstance(target, AnyType):
            return self._own_temporary(
                self.builder.emit(
                    "any_box", (value,), ANY, {"tag": self._any_tag(value.type)}
                )
            )
        if isinstance(value.type, AnyType):
            return self._own_temporary(
                self.builder.emit(
                    "any_unbox", (value,), target, {"tag": self._any_tag(target)}
                )
            )
        if isinstance(target, FloatType) and self._is_int(value.type):
            return self._to_float(value)
        if isinstance(target, SizedIntType) and isinstance(value.type, IntType):
            if isinstance(value, Const):
                return Const(target, value.value)
            return self.builder.emit("trunc", (value,), target)
        if isinstance(target, IntType) and isinstance(value.type, SizedIntType):
            return self.builder.emit("sext", (value,), INT)
        raise LoweringError(f"cannot use a {value.type} value where {target} is expected")


def lower_program(
    typed: TypedProgram,
    module_name: str = "omni_module",
    imports: "Sequence[object]" = (),
    init_symbol: "str | None" = None,
    init_calls: "Sequence[str]" = (),
) -> Module:
    """AST -> OmniIR for a whole program, or for one module of one.

    `imports` carries the `ModuleInterface` of each module this one
    imports, and is empty for a whole-program build -- which is every
    build the shipping toolchain does today (ADR #84).
    """
    return ASTToIR(
        typed,
        module_name,
        imports=imports,
        init_symbol=init_symbol,
        init_calls=init_calls,
    ).lower()
