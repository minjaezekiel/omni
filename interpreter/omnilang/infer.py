from __future__ import annotations

import dataclasses
from contextlib import contextmanager
from typing import Any

from . import ast_nodes as ast
from .errors import OmniTypeError
from .types import (
    AnyType,
    ArrayType,
    BoolType,
    EnumTypeRef,
    FloatType,
    FunctionType,
    IntType,
    MapType,
    NoneType,
    OptionType,
    RangeType,
    ResultType,
    SizedIntType,
    StringType,
    ClassTypeRef,
    TaskType,
    Type,
    TypeVar,
    VariadicAnyFunctionType,
    assignable,
    is_numeric,
    numeric_result,
    sized_int_bounds,
    substitute,
)

_EQUALITY_OPS = ("==", "!=")
_COMPARISON_OPS = ("<", ">", "<=", ">=")
_ARITH_OPS = ("-", "*", "/", "%")
# M41 — bitwise. `&`/`|`/`^` want two operands of the *same* integer
# type, exactly as arithmetic does; the shifts are asymmetric, because a
# shift count is not the same kind of thing as the value being shifted.
_BITWISE_OPS = ("&", "|", "^")
_SHIFT_OPS = ("<<", ">>")
#: The largest `Int`. M39 — see `_synth_IntLiteral`.
_INT_MAX = 2**63 - 1
# M17 — sized integer type names, each mapping to SizedIntType(bits, signed).
_SIZED_INT_NAMES: dict[str, tuple[int, bool]] = {
    "Int8": (8, True),
    "Int16": (16, True),
    "Int32": (32, True),
    "Int64": (64, True),
    "UInt8": (8, False),
    "UInt16": (16, False),
    "UInt32": (32, False),
    "UInt64": (64, False),
}

#: Every builtin whose signature is just (parameter types, return type),
#: checked off one table.
#:
#: A table rather than one `_synth_builtin_*` method each, because these
#: signatures differ only in shape and reading them off one list is how
#: they stay in step with spec/09's table and `builtins.BUILTINS`. The
#: parameter entries are spelled as constructors so each call gets fresh
#: type objects; `None` means "any type" and appears only for
#: `to_string`.
#:
#: Introduced for M33's String library and named for it until M46 added
#: the clocks, which need exactly the same checking and no more. The
#: mechanism was never string-specific — only the name was.
_SIMPLE_BUILTIN_SIGNATURES: dict[str, tuple[tuple[Any, ...], Any]] = {
    "split": ((StringType, StringType), lambda: ArrayType(StringType())),
    "join": ((lambda: ArrayType(StringType()), StringType), StringType),
    "trim": ((StringType,), StringType),
    "trim_start": ((StringType,), StringType),
    "trim_end": ((StringType,), StringType),
    "upper": ((StringType,), StringType),
    "lower": ((StringType,), StringType),
    "replace": ((StringType, StringType, StringType), StringType),
    "repeat": ((StringType, IntType), StringType),
    # `Option`, never `-1` — see spec/09.
    "find": ((StringType, StringType), lambda: OptionType(IntType())),
    "starts_with": ((StringType, StringType), BoolType),
    "ends_with": ((StringType, StringType), BoolType),
    "substring": ((StringType, IntType, IntType), StringType),
    "chars": ((StringType,), lambda: ArrayType(StringType())),
    "to_int": ((StringType,), lambda: OptionType(IntType())),
    "to_float": ((StringType,), lambda: OptionType(FloatType())),
    "to_string": ((None,), StringType),
    # M46 — the clocks. Both return `Int` nanoseconds; see
    # `builtins._now_ns` for why not `Float` seconds.
    "now_ns": ((), IntType),
    "monotonic_ns": ((), IntType),
    "sleep_ns": ((IntType,), NoneType),
    # M47 — the process and its environment. `getenv` is an `Option`
    # because an absent variable and an empty one are different states;
    # the mutations are `Result` because `setenv(3)` really can fail.
    "getenv": ((StringType,), lambda: OptionType(StringType())),
    "setenv": (
        (StringType, StringType),
        lambda: ResultType(BoolType(), StringType()),
    ),
    "unsetenv": ((StringType,), lambda: ResultType(BoolType(), StringType())),
    "environ": ((), lambda: MapType(StringType(), StringType())),
    "cwd": ((), lambda: ResultType(StringType(), StringType())),
    "chdir": ((StringType,), lambda: ResultType(BoolType(), StringType())),
    "remove_file": (
        (StringType,),
        lambda: ResultType(BoolType(), StringType()),
    ),
    "rmdir": ((StringType,), lambda: ResultType(BoolType(), StringType())),
    "rename": (
        (StringType, StringType),
        lambda: ResultType(BoolType(), StringType()),
    ),
    "pid": ((), IntType),
    # M48 — randomness. `Array<Int>` of byte values rather than a
    # String, because random bytes include `0x00` and an Omni String
    # cannot hold one.
    "random_bytes": (
        (IntType,),
        lambda: ResultType(ArrayType(IntType()), StringType()),
    ),
}


class TypeEnv:
    __slots__ = ("parent", "vars")

    def __init__(self, parent: "TypeEnv | None" = None):
        self.parent = parent
        self.vars: dict[str, tuple[Type, bool]] = {}

    def define(self, name: str, type_: Type, mutable: bool) -> None:
        self.vars[name] = (type_, mutable)

    def lookup(self, name: str) -> tuple[Type, bool] | None:
        env: TypeEnv | None = self
        while env is not None:
            if name in env.vars:
                return env.vars[name]
            env = env.parent
        return None

    def env_defining(self, name: str) -> "TypeEnv | None":
        env: TypeEnv | None = self
        while env is not None:
            if name in env.vars:
                return env
            env = env.parent
        return None

    def is_descendant_of(self, other: "TypeEnv") -> bool:
        env: TypeEnv | None = self
        while env is not None:
            if env is other:
                return True
            env = env.parent
        return False


class TypedProgram:
    """A checked program plus the types the checker inferred for it.

    Phase D, D2. Until now `check_program` returned `None`: every type it
    worked out was used once, to reject bad programs, and then discarded
    — which is why `llvm_codegen._static_type_of` existed at all, a
    partial re-derivation of work already done (deleted in D2d's
    cleanup, along with the tree walk it served). Every optimisation in
    Phase D (RC elision, escape analysis, region inference) is a dataflow
    problem over *typed* code, so throwing the types away made all of
    them unreachable. This is the record that stops that.

    Keys are `id(expr)`, so this object deliberately holds a reference to
    `program`: an id is only meaningful while the object it came from is
    alive, and the table would silently rot against a freed AST.
    """

    __slots__ = (
        "program",
        "expr_types",
        "ambiguous",
        "class_fields",
        "class_methods",
        "class_is_ref",
        "class_init",
        "function_types",
        "stmt_types",
        "trait_method_types",
        "enum_variants",
        "_whole_program",
    )

    def __init__(
        self,
        program: ast.Program,
        expr_types: dict[int, Type],
        ambiguous: frozenset[int],
        class_fields: dict[str, dict[str, Type]] | None = None,
        class_methods: dict[str, dict[str, "FunctionType"]] | None = None,
        class_is_ref: dict[str, bool] | None = None,
        class_init: dict[str, "FunctionType"] | None = None,
        function_types: dict[str, "FunctionType"] | None = None,
        stmt_types: dict[int, Type] | None = None,
        trait_method_types: dict[str, dict[str, "FunctionType"]] | None = None,
        enum_variants: dict[str, dict[str, tuple[Type, ...]]] | None = None,
    ) -> None:
        self.program = program
        self.expr_types = expr_types
        # Resolved declaration signatures — field types, method
        # signatures, constructor signatures, top-level function types.
        # Carried for the same reason `expr_types` is: the checker
        # already turned every `TypeExpr` into a `Type`, and a consumer
        # that re-resolved them would be a second implementation of
        # `_resolve_type` free to disagree with the first.
        self.class_fields = class_fields or {}
        self.class_is_ref = class_is_ref or {}
        self.class_methods = class_methods or {}
        self.class_init = class_init or {}
        self.function_types = function_types or {}
        #: `id(LetStmt|VarStmt)` -> the type of the slot it declares.
        self.stmt_types = stmt_types or {}
        #: trait name -> its default methods' signatures, private ones
        #: included (see the note where these are collected).
        self.trait_method_types = trait_method_types or {}
        #: M29 — enum name -> variant name -> payload field types, in
        #: declaration order. The order *is* the discriminant, so the
        #: backend reads it from here rather than re-deriving it.
        self.enum_variants = enum_variants or {}
        # Expressions synthesized at more than one type. A generic
        # function or trait default checked against several
        # instantiations reaches the same AST node with different
        # bindings, so a single node genuinely has no one type. Recorded
        # rather than papered over: the IR monomorphizes, and code that
        # consults this table must treat an ambiguous node as untyped
        # instead of trusting whichever binding happened to be checked
        # last.
        self.ambiguous = ambiguous
        #: Set only on a per-module view of a larger program -- see
        #: `units.scope_to`. Every table above is keyed by `id(node)`,
        #: and an id means nothing once the object behind it is gone, so
        #: a view that outlived the program it was cut from could have a
        #: recycled id silently return another statement's type. Holding
        #: the original here makes that impossible by construction
        #: rather than by remembering to keep a variable alive.
        self._whole_program: "TypedProgram | None" = None

    def type_of(self, expr: ast.Expr) -> Type | None:
        """The inferred type of `expr`, or None if it has none that can
        be trusted — either it was never synthesized (a nested position
        the checker reaches structurally rather than through `_synth`)
        or it is ambiguous in the sense above. Callers get a conservative
        None rather than a wrong answer."""
        key = id(expr)
        if key in self.ambiguous:
            return None
        return self.expr_types.get(key)


class TypeChecker:
    """Bidirectional-ish type checker: synthesizes types bottom-up from
    literals/signatures, checks against annotations where present.

    Deliberately scoped for M6 (see spec/03-types-and-inference.md):
    - No parametric generics (user-defined `<T>`) — only built-in
      Array<T>/Map<K,V> as annotation targets.
    - Trait *default* method bodies are not type-checked (their `self` has
      no fixed field set); only a conforming class's own methods are.
    - Diagnostics point at the *statement* containing the error, not a
      precise sub-expression column — see the position-tracking note in
      parser.py.
    - Fails fast on the first error, like the lexer and parser.
    """

    def __init__(self) -> None:
        self.classes: dict[str, ast.ClassDecl] = {}
        self.traits: dict[str, ast.TraitDecl] = {}
        self.class_fields: dict[str, dict[str, Type]] = {}
        self.class_methods: dict[str, dict[str, FunctionType]] = {}
        #: Which methods of each class are declared `mutating`, by class
        #: name. The checker's copy of `FunctionDecl.mutating`, needed at
        #: a *call site*, which has only the receiver's type in hand and
        #: no AST node for the method. Merged with the trait's bits,
        #: because a method a class inherits from a trait's default body
        #: is as mutating as the trait declared it. See
        #: docs/value-types.md's M1 and M2.
        self.class_method_mutating: dict[str, frozenset[str]] = {}
        #: Is the method body being checked right now declared `mutating`?
        #: What makes `self` writable inside one — the receiver half of
        #: M2, since `self` is bound immutably in the environment.
        self._current_method_mutating: bool = False
        #: Why a particular binding is immutable, when "it was declared
        #: with 'let'" would be wrong. Keyed by `(id(defining env),
        #: name)` rather than by name alone so that shadowing cannot make
        #: one binding borrow another's explanation. Currently only M7's
        #: loop variables, for which "use 'var' instead" is actively bad
        #: advice — there is no `var` form of a `for` binding.
        self._immutable_reason: dict[tuple[int, str], str] = {}
        #: Which classes are `ref class` — reference types — by name.
        #: The checker's copy of `ClassDecl.is_ref`, so the rules that
        #: only apply to value types can be written without an AST node
        #: in hand. See docs/value-types.md.
        self.class_is_ref: dict[str, bool] = {}
        # M13 — user-defined enums. enum_variants maps enum name -> variant
        # name -> its payload field types (empty tuple for a payload-less
        # variant like `North`). Non-generic, unlike classes — see
        # spec/03-types-and-inference.md.
        self.enums: dict[str, ast.EnumDecl] = {}
        self.enum_variants: dict[str, dict[str, tuple[Type, ...]]] = {}
        # M6b — a generic class/function's type parameters, keyed by name.
        # class_type_params lets _resolve_type validate `Box<Int>`'s arg
        # count and lets member access substitute a receiver's concrete
        # type_args into its (TypeVar-containing) field/method types.
        # function_type_params is only consulted for bound-checking a
        # generic top-level function call after inference.
        self.class_type_params: dict[str, tuple[ast.TypeParam, ...]] = {}
        self.function_type_params: dict[str, tuple[ast.TypeParam, ...]] = {}
        self.positions: dict[int, tuple[int, int]] = {}
        self.source_lines: list[str] = []
        # D2 — what every synthesized expression typed to, keyed by
        # id(node). Populated by `_record`; handed out as a
        # `TypedProgram` so the backend stops re-deriving it.
        self.expr_types: dict[int, Type] = {}
        self.stmt_types: dict[int, Type] = {}
        self.trait_method_types: dict[str, dict[str, FunctionType]] = {}
        self._ambiguous_exprs: set[int] = set()
        # M39 — IntLiterals that are *not* bounded by `Int`'s maximum,
        # mapping id(node) -> (node, the bound that applies instead, or
        # None for "some other check owns this one"). Two kinds:
        # the operand of a unary `-`, which may be one larger because
        # `-9223372036854775808` has no other spelling; and a literal in
        # a sized-int slot, where `_check_literal_fits_sized_int` knows
        # the real range and words the error better.
        #
        # Keyed by id and *holding the node*, never a bare id: an id
        # whose object has been freed is handed straight back to the next
        # allocation, and that aliasing has already cost this project a
        # day (ADR #31).
        self._literal_limits: dict[int, tuple[ast.IntLiteral, int | None]] = {}
        self._current_stmt: ast.Stmt | None = None
        self._current_expected_return: Type = AnyType()
        self._purity_boundary: TypeEnv | None = None
        self._is_async_context: bool = False
        # M22 — real encapsulation. `_current_class` names whichever
        # class's own method bodies are being checked right now (None
        # everywhere else) — the boundary `_member_type`/literal-
        # construction checks compare against ("this class," not "this
        # instance," matching Java). class_field_privacy/
        # class_method_privacy are parallel to class_fields/class_methods
        # (not folded in, to avoid touching their substitution logic). A
        # trait-private method (Java 9's interface-private-method
        # pattern) needs no separate tracking here — it's simply never
        # merged into class_methods in the first place, so it's already
        # unreachable via instance/external access; see
        # _register_class_signature.
        self._current_class: str | None = None
        self.class_field_privacy: dict[str, set[str]] = {}
        self.class_method_privacy: dict[str, set[str]] = {}
        # M22 — `__init__` is recognized by name, not a new AST node or
        # flag. Kept out of class_methods entirely (so `p.__init__(...)`/
        # `self.__init__(...)` is a plain "no such method" error, not
        # something callable a second time) and tracked here instead,
        # purely for constructor-call argument checking.
        self.class_init: dict[str, FunctionType] = {}
        self._global_env: TypeEnv | None = None
        # The type params currently in scope (of whichever generic
        # function/class is being declared, instantiated, or body-checked
        # right now), keyed by name — this is what makes `T` resolve to
        # TypeVar("T") instead of "unknown type 'T'". M6b.
        self._current_type_params: dict[str, ast.TypeParam] = {}
        self._builtin_env = TypeEnv()
        self._builtin_synth: dict[str, Any] = {
            "push": self._synth_builtin_push,
            "pop": self._synth_builtin_pop,
            "len": self._synth_builtin_len,
            "keys": self._synth_builtin_keys,
            "values": self._synth_builtin_values,
            "has": self._synth_builtin_has,
            "remove": self._synth_builtin_remove,
            "assert": self._synth_builtin_assert,
            "panic": self._synth_builtin_panic,
            "exit": self._synth_builtin_exit,
            "Some": self._synth_builtin_Some,
            "is_some": self._synth_builtin_is_some,
            "is_none": self._synth_builtin_is_none,
            "unwrap": self._synth_builtin_unwrap,
            "is_ok": self._synth_builtin_is_ok,
            "is_err": self._synth_builtin_is_err,
            "unwrap_err": self._synth_builtin_unwrap_err,
            "map": self._synth_builtin_map,
            "filter": self._synth_builtin_filter,
            "reduce": self._synth_builtin_reduce,
            "exists": self._synth_builtin_path_predicate,
            "is_dir": self._synth_builtin_path_predicate,
            "file_size": self._synth_builtin_file_size,
            "mkdir": self._synth_builtin_mkdir,
            "append_file": self._synth_builtin_append_file,
            "list_dir": self._synth_builtin_list_dir,
            "byte_at": self._synth_builtin_byte_at,
            "from_byte": self._synth_builtin_from_byte,
            "sort_with": self._synth_builtin_sort_with,
            "read_file": self._synth_builtin_read_file,
            "read_line": self._synth_builtin_read_line,
            "read_all": self._synth_builtin_read_all,
            "write_file": self._synth_builtin_write_file,
            # Every builtin with a fixed signature, checked by the
            # shared `_synth_simple_builtin` below rather than by one
            # near-identical method each: they differ only in what they
            # take and what they hand back, and a table is one place to
            # read that off. M33's String library and M46's clocks.
            **{name: self._synth_simple_builtin for name in _SIMPLE_BUILTIN_SIGNATURES},
            # M34 — numbers and Array ordering.
            "abs": self._synth_builtin_abs,
            "min": self._synth_builtin_min_max,
            "wrapping_add": self._synth_builtin_wrapping,
            "wrapping_sub": self._synth_builtin_wrapping,
            "wrapping_mul": self._synth_builtin_wrapping,
            "max": self._synth_builtin_min_max,
            "sqrt": self._synth_builtin_float_fn,
            "pow": self._synth_builtin_float_fn,
            "floor": self._synth_builtin_narrowing,
            "ceil": self._synth_builtin_narrowing,
            "round": self._synth_builtin_narrowing,
            "sort": self._synth_builtin_sort,
            "reverse": self._synth_builtin_reverse,
        }

    # -- entry point --------------------------------------------------------

    def _recover_binding(self, stmt: ast.Stmt, env: "TypeEnv") -> None:
        """After a failed `let`/`var`, define the name anyway.

        Only reached under `collect_errors`. Without it, one bad
        `let total: Int = "x"` makes every later `total` a second error
        about an undefined variable — cascades that bury the one real
        finding and that an editor would draw as a wall of squiggles.
        The declared type is used when there is one, `Any` otherwise,
        because `Any` is assignable both ways and so cannot manufacture
        a *third* error downstream.
        """
        if not isinstance(stmt, (ast.LetStmt, ast.VarStmt)):
            return
        if env.lookup(stmt.name) is not None:
            return
        declared: Type = AnyType()
        if stmt.type_annotation is not None:
            try:
                declared = self._resolve_type(stmt.type_annotation)
            except OmniTypeError:
                declared = AnyType()
        env.define(stmt.name, declared, isinstance(stmt, ast.VarStmt))

    def check_program(
        self,
        program: ast.Program,
        positions: dict[int, tuple[int, int]],
        source: str,
        collect_errors: bool = False,
        owners: "dict[int, object] | None" = None,
    ) -> TypedProgram:
        """Type-check `program`, raising on the first error.

        **`collect_errors=True` reports every statement's error instead
        of stopping at the first**, and exists for editors. A compiler
        is right to stop: once a program is rejected, continuing costs
        time and risks cascading nonsense. An editor is not — showing
        one squiggle at a time, and only revealing the second after the
        first is fixed and the file saved, is the difference between a
        language that feels supported and one that does not.

        Off by default so that `omni run`, `omni build` and every
        existing caller behave exactly as before, down to which error
        they report. The collecting mode is granular at the *statement*
        level, which is the granularity this checker already reports at
        (see this class's docstring), so it needs no new position
        tracking — only a `try` around the two top-level loops and a
        recovery binding so one bad `let` does not make every later use
        of that name a second, fictional error.
        """
        self.positions = positions
        self.source_lines = source.splitlines()
        #: Which file each statement came from, for the ones that came
        #: from a *different* file than the one being compiled. Empty
        #: for a single-file program, which is why nothing changes for
        #: one.
        self.owners = owners or {}
        self.collect_errors = collect_errors
        self.errors: list[OmniTypeError] = []

        self._builtin_env = TypeEnv()
        self._builtin_env.define("print", VariadicAnyFunctionType(), False)
        self._builtin_env.define("println", VariadicAnyFunctionType(), False)
        self._builtin_env.define("none", OptionType(AnyType()), False)
        self._builtin_env.define("args", ArrayType(StringType()), False)
        # M49 -- `None` as a *value*, so that `Result<None, String>` is
        # constructible and not only forwardable. The type was already
        # spellable and already had a representation (one always-zero
        # bit, `llvm_from_ir._llvm_type`); without the value, a function
        # could declare `Result<None, String>` only by returning
        # something else's, which makes the annotation half a feature.
        #
        # A builtin *binding* rather than a literal, like `none` and
        # `args` above: so `let None = ...` shadows it in both runtimes
        # by the ordinary scoping rule, and so `None` stays one concept
        # -- the unit value of the unit type -- rather than becoming a
        # keyword the lexer has to know about. Distinct from Option's
        # empty variant, which is lowercase `none`.
        self._builtin_env.define("None", NoneType(), False)

        for stmt in program.statements:
            if isinstance(stmt, ast.TraitDecl):
                self.traits[stmt.name] = stmt

        # Register class/enum names first so field/param/variant types can
        # forward-reference a class or enum declared later in the file (or,
        # for enums, even itself — a recursive enum like `enum Tree { Leaf,
        # Node(Tree, Tree) }` needs its own name known before resolving its
        # variants' field types). Also so `Box<Int>`'s arg count can be
        # validated anywhere, even before Box's own fields/methods are
        # registered.
        for stmt in program.statements:
            self._current_stmt = stmt
            if isinstance(stmt, ast.ClassDecl):
                if stmt.name in self.enums:
                    raise self._error(f"'{stmt.name}' is already declared as an enum")
                self.classes[stmt.name] = stmt
                self.class_type_params[stmt.name] = stmt.type_params
            elif isinstance(stmt, ast.EnumDecl):
                if stmt.name in self.classes:
                    raise self._error(f"'{stmt.name}' is already declared as a class")
                self.enums[stmt.name] = stmt
        for stmt in program.statements:
            if isinstance(stmt, ast.ClassDecl):
                self._register_class_signature(stmt)
            elif isinstance(stmt, ast.EnumDecl):
                self._register_enum(stmt)
        # M5 — after all of them, because a containment cycle is a
        # property of the whole set and the last declaration can be the
        # one that closes it.
        self._check_value_class_sizes()

        # Function signatures and enum variant constructors are hoisted
        # into the same global scope method bodies get checked against
        # below — a method (or any code) calling a top-level free function
        # or constructing an enum variant needs to see it regardless of
        # declaration order. Both share one namespace (an enum variant
        # name and a function name can't collide — M13, see
        # spec/03-types-and-inference.md), so variant constructors are
        # hoisted first and function hoisting checks against them too.
        global_env = TypeEnv(self._builtin_env)
        # M22 — nested classes/traits/enums (discovered lazily, see
        # _check_ClassDecl/_check_TraitDecl/_check_EnumDecl) register
        # against this same top-level scope, not whatever local function
        # scope they're textually nested inside — "static nested class,"
        # no implicit capture of the enclosing function's own locals.
        self._global_env = global_env
        for stmt in program.statements:
            if isinstance(stmt, ast.EnumDecl):
                self._hoist_enum_variants(stmt, global_env)
        for stmt in program.statements:
            if isinstance(stmt, ast.FunctionDecl):
                self._current_stmt = stmt
                with self._type_param_scope(stmt.type_params):
                    fn_type = self._function_type(stmt)
                self._define_global_once(global_env, stmt.name, fn_type, False, "a function name")
                if stmt.type_params:
                    self.function_type_params[stmt.name] = stmt.type_params
            elif isinstance(stmt, ast.ExternFunctionDecl):
                # M18 — signature only, hoisted the same way; calls
                # type-check through the ordinary FunctionType path with
                # zero special-casing (arity/argument checks are already
                # generic). See _exec_ExternFunctionDecl in interpreter.py
                # for why *calling* one is still a runtime error.
                self._current_stmt = stmt
                fn_type = self._extern_function_type(stmt)
                self._define_global_once(global_env, stmt.name, fn_type, False, "an extern function name")

        for stmt in program.statements:
            if not self.collect_errors:
                self._check_stmt(stmt, global_env, AnyType())
                continue
            try:
                self._check_stmt(stmt, global_env, AnyType())
            except OmniTypeError as exc:
                self.errors.append(exc)
                self._recover_binding(stmt, global_env)

        # Class method bodies are checked last, after every top-level
        # statement — so a method can see every top-level `let`/`var` too,
        # not just functions, matching how a method is actually invoked in
        # practice: always after the whole top-level file has already run.
        # (Field/method *signatures* were already registered above, early,
        # so cross-class forward references still work regardless.)
        for stmt in program.statements:
            if not isinstance(stmt, ast.ClassDecl):
                continue
            if not self.collect_errors:
                self._check_class_methods(stmt, global_env)
                continue
            try:
                self._check_class_methods(stmt, global_env)
            except OmniTypeError as exc:
                self.errors.append(exc)

        # D2 — every trait default's signature, *including* the private
        # ones. `class_methods` deliberately excludes a trait-private
        # method because that table answers "what does this class
        # expose"; the backend monomorphizes trait defaults into each
        # conforming class and so needs the signature of a private one
        # too. Recorded here rather than re-resolved downstream.
        for stmt in program.statements:
            if not isinstance(stmt, ast.TraitDecl):
                continue
            self._current_stmt = stmt
            self.trait_method_types[stmt.name] = {
                m.name: self._function_type(m) for m in stmt.methods if m.body is not None
            }

        function_types = {
            name: entry[0]
            for name, entry in global_env.vars.items()
            if isinstance(entry[0], FunctionType)
        }
        return TypedProgram(
            program,
            self.expr_types,
            frozenset(self._ambiguous_exprs),
            class_fields=self.class_fields,
            class_methods=self.class_methods,
            class_is_ref=self.class_is_ref,
            class_init=self.class_init,
            function_types=function_types,
            stmt_types=self.stmt_types,
            trait_method_types=self.trait_method_types,
            enum_variants=self.enum_variants,
        )

    @contextmanager
    def _type_param_scope(self, type_params: tuple[ast.TypeParam, ...]):
        """Bring `type_params` into scope for `_resolve_type` (so `T`
        resolves to TypeVar("T") instead of erroring as unknown) for the
        duration of the block — declaration signature, class field/method
        registration, or a generic function's whole body-check. M6b."""
        outer = self._current_type_params
        if type_params:
            self._current_type_params = {**outer, **{tp.name: tp for tp in type_params}}
        try:
            yield
        finally:
            self._current_type_params = outer

    # -- error helper --------------------------------------------------------

    def _error(self, message: str) -> OmniTypeError:
        pos = self.positions.get(id(self._current_stmt)) if self._current_stmt is not None else None
        line, col = pos if pos is not None else (0, 0)
        line_text = self.source_lines[line - 1] if 0 < line <= len(self.source_lines) else ""
        # `owners` holds only statements that came from another file —
        # the entry file's own errors are the ordinary case and already
        # report correctly, with a real source line.
        origin = (
            self.owners.get(id(self._current_stmt))
            if self._current_stmt is not None
            else None
        )
        error = OmniTypeError(message, line, col, "" if origin else line_text)
        error.origin = origin
        if origin is not None:
            # Re-render, now that the location knows which file it is in.
            Exception.__init__(error, error.render())
        return error

    # -- types ----------------------------------------------------------

    def _resolve_type(self, type_expr: "ast.TypeExpr | ast.FunctionTypeExpr") -> Type:
        if isinstance(type_expr, ast.FunctionTypeExpr):
            # `(Int, String) -> Bool` — found missing entirely while
            # stress-testing generic higher-order functions; see
            # FunctionTypeExpr's own docstring in ast_nodes.py. Resolves
            # to the same FunctionType every ordinary function/method
            # signature already uses — no new Type variant needed.
            params = tuple(self._resolve_type(p) for p in type_expr.params)
            ret = self._resolve_type(type_expr.ret)
            return FunctionType(params, ret)
        name = type_expr.name
        if name in self._current_type_params:
            return TypeVar(name)
        if name == "Any":
            # AnyType is already what every unannotated binding gets
            # implicitly — this just makes it spellable explicitly, which
            # a class field needs (unlike a `let`/param, a field's type
            # annotation isn't optional, so there was previously no way
            # to declare "this field can hold any type"). Surfaced by
            # Phase B's lexer.om needing a mixed-type token literal field.
            return AnyType()
        if name == "None":
            # M49 — `None` is spellable. It is the type of an expression
            # that yields no value, and it was already the type the
            # checker *gave* such expressions (`NoneType` prints as
            # `None`) and already appeared in signatures the compiler
            # printed back: `write_file` answers
            # `Result<None, String>`. It simply could not be written
            # down, so a function forwarding that result could not
            # declare its own return type and had to unwrap and rebuild
            # it. Accepting the name the checker already prints closes
            # that without changing a single existing program.
            return NoneType()
        if name == "Int":
            return IntType()
        if name in _SIZED_INT_NAMES:
            return SizedIntType(*_SIZED_INT_NAMES[name])
        if name == "Float":
            return FloatType()
        if name == "Bool":
            return BoolType()
        if name == "String":
            return StringType()
        if name == "Array":
            if len(type_expr.args) != 1:
                raise self._error("'Array' needs exactly one type argument, e.g. Array<Int>")
            return ArrayType(self._resolve_type(type_expr.args[0]))
        if name == "Map":
            if len(type_expr.args) != 2:
                raise self._error("'Map' needs exactly two type arguments, e.g. Map<String, Int>")
            return MapType(self._resolve_type(type_expr.args[0]), self._resolve_type(type_expr.args[1]))
        if name == "Result":
            if len(type_expr.args) != 2:
                raise self._error("'Result' needs exactly two type arguments, e.g. Result<Int, String>")
            return ResultType(self._resolve_type(type_expr.args[0]), self._resolve_type(type_expr.args[1]))
        if name == "Task":
            if len(type_expr.args) != 1:
                raise self._error("'Task' needs exactly one type argument, e.g. Task<Int>")
            return TaskType(self._resolve_type(type_expr.args[0]))
        if name == "Option":
            if len(type_expr.args) != 1:
                raise self._error("'Option' needs exactly one type argument, e.g. Option<Int>")
            return OptionType(self._resolve_type(type_expr.args[0]))
        if name in self.enums:
            if type_expr.args:
                raise self._error(f"'{name}' is an enum — enums don't take type arguments yet")
            return EnumTypeRef(name)
        if name in self.classes:
            expected_params = self.class_type_params.get(name, ())
            if type_expr.args:
                if len(type_expr.args) != len(expected_params):
                    raise self._error(
                        f"'{name}' needs exactly {len(expected_params)} type argument(s), "
                        f"got {len(type_expr.args)}"
                    )
                return ClassTypeRef(name, tuple(self._resolve_type(a) for a in type_expr.args))
            if expected_params:
                param_names = ", ".join(tp.name for tp in expected_params)
                raise self._error(f"'{name}' needs type argument(s) ({param_names}), e.g. {name}<...>")
            return ClassTypeRef(name)
        raise self._error(f"unknown type '{name}'")

    def _declared_return_type(self, decl: ast.FunctionDecl) -> Type:
        """The type `return` statements inside the body are checked
        against — always the plain declared type, even for `async def`
        (the Task<T> wrapping only applies to how *callers* see it)."""
        return self._resolve_type(decl.return_type) if decl.return_type else AnyType()

    def _function_type(self, decl: ast.FunctionDecl) -> FunctionType:
        """The type callers see when they reference this function by name.
        For `async def`, the return is wrapped in Task<T> — calling it
        without `await`/`spawn` yields a Task<T> value, not a T, which
        naturally makes "forgot to await" a plain assignability error
        rather than needing a bespoke check."""
        params = tuple(
            self._resolve_type(p.type_annotation) if p.type_annotation else AnyType() for p in decl.params
        )
        ret = self._declared_return_type(decl)
        if decl.is_async:
            ret = TaskType(ret)
        return FunctionType(params, ret)

    def _extern_function_type(self, decl: ast.ExternFunctionDecl) -> FunctionType:
        """M18 — same shape as _function_type, minus the async/Task
        wrapping (an extern declaration can't be `async`).

        M38 — and every type in the signature is checked against the FFI
        boundary here, at declaration time rather than at the call site:
        the restriction *is* Omni's safety story for FFI (ADR #51), so a
        program that could not be called safely must not type-check at
        all, in either runtime.
        """
        params = tuple(
            self._resolve_type(p.type_annotation) if p.type_annotation else AnyType() for p in decl.params
        )
        # No `-> T` means a `void` C function, not `Any`: there is no
        # inference to do across the boundary, so the absent annotation
        # can only mean "returns nothing".
        ret = self._resolve_type(decl.return_type) if decl.return_type else NoneType()
        for param, t in zip(decl.params, params):
            self._check_ffi_type(t, f"parameter '{param.name}' of extern function '{decl.name}'")
        self._check_ffi_type(ret, f"the return type of extern function '{decl.name}'", is_return=True)
        return FunctionType(params, ret)

    #: The types that cross the FFI boundary. Every one is passed by
    #: value in a machine register with an unambiguous C ABI mapping, so
    #: no Omni memory is ever handed to foreign code and no foreign
    #: pointer ever enters the ARC graph. See ADR #51 and spec/11.
    _FFI_SCALARS = (IntType, FloatType, BoolType, SizedIntType)

    def _check_ffi_type(self, t: Type, what: str, is_return: bool = False) -> None:
        if isinstance(t, self._FFI_SCALARS):
            return
        if is_return and isinstance(t, NoneType):
            return
        if isinstance(t, StringType):
            # M41 — a String *parameter* is a `const char*`: Omni strings
            # are already NUL-terminated `i8*` with no interior NUL (see
            # spec/09), so the pointer a C function receives is a valid C
            # string with no copy, no conversion and no check. It is
            # **borrowed** — alive for the duration of the call, and no
            # ownership transfers in either direction.
            #
            # A String *return* is refused, and that line is the whole
            # design: a returned `char*` needs an ownership answer the
            # signature cannot express. `strdup` transfers and the caller
            # must free; `getenv` does not and freeing it is a crash —
            # and nothing about `char *f(void)` distinguishes them. See
            # ADR #55.
            if not is_return:
                return
            raise self._error(
                f"{what} is 'String', which can't be returned across the FFI "
                f"boundary — a returned 'char*' carries no ownership: 'strdup' "
                f"expects the caller to free it and 'getenv' crashes if you do, "
                f"and the C signature does not say which. A String *parameter* is "
                f"fine, since nothing is transferred (see spec/11-ffi.md)"
            )
        allowed = "Int, Int8-Int64, UInt8-UInt64, Float, Bool, String"
        if is_return:
            allowed = "Int, Int8-Int64, UInt8-UInt64, Float, Bool, None"
        raise self._error(
            f"{what} has type '{t}', which can't cross the FFI boundary — "
            f"an extern signature may only use {allowed}. Omni has no 'unsafe', so "
            f"types whose layout or ownership a C function could violate are refused "
            f"rather than trusted (see spec/11-ffi.md)"
        )

    # -- class/trait registration ----------------------------------------

    def _register_class_signature(self, stmt: ast.ClassDecl) -> None:
        """Fields + method *signatures* only — no body-checking. Runs in
        an early bulk pass (before any top-level statement is checked) so
        classes can forward-reference each other regardless of order.
        Method bodies are checked later, by _check_class_methods, once
        top-level functions/lets are known too — see check_program."""
        self._current_stmt = stmt

        if stmt.trait_name is not None and stmt.trait_name not in self.traits:
            raise self._error(
                f"class '{stmt.name}' declares conformance to unknown trait '{stmt.trait_name}'"
            )

        with self._type_param_scope(stmt.type_params):
            self.class_fields[stmt.name] = {f.name: self._resolve_type(f.type_annotation) for f in stmt.fields}
            self.class_is_ref[stmt.name] = stmt.is_ref
            for f in stmt.fields:
                self._check_weak_unowned_field(stmt.name, f)
            # M22 — real encapsulation.
            self.class_field_privacy[stmt.name] = {f.name for f in stmt.fields if f.private}

            method_types: dict[str, FunctionType] = {}
            # M1 — `mutating` is part of a trait method's *signature*,
            # inherited by a class that takes the trait's default body
            # and binding on one that overrides it.
            trait_mutating: dict[str, bool] = {}
            mutating: set[str] = set()
            if stmt.trait_name is not None:
                trait_def = self.traits.get(stmt.trait_name)
                if trait_def is not None:
                    for m in trait_def.methods:
                        # A trait-private method (Java 9's interface-
                        # private-method pattern) is never merged in at
                        # all — usable only from that trait's own other
                        # default method bodies (which aren't
                        # type-checked, an existing scope cut), never
                        # part of what a conforming class exposes.
                        if m.private:
                            continue
                        method_types[m.name] = self._function_type(m)
                        trait_mutating[m.name] = m.mutating
                        if m.mutating:
                            mutating.add(m.name)
            for m in stmt.methods:
                if m.name == "__init__":
                    # M22 — a constructor, not an ordinary method: kept
                    # out of method_types entirely (see class_init's own
                    # comment for why), tracked separately instead.
                    self.class_init[stmt.name] = self._function_type(m)
                    continue
                method_types[m.name] = self._function_type(m)
                # **An override may be less mutating, never more.** A
                # caller that reached this method through the trait was
                # type-checked against the trait's bit, so an override
                # that newly mutates would write a receiver the caller
                # was told it could hold immutably. The other direction
                # is safe and useful: a conforming class whose own
                # version happens not to write `self` still satisfies a
                # caller prepared for one that does.
                if m.mutating and trait_mutating.get(m.name) is False:
                    raise self._error(
                        f"'{stmt.name}.{m.name}' is declared 'mutating', but "
                        f"'{stmt.trait_name}.{m.name}' is not — a conforming "
                        "method cannot mutate more than the trait it satisfies "
                        f"(declare '{stmt.trait_name}.{m.name}' mutating too)"
                    )
                if m.mutating:
                    mutating.add(m.name)
                elif m.name in mutating:
                    # The class's own non-mutating version replaces the
                    # trait's default body, so the inherited bit goes
                    # with it.
                    mutating.discard(m.name)
            self.class_methods[stmt.name] = method_types
            self.class_method_mutating[stmt.name] = frozenset(mutating)
            self.class_method_privacy[stmt.name] = {m.name for m in stmt.methods if m.private}

    def _check_weak_unowned_field(self, class_name: str, f: ast.ClassField) -> None:
        """`weak` must be Optional-of-a-class-type (auto-nils on target
        deallocation — see interpreter.py/arc.py); `unowned` must be a
        (non-Optional) class type (trusts the lifetime instead). Both are
        meaningless on anything ARC doesn't track — scalars, Array/Map,
        etc. — so both are restricted to class types specifically. M15,
        see spec/04-memory-model-arc.md."""
        if not (f.weak or f.unowned):
            return
        # M6 — both ends have to be reference types, and the two
        # failures are different mistakes.
        #
        # On a value class the modifier is meaningless: a weak reference
        # exists to not keep its target alive, and an inline struct has
        # no reference count for anyone to hold or drop. Pointing one *at*
        # a value class is the same problem seen from the other side —
        # there is no header to put a weak count in.
        #
        # Dormant, like M1-M5: nothing is a value class yet.
        modifier = "weak" if f.weak else "unowned"
        article = "a" if f.weak else "an"
        if not self.class_is_ref.get(class_name, True):
            raise self._error(
                f"'{modifier}' field '{f.name}' cannot appear on value class "
                f"'{class_name}' — {article} {modifier} reference exists to not "
                "keep its target alive, and a value type has no reference count "
                f"to hold (declare 'ref class {class_name}')"
            )
        resolved = self.class_fields[class_name][f.name]
        pointee = resolved.some if isinstance(resolved, OptionType) else resolved
        if isinstance(pointee, ClassTypeRef) and not self.class_is_ref.get(
            pointee.name, True
        ):
            raise self._error(
                f"'{modifier}' field '{f.name}' points at value class "
                f"'{pointee.name}', which has no reference count to hold — "
                f"declare 'ref class {pointee.name}'"
            )
        if f.weak:
            if not isinstance(resolved, OptionType) or not isinstance(resolved.some, ClassTypeRef):
                raise self._error(
                    f"'weak' field '{f.name}' must be an Optional class type, e.g. "
                    f"'weak {f.name}: SomeClass?' — got {resolved}"
                )
        else:
            if not isinstance(resolved, ClassTypeRef):
                raise self._error(
                    f"'unowned' field '{f.name}' must be a (non-Optional) class type — got {resolved}"
                )

    def _check_class_methods(self, stmt: ast.ClassDecl, global_env: "TypeEnv") -> None:
        """Body-checks the class's own methods (trait default bodies are
        never checked — see the class docstring). `global_env` is passed
        in already populated with every top-level function AND (since
        this runs after the full sequential top-level pass) every
        top-level `let`/`var` — a method needs to see both, the same way
        it actually can at runtime (methods only ever run after the whole
        top-level file has executed)."""
        self._current_stmt = stmt
        # M22 — "this class" is the boundary private-member access and
        # literal-construction checks compare against. Set for the whole
        # duration of this class's own method bodies, reset after —
        # exactly like _purity_boundary/_is_async_context right below.
        self._current_class = stmt.name
        with self._type_param_scope(stmt.type_params):
            # Inside the class's own methods, `self` is generic-over-itself
            # — its type_args are the class's own TypeVars, symbolically
            # (e.g. inside `Box<T>`, self: Box<T>, not Box<Int> or anything
            # concrete). See _synth_MemberExpr for how this stays correct
            # when a caller later substitutes in a concrete T.
            self_type_args = tuple(TypeVar(tp.name) for tp in stmt.type_params)
            self_type = ClassTypeRef(stmt.name, self_type_args)
            for m in stmt.methods:
                param_types = [
                    self._resolve_type(p.type_annotation) if p.type_annotation else AnyType() for p in m.params
                ]
                ret_type = self._resolve_type(m.return_type) if m.return_type else AnyType()
                body_env = TypeEnv(global_env)
                body_env.define("self", self_type, False)
                for p, pt in zip(m.params, param_types):
                    body_env.define(p.name, pt, True)
                self._current_expected_return = ret_type
                self._purity_boundary = body_env if m.compute == "pure" else None
                self._is_async_context = m.is_async
                # `__init__` exists to assign every field, so it is
                # implicitly mutating (the parser rejects the keyword on
                # it). See `_check_mutating` for the rest of M1.
                self._current_method_mutating = m.mutating or m.name == "__init__"
                self._check_stmt(m.body, body_env, ret_type)
                self._current_method_mutating = False
                if m.name == "__init__":
                    self._check_init_definite_assignment(stmt, m)
                else:
                    # `__init__` returns the instance, not a declared
                    # type, so the every-path rule doesn't apply to it —
                    # definite assignment above is its equivalent.
                    self._check_returns_on_every_path(m, ret_type)
            self._purity_boundary = None
            self._is_async_context = False
            # After the bodies, so an M1 error never pre-empts a plain
            # type error in the same method: "you assigned a String to an
            # Int field" is more useful than "this method should be
            # mutating" when both are true.
            self._check_mutating(stmt)
        self._current_class = None

    # -- M22: __init__ definite-assignment ---------------------------------
    #
    # "As tight and secure as Java" (not Python's __init__, which enforces
    # nothing): every declared field must be provably assigned on every
    # path through __init__ before it returns or falls off the end.
    # Deliberately conservative (sound, not maximally precise) — the same
    # standard Java's own definite-assignment rules hold to in their own
    # edge cases: `while`/`for`/`match` bodies never contribute to the
    # "assigned after" set, even if a field is clearly assigned there in
    # practice. A developer needing loop/match-assigned fields assigns a
    # placeholder before, or restructures. See docs/decisions.md's ADR.

    def _check_init_definite_assignment(self, stmt: ast.ClassDecl, init_method: ast.FunctionDecl) -> None:
        all_fields = frozenset(f.name for f in stmt.fields)
        self._current_stmt = init_method
        assigned, falls_through = self._walk_init_stmt(init_method.body, frozenset(), all_fields, stmt.name)
        if falls_through and assigned != all_fields:
            missing = ", ".join(sorted(all_fields - assigned))
            raise self._error(
                f"'{stmt.name}.__init__' doesn't definitely assign field(s) {missing} "
                "on every path before it returns"
            )

    def _walk_init_stmt(
        self, node: ast.Stmt, assigned: frozenset[str], all_fields: frozenset[str], class_name: str
    ) -> tuple[frozenset[str], bool]:
        """Returns (assigned-after, falls-through) — falls-through is
        False for a statement that never reaches whatever textually
        follows it (a `return`, or an `if`/`else` where both branches
        are themselves non-falling-through)."""
        if isinstance(node, ast.Block):
            current = assigned
            for inner in node.statements:
                current, falls = self._walk_init_stmt(inner, current, all_fields, class_name)
                if not falls:
                    return current, False
            return current, True

        if isinstance(node, ast.ExprStmt) and self._is_self_field_assign(node.expr):
            field_name = node.expr.target.name  # type: ignore[union-attr]
            return assigned | {field_name}, True

        if isinstance(node, ast.ExprStmt) and self._is_panic_or_exit_call(node.expr):
            return assigned, False

        if isinstance(node, ast.ReturnStmt):
            if assigned != all_fields:
                missing = ", ".join(sorted(all_fields - assigned))
                raise self._error(
                    f"'{class_name}.__init__' doesn't definitely assign field(s) {missing} "
                    "before this 'return'"
                )
            return assigned, False

        if isinstance(node, ast.IfStmt):
            then_assigned, then_falls = self._walk_init_stmt(node.then_block, assigned, all_fields, class_name)
            if node.else_block is not None:
                else_assigned, else_falls = self._walk_init_stmt(node.else_block, assigned, all_fields, class_name)
            else:
                else_assigned, else_falls = assigned, True
            if then_falls and else_falls:
                return then_assigned & else_assigned, True
            if then_falls:
                return then_assigned, True
            if else_falls:
                return else_assigned, True
            return assigned, False

        if isinstance(node, (ast.WhileStmt, ast.ForStmt)):
            # Conservative: still walk the body (to validate any `return`
            # inside it), but its assignments never count toward "after
            # the loop" — proving a loop runs at least once isn't
            # attempted here. See this section's module-level note.
            self._walk_init_stmt(node.body, assigned, all_fields, class_name)
            return assigned, True

        if isinstance(node, ast.MatchStmt):
            # Same conservatism as loops — walk each arm (for internal
            # `return` validation) without trusting any arm's
            # assignments toward the post-match set.
            for arm in node.arms:
                self._walk_init_stmt(arm.body, assigned, all_fields, class_name)
            return assigned, True

        # Every other statement kind (LetStmt/VarStmt, a non-self.field
        # ExprStmt, BreakStmt/ContinueStmt, ...) neither assigns a field
        # nor stops control flow from falling through, for this analysis'
        # purposes — see the loop-level conservatism above for why an
        # imprecise break/continue treatment here still can't make the
        # overall check unsound.
        return assigned, True

    @staticmethod
    def _is_self_field_assign(expr: ast.Expr) -> bool:
        return (
            isinstance(expr, ast.AssignExpr)
            and isinstance(expr.target, ast.MemberExpr)
            and isinstance(expr.target.object, ast.Identifier)
            and expr.target.object.name == "self"
        )

    # -- M1/M2: `mutating` (docs/value-types.md) --------------------------
    #
    # Both rules are **gated on `is_ref == False`** and so are dormant
    # until a declaration becomes a value type. They are written now, and
    # tested against a hand-built value `ClassDecl`, because the step
    # that flips the default should be a one-line change to a rule that
    # already works rather than the first time it runs.
    #
    # Why they exist at all: on a value class `self` is an inline struct
    # the caller owns, so a method writing it writes the *caller's* copy
    # and the caller has to be holding something writable. On a `ref
    # class` every handle already reaches a shared mutable object, so
    # neither rule applies -- which is what makes `ref class` a way to
    # silence the error rather than a second thing to fix.

    def _check_mutating(self, stmt: ast.ClassDecl) -> None:
        """M1 -- a method of a value class that writes `self` must say so.

        **Required, not inferred**, and the inference is used only to
        write the error. Inferring the bit would make a method's contract
        change when its body changes: add an assignment, and a caller
        three files away stops compiling with an error pointing at the
        call rather than at the line that caused it. Swift made the same
        choice for the same reason.

        The error names *both* fixes, because which one is right depends
        on what the type is for and the compiler cannot tell.
        """
        if stmt.is_ref:
            return
        for method in stmt.methods:
            if method.name == "__init__" or method.mutating:
                continue
            if not self._writes_self_storage_anywhere(method.body, stmt.name):
                continue
            self._current_stmt = method
            raise self._error(
                f"'{stmt.name}.{method.name}' assigns to a field of 'self', but "
                f"'{stmt.name}' is a value type and the method is not declared "
                "'mutating' — write 'mutating def "
                f"{method.name}(...)', or declare 'ref class {stmt.name}' if "
                "instances are meant to be shared"
            )
        # **Trait default bodies too**, for the methods this class does
        # not override. Those bodies are not otherwise type-checked -- an
        # existing scope cut -- but they are monomorphized into every
        # conforming class, so a default body writing `self` writes
        # *this* value class's storage and owes the same declaration. The
        # error points at the trait, because that is the line to change.
        if stmt.trait_name is None:
            return
        trait_def = self.traits.get(stmt.trait_name)
        if trait_def is None:
            return
        overridden = {m.name for m in stmt.methods}
        for method in trait_def.methods:
            if method.name in overridden or method.mutating:
                continue
            if not self._writes_self_storage_anywhere(method.body, stmt.name):
                continue
            self._current_stmt = stmt
            raise self._error(
                f"'{stmt.trait_name}.{method.name}' assigns to a field of 'self' "
                f"and '{stmt.name}' inherits that body, but '{stmt.name}' is a "
                "value type — declare 'mutating def "
                f"{method.name}(...)' in trait '{stmt.trait_name}', or declare "
                f"'ref class {stmt.name}'"
            )

    def _writes_self_storage_anywhere(self, node, class_name: str) -> bool:
        """Does anything in this subtree assign into `self`'s own bytes?

        A **generic** walk over the frozen dataclasses rather than a
        visitor per node type, and deliberately so: a visitor that
        forgot a node type added later would silently miss a mutation,
        and a missed M1 is a method that writes the caller's copy without
        saying it does. A generic walk cannot be wrong about a node it
        has never heard of. It descends into closures on purpose --
        `self.x = 1` inside a `def () { }` in a method body still writes
        `self`.
        """
        stack = [node]
        while stack:
            current = stack.pop()
            if isinstance(current, ast.AssignExpr) and self._writes_self_storage(
                current.target, class_name
            ):
                return True
            if dataclasses.is_dataclass(current) and not isinstance(current, type):
                stack.extend(
                    getattr(current, field.name)
                    for field in dataclasses.fields(current)
                )
            elif isinstance(current, (tuple, list)):
                stack.extend(current)
        return False

    def _writes_self_storage(self, target: ast.Expr, class_name: str) -> bool:
        """Does assigning to `target` write this class's own storage?

        `self.n = 1` does. `self.items[0] = 1` does **not**: `items` is
        an `Array`, which stays a reference type, so that write lands in
        a shared buffer rather than in this struct's bytes. That is the
        wart docs/value-types.md names and the reason Swift's answer
        differs here -- its `Array` is a value type too, so Swift's rule
        catches that case and Omni's cannot.

        `self.inner.x = 1` *does* when `inner` is a value-class field,
        because `inner` is stored inline and the write lands in these
        bytes. It does not when `inner` is a `ref class` field, which is
        a pointer to someone else's object.
        """
        if not isinstance(target, ast.MemberExpr):
            return False
        chain = []
        node: ast.Expr = target
        while isinstance(node, ast.MemberExpr):
            chain.append(node.name)
            node = node.object
        if not (isinstance(node, ast.Identifier) and node.name == "self"):
            return False
        # `chain` is outermost-first, so walking it in reverse walks
        # outwards from `self`. The last element is the field being
        # written and is not traversed -- only the path to it.
        current = class_name
        for field in reversed(chain[1:]):
            field_type = self.class_fields.get(current, {}).get(field)
            if not isinstance(field_type, ClassTypeRef):
                return False
            if self.class_is_ref.get(field_type.name, True):
                return False
            current = field_type.name
        return True

    def _check_field_store_target(
        self, target: ast.MemberExpr, obj_type: ClassTypeRef, env: TypeEnv
    ) -> None:
        """M3 and M4 — `p.x = v` on a **value** class.

        M3 is a genuine hole in today's checker rather than a new rule:
        the MemberExpr branch of `_synth_AssignExpr` performs no
        mutability check at all, which is why `let p = Player { ... }`
        followed by `p.takeDamage(150)` currently mutates a `let`. On a
        reference type that is defensible — the *binding* is immutable,
        the object it names is not, which is Java's and Python's rule and
        what `let` has always meant here. On a value type it is not
        defensible: the object *is* the binding.

        M4 is the one that matters most. `f().x = 3` writes an `sret`
        temporary natively and a live object under `omni run`, and the
        two outputs differ only if the program reads the value back
        afterwards — the ADR #53 divergence class, where a test passes
        and the semantics are different. `_immutable_receiver_reason`
        rejects anything that is not an addressable path, so both rules
        come from one predicate and cannot disagree.

        Dormant: `class_is_ref` says True for everything until a
        declaration becomes a value type.
        """
        if self.class_is_ref.get(obj_type.name, True):
            return
        if isinstance(target.object, ast.Identifier) and target.object.name == "self":
            # **M1 owns this case.** The condition is identical -- a
            # write to `self` from a method that did not declare itself
            # mutating -- but M1's error names the method and offers both
            # fixes (`mutating def`, or `ref class`), where this one
            # would only say the receiver is not mutable. Two rules
            # reporting the same mistake means the worse message wins by
            # accident of ordering, so this one stands down.
            return
        reason = self._immutable_receiver_reason(target.object, env)
        if reason is not None:
            raise self._error(
                f"cannot assign to field '{target.name}' — '{obj_type.name}' is a "
                f"value type, so the write needs a mutable receiver, but {reason}"
            )

    def _check_value_class_sizes(self) -> None:
        """M5 — a value class may not contain itself by value.

        Not a policy but arithmetic: an inline struct that contains
        itself inline has no finite size, so there is no layout to
        compute and the compiler would recurse until it ran out of
        memory. Swift rejects the same program ("value type cannot have
        a stored property that recursively contains it") and for the same
        reason.

        **An `Optional` field counts.** `class Node { next: Node? }` —
        the classic linked list — is an M5 error as a value class, because
        `Node?` is a tag plus an inline payload, not a pointer. Swift's
        Optional is an enum with an inline payload and rejects it too.
        The fix is one keyword, `ref class Node`, which is exactly what
        such a type wants: a linked list is about identity.

        A field whose type is a `ref class` breaks the cycle, because a
        reference is one pointer whatever it points at. So does an
        `Array<T>` or `Map<K, V>` field — those stay reference types, so
        a value class may contain a container of itself.

        Runs after every class signature is registered, because a cycle
        is a property of the whole set and the last declaration can be
        the one that closes it.
        """
        for name, is_ref in self.class_is_ref.items():
            if is_ref:
                continue
            path = self._value_containment_path(name, name, frozenset({name}))
            if path is not None:
                self._current_stmt = self.classes.get(name)
                chain = " -> ".join(path) + f" -> {name}"
                raise self._error(
                    f"value class '{name}' contains itself by value ({chain}), "
                    "which has no finite size — declare it 'ref class "
                    f"{name}', or hold the field in an Array"
                )

    def _value_containment_path(
        self, current: str, target: str, seen: frozenset[str]
    ) -> "tuple[str, ...] | None":
        """The chain of inline fields leading from `current` back to
        `target`, or None. `seen` guards against a cycle that does not
        include `target` — that one is reported when its own class is
        the target, so following it twice would only duplicate the
        error."""
        for field, field_type in self.class_fields.get(current, {}).items():
            inner = field_type.some if isinstance(field_type, OptionType) else field_type
            if not isinstance(inner, ClassTypeRef):
                continue
            if self.class_is_ref.get(inner.name, True):
                continue
            step = f"{current}.{field}"
            if inner.name == target:
                return (step,)
            if inner.name in seen:
                continue
            rest = self._value_containment_path(inner.name, target, seen | {inner.name})
            if rest is not None:
                return (step,) + rest
        return None

    def _immutable_receiver_reason(self, expr: ast.Expr, env: TypeEnv) -> str | None:
        """Why `expr` cannot be mutated through, or None if it can.

        The receiver side of M2, and the predicate M3/M4 will share: a
        value class is mutated *in place*, so the mutation has to reach
        storage that outlives the expression and that the holder is
        allowed to write.
        """
        if isinstance(expr, ast.Identifier):
            if expr.name == "self":
                if self._current_method_mutating:
                    return None
                return (
                    "'self' is not mutable here — declare the enclosing method "
                    "'mutating'"
                )
            entry = env.lookup(expr.name)
            if entry is None:
                return None  # an undefined name is reported by the caller
            if not entry[1]:
                return (
                    f"'{expr.name}' was declared with 'let' — use 'var' if it "
                    "needs to change"
                )
            return None
        if isinstance(expr, ast.MemberExpr):
            obj_type = self.expr_types.get(id(expr.object))
            if isinstance(obj_type, ClassTypeRef) and not self.class_is_ref.get(
                obj_type.name, True
            ):
                # Inline storage: writing the field writes the object,
                # so the object itself has to be mutable.
                return self._immutable_receiver_reason(expr.object, env)
            # A `ref class` field, or a type we have no record for: the
            # handle may be immutable while the object it names is not.
            return None
        if isinstance(expr, ast.IndexExpr):
            # **Mutable however the container was bound.** `Array` and
            # `Map` stay reference types, so `let ps = [...]` makes the
            # *handle* immutable and leaves the buffer shared and
            # writable — `ps[0].x = 2` is as legal as it is today, and
            # recursing into `ps` here would wrongly reject it.
            #
            # A temporary container is allowed too, and is not a
            # divergence: an Array temporary is a refcounted heap object
            # in both runtimes, so the write lands somewhere real in
            # both. It is merely useless, which is not this rule's
            # business.
            return None
        return (
            "the receiver is a temporary value, so a mutation would be "
            "discarded — assign it to a 'var' first"
        )

    @staticmethod
    def _is_panic_or_exit_call(expr: ast.Expr) -> bool:
        return (
            isinstance(expr, ast.CallExpr)
            and isinstance(expr.callee, ast.Identifier)
            and expr.callee.name in ("panic", "exit")
        )

    # -- D2d: a value-returning function must return on every path --------
    #
    # A language rule, not a backend limitation, and that distinction is
    # the whole point of where this lives. It used to be enforced in the
    # AST tree walk alone (`llvm_codegen.compile_program`). When D2d made
    # OmniIR the shipping path, the rule left with the tree walk and
    # `def f(x: Int) -> Int { if x > 0 { return 1 } }` started compiling
    # — to a fall-through marked `unreachable`, which is undefined
    # behaviour LLVM is entitled to optimise around. Found by migrating
    # this file's tests to the path that actually ships.
    #
    # Enforcing it here means `omni run` and `omni build` agree, and the
    # interpreter never has to invent a nil for a function declared to
    # return an Int. Rust, Java, Go and C# all reject the same program.
    #
    # Conservative in the same places, and for the same reason, as the
    # `__init__` definite-assignment analysis above: a loop or a
    # non-exhaustive `match` never counts as returning. `while true` is
    # the one exception, because Java's own rule makes it one and code
    # written as a `loop { ... return ... }` is otherwise unwritable.

    def _check_returns_on_every_path(self, decl: ast.FunctionDecl, return_type: Type) -> None:
        if isinstance(return_type, (NoneType, AnyType)):
            # No declared return type, or one that nil satisfies —
            # falling off the end is the value.
            return
        if isinstance(return_type, TaskType) or decl.is_async:
            return  # async lowering is a separate scope cut; see _check_FunctionDecl
        self._current_stmt = decl
        if self._falls_through(decl.body):
            raise self._error(
                f"function '{decl.name}' must return a value on every path (declared to "
                f"return {return_type}, but at least one path falls through without a "
                "'return')"
            )

    def _falls_through(self, node: ast.Stmt) -> bool:
        """Whether control can reach whatever textually follows `node`.

        False for a statement that always leaves — a `return`, a `panic`
        or `exit`, an `if`/`else` whose arms both leave, a `while true`
        with no `break`, or an exhaustive `match` whose arms all leave.
        """
        if isinstance(node, ast.Block):
            return all(self._falls_through(inner) for inner in node.statements)

        if isinstance(node, ast.ReturnStmt):
            return False

        if isinstance(node, ast.ExprStmt):
            return not self._is_panic_or_exit_call(node.expr)

        if isinstance(node, ast.IfStmt):
            if node.else_block is None:
                return True
            return self._falls_through(node.then_block) or self._falls_through(node.else_block)

        if isinstance(node, ast.WhileStmt):
            # Only a loop that cannot finish normally counts, and then
            # only if nothing breaks out of it. Any other loop may run
            # zero times, so it always falls through.
            return not (self._is_constant_true(node.condition) and not self._contains_break(node.body))

        if isinstance(node, ast.MatchStmt):
            if not self._match_is_exhaustive(node):
                return True  # no arm may be taken, so control continues past it
            return any(self._falls_through(arm.body) for arm in node.arms)

        # `for` (may iterate zero times), `break`/`continue` (they leave
        # the statement, but the enclosing loop is what decides), and
        # every declaration or binding: control continues.
        return True

    def _match_is_exhaustive(self, node: ast.MatchStmt) -> bool:
        """`_check_MatchStmt` has already run by the time this is asked,
        and it *rejects* a `match` over an enum, Option or Result that
        misses a variant and has no `else`. So an arm-less-of-`else`
        match that got this far is exhaustive by construction — the one
        exception being an `Any` subject, where nothing was proved."""
        if any(isinstance(arm.pattern, ast.ElsePattern) for arm in node.arms):
            return True
        return not isinstance(self.expr_types.get(id(node.subject)), AnyType)

    @staticmethod
    def _is_constant_true(expr: ast.Expr) -> bool:
        return isinstance(expr, ast.BoolLiteral) and expr.value is True

    def _contains_break(self, node: ast.Stmt) -> bool:
        """A `break` belonging to *this* loop — one nested inside an
        inner loop or `match` leaves that construct, not this one."""
        if isinstance(node, ast.BreakStmt):
            return True
        if isinstance(node, ast.Block):
            return any(self._contains_break(inner) for inner in node.statements)
        if isinstance(node, ast.IfStmt):
            if self._contains_break(node.then_block):
                return True
            return node.else_block is not None and self._contains_break(node.else_block)
        if isinstance(node, ast.MatchStmt):
            return any(self._contains_break(arm.body) for arm in node.arms)
        return False

    # -- enum registration (M13) ------------------------------------------

    def _register_enum(self, stmt: ast.EnumDecl) -> None:
        """Resolves each variant's payload field types. Runs in the same
        early bulk pass as _register_class_signature, after every
        class/enum *name* is known — so a variant field can reference a
        class, or the enum's own name (recursive enums), regardless of
        declaration order."""
        self._current_stmt = stmt
        variants: dict[str, tuple[Type, ...]] = {}
        for v in stmt.variants:
            if v.name in variants:
                raise self._error(f"enum '{stmt.name}' declares variant '{v.name}' more than once")
            variants[v.name] = tuple(self._resolve_type(t) for t in v.fields)
        self.enum_variants[stmt.name] = variants

    def _hoist_enum_variants(self, stmt: ast.EnumDecl, global_env: "TypeEnv") -> None:
        """Each variant becomes a global name: a payload-carrying variant
        (`Circle(Float)`) is a FunctionType constructor, exactly like a
        top-level function — so `Circle(3.0)` type-checks through the
        ordinary CallExpr/FunctionType path with zero special-casing. A
        payload-less variant (`North`) is bound directly as a value of the
        enum's own type, the same way `none` is."""
        self._current_stmt = stmt
        for v in stmt.variants:
            field_types = self.enum_variants[stmt.name][v.name]
            value_type: Type = (
                FunctionType(field_types, EnumTypeRef(stmt.name)) if field_types else EnumTypeRef(stmt.name)
            )
            self._define_global_once(global_env, v.name, value_type, False, f"the '{stmt.name}.{v.name}' variant")

    def _define_global_once(self, env: "TypeEnv", name: str, type_: Type, mutable: bool, what: str) -> None:
        if env.lookup(name) is not None:
            raise self._error(f"'{name}' is already in use — cannot also be used for {what}")
        env.define(name, type_, mutable)

    # -- statements -----------------------------------------------------

    def _check_stmt(self, stmt: ast.Stmt, env: TypeEnv, expected_return: Type) -> None:
        self._current_stmt = stmt
        method = getattr(self, f"_check_{type(stmt).__name__}")
        method(stmt, env, expected_return)

    def _refuse_binding_nothing(self, name: str, type_: Type, keyword: str) -> None:
        """A binding needs a value, and `None` is the type of *no value*.

        M49 made `None` spellable, which is what lets a function declare
        `-> Result<None, String>` and forward `write_file`'s own result
        instead of unwrapping and rebuilding it. Naming it in a *binding*
        is a different thing: `let x: None = f()` asks to store something
        that does not exist, and `let x = f()` on a void `f` asks the
        same question without saying so.

        Refused here, in the checker, so **both runtimes agree**. The
        native backend already refused the second form while `omni run`
        bound a nil and carried on — a divergence that predates `None`
        being spellable, and one no compilable program could rely on,
        since the compiler never accepted it.
        """
        if isinstance(type_, NoneType):
            raise self._error(
                f"'{name}' cannot be bound with '{keyword}': the value has type "
                f"None, which means there is no value. Call it as a statement "
                f"instead of binding its result."
            )

    def _check_LetStmt(self, stmt: ast.LetStmt, env: TypeEnv, expected_return: Type) -> None:
        if stmt.type_annotation is not None:
            declared = self._resolve_type(stmt.type_annotation)
            self._refuse_binding_nothing(stmt.name, declared, "let")
            value_type = self._synth_with_expected(stmt.value, env, declared)
            if not assignable(declared, value_type):
                raise self._error(
                    f"'{stmt.name}' is declared as {declared} but assigned a {value_type} value"
                )
            self._check_literal_fits_sized_int(declared, stmt.value, f"'{stmt.name}'")
            env.define(stmt.name, declared, False)
            self.stmt_types[id(stmt)] = declared
        else:
            value_type = self._synth(stmt.value, env)
            self._refuse_binding_nothing(stmt.name, value_type, "let")
            env.define(stmt.name, value_type, False)
            # D2 — the *slot's* type, which is the declared annotation
            # when there is one and the value's type otherwise. The IR
            # lowering needs it to type the binding, and `let x: Float =
            # 1` is exactly the case where the two differ.
            self.stmt_types[id(stmt)] = value_type

    def _check_VarStmt(self, stmt: ast.VarStmt, env: TypeEnv, expected_return: Type) -> None:
        if stmt.type_annotation is not None:
            declared = self._resolve_type(stmt.type_annotation)
            value_type = self._synth_with_expected(stmt.value, env, declared)
            if not assignable(declared, value_type):
                raise self._error(
                    f"'{stmt.name}' is declared as {declared} but assigned a {value_type} value"
                )
            self._check_literal_fits_sized_int(declared, stmt.value, f"'{stmt.name}'")
            env.define(stmt.name, declared, True)
            self.stmt_types[id(stmt)] = declared
        else:
            value_type = self._synth(stmt.value, env)
            env.define(stmt.name, value_type, True)
            # D2 — the *slot's* type, which is the declared annotation
            # when there is one and the value's type otherwise. The IR
            # lowering needs it to type the binding, and `let x: Float =
            # 1` is exactly the case where the two differ.
            self.stmt_types[id(stmt)] = value_type

    def _check_literal_fits_sized_int(self, declared: Type, value_expr: ast.Expr, what: str) -> None:
        """M17 — an out-of-range integer *literal* assigned directly to a
        sized-int-typed `let`/`var` is caught here, at compile time (the
        one case where the actual value is known statically). General
        runtime arithmetic overflow is not checked — see SizedIntType's
        docstring in types.py for why."""
        if not isinstance(declared, SizedIntType):
            return
        literal_value = _literal_int_value(value_expr)
        if literal_value is None:
            return
        lo, hi = sized_int_bounds(declared)
        if not (lo <= literal_value <= hi):
            raise self._error(
                f"{what} is declared as {declared}, but {literal_value} doesn't fit "
                f"its range ({lo}..{hi})"
            )

    def _check_ExprStmt(self, stmt: ast.ExprStmt, env: TypeEnv, expected_return: Type) -> None:
        self._synth(stmt.expr, env)

    def _check_Block(self, stmt: ast.Block, env: TypeEnv, expected_return: Type) -> None:
        block_env = TypeEnv(env)
        for inner in stmt.statements:
            self._check_stmt(inner, block_env, expected_return)

    def _check_IfStmt(self, stmt: ast.IfStmt, env: TypeEnv, expected_return: Type) -> None:
        cond_type = self._synth(stmt.condition, env)
        if not isinstance(cond_type, (BoolType, AnyType)):
            raise self._error(f"'if' condition must be a Bool, got {cond_type}")
        self._check_stmt(stmt.then_block, env, expected_return)
        if stmt.else_block is not None:
            self._check_stmt(stmt.else_block, env, expected_return)

    def _check_WhileStmt(self, stmt: ast.WhileStmt, env: TypeEnv, expected_return: Type) -> None:
        cond_type = self._synth(stmt.condition, env)
        if not isinstance(cond_type, (BoolType, AnyType)):
            raise self._error(f"'while' condition must be a Bool, got {cond_type}")
        self._check_stmt(stmt.body, env, expected_return)

    def _check_ForStmt(self, stmt: ast.ForStmt, env: TypeEnv, expected_return: Type) -> None:
        iterable_type = self._synth(stmt.iterable, env)
        if isinstance(iterable_type, RangeType):
            loop_var_type: Type = IntType()
        elif isinstance(iterable_type, ArrayType):
            loop_var_type = iterable_type.element
        elif isinstance(iterable_type, MapType):
            loop_var_type = iterable_type.key
        elif isinstance(iterable_type, AnyType):
            loop_var_type = AnyType()
        else:
            raise self._error(f"cannot iterate over {iterable_type}")
        body_env = TypeEnv(env)
        # M7 — **the loop variable binds immutably, unconditionally.**
        #
        # Not gated on anything, because the divergence it closes is not
        # about value types specifically: `for p in ps { p.x = 1 }` with a
        # mutable binding would copy natively and alias under `omni run`
        # the moment `p`'s type is a value class, and M1-M4 all miss it
        # because there is no method and no explicit receiver. Making the
        # binding immutable removes the question instead of answering it.
        #
        # It is also the right rule on its own terms: the variable is
        # rebound by the loop on every iteration, so assigning to it is
        # either dead on the next iteration or a confused attempt to
        # steer the loop. Rust, Swift and Go's `range` all bind a fresh
        # immutable (or freshly-copied) variable per iteration. Zero
        # programs in the corpus assign to one.
        body_env.define(stmt.var_name, loop_var_type, False)
        self._immutable_reason[(id(body_env), stmt.var_name)] = (
            f"cannot assign to '{stmt.var_name}' — it is a loop variable, rebound "
            "on every iteration, so the assignment would be overwritten "
            "immediately (declare a 'var' before the loop for state that "
            "carries across iterations)"
        )
        self._check_stmt(stmt.body, body_env, expected_return)

    def _check_BreakStmt(self, stmt: ast.BreakStmt, env: TypeEnv, expected_return: Type) -> None:
        pass

    def _check_ContinueStmt(self, stmt: ast.ContinueStmt, env: TypeEnv, expected_return: Type) -> None:
        pass

    def _check_ReturnStmt(self, stmt: ast.ReturnStmt, env: TypeEnv, expected_return: Type) -> None:
        value_type = (
            self._synth_with_expected(stmt.value, env, expected_return) if stmt.value is not None else NoneType()
        )
        if not isinstance(expected_return, AnyType) and not assignable(expected_return, value_type):
            raise self._error(
                f"function is declared to return {expected_return}, but this returns {value_type}"
            )

    def _check_FunctionDecl(self, stmt: ast.FunctionDecl, env: TypeEnv, expected_return: Type) -> None:
        with self._type_param_scope(stmt.type_params):
            fn_type = self._function_type(stmt)
            env.define(stmt.name, fn_type, False)
            if stmt.type_params:
                self.function_type_params[stmt.name] = stmt.type_params
            body_env = TypeEnv(env)
            for p, pt in zip(stmt.params, fn_type.params):
                body_env.define(p.name, pt, True)
            plain_ret = self._declared_return_type(stmt)
            outer_expected_return = self._current_expected_return
            outer_purity_boundary = self._purity_boundary
            outer_is_async = self._is_async_context
            self._current_expected_return = plain_ret
            self._is_async_context = stmt.is_async
            if stmt.compute == "pure":
                self._purity_boundary = body_env
            try:
                self._check_stmt(stmt.body, body_env, plain_ret)
                self._check_returns_on_every_path(stmt, plain_ret)
            finally:
                self._current_expected_return = outer_expected_return
                self._purity_boundary = outer_purity_boundary
                self._is_async_context = outer_is_async

    def _check_ClassDecl(self, stmt: ast.ClassDecl, env: TypeEnv, expected_return: Type) -> None:
        if self.classes.get(stmt.name) is stmt:
            return  # top-level — already registered + body-checked via check_program's bulk passes
        # M22 — a nested class (inside a function/method body), first
        # encountered here. Registered/checked *now*, not hoisted —
        # matching the interpreter's own sequential `_exec_ClassDecl`,
        # which only ever defines a nested class when its statement
        # actually runs. Hoisting this for type-checking while the
        # interpreter stays order-sensitive would let a program type-check
        # cleanly and then crash at runtime referencing a not-yet-defined
        # class — see docs/decisions.md's ADR. Same flat, global
        # namespace as top-level classes ("static nested classes," no
        # implicit enclosing-instance reference) — a name collision here
        # is reported the same way two top-level classes colliding
        # already are.
        if stmt.name in self.classes or stmt.name in self.enums:
            raise self._error(f"'{stmt.name}' is already declared elsewhere")
        self.classes[stmt.name] = stmt
        self.class_type_params[stmt.name] = stmt.type_params
        self._register_class_signature(stmt)
        assert self._global_env is not None
        self._check_class_methods(stmt, self._global_env)

    def _check_TraitDecl(self, stmt: ast.TraitDecl, env: TypeEnv, expected_return: Type) -> None:
        if self.traits.get(stmt.name) is stmt:
            return  # top-level — already registered
        # M22 — a nested trait, same order-sensitive treatment as nested
        # classes above. Trait default bodies still aren't type-checked
        # either way (existing scope cut, unchanged) — registering the
        # name is all that's needed here.
        if stmt.name in self.traits:
            raise self._error(f"'{stmt.name}' is already declared elsewhere")
        self.traits[stmt.name] = stmt

    def _check_EnumDecl(self, stmt: ast.EnumDecl, env: TypeEnv, expected_return: Type) -> None:
        if self.enums.get(stmt.name) is stmt:
            return  # top-level — already registered, variants already hoisted
        # M22 — a nested enum, same order-sensitive/flat-namespace
        # treatment as nested classes above.
        if stmt.name in self.enums or stmt.name in self.classes:
            raise self._error(f"'{stmt.name}' is already declared elsewhere")
        self.enums[stmt.name] = stmt
        self._register_enum(stmt)
        assert self._global_env is not None
        self._hoist_enum_variants(stmt, self._global_env)

    def _check_ExternFunctionDecl(self, stmt: ast.ExternFunctionDecl, env: TypeEnv, expected_return: Type) -> None:
        pass  # signature already hoisted, and there's no body to check — see check_program

    def _all_variant_names(self, t: Type) -> set[str] | None:
        """The full set of variant names a `match` over type `t` needs to
        cover for exhaustiveness — None if `t` isn't matchable at all."""
        if isinstance(t, EnumTypeRef):
            return set(self.enum_variants.get(t.name, {}))
        if isinstance(t, OptionType):
            return {"Some", "none"}
        if isinstance(t, ResultType):
            return {"Ok", "Err"}
        return None

    def _check_MatchStmt(self, stmt: ast.MatchStmt, env: TypeEnv, expected_return: Type) -> None:
        # Pattern-level errors (unknown variant, wrong binding count,
        # exhaustiveness) report at the 'match' statement's own position —
        # MatchArm/Pattern nodes aren't separately position-tracked (see
        # parser.py's statement-level position-tracking note), and this is
        # far better than leaking whichever arm body was checked last.
        self._current_stmt = stmt
        subject_type = self._synth(stmt.subject, env)
        covered: set[str] = set()
        has_else = False

        for arm in stmt.arms:
            self._current_stmt = stmt  # reset — a prior arm's body-check may have moved this
            arm_env = TypeEnv(env)
            if isinstance(arm.pattern, ast.ElsePattern):
                has_else = True
                self._check_stmt(arm.body, arm_env, expected_return)
                continue

            pattern = arm.pattern
            if isinstance(subject_type, EnumTypeRef):
                variants = self.enum_variants.get(subject_type.name, {})
                if pattern.variant_name not in variants:
                    raise self._error(f"'{subject_type.name}' has no variant '{pattern.variant_name}'")
                field_types = variants[pattern.variant_name]
                if len(pattern.bindings) != len(field_types):
                    raise self._error(
                        f"variant '{pattern.variant_name}' has {len(field_types)} payload value(s), "
                        f"but the pattern binds {len(pattern.bindings)}"
                    )
                for bname, btype in zip(pattern.bindings, field_types):
                    arm_env.define(bname, btype, True)
            elif isinstance(subject_type, OptionType):
                if pattern.variant_name == "Some":
                    if len(pattern.bindings) != 1:
                        raise self._error("'Some' pattern expects exactly 1 binding, e.g. 'case Some(x)'")
                    arm_env.define(pattern.bindings[0], subject_type.some, True)
                elif pattern.variant_name == "none":
                    if pattern.bindings:
                        raise self._error("'none' pattern doesn't take any bindings")
                else:
                    raise self._error(
                        f"Option has no variant '{pattern.variant_name}' — expected 'Some' or 'none'"
                    )
            elif isinstance(subject_type, ResultType):
                if pattern.variant_name == "Ok":
                    if len(pattern.bindings) != 1:
                        raise self._error("'Ok' pattern expects exactly 1 binding, e.g. 'case Ok(x)'")
                    arm_env.define(pattern.bindings[0], subject_type.ok, True)
                elif pattern.variant_name == "Err":
                    if len(pattern.bindings) != 1:
                        raise self._error("'Err' pattern expects exactly 1 binding, e.g. 'case Err(e)'")
                    arm_env.define(pattern.bindings[0], subject_type.err, True)
                else:
                    raise self._error(
                        f"Result has no variant '{pattern.variant_name}' — expected 'Ok' or 'Err'"
                    )
            elif isinstance(subject_type, AnyType):
                for bname in pattern.bindings:
                    arm_env.define(bname, AnyType(), True)
            else:
                raise self._error(f"'match' subject must be an enum, Option, or Result value, got {subject_type}")

            covered.add(pattern.variant_name)
            self._check_stmt(arm.body, arm_env, expected_return)

        if not has_else and not isinstance(subject_type, AnyType):
            self._current_stmt = stmt
            all_variants = self._all_variant_names(subject_type)
            if all_variants is not None:
                missing = all_variants - covered
                if missing:
                    raise self._error(
                        f"'match' doesn't cover variant(s) {', '.join(sorted(missing))} — "
                        f"add a 'case' for each, or an 'else' arm"
                    )

    # -- expressions ------------------------------------------------------

    def _synth(self, expr: ast.Expr, env: TypeEnv) -> Type:
        method = getattr(self, f"_synth_{type(expr).__name__}")
        return self._record(expr, method(expr, env))

    def _record(self, expr: ast.Expr, type_: Type) -> Type:
        """Remembers what `expr` synthesized to, for `TypedProgram`.

        Every expression the checker types flows through here, so the
        table is complete by construction rather than by a second walk
        that could drift out of step with this one. Recording a *second*
        different type for a node doesn't overwrite blindly — see
        `TypedProgram.ambiguous`."""
        key = id(expr)
        previous = self.expr_types.get(key)
        if previous is not None and previous != type_:
            self._ambiguous_exprs.add(key)
        self.expr_types[key] = type_
        return type_

    def _synth_IntLiteral(self, expr: ast.IntLiteral, env: TypeEnv) -> Type:
        # M39 — an `Int` is 64 bits, so a literal too big to be one is
        # not a program that overflows at runtime, it is a program that
        # never had a value to begin with. Rejected here, at compile
        # time, exactly as Rust ("literal out of range for `i64`") and Go
        # ("overflows") do. Before this, `omni run` printed the bignum
        # and a compiled binary printed the wrapped negative.
        #
        # The bound is `2**63`, not `2**63 - 1`, only for a literal the
        # parser handed to a unary `-`: `-9223372036854775808` is the
        # smallest Int and there is no other way to write it, since the
        # lexer never produces a negative literal directly.
        _, limit = self._literal_limits.get(id(expr), (expr, _INT_MAX))
        if limit is not None and expr.value > limit:
            raise self._error(
                f"{expr.value} doesn't fit in an Int (-{_INT_MAX + 1}..{_INT_MAX})"
            )
        return IntType()

    def _exempt_literal(self, expr: ast.Expr, limit: int | None) -> None:
        """Record a looser bound for an integer literal — see
        `_literal_limits`. Reaches through a unary `-`, since that is how
        every negative literal is spelled.

        `setdefault`, not assignment: a sized-int slot registers its
        exemption before `_synth_UnaryExpr` sees the same literal, and
        the outer context is the one that knows which check owns it.
        """
        if isinstance(expr, ast.UnaryExpr) and expr.op == "-":
            expr = expr.operand
        if isinstance(expr, ast.IntLiteral):
            self._literal_limits.setdefault(id(expr), (expr, limit))

    def _synth_FloatLiteral(self, expr: ast.FloatLiteral, env: TypeEnv) -> Type:
        return FloatType()

    def _synth_StringLiteral(self, expr: ast.StringLiteral, env: TypeEnv) -> Type:
        return StringType()

    def _synth_BoolLiteral(self, expr: ast.BoolLiteral, env: TypeEnv) -> Type:
        return BoolType()

    def _synth_Identifier(self, expr: ast.Identifier, env: TypeEnv) -> Type:
        entry = env.lookup(expr.name)
        if entry is None:
            raise self._error(f"undefined variable '{expr.name}'")
        return entry[0]

    def _synth_FunctionExpr(self, expr: ast.FunctionExpr, env: TypeEnv) -> Type:
        """An anonymous function literal (M35). Bottom-up, every parameter
        and the return type must be annotated; the bidirectional path
        (`_synth_with_expected`) fills them from an expected FunctionType
        when they are omitted, so `map(xs, def (x) -> Int { ... })` is the
        only shape that ever needs the annotations spelled out here."""
        return self._type_function_expr(expr, env, None)

    def _type_function_expr(
        self, expr: ast.FunctionExpr, env: TypeEnv, expected: Type | None
    ) -> FunctionType:
        expected_fn = expected if isinstance(expected, FunctionType) else None
        if expected_fn is not None and len(expected_fn.params) != len(expr.params):
            expected_fn = None  # arity mismatch — fall back to the annotations
        param_types: list[Type] = []
        for i, p in enumerate(expr.params):
            if p.type_annotation is not None:
                param_types.append(self._resolve_type(p.type_annotation))
            elif expected_fn is not None:
                param_types.append(expected_fn.params[i])
            else:
                raise self._error(
                    f"closure parameter '{p.name}' needs a type annotation "
                    f"(a `def (...)` used where its type isn't already known)"
                )
        if expr.return_type is not None:
            ret = self._resolve_type(expr.return_type)
        elif expected_fn is not None:
            ret = expected_fn.ret
        else:
            raise self._error(
                "this closure needs a return type — write `def (...) -> T { ... }` "
                "(it can be omitted only where the expected function type is known)"
            )

        body_env = TypeEnv(env)
        for p, pt in zip(expr.params, param_types):
            body_env.define(p.name, pt, True)
        # A synthetic decl so the shared body checks (return-on-every-path,
        # nested-return expectations) apply to a closure unchanged. Never
        # async — a closure is a plain synchronous value in v1.
        synthetic = ast.FunctionDecl("closure", expr.params, expr.return_type, expr.body)
        outer_expected_return = self._current_expected_return
        outer_is_async = self._is_async_context
        self._current_expected_return = ret
        self._is_async_context = False
        try:
            self._check_stmt(expr.body, body_env, ret)
            self._check_returns_on_every_path(synthetic, ret)
        finally:
            self._current_expected_return = outer_expected_return
            self._is_async_context = outer_is_async
        return FunctionType(tuple(param_types), ret)

    def _synth_UnaryExpr(self, expr: ast.UnaryExpr, env: TypeEnv) -> Type:
        if expr.op == "-":
            # Recorded *before* synthesising it, since that is what reads
            # the table. See `_synth_IntLiteral`.
            self._exempt_literal(expr.operand, _INT_MAX + 1)
        operand = self._synth(expr.operand, env)
        if expr.op == "-":
            if not is_numeric(operand) and not isinstance(operand, (AnyType, SizedIntType)):
                raise self._error(f"operator '-' expects a number, got {operand}")
            return operand
        if expr.op == "~":
            if isinstance(operand, AnyType):
                return operand
            self._require_bit_operand("~", operand, "right")
            return operand
        if not isinstance(operand, (BoolType, AnyType)):
            raise self._error(f"operator '!' expects a Bool, got {operand}")
        return BoolType()

    @staticmethod
    def _literal_chain(expr: ast.Expr) -> "list[ast.Expr] | None":
        """The nodes from `expr` down to a written-out integer, or None
        if `expr` is not one.

        Reaches through `-` and `~`, the two unary operators that make a
        constant out of a constant: `-5`, `~0xFF`, `~~0`. Everything on
        the chain gets the adopted type stamped on it, because the
        interpreter reads each node's *own* static type to know what
        width to answer at — `~0xFF` at 64 unsigned bits is not the same
        number as `~0xFF` at 64 signed bits.
        """
        chain: list[ast.Expr] = []
        while isinstance(expr, ast.UnaryExpr) and expr.op in ("-", "~"):
            chain.append(expr)
            expr = expr.operand
        if not isinstance(expr, ast.IntLiteral):
            return None
        chain.append(expr)
        return chain

    def _is_int_literal(self, expr: ast.Expr) -> bool:
        return self._literal_chain(expr) is not None

    def _adopt_sized(
        self, left_expr: ast.Expr, right_expr: ast.Expr, left: Type, right: Type
    ) -> tuple[Type, Type]:
        """Let a written-out integer take the other operand's sized type.

        M17's rule is that two different sized types never implicitly
        mix, and that stands: `Int8 + Int16` is still an error. But a
        literal is not a sized type — it is a number with no width until
        the context supplies one, exactly as in Rust, where `let x: u8 =
        200; x + 55` compiles because `55` is inferred `u8`.

        Without this, `byte + 55` and `flags & 0xFF` are compile errors
        whenever the other side is anything but the unsized `Int`, which
        makes the sized types unusable for the bit manipulation they
        exist to serve. The range check comes along: `byte + 300` still
        fails, now naming `UInt8` rather than `Int`.
        """
        for literal_side, other in ((left_expr, right), (right_expr, left)):
            if not isinstance(other, SizedIntType):
                continue
            chain = self._literal_chain(literal_side)
            if chain is None:
                continue
            self._stamp_literal(chain, other)
        if isinstance(left, SizedIntType) and self._is_int_literal(right_expr):
            return left, left
        if isinstance(right, SizedIntType) and self._is_int_literal(left_expr):
            return right, right
        return left, right

    def _adopt_none(
        self,
        left_expr: ast.Expr,
        right_expr: ast.Expr,
        left: Type,
        right: Type,
    ) -> tuple[Type, Type]:
        """`x == none` — the bare `none` takes the other side's `Option`
        type.

        `none` is defined as `Option<Any>`, because on its own that is
        all it is. Comparing it against an `Option<Int>` then failed to
        unify, so the obvious way to ask whether an option is empty was
        a **type error** — `cannot compare Option<Int> and Option<Any>`
        — and callers had to know to reach for `is_none()` instead. For
        a language whose north star is being as easy to write as Python,
        `x == none` not working is the kind of thing that costs a reader
        ten minutes and teaches them nothing.

        Stamping the other side's type onto the literal is the same
        device `_adopt_sized` uses to let an integer literal take a
        sized width, and it matters here for the same reason: the
        **lowering** reads `expr_types`, so without the stamp the two
        operands would arrive at the backend as different types and the
        structural comparison would have no single type to walk.

        Only the literal `none` identifier adopts, never an arbitrary
        expression that happens to be an `Option<Any>`. A variable of
        that type really is a different type from `Option<Int>` — they
        hold different things — and quietly restamping one would hand
        the backend a box whose payload is not what the type says.
        """

        def is_bare_none(expr: ast.Expr, type_: Type) -> bool:
            return (
                isinstance(expr, ast.Identifier)
                and expr.name == "none"
                and isinstance(type_, OptionType)
                and isinstance(type_.some, AnyType)
            )

        def adoptable(type_: Type) -> bool:
            return isinstance(type_, OptionType) and not isinstance(type_.some, AnyType)

        if is_bare_none(left_expr, left) and adoptable(right):
            self.expr_types[id(left_expr)] = right
            return right, right
        if is_bare_none(right_expr, right) and adoptable(left):
            self.expr_types[id(right_expr)] = left
            return left, left
        return left, right

    def _stamp_literal(self, chain: "list[ast.Expr]", sized: SizedIntType) -> None:
        """Record `sized` on every node of a literal chain, range-checking
        the value the source actually wrote."""
        literal = chain[-1]
        assert isinstance(literal, ast.IntLiteral)
        low, high = sized_int_bounds(sized)
        # `-5` is the only spelling of a negative literal, so the sign
        # is applied before the check.
        #
        # A **complemented** literal is checked more leniently, and
        # deliberately: `~0xFF` on a signed `Int8` means "the complement
        # of the byte 0xFF", and 0xFF is not writable as an `Int8` even
        # though the byte pattern is perfectly ordinary. So it is
        # accepted when it fits *either* reading at that width, and the
        # complement of an in-range value is in range at the same width
        # by construction.
        negated = any(
            isinstance(node, ast.UnaryExpr) and node.op == "-" for node in chain[:-1]
        )
        value = -literal.value if negated else literal.value
        complemented = any(
            isinstance(node, ast.UnaryExpr) and node.op == "~" for node in chain[:-1]
        )
        self._exempt_literal(literal, None)
        if not complemented and not low <= value <= high:
            raise self._error(f"{value} doesn't fit in {sized} ({low}..{high})")
        if complemented and not low <= literal.value <= high and not 0 <= literal.value <= high:
            raise self._error(f"{literal.value} doesn't fit in {sized} ({low}..{high})")
        for node in chain:
            self.expr_types[id(node)] = sized

    def _bitwise_result(self, op: str, left: Type, right: Type, either_any: bool) -> Type:
        """`&`/`|`/`^` — both sides the same integer type.

        The same rule arithmetic follows (M17): two *different* sized
        types never implicitly mix, and a sized type never silently
        becomes the unsized `Int`. A bit pattern's width is the whole
        point of it, so widening one behind the programmer's back is
        exactly the operation that must not happen quietly."""
        if either_any:
            return AnyType()
        self._require_bit_operand(op, left, "left")
        self._require_bit_operand(op, right, "right")
        if left != right:
            raise self._error(
                f"operator '{op}' expects both sides to be the same integer type, "
                f"got {left} and {right} — a bit pattern's width is part of its "
                f"meaning, so it is never widened implicitly"
            )
        return left

    def _require_bit_operand(self, op: str, t: Type, side: str, what: str = "an integer") -> None:
        if isinstance(t, (IntType, SizedIntType)):
            return
        if isinstance(t, BoolType):
            # The single most likely mistake, so it gets its own answer
            # rather than "expects an integer".
            logical = {"&": "&&", "|": "||"}.get(op)
            hint = (
                f" — for logical 'and'/'or' on Bool, use '{logical}'"
                if logical is not None
                else ""
            )
            raise self._error(f"operator '{op}' expects {what}, got Bool{hint}")
        if isinstance(t, FloatType):
            raise self._error(
                f"operator '{op}' expects {what} on the {side}, got Float — a Float "
                f"has no bit pattern Omni will let you take apart; convert to an "
                f"integer first"
            )
        raise self._error(f"operator '{op}' expects {what} on the {side}, got {t}")

    def _synth_BinaryExpr(self, expr: ast.BinaryExpr, env: TypeEnv) -> Type:
        op = expr.op

        if op in ("&&", "||"):
            left = self._synth(expr.left, env)
            right = self._synth(expr.right, env)
            if not isinstance(left, (BoolType, AnyType)):
                raise self._error(f"operator '{op}' expects Bool on the left, got {left}")
            if not isinstance(right, (BoolType, AnyType)):
                raise self._error(f"operator '{op}' expects Bool on the right, got {right}")
            return BoolType()

        left = self._synth(expr.left, env)
        right = self._synth(expr.right, env)
        either_any = isinstance(left, AnyType) or isinstance(right, AnyType)
        if op in _ARITH_OPS or op in _BITWISE_OPS or op == "+":
            # A literal adopts the other side's width before any of the
            # rules below look at the pair. Not for the shifts: there
            # the count is a count, and not for comparisons, which are
            # already lenient about mixing a sized value with `Int`.
            left, right = self._adopt_sized(expr.left, expr.right, left, right)

        if op == "+":
            if isinstance(left, StringType) or isinstance(right, StringType):
                if either_any:
                    return AnyType()
                if isinstance(left, StringType) and isinstance(right, StringType):
                    return StringType()
                raise self._error(f"cannot add {left} and {right} — convert one side to String first")
            result = numeric_result(left, right)
            if result is None:
                if either_any:
                    return AnyType()
                raise self._error(f"cannot add {left} and {right}")
            return result

        if op in _BITWISE_OPS:
            return self._bitwise_result(op, left, right, either_any)

        if op in _SHIFT_OPS:
            # The value keeps its own type; the count may be any integer.
            # `x << 1` should not force the literal `1` to be a UInt8
            # just because `x` is — a count is a count.
            if either_any:
                return AnyType()
            self._require_bit_operand(op, left, "left")
            self._require_bit_operand(op, right, "right", what="a shift count")
            return left

        if op in _ARITH_OPS:
            result = numeric_result(left, right)
            if result is None:
                if either_any:
                    return AnyType()
                raise self._error(f"operator '{op}' expects numbers, got {left} and {right}")
            return result

        if op in _EQUALITY_OPS:
            left, right = self._adopt_none(expr.left, expr.right, left, right)
            # M17 — same leniency as the ordered comparisons below: a
            # sized int compared against the ordinary unsized Int (e.g.
            # `x == 0`) is fine; two *different* sized types aren't.
            sized_ok = (isinstance(left, SizedIntType) or isinstance(right, SizedIntType)) and (
                isinstance(left, IntType) or isinstance(right, IntType)
            )
            comparable = left == right or (is_numeric(left) and is_numeric(right)) or sized_ok or either_any
            if not comparable:
                raise self._error(f"cannot compare {left} and {right} — they're different types")
            return BoolType()

        if op == "in":
            if either_any:
                return BoolType()
            if isinstance(right, ArrayType):
                if not assignable(right.element, left):
                    raise self._error(
                        f"'in' left side ({left}) doesn't match the Array's element type {right.element}"
                    )
                return BoolType()
            if isinstance(right, MapType):
                if not assignable(right.key, left):
                    raise self._error(
                        f"'in' left side ({left}) doesn't match the Map's key type {right.key}"
                    )
                return BoolType()
            if isinstance(right, StringType):
                if not isinstance(left, StringType):
                    raise self._error(f"'in' expects a String on the left when testing membership in a String, got {left}")
                return BoolType()
            raise self._error(f"'in' expects an Array, Map, or String on the right, got {right}")

        if op in _COMPARISON_OPS:
            if isinstance(left, StringType) and isinstance(right, StringType):
                # Lexicographic ordering, by code unit. The runtime has
                # always been able to do this — the interpreter's
                # comparison table is Python's own `<`, and the native
                # backend already calls `strcmp` for `==` — so this was
                # a hole in the *checker* rather than a missing feature,
                # and sorting an Array<String> is too ordinary a thing to
                # want for it to stay one.
                return BoolType()
            if isinstance(left, SizedIntType) or isinstance(right, SizedIntType):
                # M17 — unlike arithmetic (where the result type would be
                # ambiguous between two different sized types), a
                # comparison always produces Bool regardless of operand
                # types, so a sized int comparing against the *ordinary*
                # unsized Int (e.g. `x < 0`, a bare literal) is allowed —
                # same leniency assignable() already gives that pair.
                # Two *different* sized types still can't compare.
                ok = (
                    left == right
                    or isinstance(left, IntType)
                    or isinstance(right, IntType)
                    or either_any
                )
                if not ok:
                    raise self._error(
                        f"operator '{op}' expects matching sized-integer types, got {left} and {right}"
                    )
                return BoolType()
            if not ((is_numeric(left) and is_numeric(right)) or either_any):
                raise self._error(f"operator '{op}' expects numbers, got {left} and {right}")
            return BoolType()

        raise self._error(f"unknown operator '{op}'")  # pragma: no cover - parser guards this

    def _synth_AssignExpr(self, expr: ast.AssignExpr, env: TypeEnv) -> Type:
        value_type = self._synth(expr.value, env)

        if isinstance(expr.target, ast.Identifier):
            entry = env.lookup(expr.target.name)
            if entry is None:
                raise self._error(f"undefined variable '{expr.target.name}'")
            target_type, mutable = entry
            if not mutable:
                defining = env.env_defining(expr.target.name)
                reason = self._immutable_reason.get(
                    (id(defining), expr.target.name)
                ) if defining is not None else None
                raise self._error(
                    reason
                    if reason is not None
                    else f"cannot assign to '{expr.target.name}' — it was declared with 'let' "
                    f"(use 'var' instead if it needs to change)"
                )
            if self._purity_boundary is not None:
                defining_env = env.env_defining(expr.target.name)
                if defining_env is not None and not defining_env.is_descendant_of(self._purity_boundary):
                    raise self._error(
                        f"compute(pure) function cannot mutate '{expr.target.name}' — "
                        f"it's captured from an outer scope"
                    )
            if not assignable(target_type, value_type):
                raise self._error(
                    f"cannot assign a {value_type} value to '{expr.target.name}' (declared as {target_type})"
                )
            # D2 — an assignment target is looked up rather than
            # synthesized, so it would otherwise be the one expression
            # position the type table has no entry for. The IR lowering
            # needs the *declared* type here, not the value's: `var x:
            # Float = 0.0; x = 1` assigns an Int expression to a Float
            # slot, and it is the slot's type that decides the store.
            self._record(expr.target, target_type)
            return value_type

        if isinstance(expr.target, ast.IndexExpr):
            container_type = self._synth(expr.target.object, env)
            index_type = self._synth(expr.target.index, env)
            if isinstance(container_type, ArrayType):
                if not isinstance(index_type, (IntType, AnyType)):
                    raise self._error(f"Array index must be an Int, got {index_type}")
                if not assignable(container_type.element, value_type):
                    raise self._error(f"cannot assign a {value_type} value into {container_type}")
            elif isinstance(container_type, MapType):
                if not assignable(container_type.key, index_type):
                    raise self._error(f"Map key must be {container_type.key}, got {index_type}")
                if not assignable(container_type.value, value_type):
                    raise self._error(f"cannot assign a {value_type} value into {container_type}")
            elif not isinstance(container_type, AnyType):
                raise self._error(f"{container_type} is not indexable")
            # The element/value type the slot holds — again the target's
            # own type, not the assigned value's.
            if isinstance(container_type, ArrayType):
                self._record(expr.target, container_type.element)
            elif isinstance(container_type, MapType):
                self._record(expr.target, container_type.value)
            return value_type

        if isinstance(expr.target, ast.MemberExpr):
            obj_type = self._synth(expr.target.object, env)
            if isinstance(obj_type, ClassTypeRef):
                if expr.target.name not in self.class_fields.get(obj_type.name, {}):
                    raise self._error(f"'{obj_type.name}' has no field '{expr.target.name}'")
                self._check_field_store_target(expr.target, obj_type, env)
                field_type = self._member_type(obj_type, expr.target.name)
                if not assignable(field_type, value_type):
                    raise self._error(
                        f"cannot assign a {value_type} value to field '{expr.target.name}' "
                        f"(declared as {field_type})"
                    )
                self._record(expr.target, field_type)
            elif not isinstance(obj_type, AnyType):
                raise self._error(f"cannot assign a field on a {obj_type} value")
            return value_type

        raise self._error("invalid assignment target")  # pragma: no cover - parser guards this

    def _synth_ArrayLiteral(self, expr: ast.ArrayLiteral, env: TypeEnv) -> Type:
        if not expr.elements:
            return ArrayType(AnyType())
        element_types = [self._synth(e, env) for e in expr.elements]
        return ArrayType(self._unify_all(element_types, "array elements"))

    def _synth_MapLiteral(self, expr: ast.MapLiteral, env: TypeEnv) -> Type:
        if not expr.pairs:
            return MapType(AnyType(), AnyType())
        key_types = [self._synth(k, env) for k, _ in expr.pairs]
        value_types = [self._synth(v, env) for _, v in expr.pairs]
        return MapType(
            self._unify_all(key_types, "map keys"),
            self._unify_all(value_types, "map values"),
        )

    def _synth_with_expected(self, expr: ast.Expr, env: TypeEnv, expected: Type | None) -> Type:
        """Bidirectional entry point for the handful of expression
        positions that already know a target type before synthesizing
        their value: a `let`/`var` type annotation, a `return`'s
        declared return type, a call argument's declared parameter
        type, a class-literal field's declared type (see the call
        sites of this method). Only Array/Map literals actually use
        `expected` — every other expression kind, and an Array/Map
        literal whose `expected` isn't a matching *fully concrete*
        container type (e.g. `expected` is `None`, `AnyType`, or still
        contains an unbound generic `TypeVar` — `_contains_type_var`
        guards exactly this: `assignable()` has no case for a bare
        `TypeVar`, so checking a literal's elements against one
        directly would raise, where the existing bottom-up synthesis +
        `_unify_type_var` machinery at the call site already handles
        binding `T` correctly), falls straight through to the ordinary
        bottom-up `_synth`. Deliberately doesn't touch `_synth`'s own
        generic dispatch table (used by all ~44 expression kinds) —
        this closes the "container-literal synthesis isn't
        bidirectional" gap (see ADR #19) as a small, additive entry
        point instead of a change to that shared, most-traveled path."""
        if isinstance(expected, SizedIntType):
            # M39 — every position that can put a literal in a sized-int
            # slot goes through here (see the docstring's list), and a
            # `UInt64` literal is legitimately larger than `Int`'s
            # maximum. `_check_literal_fits_sized_int` owns the range for
            # these, and knows which range to name.
            self._exempt_literal(expr, None)
        if isinstance(expr, ast.FunctionExpr) and isinstance(expected, FunctionType):
            # M35 — a closure whose parameter/return types can be read off
            # the expected function type, so `f: (Int) -> Int = def (x) { ... }`
            # and a callback argument need no annotations spelled out.
            return self._record(expr, self._type_function_expr(expr, env, expected))
        if expected is not None and not self._contains_type_var(expected):
            # Recorded here too: these two are the only paths that
            # produce a type without going through `_synth`.
            if isinstance(expr, ast.ArrayLiteral) and isinstance(expected, ArrayType):
                return self._record(expr, self._synth_ArrayLiteral_expected(expr, env, expected))
            if isinstance(expr, ast.MapLiteral) and isinstance(expected, MapType):
                return self._record(expr, self._synth_MapLiteral_expected(expr, env, expected))
            if isinstance(expr, ast.ClassLiteral) and isinstance(expected, ClassTypeRef):
                # A *generic* class literal needs the expectation for
                # the same reason an Array literal does, one level
                # further in: `Bag { items: [] }` has nothing in the
                # literal to bind `T` from. See `_synth_ClassLiteral`.
                return self._record(
                    expr, self._synth_ClassLiteral(expr, env, expected)
                )
        return self._synth(expr, env)

    def _contains_type_var(self, type_: Type) -> bool:
        """Mirrors `substitute()`'s recursive structure (types.py), but
        detects rather than replaces — an unbound generic parameter
        anywhere inside `type_` means it isn't concrete enough for
        `_synth_with_expected`'s bidirectional checking (see there)."""
        if isinstance(type_, TypeVar):
            return True
        if isinstance(type_, ArrayType):
            return self._contains_type_var(type_.element)
        if isinstance(type_, MapType):
            return self._contains_type_var(type_.key) or self._contains_type_var(type_.value)
        if isinstance(type_, ResultType):
            return self._contains_type_var(type_.ok) or self._contains_type_var(type_.err)
        if isinstance(type_, OptionType):
            return self._contains_type_var(type_.some)
        if isinstance(type_, TaskType):
            return self._contains_type_var(type_.inner)
        if isinstance(type_, ClassTypeRef):
            return any(self._contains_type_var(a) for a in type_.type_args)
        if isinstance(type_, FunctionType):
            return any(self._contains_type_var(p) for p in type_.params) or self._contains_type_var(type_.ret)
        return False

    def _synth_ArrayLiteral_expected(self, expr: ast.ArrayLiteral, env: TypeEnv, expected: ArrayType) -> Type:
        if not expr.elements:
            return expected
        for e in expr.elements:
            element_type = self._synth_with_expected(e, env, expected.element)
            if not assignable(expected.element, element_type):
                raise self._error(f"array elements must all be {expected.element} — found {element_type}")
        return expected

    def _synth_MapLiteral_expected(self, expr: ast.MapLiteral, env: TypeEnv, expected: MapType) -> Type:
        if not expr.pairs:
            return expected
        for k, v in expr.pairs:
            key_type = self._synth_with_expected(k, env, expected.key)
            if not assignable(expected.key, key_type):
                raise self._error(f"map keys must all be {expected.key} — found {key_type}")
            value_type = self._synth_with_expected(v, env, expected.value)
            if not assignable(expected.value, value_type):
                raise self._error(f"map values must all be {expected.value} — found {value_type}")
        return expected

    def _unify_all(self, types_: list[Type], what: str) -> Type:
        result = types_[0]
        for t in types_[1:]:
            if isinstance(result, AnyType):
                result = t
                continue
            if isinstance(t, AnyType) or result == t:
                continue
            if is_numeric(result) and is_numeric(t):
                if isinstance(t, FloatType):
                    result = FloatType()
                continue
            raise self._error(f"{what} must all have the same type — found {result} and {t}")
        return result

    # -- generics: inference & bound checking (M6b) ------------------------
    # See spec/03-types-and-inference.md. Type erasure at runtime — this is
    # all the "real work" generics need; the interpreter needs no changes.

    def _unify_type_var(
        self, expected: Type, actual: Type, bindings: dict[str, Type], label: str, context: str
    ) -> None:
        """Walk `expected` (which may contain TypeVars) against `actual`
        (always concrete), recording/checking bindings as it goes. Doesn't
        itself raise on a structural mismatch (e.g. Array<T> vs Int) —
        that's caught afterward by the caller's own `assignable()` check
        against the substituted type; this only raises when the *same*
        type var is bound to two genuinely incompatible types."""
        if isinstance(expected, TypeVar):
            if expected.name in bindings:
                prior = bindings[expected.name]
                if assignable(prior, actual):
                    return
                if assignable(actual, prior):
                    bindings[expected.name] = actual  # widen, e.g. Int seen first, Float second
                    return
                raise self._error(
                    f"{context}: expected {expected.name} to be {prior} (inferred earlier), "
                    f"but {label} is {actual}"
                )
            bindings[expected.name] = actual
            return
        if isinstance(expected, ArrayType) and isinstance(actual, ArrayType):
            self._unify_type_var(expected.element, actual.element, bindings, label, context)
        elif isinstance(expected, MapType) and isinstance(actual, MapType):
            self._unify_type_var(expected.key, actual.key, bindings, label, context)
            self._unify_type_var(expected.value, actual.value, bindings, label, context)
        elif isinstance(expected, OptionType) and isinstance(actual, OptionType):
            self._unify_type_var(expected.some, actual.some, bindings, label, context)
        elif isinstance(expected, ResultType) and isinstance(actual, ResultType):
            self._unify_type_var(expected.ok, actual.ok, bindings, label, context)
            self._unify_type_var(expected.err, actual.err, bindings, label, context)
        elif isinstance(expected, TaskType) and isinstance(actual, TaskType):
            self._unify_type_var(expected.inner, actual.inner, bindings, label, context)
        elif (
            isinstance(expected, ClassTypeRef)
            and isinstance(actual, ClassTypeRef)
            and expected.name == actual.name
        ):
            for e, a in zip(expected.type_args, actual.type_args):
                self._unify_type_var(e, a, bindings, label, context)
        elif isinstance(expected, FunctionType) and isinstance(actual, FunctionType):
            # Found missing while stress-testing generic higher-order
            # functions: a callback parameter typed `(T) -> U` needs its
            # own params/return unified against the actual function
            # passed in, the same as every other TypeVar-bearing
            # container shape above — without this, `map_array(nums,
            # double)` silently left `U` unbound (defaulting to `Any`)
            # instead of inferring `Int`.
            for e, a in zip(expected.params, actual.params):
                self._unify_type_var(e, a, bindings, label, context)
            self._unify_type_var(expected.ret, actual.ret, bindings, label, context)
        # else: not a type-var-bearing shape, or a structural mismatch —
        # nothing to bind; the caller's assignable() check reports it.

    def _check_type_var_bounds(
        self, type_params: tuple[ast.TypeParam, ...], bindings: dict[str, Type], context: str
    ) -> None:
        """Best-effort bound check: only enforced when a type param was
        bound to a class-typed argument (traits are class-only today, see
        spec/03's scope cuts — a scalar type satisfying a bound isn't
        checked, and an unbound/erased type param is skipped, not flagged)."""
        for tp in type_params:
            if tp.bound is None:
                continue
            bound_type = bindings.get(tp.name)
            if bound_type is None or isinstance(bound_type, AnyType):
                continue
            if isinstance(bound_type, ClassTypeRef):
                class_def = self.classes.get(bound_type.name)
                if class_def is not None and class_def.trait_name == tp.bound:
                    continue
                raise self._error(
                    f"{context}: {tp.name} is bound to '{tp.bound}', but {bound_type} doesn't conform to it"
                )

    def _synth_IndexExpr(self, expr: ast.IndexExpr, env: TypeEnv) -> Type:
        container_type = self._synth(expr.object, env)
        index_type = self._synth(expr.index, env)
        if isinstance(container_type, ArrayType):
            if not isinstance(index_type, (IntType, AnyType)):
                raise self._error(f"Array index must be an Int, got {index_type}")
            return container_type.element
        if isinstance(container_type, MapType):
            if not assignable(container_type.key, index_type) and not assignable(index_type, container_type.key):
                raise self._error(f"Map key must be {container_type.key}, got {index_type}")
            return container_type.value
        if isinstance(container_type, StringType):
            if not isinstance(index_type, (IntType, AnyType)):
                raise self._error(f"String index must be an Int, got {index_type}")
            return StringType()
        if isinstance(container_type, AnyType):
            return AnyType()
        raise self._error(f"{container_type} is not indexable")

    def _synth_RangeExpr(self, expr: ast.RangeExpr, env: TypeEnv) -> Type:
        start_type = self._synth(expr.start, env)
        end_type = self._synth(expr.end, env)
        if not isinstance(start_type, (IntType, AnyType)):
            raise self._error(f"range start must be an Int, got {start_type}")
        if not isinstance(end_type, (IntType, AnyType)):
            raise self._error(f"range end must be an Int, got {end_type}")
        return RangeType()

    def _synth_ClassLiteral(
        self,
        expr: ast.ClassLiteral,
        env: TypeEnv,
        expected: Type | None = None,
    ) -> Type:
        """A class literal's type, inferring a generic class's arguments
        from the field values.

        `expected` is used for **one** thing: pre-binding the class's
        type parameters so that each field's declared type is concrete
        before the field's value is synthesized. That is what makes

            let b: Bag<Int> = Bag { items: [] }

        work. Bottom-up, `items`'s declared type is `Array<T>`, which
        contains an unbound parameter, so `_synth_with_expected` passes
        the empty literal nothing and it synthesizes as `Array<Any>` --
        binding `T = Any` and producing a `Bag$Any` where a `Bag$Int`
        was asked for. The reference interpreter does not care, because
        it is untyped at runtime; the native backend refuses. A
        two-runtime divergence on about the most ordinary line of code
        there is.

        It only has to reach the field *expectations*: once `items` is
        checked against `Array<Int>` and comes back as `Array<Int>`, the
        existing `_unify_type_var` pass below arrives at `T = Int` by
        itself. So the bottom-up machinery is untouched and this adds no
        second source of truth for the bindings -- it only stops the
        bottom-up pass from being asked a question that has no answer.
        """
        if expr.class_name not in self.class_fields:
            raise self._error(f"unknown class '{expr.class_name}'")
        # M22 — a class with a constructor, or any private field, has
        # exactly one construction path from outside it: `__init__`
        # (or, for private-field-only classes with no `__init__` at all,
        # none from outside — see docs/decisions.md's ADR). Literal
        # syntax stays available *inside* the class's own methods either
        # way (used by `__init__` itself, or a private-field class with
        # no constructor that only ever builds itself internally).
        if self._current_class != expr.class_name:
            if expr.class_name in self.class_init:
                raise self._error(
                    f"'{expr.class_name}' has a constructor — use '{expr.class_name}(...)' instead of a literal"
                )
            if self.class_field_privacy.get(expr.class_name):
                private_names = ", ".join(sorted(self.class_field_privacy[expr.class_name]))
                raise self._error(
                    f"cannot construct '{expr.class_name}' with a literal from here — "
                    f"private field(s): {private_names}"
                )
        fields = self.class_fields[expr.class_name]

        # Only a *concrete* argument pre-binds. An `AnyType` argument is
        # what the expected type carries when inference already failed
        # somewhere, so taking it here would spread that rather than fix
        # it, and would change what a `Bag<Any>` annotation means today.
        prebound: dict[str, Type] = {}
        params = self.class_type_params.get(expr.class_name, ())
        if (
            isinstance(expected, ClassTypeRef)
            and expected.name == expr.class_name
            and params
            and len(expected.type_args) == len(params)
        ):
            prebound = {
                param.name: arg
                for param, arg in zip(params, expected.type_args)
                if not isinstance(arg, AnyType)
            }

        provided: dict[str, Type] = {}
        for field_name, value_expr in expr.fields:
            want = fields.get(field_name)
            if want is not None and prebound:
                want = substitute(want, prebound)
            provided[field_name] = self._synth_with_expected(value_expr, env, want)

        expected_names = set(fields)
        provided_names = set(provided)
        missing = expected_names - provided_names
        if missing:
            raise self._error(
                f"missing field(s) {', '.join(sorted(missing))} in class literal for '{expr.class_name}'"
            )
        extra = provided_names - expected_names
        if extra:
            raise self._error(f"unknown field(s) {', '.join(sorted(extra))} for class '{expr.class_name}'")

        # M6b: infer the class's type args from the provided field values
        # (the same mechanism used for a generic function call's
        # arguments, just keyed by field name instead of position).
        type_params = self.class_type_params.get(expr.class_name, ())
        context = f"class literal for '{expr.class_name}'"
        bindings: dict[str, Type] = {}
        for field_name, value_type in provided.items():
            self._unify_type_var(fields[field_name], value_type, bindings, f"field '{field_name}'", context)

        for field_name, value_type in provided.items():
            expected_type = substitute(fields[field_name], bindings)
            if not assignable(expected_type, value_type):
                raise self._error(
                    f"field '{field_name}' expects {expected_type}, got {value_type}"
                )

        if type_params:
            self._check_type_var_bounds(type_params, bindings, context)
            return ClassTypeRef(expr.class_name, tuple(bindings.get(tp.name, AnyType()) for tp in type_params))
        return ClassTypeRef(expr.class_name)

    def _synth_MemberExpr(self, expr: ast.MemberExpr, env: TypeEnv) -> Type:
        obj_type = self._synth(expr.object, env)
        if isinstance(obj_type, ClassTypeRef):
            self._check_mutating_receiver(expr, obj_type, env)
            return self._member_type(obj_type, expr.name)
        if isinstance(obj_type, TypeVar):
            return self._bounded_type_var_member(obj_type, expr.name)
        if isinstance(obj_type, AnyType):
            return AnyType()
        raise self._error(f"cannot access '.{expr.name}' on a {obj_type} value")

    def _check_mutating_receiver(
        self, expr: ast.MemberExpr, obj_type: ClassTypeRef, env: TypeEnv
    ) -> None:
        """M2 — reaching a `mutating` method needs a mutable receiver.

        Dormant: `class_is_ref` says True for everything until a
        declaration becomes a value type, and on a `ref class` every
        handle already reaches a shared mutable object.

        Checked at member *access* rather than at the call, so that
        taking a mutating method off an immutable receiver is rejected
        too — the value would be a bound method that writes a copy
        nobody can see. See docs/value-types.md's M2.
        """
        if self.class_is_ref.get(obj_type.name, True):
            return
        if expr.name not in self.class_method_mutating.get(obj_type.name, ()):
            return
        reason = self._immutable_receiver_reason(expr.object, env)
        if reason is not None:
            raise self._error(
                f"'{obj_type.name}.{expr.name}' is 'mutating', so it needs a "
                f"mutable receiver, but {reason}"
            )

    def _member_type(self, obj_type: ClassTypeRef, name: str) -> Type:
        """Field/method lookup for a (possibly generic) class type,
        substituting the receiver's concrete type_args in — e.g. on a
        `Box<Int>` receiver, a field declared as `T` resolves to `Int`
        here, not the symbolic TypeVar it's stored as in class_fields.

        M22 — the single chokepoint every field/method access already
        flows through (reads, assignment targets, and `.?` optional
        chaining alike), so it's also the one place privacy needs
        enforcing: private + accessed from outside this class's own
        method bodies (`self._current_class`) is a clear compile error.
        The boundary is "this class," not "this instance" — a method
        comparing `self.x` to `other.x` (both this same class) can read
        `other`'s private fields too, matching Java."""
        type_params = self.class_type_params.get(obj_type.name, ())
        bindings = {tp.name: ta for tp, ta in zip(type_params, obj_type.type_args)}
        fields = self.class_fields.get(obj_type.name, {})
        if name in fields:
            if name in self.class_field_privacy.get(obj_type.name, ()) and self._current_class != obj_type.name:
                raise self._error(f"'{name}' is a private field of '{obj_type.name}' — cannot access it from here")
            return substitute(fields[name], bindings)
        methods = self.class_methods.get(obj_type.name, {})
        if name in methods:
            if name in self.class_method_privacy.get(obj_type.name, ()) and self._current_class != obj_type.name:
                raise self._error(f"'{name}' is a private method of '{obj_type.name}' — cannot call it from here")
            return substitute(methods[name], bindings)
        raise self._error(f"'{obj_type.name}' has no field or method '{name}'")

    def _bounded_type_var_member(self, obj_type: TypeVar, name: str) -> Type:
        """`.member` access on a value of generic type `T` — only valid
        when `T` carries a trait bound, and only for methods that bound
        trait actually declares (see spec/03: this is what makes
        `def show<T: Displayable>(x: T) { print(x.describe()) }` work)."""
        tp = self._current_type_params.get(obj_type.name)
        if tp is None or tp.bound is None:
            raise self._error(f"cannot access '.{name}' on {obj_type} — it has no trait bound")
        trait_def = self.traits.get(tp.bound)
        if trait_def is not None:
            for m in trait_def.methods:
                if m.name == name:
                    return self._function_type(m)
        raise self._error(f"'{obj_type}' (bound to '{tp.bound}') has no method '{name}'")

    def _synth_TryExpr(self, expr: ast.TryExpr, env: TypeEnv) -> Type:
        inner_type = self._synth(expr.expr, env)
        if isinstance(inner_type, AnyType):
            return AnyType()
        if not isinstance(inner_type, ResultType):
            raise self._error(f"'?' can only be used on a Result value, got {inner_type}")

        expected = self._current_expected_return
        if isinstance(expected, ResultType):
            if not assignable(expected.err, inner_type.err):
                raise self._error(
                    f"'?' propagates {inner_type.err}, but the enclosing function returns "
                    f"Result<{expected.ok}, {expected.err}>"
                )
        elif not isinstance(expected, AnyType):
            raise self._error(
                f"'?' can only be used in a function that returns a Result, "
                f"but this function returns {expected}"
            )
        return inner_type.ok

    def _synth_AwaitExpr(self, expr: ast.AwaitExpr, env: TypeEnv) -> Type:
        if not self._is_async_context:
            raise self._error("'await' can only be used inside an async function")
        inner_type = self._synth(expr.expr, env)
        if isinstance(inner_type, AnyType):
            return AnyType()
        if isinstance(inner_type, TaskType):
            return inner_type.inner
        raise self._error(f"'await' can only be used on an async call or a spawned task, got {inner_type}")

    def _synth_SpawnExpr(self, expr: ast.SpawnExpr, env: TypeEnv) -> Type:
        if not self._is_async_context:
            raise self._error("'spawn' can only be used inside an async function")
        if not isinstance(expr.expr, ast.CallExpr):
            raise self._error("'spawn' can only be used directly on a function call")
        call_type = self._synth(expr.expr, env)
        if isinstance(call_type, AnyType):
            return AnyType()
        if not isinstance(call_type, TaskType):
            raise self._error("'spawn' can only be used on a call to an async function")
        return call_type

    def _synth_InterpolatedStringExpr(self, expr: ast.InterpolatedStringExpr, env: TypeEnv) -> Type:
        for part in expr.parts:
            self._synth(part, env)  # any well-typed value can be interpolated (auto-stringified)
        return StringType()

    def _synth_OptionalChainExpr(self, expr: ast.OptionalChainExpr, env: TypeEnv) -> Type:
        obj_type = self._synth(expr.object, env)
        if isinstance(obj_type, AnyType):
            return AnyType()
        if not isinstance(obj_type, OptionType):
            raise self._error(f"'.?' can only be used on an Option value, got {obj_type}")
        inner = obj_type.some
        if isinstance(inner, AnyType):
            return OptionType(AnyType())
        if isinstance(inner, ClassTypeRef):
            return OptionType(self._member_type(inner, expr.name))
        raise self._error(f"cannot access '.{expr.name}' on a {inner} value")

    def _synth_NilCoalesceExpr(self, expr: ast.NilCoalesceExpr, env: TypeEnv) -> Type:
        left_type = self._synth(expr.left, env)
        right_type = self._synth(expr.right, env)
        if isinstance(left_type, AnyType):
            return right_type
        if not isinstance(left_type, OptionType):
            raise self._error(f"'??' left side must be an Option value, got {left_type}")
        inner = left_type.some
        if not assignable(inner, right_type) and not assignable(right_type, inner):
            raise self._error(f"'??' fallback expects {inner}, got {right_type}")
        if is_numeric(inner) and is_numeric(right_type) and isinstance(right_type, FloatType):
            return FloatType()  # widen, matching _unify_all's numeric-widening rule
        return inner

    # -- stdlib builtins (M11) --------------------------------------------
    # Free functions, not dot-methods — see spec/09-standard-library.md for
    # why (MemberExpr is wired exclusively to class fields/methods today).
    # NativeFunction carries no declared FunctionType (same reason Ok/Err
    # are special-cased by name below), so each generic builtin gets its
    # own small synthesis rule here, dispatched via self._builtin_synth.

    def _require_arity(self, expr: ast.CallExpr, name: str, n: int) -> None:
        if len(expr.args) != n:
            raise self._error(f"'{name}' expects {n} argument(s), got {len(expr.args)}")

    # -- M34: numbers and Array ordering ----------------------------------

    def _synth_numeric_arg(self, expr: ast.CallExpr, env: TypeEnv, name: str, index: int) -> Type:
        actual = self._synth(expr.args[index], env)
        if isinstance(actual, AnyType) or is_numeric(actual):
            return actual
        raise self._error(f"'{name}' expects an Int or Float, got {actual}")

    def _synth_builtin_abs(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "abs", 1)
        actual = self._synth_numeric_arg(expr, env, "abs", 0)
        # `abs` preserves its argument's type rather than widening — an
        # `Int` in, an `Int` out — which is why it is not one of the
        # Float-only functions below.
        return FloatType() if isinstance(actual, FloatType) else IntType()

    def _synth_builtin_min_max(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        name = expr.callee.name  # type: ignore[union-attr]
        self._require_arity(expr, name, 2)
        left = self._synth_numeric_arg(expr, env, name, 0)
        right = self._synth_numeric_arg(expr, env, name, 1)
        # Mixed operands widen exactly as `+` does, through the same
        # function, so there is one rule for numeric promotion rather
        # than one for operators and another for builtins.
        if isinstance(left, AnyType) or isinstance(right, AnyType):
            return AnyType()
        return numeric_result(left, right)

    def _synth_builtin_wrapping(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """M41 — `wrapping_add(a, b)` and friends: both operands the same
        integer type, result that type, wrapping at its width.

        The same operand rule `&`/`|`/`^` follow, and for the same
        reason: the width *is* the modulus, so mixing widths would make
        the answer depend on a promotion the programmer never wrote."""
        name = expr.callee.name  # type: ignore[union-attr]
        self._require_arity(expr, name, 2)
        left = self._synth(expr.args[0], env)
        right = self._synth(expr.args[1], env)
        if isinstance(left, AnyType) or isinstance(right, AnyType):
            return AnyType()
        # A literal argument adopts the other one's width, exactly as it
        # does for `+` and `&` — `wrapping_mul(h, 0x100000001b3)` on a
        # `UInt64` hash is the whole point of the function.
        left, right = self._adopt_sized(expr.args[0], expr.args[1], left, right)
        for side, t in (("first", left), ("second", right)):
            if not isinstance(t, (IntType, SizedIntType)):
                raise self._error(
                    f"'{name}' expects an integer as its {side} argument, got {t}"
                )
        if left != right:
            raise self._error(
                f"'{name}' expects both arguments to be the same integer type, got "
                f"{left} and {right} — the width is the modulus, so mixing widths "
                f"would make the answer depend on a promotion you did not write"
            )
        return left

    def _synth_builtin_float_fn(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        name = expr.callee.name  # type: ignore[union-attr]
        arity = 2 if name == "pow" else 1
        self._require_arity(expr, name, arity)
        for index in range(arity):
            self._synth_numeric_arg(expr, env, name, index)
        return FloatType()

    def _synth_builtin_narrowing(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`floor`/`ceil`/`round` — Float in, **Int** out.

        Not `Float` out: `Float` never narrows to `Int` implicitly and
        Omni has no conversion function, so a `Float` result would leave
        the value unusable as an index, which is the reason to call
        `floor` at all. See spec/09.
        """
        name = expr.callee.name  # type: ignore[union-attr]
        self._require_arity(expr, name, 1)
        self._synth_numeric_arg(expr, env, name, 0)
        return IntType()

    def _synth_builtin_sort(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "sort", 1)
        actual = self._synth(expr.args[0], env)
        if isinstance(actual, AnyType):
            return NoneType()
        if not isinstance(actual, ArrayType):
            raise self._error(f"'sort' expects an Array, got {actual}")
        element = actual.element
        if not isinstance(element, (IntType, FloatType, StringType, AnyType)):
            raise self._error(
                f"'sort' has no built-in ordering for {element} — use "
                f"`sort_with(arr, less)` and say how two of them compare"
            )
        return NoneType()

    def _synth_builtin_reverse(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "reverse", 1)
        actual = self._synth(expr.args[0], env)
        if not isinstance(actual, (ArrayType, AnyType)):
            raise self._error(f"'reverse' expects an Array, got {actual}")
        return NoneType()

    def _synth_simple_builtin(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """Every builtin with a fixed signature, off one table.

        `AnyType` is accepted wherever a concrete type is expected, the
        same latitude every other builtin here gives it: it is the
        checker's "I could not work this out" answer, and rejecting it
        would turn an inference gap into a spurious type error.
        """
        name = expr.callee.name  # type: ignore[union-attr]
        params, result = _SIMPLE_BUILTIN_SIGNATURES[name]
        self._require_arity(expr, name, len(params))
        for position, (arg, expected) in enumerate(zip(expr.args, params)):
            actual = self._synth(arg, env)
            if expected is None or isinstance(actual, AnyType):
                continue
            wanted = expected()
            if not assignable(actual, wanted):
                where = "" if len(params) == 1 else f" for argument {position + 1}"
                raise self._error(f"'{name}' expects a {wanted}{where}, got {actual}")
        return result()

    def _synth_builtin_push(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "push", 2)
        arr_t = self._synth(expr.args[0], env)
        val_t = self._synth(expr.args[1], env)
        if isinstance(arr_t, AnyType):
            return NoneType()
        if not isinstance(arr_t, ArrayType):
            raise self._error(f"'push' argument 1 expects an Array, got {arr_t}")
        if not assignable(arr_t.element, val_t):
            raise self._error(f"'push' argument 2 expects {arr_t.element} (the Array's element type), got {val_t}")
        return NoneType()

    def _synth_builtin_pop(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "pop", 1)
        arr_t = self._synth(expr.args[0], env)
        if isinstance(arr_t, AnyType):
            return AnyType()
        if not isinstance(arr_t, ArrayType):
            raise self._error(f"'pop' expects an Array, got {arr_t}")
        return arr_t.element

    def _synth_builtin_len(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "len", 1)
        t = self._synth(expr.args[0], env)
        if isinstance(t, (ArrayType, MapType, StringType, AnyType)):
            return IntType()
        raise self._error(f"'len' expects an Array, Map, or String, got {t}")

    def _synth_builtin_keys(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "keys", 1)
        t = self._synth(expr.args[0], env)
        if isinstance(t, AnyType):
            return ArrayType(AnyType())
        if not isinstance(t, MapType):
            raise self._error(f"'keys' expects a Map, got {t}")
        return ArrayType(t.key)

    def _synth_builtin_values(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "values", 1)
        t = self._synth(expr.args[0], env)
        if isinstance(t, AnyType):
            return ArrayType(AnyType())
        if not isinstance(t, MapType):
            raise self._error(f"'values' expects a Map, got {t}")
        return ArrayType(t.value)

    def _synth_builtin_has(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "has", 2)
        map_t = self._synth(expr.args[0], env)
        self._synth(expr.args[1], env)
        if not isinstance(map_t, (MapType, AnyType)):
            raise self._error(f"'has' expects a Map, got {map_t}")
        return BoolType()

    def _synth_builtin_remove(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "remove", 2)
        map_t = self._synth(expr.args[0], env)
        self._synth(expr.args[1], env)
        if not isinstance(map_t, (MapType, AnyType)):
            raise self._error(f"'remove' expects a Map, got {map_t}")
        return NoneType()

    def _synth_builtin_assert(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "assert", 2)
        cond_t = self._synth(expr.args[0], env)
        self._synth(expr.args[1], env)
        if not isinstance(cond_t, (BoolType, AnyType)):
            raise self._error(f"'assert' expects a Bool condition, got {cond_t}")
        return NoneType()

    def _synth_builtin_panic(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "panic", 1)
        self._synth(expr.args[0], env)
        return AnyType()  # never returns normally — unifies with any expected type

    def _synth_builtin_exit(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        # M16 — like panic, never returns normally (unifies with any
        # expected type), but a *clean* stop with a real exit code
        # rather than an error — see ExitSignal in interpreter.py.
        self._require_arity(expr, "exit", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (IntType, AnyType)):
            raise self._error(f"'exit' expects an Int exit code, got {t}")
        return AnyType()

    def _synth_builtin_Some(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "Some", 1)
        return OptionType(self._synth(expr.args[0], env))

    def _synth_builtin_is_some(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "is_some", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (OptionType, AnyType)):
            raise self._error(f"'is_some' expects an Option value, got {t}")
        return BoolType()

    def _synth_builtin_is_none(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "is_none", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (OptionType, AnyType)):
            raise self._error(f"'is_none' expects an Option value, got {t}")
        return BoolType()

    def _synth_builtin_unwrap(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        # Works on both Option and Result — see builtins.py's _unwrap.
        self._require_arity(expr, "unwrap", 1)
        t = self._synth(expr.args[0], env)
        if isinstance(t, AnyType):
            return AnyType()
        if isinstance(t, OptionType):
            return t.some
        if isinstance(t, ResultType):
            return t.ok
        raise self._error(f"'unwrap' expects an Option or Result value, got {t}")

    def _synth_builtin_is_ok(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "is_ok", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (ResultType, AnyType)):
            raise self._error(f"'is_ok' expects a Result value, got {t}")
        return BoolType()

    def _synth_builtin_is_err(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "is_err", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (ResultType, AnyType)):
            raise self._error(f"'is_err' expects a Result value, got {t}")
        return BoolType()

    def _synth_builtin_unwrap_err(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "unwrap_err", 1)
        t = self._synth(expr.args[0], env)
        if isinstance(t, AnyType):
            return AnyType()
        if not isinstance(t, ResultType):
            raise self._error(f"'unwrap_err' expects a Result value, got {t}")
        return t.err

    def _synth_builtin_read_file(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "read_file", 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (StringType, AnyType)):
            raise self._error(f"'read_file' expects a String path, got {t}")
        return ResultType(StringType(), StringType())

    def _require_path(self, expr: ast.CallExpr, env: TypeEnv, who: str) -> None:
        self._require_arity(expr, who, 1)
        t = self._synth(expr.args[0], env)
        if not isinstance(t, (StringType, AnyType)):
            raise self._error(f"'{who}' expects a String path, got {t}")

    def _synth_builtin_path_predicate(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`exists` / `is_dir` — a `Bool`, not a `Result`.

        "It is not there" is the answer to both questions, not a failure
        to answer them.
        """
        self._require_path(expr, env, expr.callee.name)
        return BoolType()

    def _synth_builtin_file_size(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_path(expr, env, "file_size")
        return ResultType(IntType(), StringType())

    def _synth_builtin_mkdir(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_path(expr, env, "mkdir")
        return ResultType(BoolType(), StringType())

    def _synth_builtin_list_dir(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_path(expr, env, "list_dir")
        return ResultType(ArrayType(StringType()), StringType())

    def _synth_builtin_append_file(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "append_file", 2)
        path_t = self._synth(expr.args[0], env)
        contents_t = self._synth(expr.args[1], env)
        if not isinstance(path_t, (StringType, AnyType)):
            raise self._error(f"'append_file' expects a String path, got {path_t}")
        if not isinstance(contents_t, (StringType, AnyType)):
            raise self._error(
                f"'append_file' expects String contents, got {contents_t}"
            )
        return ResultType(BoolType(), StringType())

    def _synth_builtin_byte_at(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`byte_at(s, i) -> Int` — the byte value at an index."""
        self._require_arity(expr, "byte_at", 2)
        text = self._synth(expr.args[0], env)
        if not isinstance(text, (StringType, AnyType)):
            raise self._error(f"'byte_at' expects a String, got {text}")
        index = self._synth(expr.args[1], env)
        if not isinstance(index, (IntType, AnyType)):
            raise self._error(f"'byte_at' expects an Int index, got {index}")
        return IntType()

    def _synth_builtin_from_byte(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`from_byte(v) -> String` — a length-1 String holding byte `v`."""
        self._require_arity(expr, "from_byte", 1)
        value = self._synth(expr.args[0], env)
        if not isinstance(value, (IntType, AnyType)):
            raise self._error(f"'from_byte' expects an Int, got {value}")
        return StringType()

    def _synth_builtin_sort_with(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`sort_with(arr, less) -> None` — sorts in place.

        `less` is a **strictly-less predicate**, `(T, T) -> Bool`, not a
        three-way comparison and not a key function. One primitive, and
        the one that every other shape is written in terms of:
        descending is the arguments swapped, by-field is a field read in
        the body, and a key function is a closure over the key. A
        three-way `Int` result would be a second convention for the
        same thing, and a key function would need an ordering on the key
        type, which needs trait bounds Omni does not have yet.

        Returns `None`, like `sort`: it mutates the array it was given,
        and a function that both mutates and hands back the same object
        invites the belief that it did not mutate.
        """
        self._require_arity(expr, "sort_with", 2)
        array_t = self._synth(expr.args[0], env)
        if not isinstance(array_t, (ArrayType, AnyType)):
            raise self._error(f"'sort_with' expects an Array, got {array_t}")
        less_t = self._synth(expr.args[1], env)
        if isinstance(array_t, AnyType) or isinstance(less_t, AnyType):
            return NoneType()
        element = array_t.element
        if not isinstance(less_t, FunctionType):
            raise self._error(
                f"'sort_with' expects a comparator function as its second "
                f"argument, got {less_t}"
            )
        if len(less_t.params) != 2:
            raise self._error(
                f"'sort_with' expects a comparator taking 2 arguments, got "
                f"{len(less_t.params)}"
            )
        for param in less_t.params:
            if not assignable(param, element):
                raise self._error(
                    f"'sort_with' comparator takes {param}, but the Array holds "
                    f"{element}"
                )
        if not isinstance(less_t.ret, (BoolType, AnyType)):
            raise self._error(
                f"'sort_with' expects a comparator returning Bool — is this "
                f"element less than that one — got {less_t.ret}"
            )
        return NoneType()

    def _synth_builtin_read_line(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`read_line() -> Option<String>` — `none` is end of input.

        An `Option` rather than a `Result`: end of input is the ordinary
        way reading stops, not a failure, and making every caller unwrap
        an `Err` that only ever means "the terminal went away" would be
        the kind of ceremony this language is trying not to have. A real
        read error panics — see `builtins._stdin_text`.
        """
        self._require_arity(expr, "read_line", 0)
        return OptionType(StringType())

    def _synth_builtin_read_all(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "read_all", 0)
        return StringType()

    def _synth_builtin_write_file(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "write_file", 2)
        path_t = self._synth(expr.args[0], env)
        contents_t = self._synth(expr.args[1], env)
        if not isinstance(path_t, (StringType, AnyType)):
            raise self._error(f"'write_file' expects a String path, got {path_t}")
        if not isinstance(contents_t, (StringType, AnyType)):
            raise self._error(f"'write_file' expects String contents, got {contents_t}")
        return ResultType(NoneType(), StringType())

    def _synth_builtin_map(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "map", 2)
        arr_t = self._synth(expr.args[0], env)
        fn_t = self._synth(expr.args[1], env)
        if isinstance(arr_t, AnyType) or isinstance(fn_t, AnyType):
            return ArrayType(AnyType())
        if not isinstance(arr_t, ArrayType):
            raise self._error(f"'map' expects an Array, got {arr_t}")
        if not isinstance(fn_t, FunctionType) or len(fn_t.params) != 1:
            raise self._error("'map' expects a function taking exactly 1 argument")
        if not assignable(fn_t.params[0], arr_t.element):
            raise self._error(f"'map' callback expects {fn_t.params[0]}, but the Array holds {arr_t.element}")
        return ArrayType(fn_t.ret)

    def _synth_builtin_filter(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "filter", 2)
        arr_t = self._synth(expr.args[0], env)
        fn_t = self._synth(expr.args[1], env)
        if isinstance(arr_t, AnyType):
            return ArrayType(AnyType())
        if not isinstance(arr_t, ArrayType):
            raise self._error(f"'filter' expects an Array, got {arr_t}")
        if isinstance(fn_t, AnyType):
            return arr_t
        if not isinstance(fn_t, FunctionType) or len(fn_t.params) != 1:
            raise self._error("'filter' expects a function taking exactly 1 argument")
        if not isinstance(fn_t.ret, (BoolType, AnyType)):
            raise self._error(f"'filter' callback must return a Bool, got {fn_t.ret}")
        return arr_t

    def _synth_builtin_reduce(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        self._require_arity(expr, "reduce", 3)
        arr_t = self._synth(expr.args[0], env)
        fn_t = self._synth(expr.args[1], env)
        init_t = self._synth(expr.args[2], env)
        if not isinstance(arr_t, (ArrayType, AnyType)):
            raise self._error(f"'reduce' expects an Array, got {arr_t}")
        if isinstance(fn_t, FunctionType) and len(fn_t.params) != 2:
            raise self._error("'reduce' expects a function taking exactly 2 arguments (accumulator, item)")
        return init_t

    def _synth_constructor_call(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        """`Player(args...)` — resolves to `__init__`, positional-only
        (matching every other Omni call site; no named-argument calling
        convention exists anywhere else in the language). M22. Arguments
        are evaluated in the caller's own scope (`env`), same as any
        other call — only the callee itself is special-resolved here."""
        class_name = expr.callee.name  # type: ignore[union-attr]
        init_type = self.class_init.get(class_name)
        if init_type is None:
            raise self._error(
                f"'{class_name}' has no constructor — use '{class_name} {{ field: value, ... }}' instead"
            )
        if self.class_type_params.get(class_name):
            raise self._error(
                f"'{class_name}' is generic — __init__ on a generic class isn't supported yet"
            )
        if len(expr.args) != len(init_type.params):
            raise self._error(
                f"'{class_name}' constructor expects {len(init_type.params)} argument(s), got {len(expr.args)}"
            )
        for i, (arg_expr, param_type) in enumerate(zip(expr.args, init_type.params), start=1):
            arg_type = self._synth_with_expected(arg_expr, env, param_type)
            if not assignable(param_type, arg_type):
                raise self._error(
                    f"'{class_name}' constructor argument {i} expects {param_type}, got {arg_type}"
                )
        return ClassTypeRef(class_name)

    def _synth_CallExpr(self, expr: ast.CallExpr, env: TypeEnv) -> Type:
        if (
            isinstance(expr.callee, ast.Identifier)
            and expr.callee.name in self.classes
            and env.lookup(expr.callee.name) is None
        ):
            # M22 — `Player(...)` construction syntax, resolved here
            # rather than falling through to `_synth(expr.callee, env)`
            # below (which would otherwise fail with "undefined
            # variable" — a bare class name is never a bound value in
            # `env` at all, it lives in the separate class registry).
            return self._synth_constructor_call(expr, env)

        if isinstance(expr.callee, ast.Identifier) and expr.callee.name in ("Ok", "Err"):
            if len(expr.args) != 1:
                raise self._error(
                    f"'{expr.callee.name}' expects exactly 1 argument, got {len(expr.args)}"
                )
            arg_type = self._synth(expr.args[0], env)
            if expr.callee.name == "Ok":
                return ResultType(arg_type, AnyType())
            return ResultType(AnyType(), arg_type)

        if (
            self._purity_boundary is not None
            and isinstance(expr.callee, ast.Identifier)
            and expr.callee.name in ("print", "println")
        ):
            raise self._error(f"compute(pure) function cannot call '{expr.callee.name}' — that's I/O")

        if (
            self._purity_boundary is not None
            and isinstance(expr.callee, ast.Identifier)
            and expr.callee.name == "exit"
        ):
            # M16 — halting the whole process is about as externally
            # observable as a side effect gets, well past what
            # compute(pure) (no I/O, no captured-state mutation) allows.
            raise self._error("compute(pure) function cannot call 'exit' — that halts the whole program")

        if isinstance(expr.callee, ast.Identifier):
            # A user binding of the same name **wins**. `def find(n: Int)`
            # is an ordinary function that happens to collide with a
            # stdlib name, and both other layers already treat it that
            # way: `interpreter.py` resolves the callee through the
            # environment, where the program's own globals sit in front
            # of the builtins, and `ir/lower.py`'s `_lower_call` checks
            # `self.module.functions` before any builtin table.
            #
            # This checker did not, so a builtin name was unshadowable
            # here alone — latent since M11 and harmless while the table
            # held `push`/`keys`/`unwrap`, and immediately visible when
            # M33 added `find`, `replace`, `join` and `chars` to it.
            if env.lookup(expr.callee.name) is None:
                handler = self._builtin_synth.get(expr.callee.name)
                if handler is not None:
                    return handler(expr, env)

        callee_type = self._synth(expr.callee, env)

        if isinstance(callee_type, VariadicAnyFunctionType):
            for arg in expr.args:
                self._synth(arg, env)
            return NoneType()

        if isinstance(callee_type, FunctionType):
            name = _callee_name(expr.callee)
            if len(expr.args) != len(callee_type.params):
                raise self._error(
                    f"'{name}' expects {len(callee_type.params)} argument(s), got {len(expr.args)}"
                )
            # M6b: unify first (collecting TypeVar bindings — a no-op dict
            # if callee_type has none, i.e. an ordinary non-generic
            # function/method), then check every argument against its
            # *substituted* expected type. Two passes because a later
            # argument's binding can affect an earlier argument's
            # resolved expected type in general (see spec/03).
            arg_types = []
            bindings: dict[str, Type] = {}
            for i, (arg_expr, param_type) in enumerate(zip(expr.args, callee_type.params), start=1):
                arg_type = self._synth_with_expected(arg_expr, env, param_type)
                arg_types.append(arg_type)
                self._unify_type_var(param_type, arg_type, bindings, f"argument {i}", f"call to '{name}'")
            for i, (param_type, arg_type) in enumerate(zip(callee_type.params, arg_types), start=1):
                resolved_param = substitute(param_type, bindings)
                if not assignable(resolved_param, arg_type):
                    raise self._error(
                        f"'{name}' argument {i} expects {resolved_param}, got {arg_type}"
                    )
            if isinstance(expr.callee, ast.Identifier):
                type_params = self.function_type_params.get(expr.callee.name)
                if type_params:
                    self._check_type_var_bounds(type_params, bindings, f"call to '{name}'")
            return substitute(callee_type.ret, bindings)

        if isinstance(callee_type, AnyType):
            for arg in expr.args:
                self._synth(arg, env)
            return AnyType()

        name = _callee_name(expr.callee)
        raise self._error(f"'{name}' is not callable")


def _callee_name(expr: ast.Expr) -> str:
    if isinstance(expr, (ast.Identifier, ast.MemberExpr)):
        return expr.name
    return "<expression>"


def _literal_int_value(expr: ast.Expr) -> int | None:
    """The literal integer value of `expr`, if it statically *is* one —
    a bare IntLiteral, or a negated one (`-100` parses as
    `UnaryExpr("-", IntLiteral(100))`, never a negative IntLiteral
    directly). None for anything else (a variable, a call, ...). M17,
    used only for the sized-int literal-range check above."""
    if isinstance(expr, ast.IntLiteral):
        return expr.value
    if isinstance(expr, ast.UnaryExpr) and expr.op == "-" and isinstance(expr.operand, ast.IntLiteral):
        return -expr.operand.value
    return None
