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

from typing import Iterable

from .. import ast_nodes as ast
from ..infer import TypedProgram
from ..types import (
    AnyType,
    ArrayType,
    BoolType,
    ClassTypeRef,
    EnumTypeRef,
    FloatType,
    IntType,
    MapType,
    OptionType,
    ResultType,
    SizedIntType,
    StringType,
    TaskType,
    Type,
)
from .build import IRBuilder
from .core import (
    VOID,
    IRError,
    Block,
    ClassLayout,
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

PRINT_BUILTINS = ("print", "println")


def _contains_any(type_: Type) -> bool:
    """Whether `Any` appears anywhere in a type. `Any` is the checker's
    "accepts everything" answer and has no machine representation, so a
    slot typed with one — at any depth — cannot be lowered."""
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

#: `sort`/`reverse` mutate in place and return nil, like `push`.
ARRAY_ORDER_BUILTINS = {"sort": "array_sort", "reverse": "array_reverse"}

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
#: `%` on Floats is `frem`, which truncates like C's `fmod` — the
#: remainder takes the sign of the *dividend*, matching the rule Int
#: `%` already follows. Added in M34; before that it was a native
#: scope cut while `omni run` computed it.
FLOAT_ARITH_OPS = {"+": "fadd", "-": "fsub", "*": "fmul", "/": "fdiv", "%": "frem"}
ORDER_OPS = frozenset({"<", ">", "<=", ">="})
EQ_OPS = frozenset({"==", "!="})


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


class ASTToIR:
    def __init__(self, typed: TypedProgram, module_name: str = "omni_module") -> None:
        self.typed = typed
        self.module = Module(module_name)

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

    # -- entry point ------------------------------------------------------

    def lower(self) -> Module:
        program = self.typed.program
        statements = program.statements

        self._collect_declarations(statements)
        self._declare_classes()
        self._declare_enums()

        function_decls = [s for s in statements if isinstance(s, ast.FunctionDecl)]
        main_statements = tuple(
            s for s in statements if not isinstance(s, (ast.FunctionDecl, ast.ClassDecl, ast.TraitDecl))
        )

        for decl in function_decls:
            self._declare_function(decl)
        self._declare_methods()
        self._declare_globals(main_statements)

        for decl in function_decls:
            self._define_function(decl)
        self._define_methods()
        self._define_main(main_statements)
        return self.module

    # -- declarations -------------------------------------------------------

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
            self._reject_non_owning_fields(name, decl)
            resolved = self.typed.class_fields.get(name, {})
            # Order from the declaration, types from the checker: the
            # order is a layout decision (D9 will change it), the types
            # are already-resolved work that must not be redone.
            fields = tuple(
                (field.name, resolved[field.name])
                for field in decl.fields
                if field.name in resolved
            )
            self.module.classes[name] = ClassLayout(name, fields, self._method_names(decl))

    def _reject_non_owning_fields(self, name: str, decl: ast.ClassDecl) -> None:
        """`weak`/`unowned` are not implemented in this backend, and the
        failure has to be *loud*.

        It was silent: the modifier was dropped at lowering, so a `weak`
        field retained its target like any other, and
        `examples/13_weak_and_unowned_references.om` compiled and printed
        the opposite of what it says. Both of the things `weak` exists
        for were wrong — the target stayed alive, and a cycle through a
        `weak` field leaked — with no diagnostic anywhere.

        Every other gap in this backend is a refusal to compile. This one
        was a wrong answer, which is strictly worse: a scope cut you can
        see is a scope cut you can plan around. See docs/roadmap.md M30
        for the design that removes this — a second count in the header,
        Rust's `RcBox` layout, so a weak read is `refcount == 0 ? none :
        Some(retain(p))` rather than a side table or a proactive walk.
        """
        for field in decl.fields:
            if field.weak or field.unowned:
                kind = "weak" if field.weak else "unowned"
                raise LoweringError(
                    f"the native backend doesn't support '{kind}' fields yet — "
                    f"'{name}.{field.name}' is {kind} (see docs/roadmap.md M30)"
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
        return declared.inner if isinstance(declared, TaskType) else declared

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
                initializer=self._constant_of(stmt.value),
                mutable=isinstance(stmt, ast.VarStmt),
            )

    def _declared_type(self, stmt: ast.LetStmt | ast.VarStmt) -> Type | None:
        """The type of the slot this declaration introduces — the checker's
        own answer, which is the annotation where there is one and the
        value's inferred type otherwise."""
        return self.typed.stmt_types.get(id(stmt))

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
            self._lower_body(
                main_statements, implicit_return=Const(self.MAIN_RETURN_TYPE, 0)
            )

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
    ) -> None:
        assert self.builder is not None and self.function is not None
        self._lower_statements(statements)
        if self.builder.block is not None and not self.builder.block.is_terminated:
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

        is_global = len(self._scopes) == 1 and self.function is not None and self.function.name == "main"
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
        """`Any` has no machine representation, so a declaration whose
        type contains one cannot be lowered. Reported *here*, naming the
        expression that produced it, rather than left to `_llvm_type` —
        which only ever sees the bare `Any` and can say nothing about
        where it came from.

        Restored in D2d's cleanup. The AST tree walk named each of these
        cases; when OmniIR became the shipping path all three collapsed
        into one "'Any' can't be lowered yet", which tells a developer
        nothing they can act on.
        """
        if not _contains_any(declared):
            return  # the annotation, or inference, already answered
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
        if isinstance(stmt.value, ast.CallExpr):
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
        if _contains_any(declared):
            raise LoweringError(
                f"the native backend can't work out a concrete type for '{stmt.name}' "
                f"(inferred {declared}) — add a type annotation"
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
        result_type = self.typed.type_of(expr) or subject.type.some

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
            sequence_type = self.typed.type_of(stmt.iterable)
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
            self.builder.emit("iadd", (self.builder.read_variable(index_key), Const(INT, 1)), INT),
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
        type_ = self._enum_target(expected, self.typed.type_of(expr))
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

        if isinstance(left.type, ClassTypeRef) and left.type == right.type:
            # Structural, field-by-field equality — never a pointer
            # compare. `examples/05` prints `hero == Player { ... }`
            # expecting fields to be compared, not identity.
            if op not in EQ_OPS:
                raise LoweringError(
                    f"the native backend doesn't support '{op}' on class instances"
                )
            same = self.builder.emit(
                "call",
                (FuncRef(BOOL, self._class_eq_symbol(left.type.name)), left, right),
                BOOL,
            )
            return same if op == "==" else self.builder.emit("not", (same,), BOOL)

        if isinstance(left.type, (ArrayType, MapType)) or isinstance(right.type, (ArrayType, MapType)):
            # An Array handle is a pointer, so comparing two of them
            # would answer a different question than the interpreter's
            # structural equality. Rejected outright rather than lowered
            # wrong — a narrow, named gap.
            raise LoweringError(
                f"the native backend doesn't support '{op}' on Array or Map operands yet"
            )

        if isinstance(left.type, StringType) or isinstance(right.type, StringType):
            return self._lower_string_binary(op, left, right)
        if isinstance(left.type, FloatType) or isinstance(right.type, FloatType):
            return self._lower_float_binary(op, left, right)

        if not (self._is_int(left.type) and self._is_int(right.type)):
            raise LoweringError(f"'{op}' only supports Int operands so far")
        if op in ARITH_OPS:
            return self.builder.emit(
                ARITH_OPS[op], (left, right), self._wider_int(left.type, right.type)
            )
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

    def _lower_field_assign(self, target: ast.MemberExpr, value_expr: ast.Expr) -> Value:
        assert self.builder is not None
        obj = self._lower_expr(target.object)
        if not isinstance(obj.type, ClassTypeRef):
            raise LoweringError(f"cannot assign a field on a {obj.type} value")
        layout = self.module.classes[obj.type.name]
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
        array_type = expected if isinstance(expected, ArrayType) else self.typed.type_of(expr)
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
        map_type = expected if isinstance(expected, MapType) else self.typed.type_of(expr)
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
        layout = self.module.classes.get(expr.class_name)
        if layout is None:
            raise LoweringError(f"the native backend doesn't know the class '{expr.class_name}' yet")
        provided = {name: value for name, value in expr.fields}
        operands: list[Value] = []
        for field_name, field_type in layout.fields:
            if field_name not in provided:
                raise LoweringError(
                    f"'{expr.class_name}' literal is missing field '{field_name}'"
                )
            value = self._coerce(self._lower_expr(provided[field_name], field_type), field_type)
            operands.append(self._as_owned(value))
        return self._own_temporary(
            self.builder.emit(
                "class_new", tuple(operands), ClassTypeRef(expr.class_name), {"class": expr.class_name}
            )
        )

    def _lower_member(self, expr: ast.MemberExpr) -> Value:
        assert self.builder is not None
        obj = self._lower_expr(expr.object)
        if not isinstance(obj.type, ClassTypeRef):
            raise LoweringError(
                f"the native backend doesn't support reading '{expr.name}' on a {obj.type} yet"
            )
        layout = self.module.classes[obj.type.name]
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
        if not isinstance(expr.callee, ast.Identifier):
            raise LoweringError("the native backend doesn't support this call yet")

        name = expr.callee.name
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
        constructed = self._enum_target(expected, self.typed.type_of(expr))
        if constructed is not None and self._enum_of(constructed) is not None:
            _, layout = self._enum_of(constructed)
            try:
                layout.tag_of(name)
            except IRError:
                pass
            else:
                return self._lower_enum_construct(constructed, name, expr.args)
        if name in PRINT_BUILTINS:
            return self._lower_print(expr, newline=name == "println")
        # A user-defined function wins over a same-named builtin, exactly
        # as a top-level `def len(...)` shadows the builtin in the
        # interpreter's globals.
        if name in self.module.functions:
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

    def _lower_direct_call(self, symbol: str, args: tuple[ast.Expr, ...], expr: ast.CallExpr) -> Value:
        assert self.builder is not None
        _, return_type = self.function_types[symbol]
        operands = self._call_operands(symbol, args)
        # Arguments are passed +0; a managed *result* arrives at +1.
        return self._own_temporary(
            self.builder.emit("call", tuple(operands), return_type, origin=expr)
        )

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
                f"'sort' has no built-in ordering for {element} — sorting by a "
                f"comparator needs function values (see docs/roadmap.md M35)"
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

    @staticmethod
    def _class_eq_symbol(class_name: str) -> str:
        return f"{class_name}.__eq__"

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

    def _coerce(self, value: Value, target: Type) -> Value:
        """The one implicit widening the type checker allows for a scalar
        mismatch: Int -> Float, matching `numeric_result()`. Anything else
        reaching here is a real mismatch that a type-checked program
        should not be able to produce."""
        if value.type == target or isinstance(target, AnyType) or isinstance(value.type, AnyType):
            return value
        if isinstance(target, FloatType) and self._is_int(value.type):
            return self._to_float(value)
        if isinstance(target, SizedIntType) and isinstance(value.type, IntType):
            if isinstance(value, Const):
                return Const(target, value.value)
            return self.builder.emit("trunc", (value,), target)
        if isinstance(target, IntType) and isinstance(value.type, SizedIntType):
            return self.builder.emit("sext", (value,), INT)
        raise LoweringError(f"cannot use a {value.type} value where {target} is expected")


def lower_program(typed: TypedProgram, module_name: str = "omni_module") -> Module:
    """AST -> OmniIR for a whole program."""
    return ASTToIR(typed, module_name).lower()
