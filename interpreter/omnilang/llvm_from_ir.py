"""OmniIR -> LLVM.

Phase D, D2d. The last step of the IR milestone: code generation stops
walking the AST and starts lowering OmniIR.

What this deletes is the point, and as of D2d's cleanup the deletion is
literal. The AST-driven backend had to re-derive, at emission time,
everything the front end already knew — an expression's type
(`_static_type_of`), which variable a name referred to (`_lookup_var`,
`_scopes`), whether a value was a container and of what
(`_container_of`), where a scope ended and what it owned
(`_release_scopes`), and where a retain or release belonged. All of that
is decided in `ir/lower.py` now and written down in the IR; this module
reads it, and all 1,672 lines of the tree walk are gone from
`llvm_codegen.py`.

What it keeps is deliberate too. `LLVMCodegen` is subclassed rather than
replaced, because roughly half of it is not analysis at all — libc
declarations, string constants, the `_stringify_*` formatters that make a
native program's output match `omni run` byte for byte, the container
runtime in `llvm_runtime.py`, entry-block allocas, the ARC header. None
of that has anything to do with walking an AST, and reimplementing it
would risk exactly the byte-level divergences the project's verification
bar exists to catch. So the front half is overridden and the back half
inherited.

**Block arguments become phi nodes here.** That is the one structural
translation: OmniIR puts the values crossing a control edge in the
branch, LLVM puts them in the target. Since a back edge carries a value
defined later in the function, phis are created empty in a first pass and
filled in once every block has been lowered.
"""

from __future__ import annotations

from llvmlite import ir

from . import ir as omniir
from .infer import TypedProgram
from .ir.lower import LoweringError, lower_program
from .resolve import SEPARATOR
from .resolve import display_name
from .llvm_codegen import LLVMCodegen
from .llvm_runtime import (
    _F64,
    _I1,
    _I8,
    _I8_PTR,
    _I32,
    _I64,
    IS_WINDOWS,
    LLVMCodegenError,
    declare_c,
    mangle_type,
)
from .types import (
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
)

_ORDER_PREDICATES = {"<": "<", ">": ">", "<=": "<=", ">=": ">="}
_FLOAT_PREDICATES = {
    "<": "olt",
    ">": "ogt",
    "<=": "ole",
    ">=": "oge",
    "==": "oeq",
    "!=": "one",
}
_INT_ARITH = {"iadd": "add", "isub": "sub", "imul": "mul", "idiv": "sdiv", "imod": "srem"}
_FLOAT_ARITH = {
    "fadd": "fadd",
    "fsub": "fsub",
    "fmul": "fmul",
    "fdiv": "fdiv",
    "frem": "frem",
}

#: Alignment of a coroutine's promise slot (M28b). 8 covers every type
#: Omni can currently return — i64, double and every pointer — and the
#: *caller* has to name the same number to `llvm.coro.promise`, so it is
#: one constant rather than a per-function property neither side could
#: derive from the other.
_PROMISE_ALIGN = 8


def _gep_field(builder: ir.IRBuilder, pointer: ir.Value, index: int) -> ir.Value:
    return builder.gep(pointer, [ir.Constant(_I32, 0), ir.Constant(_I32, index)], inbounds=True)


class _Coroutine:
    """The handful of values the body of an `async def` needs to reach:
    where to put its result, and where to jump when it has one."""

    __slots__ = ("coro_id", "handle", "promise", "final_block", "cleanup_block", "suspend_block")

    def __init__(self, coro_id, handle, promise, final_block, cleanup_block, suspend_block) -> None:
        self.coro_id = coro_id
        self.handle = handle
        self.promise = promise
        self.final_block = final_block
        self.cleanup_block = cleanup_block
        self.suspend_block = suspend_block


class IRToLLVM(LLVMCodegen):
    """Lowers an OmniIR module to LLVM."""

    def __init__(
        self,
        module_name: str = "omni_module",
        instrument: bool = False,
        unit_role: str = "whole",
        unit_prefix: str = "",
    ) -> None:
        super().__init__(
            module_name=module_name, instrument=instrument, unit_role=unit_role
        )
        #: The `::` prefix this object's *own* symbols carry -- empty for
        #: the entry module, which is also what a whole-program build
        #: uses. Read only by `_definition_linkage`, to answer "do I own
        #: this symbol?" for a function it is about to define.
        self._unit_prefix = unit_prefix
        # `_classes` holds `ir.ClassLayout`s here rather than `ClassDecl`s.
        # Only membership and `_class_field_names` are asked of it by the
        # inherited helpers, and both work the same either way.
        self._classes = {}
        self._layouts: dict[str, omniir.ClassLayout] = {}
        self._ir_module: omniir.Module | None = None
        self._functions_by_name: dict[str, ir.Function] = {}
        self._function_returns: dict[str, Type] = {}
        self._values: dict[int, ir.Value] = {}
        self._blocks: dict[int, ir.Block] = {}
        self._phis: dict[int, ir.PhiInstr] = {}
        # M28b — set while an `async def` body is being emitted; see
        # `_begin_coroutine`.
        self._coroutine: _Coroutine | None = None
        # M28c — the *last* LLVM block an OmniIR block lowered into. An
        # `await` splits a block in two, so the predecessor a phi should
        # name is no longer the block lowering started in.
        self._block_tails: dict[int, ir.Block] = {}
        # M29 — `Enum.<name>` prefix structs and `Enum.<name>.<variant>`
        # payload structs, both built on demand.
        self._enum_types: dict[str, ir.IdentifiedStructType] = {}
        # M38 — the one `%omni.Any` struct, built on first use.
        self._any_struct_type: ir.IdentifiedStructType | None = None

    # -- entry point --------------------------------------------------------

    def compile_ir_module(self, module: omniir.Module) -> ir.Module:
        self._ir_module = module
        self._layouts = dict(module.classes)
        self._classes = dict(module.classes)

        self._declare_class_types_from_layouts()
        self._declare_globals_from_ir(module)
        self._declare_externs(module)
        for function in module.functions.values():
            self._declare_ir_function(function)
        for function in module.functions.values():
            if function.is_declaration:
                # Another object defines it (ADR #84). An `ir.Function`
                # with no blocks is exactly LLVM's `declare`, so the
                # declaring pass above has already emitted all there is.
                continue
            self._define_ir_function(function)
        return self.module

    # -- types ---------------------------------------------------------------

    def _llvm_type(self, type_: Type) -> ir.Type:
        if isinstance(type_, omniir.VoidType):
            return ir.VoidType()
        if isinstance(type_, IntType):
            return _I64
        if isinstance(type_, FloatType):
            return _F64
        if isinstance(type_, BoolType):
            return _I1
        if isinstance(type_, StringType):
            return _I8_PTR
        if isinstance(type_, SizedIntType):
            return ir.IntType(type_.bits)
        if isinstance(type_, ArrayType):
            return self.runtime.array_ptr_type(self._storage_type(type_.element))
        if isinstance(type_, MapType):
            return self.runtime.map_ptr_type(
                self._storage_type(type_.key), self._storage_type(type_.value)
            )
        enum = self._enum_layout(type_)
        if enum is not None:
            return self._enum_struct(enum.name).as_pointer()
        if isinstance(type_, TaskType):
            # M28c — `Task<T>` is one machine type regardless of `T`: the
            # value lives in the coroutine's promise, not in the task, so
            # a container of tasks needs no per-`T` monomorphization.
            return self.runtime.task_type().as_pointer()
        if isinstance(type_, FunctionType):
            # M35 — a function value is a pointer to a closure box. Every
            # box shares the prefix `{ i8* code }`, so one pointer type
            # serves all signatures: the call site reads the code pointer
            # at offset 0 and gets the real signature from the IR type, and
            # a container of functions needs no per-signature struct.
            return self._closure_prefix_type().as_pointer()
        if isinstance(type_, ClassTypeRef):
            struct = self._class_types.get(type_.name)
            if struct is None:
                raise LLVMCodegenError(
                    f"the native backend doesn't know the class '{type_.name}' yet"
                )
            return struct.as_pointer()
        if isinstance(type_, AnyType):
            # M38 — gradual typing's escape hatch, as one managed heap
            # box. See `_any_struct` and ADR #52.
            return self._any_struct().as_pointer()
        if isinstance(type_, NoneType):
            # M38 — the unit payload of `Ok(None)` in
            # `Result<None, String>`, which `write_file` returns. One bit,
            # always zero: `None` carries no information, and giving it a
            # zero-sized representation would mean an enum variant whose
            # arity differs between the checker and the layout.
            return _I1
        raise LLVMCodegenError(f"the native backend doesn't support the type {type_} yet")

    def _storage_type(self, type_: Type) -> ir.Type:
        """The LLVM type of a *storage slot* holding a value of `type_`:
        an array element, a map key or value, an enum payload field, a
        closure capture, a class field, a global.

        The same as `_llvm_type` for everything today, and for everything
        except a value class ever. A value class is an **address** while
        it is a local — SILGen's `alloc_stack` model, so `_llvm_type`
        gives `%Class.X*` — and a **bare struct** wherever it is stored,
        because storing the address instead would store a pointer into a
        frame that is about to end, which is the use-after-free the whole
        design exists to avoid.

        One function rather than the rule written out at each site, so
        that adding a new kind of storage means calling this and a site
        that forgets to is a type error at the store rather than a
        pointer into a dead frame. `_value_class_of` is the inverse: it
        recognises what this produces. See docs/value-types.md.
        """
        if isinstance(type_, ClassTypeRef) and not self._is_ref_class(type_.name):
            struct = self._class_types.get(type_.name)
            if struct is not None:
                return struct
        return self._llvm_type(type_)

    # -- M38: the dynamic box --------------------------------------------
    #
    #     %omni.Any = type { i64 tag, i64 payload }
    #
    # behind the standard ARC header, so an `Any` retains, releases and
    # gets counted by the leak oracle exactly like a String or an Array
    # — no new drop path anywhere. One struct for every boxed type, with
    # the payload reinterpreted per tag (a double bitcast in, a String
    # pointer `ptrtoint`'d in), rather than a struct per type: the tag
    # has to be read at runtime to know which one it is, so a per-type
    # struct would buy nothing and cost a second layout table.
    #
    # **Not NaN boxing**, and the reasoning is recorded in ADR #52 and
    # docs/roadmap.md M38: NaN boxing pays off when the dynamic
    # representation is the *universal* one. In Omni it is an escape
    # hatch reached by `Map<String, Any>` and little else, so halving
    # the size of a representation most programs never instantiate buys
    # nothing — and it would make `Float` the special case in the one
    # type whose `nan` behaviour ADR #44/#45 just finished pinning down.

    def _any_struct(self) -> ir.IdentifiedStructType:
        struct = self._any_struct_type
        if struct is None:
            struct = self.module.context.get_identified_type("omni.Any")
            struct.set_body(_I64, _I64)
            self._any_struct_type = struct
        return struct

    def _any_destroy(self) -> ir.Function:
        """One destructor for every `Any`, switching on the tag. Only the
        managed tags release anything; the scalar ones fall straight
        through to the free the header does for them."""

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            typed = builder.bitcast(payload, self._any_struct().as_pointer())
            tag = builder.load(_gep_field(builder, typed, 0))
            done = builder.function.append_basic_block("done")
            arms = [
                (index, name, builder.function.append_basic_block(f"any.{name}"))
                for index, name in enumerate(omniir.ANY_TAGS)
                if name in omniir.ANY_MANAGED_TAGS
            ]
            switch = builder.switch(tag, done)
            for index, _, block in arms:
                switch.add_case(ir.Constant(_I64, index), block)

            saved = self.builder
            for _, _, block in arms:
                self.builder = ir.IRBuilder(block)
                word = self.builder.load(_gep_field(self.builder, typed, 1))
                self._emit_release(self.builder.inttoptr(word, _I8_PTR))
                self.builder.branch(done)
            self.builder = saved

            builder.position_at_end(done)
            builder.ret_void()

        return self.runtime.define_helper(
            "omni.any.destroy", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def _any_payload_word(self, value: ir.Value, tag: str) -> ir.Value:
        """`value` widened to the box's single `i64` payload slot."""
        if tag == "Int":
            return value
        if tag == "Float":
            return self.builder.bitcast(value, _I64)
        if tag == "Bool":
            return self.builder.zext(value, _I64)
        if tag == "String":
            # The box takes ownership of its payload: the destructor
            # above releases it, so it must hold a +1 reference. A
            # borrowed operand retained here is the same discipline a
            # class field or an array element follows.
            self._emit_retain(value)
            return self.builder.ptrtoint(value, _I64)
        assert tag == "None", tag
        return ir.Constant(_I64, 0)

    def _any_payload_value(self, word: ir.Value, tag: str, llvm_type: ir.Type) -> ir.Value:
        if tag == "Int":
            return word
        if tag == "Float":
            return self.builder.bitcast(word, _F64)
        if tag == "Bool":
            return self.builder.trunc(word, _I1)
        if tag == "String":
            unboxed = self.builder.inttoptr(word, _I8_PTR)
            # Handed out at +1, like every other managed result: the box
            # keeps its own reference.
            self._emit_retain(unboxed)
            return unboxed
        assert tag == "None", tag
        return ir.Constant(llvm_type, None) if llvm_type.is_pointer else ir.Constant(llvm_type, 0)

    def _emit_any_box(self, inst: omniir.Inst) -> ir.Value:
        tag = inst.attrs["tag"]
        value = self._operands(inst)[0]
        raw = self.builder.call(
            self.runtime.alloc(),
            [self.runtime.sizeof(self.builder, self._any_struct()), self._any_destroy()],
            name="any",
        )
        typed = self.builder.bitcast(raw, self._any_struct().as_pointer())
        self.builder.store(
            ir.Constant(_I64, omniir.ANY_TAGS.index(tag)), _gep_field(self.builder, typed, 0)
        )
        self.builder.store(
            self._any_payload_word(value, tag), _gep_field(self.builder, typed, 1)
        )
        return typed

    def _emit_any_unbox(self, inst: omniir.Inst) -> ir.Value:
        """Checked, always. Omni has no `unsafe`, and an unchecked unbox
        is precisely the hole `Any` would otherwise open in a statically
        typed language — so a tag mismatch panics with both types named,
        the same wording `omni run` produces."""
        tag = inst.attrs["tag"]
        box = self._operands(inst)[0]
        want = omniir.ANY_TAGS.index(tag)
        actual = self.builder.load(_gep_field(self.builder, box, 0))
        ok_block = self.builder.append_basic_block("any.ok")
        bad_block = self.builder.append_basic_block("any.bad")
        self.builder.cbranch(
            self.builder.icmp_signed("==", actual, ir.Constant(_I64, want)),
            ok_block,
            bad_block,
        )

        self.builder.position_at_end(bad_block)
        self.builder.call(
            self.runtime.panic(),
            [
                self.build_message(
                    "error: this Any holds a ",
                    self.builder.call(self._any_tag_name(), [actual]),
                    f", but {tag} was expected",
                )
            ],
        )
        self.builder.unreachable()

        self.builder.position_at_end(ok_block)
        word = self.builder.load(_gep_field(self.builder, box, 1))
        return self._any_payload_value(word, tag, self._llvm_type(inst.type))

    def _any_tag_name(self) -> ir.Function:
        """tag -> its Omni spelling, as a String — so the mismatch panic
        names what was actually found, not just what was wanted."""

        def build(fn, builder):
            tag = fn.args[0]
            tag.name = "tag"
            blocks = [
                (index, name, builder.function.append_basic_block(f"tag.{name}"))
                for index, name in enumerate(omniir.ANY_TAGS)
            ]
            unknown = builder.function.append_basic_block("tag.unknown")
            switch = builder.switch(tag, unknown)
            for index, _, block in blocks:
                switch.add_case(ir.Constant(_I64, index), block)
            saved = self.builder
            for _, name, block in blocks:
                self.builder = ir.IRBuilder(block)
                self.builder.ret(self._string_constant(name))
            self.builder = saved
            builder.position_at_end(unknown)
            builder.ret(self._string_constant("?"))

        return self.runtime.define_helper(
            "omni.any.tag_name", ir.FunctionType(_I8_PTR, [_I64]), build
        )

    def _any_str(self, quoted: bool) -> ir.Function:
        """An `Any` rendered, switching on the tag to the same per-type
        renderer a statically typed value of that type would use — so a
        boxed Int prints exactly as an Int does, and `omni run`'s output
        needs no separate agreement."""
        suffix = "repr" if quoted else "str"

        def build(fn, builder):
            box = fn.args[0]
            box.name = "any"
            tag = builder.load(_gep_field(builder, box, 0))
            word_slot = _gep_field(builder, box, 1)
            blocks = [
                (index, name, builder.function.append_basic_block(f"any.{name}"))
                for index, name in enumerate(omniir.ANY_TAGS)
            ]
            unknown = builder.function.append_basic_block("any.unknown")
            switch = builder.switch(tag, unknown)
            for index, _, block in blocks:
                switch.add_case(ir.Constant(_I64, index), block)

            saved = self.builder
            for _, name, block in blocks:
                self.builder = ir.IRBuilder(block)
                word = self.builder.load(word_slot)
                if name == "None":
                    self.builder.ret(self._string_constant("None"))
                    continue
                value = self._any_payload_value(
                    word, name, {"Int": _I64, "Float": _F64, "Bool": _I1, "String": _I8_PTR}[name]
                )
                render = self.repr_value if quoted else self._stringify_value
                self.builder.ret(render(value))
            self.builder = saved

            builder.position_at_end(unknown)
            builder.ret(self._string_constant("?"))

        return self.runtime.define_helper(
            f"omni.any.{suffix}",
            ir.FunctionType(_I8_PTR, [self._any_struct().as_pointer()]),
            build,
        )

    def _stringify_dynamic(self, value: ir.Value) -> ir.Value | None:
        if not self._is_any(value.type):
            return None
        return self.builder.call(self._any_str(quoted=False), [value])

    def _repr_dynamic(self, value: ir.Value) -> ir.Value | None:
        if not self._is_any(value.type):
            return None
        return self.builder.call(self._any_str(quoted=True), [value])

    def _is_any(self, type_: ir.Type) -> bool:
        return (
            self._any_struct_type is not None
            and type_.is_pointer
            and type_.pointee is self._any_struct_type
        )

    # -- M29: sum types --------------------------------------------------
    #
    # An enum value is an ARC-managed heap object, laid out as
    #
    #     %Enum.Shape        = { i64 tag }                 <- common prefix
    #     %Enum.Shape.Circle = { i64 tag, i64 radius }     <- one per variant
    #
    # and **allocated at the constructed variant's exact size**, not at
    # the largest variant's. `omni.alloc` takes a runtime size, so a
    # payload-less `Empty` costs one word where a Rust-style union would
    # cost as much as the widest arm. Reading the tag needs only the
    # prefix, which every variant shares; reading a payload happens where
    # the tag has already been proved, so the bitcast to the variant's
    # own struct is always sound.
    #
    # Heap-allocated rather than an unboxed tagged union because that is
    # what every other Omni aggregate is: one ARC discipline, one
    # destructor mechanism, one leak oracle. D4 (partial escape analysis
    # and scalar replacement) is what makes a non-escaping one free, and
    # it does that for classes and enums together rather than twice.

    def _enum_layout(self, type_: Type) -> omniir.EnumLayout | None:
        module = self._ir_module
        if module is None:
            return None
        if isinstance(type_, EnumTypeRef):
            return module.enums.get(type_.name)
        if isinstance(type_, (OptionType, ResultType)):
            for layout in module.enums.values():
                if self._matches_builtin(layout, type_):
                    return layout
        return None

    @staticmethod
    def _matches_builtin(layout: omniir.EnumLayout, type_: Type) -> bool:
        names = tuple(name for name, _ in layout.variants)
        if isinstance(type_, OptionType):
            return names == ("none", "Some") and layout.variants[1][1] == (type_.some,)
        return (
            names == ("Ok", "Err")
            and layout.variants[0][1] == (type_.ok,)
            and layout.variants[1][1] == (type_.err,)
        )

    def _enum_struct(self, name: str) -> ir.IdentifiedStructType:
        struct = self._enum_types.get(name)
        if struct is None:
            struct = self.module.context.get_identified_type(f"Enum.{name}")
            struct.set_body(_I64)
            self._enum_types[name] = struct
        return struct

    def _variant_struct(self, layout: omniir.EnumLayout, variant: str) -> ir.IdentifiedStructType:
        key = f"{layout.name}.{variant}"
        struct = self._enum_types.get(key)
        if struct is None:
            struct = self.module.context.get_identified_type(f"Enum.{key}")
            struct.set_body(
                _I64, *(self._storage_type(field) for field in layout.payload_of(variant))
            )
            self._enum_types[key] = struct
        return struct

    def _enum_destroy(self, layout: omniir.EnumLayout) -> ir.Function:
        """One destructor per enum, switching on the tag.

        A variant whose payload is all scalars releases nothing; one that
        carries a String, an Array or an instance releases exactly those.
        Reached through the ordinary ARC path, so nothing about dropping
        an enum is special-cased anywhere else.
        """

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            prefix = builder.bitcast(payload, self._enum_struct(layout.name).as_pointer())
            tag = builder.load(
                builder.gep(prefix, [ir.Constant(_I32, 0), ir.Constant(_I32, 0)], inbounds=True)
            )
            done = builder.function.append_basic_block("done")
            arms = []
            for index, (variant, fields) in enumerate(layout.variants):
                if not any(self.owes_destroy(self._storage_type(field)) for field in fields):
                    continue
                arms.append((index, variant, fields, builder.function.append_basic_block(variant)))
            switch = builder.switch(tag, done)
            for index, _, _, block in arms:
                switch.add_case(ir.Constant(_I64, index), block)

            saved = self.builder
            for _, variant, fields, block in arms:
                self.builder = ir.IRBuilder(block)
                typed = self.builder.bitcast(
                    payload, self._variant_struct(layout, variant).as_pointer()
                )
                for position, field in enumerate(fields):
                    if not self.owes_destroy(self._storage_type(field)):
                        continue
                    self.runtime.emit_destroy(
                        self.builder, _gep_field(self.builder, typed, position + 1)
                    )
                self.builder.branch(done)
            self.builder = saved

            builder.position_at_end(done)
            builder.ret_void()

        return self.runtime.define_helper(
            f"omni.enum.{layout.name}.destroy",
            ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            build,
        )

    def _emit_enum_new(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        variant = inst.attrs["variant"]
        struct = self._variant_struct(layout, variant)
        size = self.runtime.sizeof(self.builder, struct)
        raw = self.builder.call(
            self.runtime.alloc(), [size, self._enum_destroy(layout)], name="enum"
        )
        typed = self.builder.bitcast(raw, struct.as_pointer())
        self.builder.store(
            ir.Constant(_I64, layout.tag_of(variant)), _gep_field(self.builder, typed, 0)
        )
        for position, value in enumerate(self._operands(inst)):
            self._init_payload(
                _gep_field(self.builder, typed, position + 1),
                value,
                omniir.consumes_operand(inst, position),
            )
        return self.builder.bitcast(raw, self._enum_struct(layout.name).as_pointer())

    def _emit_enum_tag(self, inst: omniir.Inst) -> ir.Value:
        subject = self._operands(inst)[0]
        return self.builder.load(_gep_field(self.builder, subject, 0), name="tag")

    def _emit_enum_payload(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.operands[0].type)
        assert layout is not None
        variant = inst.attrs["variant"]
        typed = self.builder.bitcast(
            self._operands(inst)[0], self._variant_struct(layout, variant).as_pointer()
        )
        return self._read_storage(
            _gep_field(self.builder, typed, inst.attrs["index"] + 1), name="payload"
        )

    # -- closures (M35) --------------------------------------------------
    #
    # A function value is a managed heap box, the same ARC discipline as
    # an enum: `make_closure` allocs it with a per-closure destructor,
    # `closure_capture` reads a captured field, `closure_call` reads the
    # code pointer and calls through it. Every box begins with an `i8*`
    # code pointer, so the pointer type is shared across signatures and a
    # call derives the real signature from the OmniIR closure value.

    def _closure_prefix_type(self) -> ir.IdentifiedStructType:
        struct = self.module.context.get_identified_type("omni.Closure")
        if not struct.elements:
            struct.set_body(_I8_PTR)  # { i8* code }
        return struct

    def _closure_struct(self, symbol: str) -> ir.IdentifiedStructType:
        """The full box layout for one closure: `{ i8* code, captures... }`."""
        module = self._ir_module
        assert module is not None
        layout = module.closures[symbol]
        struct = self.module.context.get_identified_type(f"Closure.{symbol}")
        if not struct.elements:
            struct.set_body(_I8_PTR, *(self._storage_type(t) for t in layout.captures))
        return struct

    def _closure_fn_ptr_type(self, inst: omniir.Inst) -> ir.Type:
        """The LLVM function-pointer type a `closure_call` casts the code
        pointer to: `ret (%omni.Closure* self, args...)`."""
        closure = inst.operands[0]
        assert isinstance(closure.type, FunctionType)
        ret = self._llvm_type(inst.type)
        params = [self._closure_prefix_type().as_pointer()]
        params.extend(self._llvm_type(operand.type) for operand in inst.operands[1:])
        return ir.FunctionType(ret, params).as_pointer()

    def _closure_destroy(self, symbol: str) -> ir.Function:
        """One destructor per closure layout, releasing exactly the managed
        captures — the enum-destructor pattern, minus the tag switch (a
        closure has a single shape)."""
        module = self._ir_module
        assert module is not None
        layout = module.closures[symbol]

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            typed = builder.bitcast(payload, self._closure_struct(symbol).as_pointer())
            for index, capture_type in enumerate(layout.captures):
                if not self.owes_destroy(self._storage_type(capture_type)):
                    continue
                self.runtime.emit_destroy(builder, _gep_field(builder, typed, index + 1))
            builder.ret_void()

        return self.runtime.define_helper(
            f"omni.closure.{symbol}.destroy",
            ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            build,
        )

    def _emit_make_closure(self, inst: omniir.Inst) -> ir.Value:
        symbol = inst.attrs["closure"]
        module = self._ir_module
        assert module is not None
        layout = module.closures[symbol]
        struct = self._closure_struct(symbol)
        raw = self.builder.call(
            self.runtime.alloc(), [self.runtime.sizeof(self.builder, struct), self._closure_destroy(symbol)],
            name="closure",
        )
        typed = self.builder.bitcast(raw, struct.as_pointer())
        impl = self._functions_by_name[layout.impl]
        self.builder.store(
            self.builder.bitcast(impl, _I8_PTR), _gep_field(self.builder, typed, 0)
        )
        for index, value in enumerate(self._operands(inst)):
            self._init_storage(
                _gep_field(self.builder, typed, index + 1), value, inst, index
            )
        return self.builder.bitcast(raw, self._closure_prefix_type().as_pointer())

    def _emit_closure_capture(self, inst: omniir.Inst) -> ir.Value:
        symbol = inst.attrs["closure"]
        typed = self.builder.bitcast(
            self._operands(inst)[0], self._closure_struct(symbol).as_pointer()
        )
        return self._read_storage(
            _gep_field(self.builder, typed, inst.attrs["index"] + 1), name="capture"
        )

    def _emit_closure_call(self, inst: omniir.Inst) -> ir.Value | None:
        operands = self._operands(inst)
        closure = operands[0]
        code = self.builder.load(_gep_field(self.builder, closure, 0), name="code")
        fn_ptr = self.builder.bitcast(code, self._closure_fn_ptr_type(inst))
        result = self.builder.call(fn_ptr, [closure, *operands[1:]])
        return None if isinstance(inst.type, omniir.VoidType) else result

    def _stringify_sum(self, value: ir.Value) -> ir.Value | None:
        if not self._is_named_pointer(value.type, "Enum."):
            return None
        name = value.type.pointee.name[len("Enum.") :]
        module = self._ir_module
        layout = module.enums.get(name) if module else None
        if layout is None:
            return None
        return self.builder.call(self._enum_str(layout), [value])

    def _enum_str(self, layout: omniir.EnumLayout) -> ir.Function:
        """`Variant` for a payload-less one, `Variant(a, b)` otherwise,
        with nested Strings quoted — `interpreter.py`'s `_repr`, so a
        native `print` of an enum matches `omni run` byte for byte.

        `Ok`, `Err`, `Some` and `none` come out right for free, because
        they are variants of an ordinary enum here rather than four
        special cases.
        """

        def build(fn, builder):
            subject = fn.args[0]
            subject.name = "value"
            done = builder.function.append_basic_block("done")
            blocks = [
                (index, variant, fields, builder.function.append_basic_block(variant))
                for index, (variant, fields) in enumerate(layout.variants)
            ]
            switch = builder.switch(
                builder.load(
                    builder.gep(
                        subject, [ir.Constant(_I32, 0), ir.Constant(_I32, 0)], inbounds=True
                    )
                ),
                blocks[0][3],
            )
            for index, _, _, block in blocks:
                switch.add_case(ir.Constant(_I64, index), block)

            saved = self.builder
            rendered: list[tuple[ir.Value, ir.Block]] = []
            for _, variant, fields, block in blocks:
                self.builder = ir.IRBuilder(block)
                if not fields:
                    text = self._string_constant(display_name(variant))
                    self._emit_retain(text)
                else:
                    typed = self.builder.bitcast(
                        subject, self._variant_struct(layout, variant).as_pointer()
                    )
                    text = self.build_message(display_name(variant), "(")
                    for position, field in enumerate(fields):
                        if position:
                            text = self.fold_strings(text, self._string_constant(", "))
                        element = self._read_storage(
                            _gep_field(self.builder, typed, position + 1)
                        )
                        text = self.fold_strings(
                            text,
                            # The same dispatch as `_emit_to_str` and
                            # `_emit_print`, for the same reason: the unit
                            # value is an `i1`, so `repr_value` sees a
                            # `Bool` and renders `Ok(None)` as `Ok(false)`.
                            # Only the OmniIR field type can tell them
                            # apart. M49 fixed the other two paths; a
                            # payload rendered inside its variant is the
                            # third, and the one `write_file` returns.
                            self._string_constant("None")
                            if isinstance(field, NoneType)
                            else self.repr_value(element),
                        )
                    text = self.fold_strings(text, self._string_constant(")"))
                rendered.append((text, self.builder.block))
                self.builder.branch(done)
            self.builder = saved

            # A phi rather than a stack slot: every arm produces exactly
            # one string and the join needs no memory to merge them.
            builder.position_at_end(done)
            merged = builder.phi(_I8_PTR, name="rendered")
            for text, block in rendered:
                merged.add_incoming(text, block)
            builder.ret(merged)

        return self.runtime.define_helper(
            f"omni.enum.{layout.name}.str",
            ir.FunctionType(_I8_PTR, [self._enum_struct(layout.name).as_pointer()]),
            build,
        )

    def _emit_switch(self, inst: omniir.Inst) -> None:
        targets = inst.attrs["targets"]
        switch = self.builder.switch(self._operands(inst)[0], self._blocks[id(targets[0])])
        for value, target in zip(inst.attrs["cases"], targets[1:]):
            switch.add_case(ir.Constant(_I64, value), self._blocks[id(target)])

    def _class_field_names(self, class_name: str) -> list[str]:
        return [name for name, _ in self._layouts[class_name].fields]

    def _declare_class_types_from_layouts(self) -> None:
        # Two sub-passes, for the same reason the AST-driven version had
        # them: a class field can name another class, or its own class,
        # and mutual references are unresolvable in one pass.
        for name in self._layouts:
            self._class_types[name] = self.module.context.get_identified_type(f"Class.{name}")
        for name, layout in self._layouts.items():
            self._class_types[name].set_body(
                *(self._storage_type(field_type) for _, field_type in layout.fields)
            )

    # -- globals ---------------------------------------------------------------

    def _declare_globals_from_ir(self, module: omniir.Module) -> None:
        for global_ in module.globals.values():
            llvm_type = self._storage_type(global_.type)
            variable = ir.GlobalVariable(self.module, llvm_type, name=f".global.{global_.name}")
            if global_.is_declaration:
                # Defined in another object: promoted linkage and *no*
                # initializer, which is what makes this a reference
                # rather than a second home for the same state. It is
                # still registered below -- this module reads and writes
                # it, it just does not lay it out.
                variable.linkage = self.declaration_linkage()
                self._globals[global_.name] = variable
                continue
            # Promoted when the program is split across objects, because
            # state has one home (ADR #84). Note this is *not* the
            # entry-owns rule `runtime_state_global` applies: a module's
            # own `let`/`var` is defined by that module, not by the entry
            # one, and which module owns a given global is already in its
            # name -- `.global.lib::counter` versus the entry module's
            # unprefixed `.global.counter`. Splitting definitions from
            # declarations by that prefix belongs to the driver, which is
            # the only thing that knows which module it is emitting.
            variable.linkage = self.state_linkage("private")
            # A compile-time-constant initializer becomes the global's
            # own `.initializer` and costs no instructions at all; the
            # lowering knows this and emits no store for it. Anything
            # else starts zeroed and is stored by `main` in program
            # order.
            variable.initializer = (
                ir.Constant(llvm_type, None)
                if global_.initializer is None
                else ir.Constant(llvm_type, global_.initializer)
            )
            self._globals[global_.name] = variable

    # -- functions ---------------------------------------------------------------

    def _declare_externs(self, module: omniir.Module) -> None:
        """M38 — one LLVM declaration per `extern def`, resolved by the
        linker from the `-l` flags `cmd_build` derives from the same
        table.

        No wrapper, no marshalling, no trampoline: every type here is a
        scalar the C ABI and Omni already agree on (the checker refuses
        the rest — ADR #51), so the call site emitted for an extern is
        byte-identical to the one emitted for an Omni function. A `Bool`
        is the one type needing a word: C's `_Bool` is a byte in memory
        but is passed `zeroext i1`, which is exactly what llvmlite emits
        for an `i1` parameter here.
        """
        for omni_name, extern in module.externs.items():
            fn_type = ir.FunctionType(
                self._llvm_type(extern.return_type),
                [self._llvm_type(t) for t in extern.params],
            )
            # The runtime declares a handful of libc symbols for its own
            # use — `strlen`, `strcmp`, `write`, `malloc`. A program that
            # declares one of those itself is not an error: it is the
            # same function, and there can only be one declaration of it
            # in a module. Reuse it when the signature agrees, and refuse
            # clearly when it does not, because two disagreeing
            # declarations of one symbol is an ABI mismatch that would
            # show up as corrupted arguments at runtime.
            # `extern.name` is the C symbol the linker resolves;
            # `omni_name` is what call sites in this program refer to.
            # Keeping them apart is what lets two modules each declare
            # the same libc function: `declare_c` sees one symbol and
            # reuses its single declaration, while each module keeps its
            # own binding.
            llvm_fn = declare_c(self.module, extern.name, fn_type)
            self._functions_by_name[omni_name] = llvm_fn
            self._function_returns[omni_name] = extern.return_type

    def _definition_linkage(self, symbol: str) -> str:
        """The linkage for a function *this* object defines.

        Whole-program: default, as always. Split across objects the
        question is the same one the rest of ADR #84 turns on -- **do I
        own this symbol?** -- and the answer is in the name, since a
        module prefix comes first in every compound one.

        A module emits two kinds of definition. Its own functions are
        prefixed with its own module id, so no other object can emit
        them. But a *monomorphization* of an imported generic is named
        for the module that declared the template -- `counter::bump$Int`
        from `counter.om` -- so every importer that instantiates it at
        the same type emits the same symbol. Those are `linkonce_odr`:
        identical bodies from one template, which is precisely ODR's
        premise.

        This was a latent trap rather than a guess. Functions have
        always taken LLVM's default linkage, which is fine while a
        program is one object; the first time two modules instantiated
        the *same* generic the link failed with `duplicate symbol
        '_counter::bump$Int'`. Had the acceptance test instantiated at
        two different types it would have passed over a broken design.
        """
        if not self.separately_compiled:
            return ""
        owner = symbol.split(SEPARATOR, 1)[0] if SEPARATOR in symbol else ""
        if owner == self._unit_prefix:
            return ""
        return self.code_linkage("")

    def _declare_ir_function(self, function: omniir.Function) -> None:
        param_types = [self._llvm_type(param.type) for param in function.params]
        if function.name == "main":
            # M38 — `main` takes C's `(argc, argv)` so `args` has
            # something to read. OmniIR's `main` stays parameterless:
            # the program's arguments are a *runtime* fact reached
            # through the `args` opcode, not something an Omni function
            # declares, and the interpreter's `args` global works the
            # same way.
            param_types = [_I32, _I8_PTR.as_pointer()]
        sret_class = self._returns_value_class(function)
        if function.is_coroutine:
            # M28b — an `async def` returns a coroutine *handle*, not its
            # value. The value lives in the frame's promise, which the
            # caller reads off the handle before destroying it; see
            # `_begin_coroutine`.
            return_type = _I8_PTR
        elif sret_class is not None:
            # The caller's storage comes in as a hidden first parameter
            # and the function returns void — see
            # `_returns_value_class`.
            param_types = [self._class_types[sret_class].as_pointer(), *param_types]
            return_type = ir.VoidType()
        else:
            return_type = self._llvm_type(function.return_type)
        fn_type = ir.FunctionType(return_type, param_types)
        llvm_fn = ir.Function(self.module, fn_type, name=self._symbol(function.name))
        if not function.is_declaration:
            llvm_fn.linkage = self._definition_linkage(function.name)
        if function.is_coroutine:
            # `attributes.add` validates against llvmlite's own list of
            # known function attributes, which predates coroutines and
            # does not include this one. `set.add` is the same set's
            # unvalidated insert, and it renders identically — verified
            # by parsing and verifying the result, which is the only
            # thing that decides whether an attribute is real.
            #
            # Preferred over widening `ir.FunctionAttributes._known`,
            # which would mutate a third-party class for every llvmlite
            # user in the process, not just this module.
            set.add(llvm_fn.attributes, "presplitcoroutine")
        # Parameters are left with llvmlite's default numbering rather
        # than named after the source. Names belong in OmniIR's own
        # printed form, which is where anyone debugging this pipeline
        # actually reads them; keeping the emitted LLVM textually
        # identical to what the AST backend produced is worth more here.
        self._functions_by_name[function.name] = llvm_fn
        self._function_returns[function.name] = function.return_type

    @staticmethod
    def _symbol(name: str) -> str:
        # `main` keeps its name because the linker needs it to; a method
        # symbol like `Point.__init__` is passed through unchanged, which
        # LLVM accepts and which keeps a disassembly readable.
        return name

    def _define_ir_function(self, function: omniir.Function) -> None:
        llvm_fn = self._functions_by_name[function.name]
        self._values = {}
        self._blocks = {}
        self._phis = {}
        self._block_tails = {}

        # The inherited two-block layout: an `entry` block holding
        # nothing but allocas, branching into the body. The runtime
        # helpers' scratch buffers land there, which is what stops a
        # `_stringify_float` inside a loop from growing the stack once
        # per iteration.
        self._begin_function_body(llvm_fn)
        self._current_return_type = (
            None
            if isinstance(function.return_type, omniir.VoidType)
            else self._llvm_type(function.return_type)
        )
        self._coroutine = None
        self._sret_slot: "ir.Value | None" = None
        if function.is_coroutine:
            self._coroutine = self._begin_coroutine(function, llvm_fn)

        # The hidden sret parameter, when there is one. Held aside so
        # `_emit_ret` can copy into it, and skipped when the declared
        # parameters are bound, because it is not one of them.
        self._sret_slot = None
        declared_args = llvm_fn.args
        sret_class = self._returns_value_class(function)
        if sret_class is not None:
            self._sret_slot = llvm_fn.args[0]
            self._sret_slot.name = "out"
            declared_args = llvm_fn.args[1:]
        for param, llvm_param in zip(function.params, declared_args):
            self._values[id(param)] = llvm_param
        if function.name == "main":
            argc, argv = llvm_fn.args
            argc.name, argv.name = "argc", "argv"
            if IS_WINDOWS:
                self.runtime.emit_windows_startup(self.builder)
            self.builder.store(argc, self._argc_global())
            self.builder.store(argv, self._argv_global())

        first = True
        for block in function.blocks:
            # The IR's own entry block reuses the LLVM `body` block that
            # `_begin_function_body` already made, so the entry branch
            # lands somewhere real.
            llvm_block = self._body_block if first else llvm_fn.append_basic_block(block.label)
            first = False
            self._blocks[id(block)] = llvm_block

        for block in function.blocks:
            llvm_block = self._blocks[id(block)]
            builder = ir.IRBuilder(llvm_block)
            for arg in block.args:
                phi = builder.phi(self._llvm_type(arg.type), name=arg.name)
                self._phis[id(arg)] = phi
                self._values[id(arg)] = phi

        # Reverse postorder, not the order blocks were created in.
        # Dominance guarantees that a definition precedes its uses in
        # RPO; creation order guarantees nothing of the sort, and a
        # nested loop is enough to produce a block that is built early
        # and reached late. Getting this wrong fails as "value used
        # before it was defined" a long way from the cause.
        reachable = omniir.reachable_blocks(function)
        for block in reachable:
            llvm_block = self._blocks[id(block)]
            self.builder = ir.IRBuilder(llvm_block)
            self.builder.position_at_end(llvm_block)
            for inst in block.instructions:
                self._emit(inst)
            # `await` continues in a fresh block, so where this one ended
            # is not where it began.
            self._block_tails[id(block)] = self.builder.block

        visited = {id(block) for block in reachable}
        for block in function.blocks:
            if id(block) in visited:
                continue
            # Unreachable: `if.join` where both arms returned, and the
            # like. Its instructions may name values from blocks that
            # never run, so it gets a terminator and nothing else — LLVM
            # requires every block to end in one.
            builder = ir.IRBuilder(self._blocks[id(block)])
            builder.unreachable()

        # Phis last: a back edge carries a value defined further down the
        # function, so no single traversal order could fill them in as it
        # went.
        self._patch_phis(function)
        if self._coroutine is not None:
            self._finish_coroutine(self._coroutine)
            self._coroutine = None
        self._finish_function_body()

    # -- M28b: `async def` is a coroutine ------------------------------------
    #
    # The shape, and why each piece is load-bearing:
    #
    #     entry:   promise = alloca T
    #              id      = coro.id(align, promise, null, null)
    #              frame   = omni.alloc(coro.size(), destroy.noop)
    #              handle  = coro.begin(id, frame)
    #     body:    ... the function ...
    #              store result -> promise ; br final
    #     final:   coro.suspend(none, isFinal=true)     <- the frame stays alive
    #     cleanup: omni.release(coro.free(id, handle))
    #     suspend: coro.end(handle, false, none) ; ret handle
    #
    # **The final suspend is not optional.** Without it the coroutine
    # runs entry -> body -> cleanup -> suspend and frees its own frame
    # before returning, so the caller reads the promise out of memory
    # that has already gone back to the allocator. This is exactly what
    # C++20 spells `final_suspend`, and it is the whole reason a
    # coroutine that never suspends still needs a suspend point.
    #
    # **The frame is allocated through `omni.alloc`, not `malloc`.** It
    # is a heap object with a lifetime, and M27 made "every heap object
    # is counted" the property the portable leak oracle depends on:
    # `alloc - free` at exit is the live count, and a frame allocated
    # behind the runtime's back would make that number a lie. It costs
    # one header per task and buys a coroutine that cannot leak
    # unnoticed.

    def _promise_type(self, function: omniir.Function) -> ir.Type:
        """`{ i8* waiter, T value }` — and the field order is the whole
        design.

        The scheduler has to find "who is waiting on this task" given
        nothing but a coroutine handle, and it cannot know `T`. Putting
        the waiter *first* makes it live at offset 0 from
        `llvm.coro.promise`, so one type-independent helper serves every
        coroutine in the program. The value follows at the same
        alignment, which covers every type Omni can return: i64, double
        and every pointer are all 8-aligned.
        """
        returns_value = not isinstance(function.return_type, omniir.VoidType)
        value_type = self._llvm_type(function.return_type) if returns_value else _I8
        return ir.LiteralStructType([_I8_PTR, value_type])

    def _begin_coroutine(self, function: omniir.Function, llvm_fn: ir.Function) -> "_Coroutine":
        assert self._entry_builder is not None
        entry = self._entry_builder
        promise = entry.alloca(self._promise_type(function), name="promise")
        promise.align = _PROMISE_ALIGN
        # No one is waiting on a coroutine that has not been handed out.
        entry.store(ir.Constant(_I8_PTR, None), _gep_field(entry, promise, 0))
        # `coro.id`'s promise argument is what makes `coro.promise` able
        # to find this alloca again from nothing but the handle: LLVM
        # gives it a known offset in the frame.
        coro_id = entry.call(
            self.runtime.coro("id"),
            [
                ir.Constant(_I32, _PROMISE_ALIGN),
                entry.bitcast(promise, _I8_PTR),
                ir.Constant(_I8_PTR, None),
                ir.Constant(_I8_PTR, None),
            ],
            name="coro.id",
        )
        size = entry.call(self.runtime.coro("size.i64"), [], name="coro.size")
        frame = entry.call(
            self.runtime.alloc(), [size, self.runtime.no_op_destroy()], name="coro.frame"
        )
        handle = entry.call(self.runtime.coro("begin"), [coro_id, frame], name="coro.handle")

        final_block = llvm_fn.append_basic_block("coro.final")
        cleanup_block = llvm_fn.append_basic_block("coro.cleanup")
        suspend_block = llvm_fn.append_basic_block("coro.suspend")
        # **The initial suspend**, and `spawn` is why it exists. asyncio's
        # `create_task` does not start the coroutine — it schedules it —
        # so `spawn f()` has to produce a task that has not run a single
        # instruction of `f`. An LLVM coroutine begins executing when its
        # function is called, and suspending immediately is the only way
        # to hand back a handle to something not yet started. C++20
        # spells this `initial_suspend`.
        #
        # It costs a direct call one `coro.resume` to get going, which is
        # exactly `await coro` in asyncio: entering the coroutine eagerly.
        initial = entry.call(
            self.runtime.coro("suspend"),
            [self.runtime.token_none(), ir.Constant(_I1, 0)],
            name="coro.initial",
        )
        switch = entry.switch(initial, suspend_block)
        switch.add_case(ir.Constant(_I8, 0), self._body_block)
        switch.add_case(ir.Constant(_I8, 1), cleanup_block)
        # `_finish_function_body` would otherwise append the entry->body
        # branch this switch has already made.
        self._entry_builder = None
        # But allocas still belong in the entry block, so keep a builder
        # pointed just before the switch. See `_alloca_builder`.
        alloca_builder = ir.IRBuilder(switch.parent)
        alloca_builder.position_before(switch)
        self._alloca_builder = alloca_builder
        return _Coroutine(
            coro_id=coro_id,
            handle=handle,
            promise=promise,
            final_block=final_block,
            cleanup_block=cleanup_block,
            suspend_block=suspend_block,
        )

    def _finish_coroutine(self, coro: "_Coroutine") -> None:
        builder = ir.IRBuilder(coro.final_block)
        # `isFinal=true` says the coroutine can be destroyed but never
        # resumed from here, which is what lets LLVM drop the resume arm.
        state = builder.call(
            self.runtime.coro("suspend"),
            [self.runtime.token_none(), ir.Constant(_I1, 1)],
            name="coro.state",
        )
        switch = builder.switch(state, coro.suspend_block)
        # 0 means "resumed", which a final suspend cannot be.
        resumed = builder.function.append_basic_block("coro.resumed")
        ir.IRBuilder(resumed).unreachable()
        switch.add_case(ir.Constant(_I8, 0), resumed)
        switch.add_case(ir.Constant(_I8, 1), coro.cleanup_block)

        self.builder = builder = ir.IRBuilder(coro.cleanup_block)
        memory = builder.call(
            self.runtime.coro("free"), [coro.coro_id, coro.handle], name="coro.mem"
        )
        # `omni.release` rather than `free`: the frame carries an ARC
        # header like every other heap object, so the portable leak
        # oracle's `alloc - free` stays exact (M27).
        self._emit_release(memory)
        builder.branch(coro.suspend_block)

        builder = ir.IRBuilder(coro.suspend_block)
        builder.call(
            self.runtime.coro("end"),
            [coro.handle, ir.Constant(_I1, 0), self.runtime.token_none()],
        )
        builder.ret(coro.handle)

    def _patch_phis(self, function: omniir.Function) -> None:
        reachable = {id(block) for block in omniir.reachable_blocks(function)}
        for block in function.blocks:
            terminator = block.terminator
            if terminator is None or id(block) not in reachable:
                # An unreachable predecessor was replaced by a bare
                # `unreachable`, so it carries no values to wire up.
                continue
            for target in terminator.successors():
                args = self._edge_arguments(terminator, target)
                for arg, value in zip(target.args, args):
                    # Every one of these was materialized while its own
                    # predecessor was being lowered (see
                    # `_materialize_edge_arguments`), so nothing is
                    # emitted here — this pass only wires up values that
                    # already exist, in blocks that are already finished.
                    self._phis[id(arg)].add_incoming(
                        self._values[id(value)],
                        self._block_tails.get(id(block), self._blocks[id(block)]),
                    )

    def _materialize_edge_arguments(self, inst: omniir.Inst) -> None:
        """Resolve the values a branch carries, *before* the branch is
        emitted.

        A block argument that is a String constant needs a real
        `getelementptr`, and an instruction has to go somewhere. The
        right somewhere is this predecessor, ahead of its terminator: it
        dominates the phi, which is what LLVM requires. Doing it later,
        while patching phis, would append to a block that already ends in
        a branch — invalid IR, and the failure surfaces as a parse error
        a long way from the cause.
        """
        for operand in inst.operands:
            if id(operand) not in self._values:
                self._values[id(operand)] = self._value(operand)

    @staticmethod
    def _edge_arguments(terminator: omniir.Inst, target: omniir.Block) -> tuple:
        if terminator.op == "switch":
            return ()  # a match arm reads its payload from the subject
        if terminator.op == "br":
            return terminator.operands
        then_block, _ = terminator.successors()
        then_argc = terminator.attrs["then_argc"]
        if target is then_block:
            return terminator.operands[1 : 1 + then_argc]
        return terminator.operands[1 + then_argc :]

    # -- values -------------------------------------------------------------------

    def _value(self, value: omniir.Value) -> ir.Value:
        cached = self._values.get(id(value))
        if cached is not None:
            return cached
        if isinstance(value, omniir.Const):
            return self._constant(value)
        if isinstance(value, omniir.Undef):
            llvm_type = self._llvm_type(value.type)
            # Reached only on a path the type checker already proved
            # impossible (it rejects use-before-assignment), so a
            # well-defined zero is preferable to LLVM's `undef`, whose
            # value may differ between two reads of the same register.
            return ir.Constant(llvm_type, None)
        if isinstance(value, omniir.GlobalRef):
            return self._globals[value.global_name]
        if isinstance(value, omniir.FuncRef):
            target = self._functions_by_name.get(value.func_name)
            if target is None:
                raise LLVMCodegenError(
                    f"the native backend doesn't know the function "
                    f"'{value.func_name}'"
                )
            return target
        existing = self._values.get(id(value))
        if existing is None:  # pragma: no cover - the verifier rules this out
            raise LLVMCodegenError(f"OmniIR value {value} was used before it was defined")
        return existing

    def _constant(self, const: omniir.Const) -> ir.Value:
        if isinstance(const.type, StringType):
            return self._string_constant(const.value)
        if isinstance(const.type, BoolType):
            return ir.Constant(_I1, int(const.value))
        if isinstance(const.type, FloatType):
            return ir.Constant(_F64, float(const.value))
        if isinstance(const.type, omniir.VoidType):
            # The placeholder result of a statement-position `print` or
            # `exit`; never actually read.
            return ir.Constant(_I32, 0)
        return ir.Constant(self._llvm_type(const.type), const.value)

    def _operands(self, inst: omniir.Inst) -> list[ir.Value]:
        return [self._value(operand) for operand in inst.operands]

    # -- instructions ----------------------------------------------------------------

    def _emit(self, inst: omniir.Inst) -> None:
        handler = getattr(self, f"_emit_{inst.op}", None)
        if handler is None:
            raise LLVMCodegenError(
                f"the native backend has no lowering for the OmniIR instruction '{inst.op}'"
            )
        result = handler(inst)
        if result is not None:
            self._values[id(inst)] = result

    # arithmetic ---------------------------------------------------------------------

    #: The source operator each checked-arithmetic opcode came from —
    #: only for the panic wording, which quotes what was written.
    _CHECKED_INT_OP = {"iadd": "+", "isub": "-", "imul": "*"}

    def _emit_arith(self, inst: omniir.Inst) -> ir.Value:
        """Through a checked helper, not a bare `add`/`sub`/`mul`.

        A wrapped result is representable but wrong, and it is the only
        way a correct-looking Omni program could produce a number that is
        not the answer. M39, spec/09.

        **Plain `Int` only.** M17's sized integers are deliberately not
        range-checked at their own widths — spec/03 says so in as many
        words, and `Int8 + Int8` is computed wide rather than wrapped —
        so they keep the bare instruction. Giving them the same rule is
        real work and its own milestone; see docs/roadmap.md.
        """
        left, right = self._operands(inst)
        op = self._CHECKED_INT_OP[inst.op]
        if inst.attrs.get("no_overflow"):
            # **The check was proved redundant**, not turned off: see
            # `ir/lower.py`'s `_NO_OVERFLOW` for the proof and for why
            # there is no flag that does this.
            #
            # `nsw` is the whole point. Without it LLVM has to assume the
            # add can wrap, and a loop counter that might wrap has no
            # computable trip count -- which costs unrolling, hoisting
            # the bound load out of the loop, and vectorisation
            # eligibility. Emitting a plain `add` without `nsw` would
            # remove the call and keep the pessimism.
            return getattr(self.builder, _INT_ARITH[inst.op])(
                left, right, flags=("nsw",)
            )
        if isinstance(inst.type, SizedIntType):
            # M40 — checked at the sized width, signed or unsigned.
            return self.builder.call(
                self.runtime.int_arith_sized(op, inst.type.bits, inst.type.signed),
                [left, right],
            )
        if left.type != _I64:
            return getattr(self.builder, _INT_ARITH[inst.op])(left, right)
        return self.builder.call(self.runtime.int_arith(op), [left, right])

    _emit_iadd = _emit_isub = _emit_imul = _emit_arith

    def _emit_idiv(self, inst: omniir.Inst) -> ir.Value:
        """Through a checked helper, not a bare `sdiv`.

        `sdiv`/`srem` by zero and `INT_MIN / -1` are **undefined
        behaviour** in LLVM, and on x86 they raise SIGFPE — so a
        compiled Omni program used to die on signal 8 with no message
        where `omni run` printed `error: division by zero in '/'` and
        exited 1. M34, spec/09.
        """
        left, right = self._operands(inst)
        op = "/" if inst.op == "idiv" else "%"
        if isinstance(inst.type, SizedIntType):
            # M40 — checked at the sized width, signed or unsigned.
            return self.builder.call(
                self.runtime.int_divide_sized(op, inst.type.bits, inst.type.signed),
                [left, right],
            )
        return self.builder.call(self.runtime.int_divide(op), [left, right])

    _emit_imod = _emit_idiv

    def _emit_float_arith(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return getattr(self.builder, _FLOAT_ARITH[inst.op])(left, right)

    _emit_fadd = _emit_fsub = _emit_fmul = _emit_fdiv = _emit_frem = _emit_float_arith

    def _emit_ineg(self, inst: omniir.Inst) -> ir.Value:
        # `-INT_MIN` is the overflow `abs(INT_MIN)` already refuses,
        # spelled differently. M39 — plain `Int` only, as in `_emit_arith`.
        operand = self._operands(inst)[0]
        if operand.type != _I64:
            return self.builder.neg(operand)
        return self.builder.call(self.runtime.int_negate(), [operand])

    def _emit_fneg(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.fneg(self._operands(inst)[0])

    # -- M41: bitwise ------------------------------------------------------
    #
    # `and`/`or`/`xor` on a fixed-width value are total — every bit
    # pattern of that width is a value of that type — so these are the
    # only integer instructions Omni emits with no check attached. One
    # instruction each, no branch, no flag test. That is the point of
    # putting bit manipulation on the integer types themselves.

    def _emit_wadd(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.add(left, right)

    def _emit_wsub(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.sub(left, right)

    def _emit_wmul(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        # No `nsw`/`nuw`: LLVM's plain `mul` is two's-complement
        # wrapping, which *is* the defined answer here. The overflow
        # flags are what make `imul` a checked operation, and their
        # absence is what makes this one modular.
        return self.builder.mul(left, right)

    def _emit_band(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.and_(left, right)

    def _emit_bor(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.or_(left, right)

    def _emit_bxor(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.xor(left, right)

    def _emit_bnot(self, inst: omniir.Inst) -> ir.Value:
        # `~x` is `x ^ -1`: LLVM has no `not` on integers, and
        # `builder.not_` emits exactly this.
        return self.builder.not_(self._operands(inst)[0])

    def _emit_shl(self, inst: omniir.Inst) -> ir.Value:
        return self._emit_shift(inst, left_shift=True)

    def _emit_shr(self, inst: omniir.Inst) -> ir.Value:
        return self._emit_shift(inst, left_shift=False)

    def _emit_shift(self, inst: omniir.Inst, left_shift: bool) -> ir.Value:
        """`<<` and `>>`, with the two facts LLVM will not give for free.

        **A count at or past the width is defined**, not undefined:
        every bit moves out, so the answer is 0 — or all-ones for an
        arithmetic `>>` of a negative value, which is the same rule
        applied to the sign. LLVM's `shl`/`ashr`/`lshr` produce `poison`
        there and C leaves it undefined, which is the origin of a
        well-known family of bugs (`hash >> (64 - k)` with `k == 0` is
        ordinary, correct code). A `select` on the count costs one
        compare and no branch, and Phase D deletes it wherever the count
        is a constant in range.

        **A negative count panics**, because it has no defined answer at
        any width — the same standing as a negative array index.

        `>>` is arithmetic for a signed type and logical for an unsigned
        one, decided by the operand's own type exactly as `<` already is.
        """
        value, count = self._operands(inst)
        value_type = inst.operands[0].type
        signed = not (isinstance(value_type, SizedIntType) and not value_type.signed)
        width = value.type.width

        # The count arrives as whatever integer type it was written at;
        # LLVM needs both operands of a shift to share a type.
        if count.type.width > width:
            in_range = self.builder.icmp_signed(
                "<", count, ir.Constant(count.type, width)
            )
            negative = self.builder.icmp_signed("<", count, ir.Constant(count.type, 0))
            narrowed = self.builder.trunc(count, value.type)
        else:
            widened = (
                self.builder.sext(count, value.type)
                if count.type.width < width
                else count
            )
            in_range = self.builder.icmp_signed(
                "<", widened, ir.Constant(value.type, width)
            )
            negative = self.builder.icmp_signed("<", widened, ir.Constant(value.type, 0))
            narrowed = widened

        ok_block = self.builder.append_basic_block("shift.ok")
        bad_block = self.builder.append_basic_block("shift.neg")
        self.builder.cbranch(negative, bad_block, ok_block)

        self.builder.position_at_end(bad_block)
        self.builder.call(
            self.runtime.panic(),
            [
                self.build_message(
                    "error: negative shift amount ",
                    self._stringify_int(self._widen_to_i64(count)),
                    f" in '{'<<' if left_shift else '>>'}' — a shift count says how "
                    f"many bits to move, and there is no such thing as moving a "
                    f"negative number of them",
                )
            ],
        )
        self.builder.unreachable()

        self.builder.position_at_end(ok_block)
        if left_shift:
            shifted = self.builder.shl(value, narrowed)
            overshot = ir.Constant(value.type, 0)
        elif signed:
            shifted = self.builder.ashr(value, narrowed)
            # Every bit moved out leaves the sign behind: `x >> 64` is
            # `x >> 63` repeated, which is 0 or -1.
            overshot = self.builder.ashr(value, ir.Constant(value.type, width - 1))
        else:
            shifted = self.builder.lshr(value, narrowed)
            overshot = ir.Constant(value.type, 0)
        return self.builder.select(in_range, shifted, overshot)

    def _widen_to_i64(self, value: ir.Value) -> ir.Value:
        if value.type == _I64:
            return value
        if value.type.width < 64:
            return self.builder.sext(value, _I64)
        return self.builder.trunc(value, _I64)

    def _emit_not(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.not_(self._operands(inst)[0])

    def _emit_icmp(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        # M40 — an unsigned sized integer compares unsigned: `UInt8` 200 is
        # 200, not the -56 a signed compare would see. Ordering flips;
        # `==`/`!=` are the same either way. A comparison against a bare
        # `Int` literal (`byte > 0`) still counts as unsigned, because the
        # sized operand is what fixes the interpretation.
        if any(
            isinstance(op.type, SizedIntType) and not op.type.signed for op in inst.operands
        ):
            return self.builder.icmp_unsigned(inst.attrs["pred"], left, right)
        return self.builder.icmp_signed(inst.attrs["pred"], left, right)

    def _emit_fcmp(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.fcmp_ordered(_FLOAT_PREDICATES[inst.attrs["pred"]], left, right)

    def _emit_select(self, inst: omniir.Inst) -> ir.Value:
        condition, when_true, when_false = self._operands(inst)
        return self.builder.select(condition, when_true, when_false)

    # numbers (M34) ------------------------------------------------------------------
    #
    # Single intrinsics or a short checked helper. None of them calls
    # libm and none allocates.

    def _emit_iabs(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.int_abs(), self._operands(inst))

    def _emit_fabs(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.intrinsic("fabs"), self._operands(inst))

    def _emit_fsqrt(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.intrinsic("sqrt"), self._operands(inst))

    def _emit_fpow(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.intrinsic("pow", 2), self._operands(inst))

    # `minimum`/`maximum`, not `minnum`/`maxnum` — see opcodes.py. Seven
    # instructions dearer on x86, and the difference buys a specified
    # answer for `min(-0.0, 0.0)`.

    def _emit_fmin(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.intrinsic("minimum", 2), self._operands(inst))

    def _emit_fmax(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.intrinsic("maximum", 2), self._operands(inst))

    def _emit_f_to_int(self, inst: omniir.Inst) -> ir.Value:
        helper = self.runtime.float_to_int(inst.attrs["mode"])
        return self.builder.call(helper, self._operands(inst))

    def _emit_array_sort(self, inst: omniir.Inst) -> None:
        helper = self.runtime.array_sort(inst.attrs["order"])
        self.builder.call(helper, self._operands(inst))

    def _emit_array_reverse(self, inst: omniir.Inst) -> None:
        array = self._operands(inst)[0]
        element = self.runtime.array_element_type(array.type)
        if element is None:
            raise LLVMCodegenError("'reverse' expects an Array")
        self.builder.call(self.runtime.array_reverse(element), [array])

    def _emit_sitofp(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.sitofp(self._operands(inst)[0], _F64)

    def _emit_trunc(self, inst: omniir.Inst) -> ir.Value:
        value = self._operands(inst)[0]
        target = self._llvm_type(inst.type)
        if value.type.width == target.width:
            return value
        if value.type.width < target.width:
            return self.builder.sext(value, target)
        return self.builder.trunc(value, target)

    def _emit_sext(self, inst: omniir.Inst) -> ir.Value:
        value = self._operands(inst)[0]
        target = self._llvm_type(inst.type)
        signed = getattr(inst.operands[0].type, "signed", True)
        if value.type.width >= target.width:
            return self.builder.trunc(value, target)
        return self.builder.sext(value, target) if signed else self.builder.zext(value, target)

    _emit_zext = _emit_sext

    # reference counting -------------------------------------------------------------

    def _emit_dup(self, inst: omniir.Inst) -> ir.Value:
        value = self._operands(inst)[0]
        class_name = self._value_class_handle(value)
        if class_name is not None:
            # **A new address, not the same one.** For a reference type a
            # `dup` is a retain and the two values are the same pointer;
            # for a value class "make this mine" means a distinct copy,
            # so the result is fresh frame storage with the bytes copied
            # into it. `dup` stays one opcode -- its contract was already
            # "make this mine" and the backend knows the mechanism from
            # the type.
            copy = self._value_class_storage(class_name)
            self.runtime.emit_copy_init(self.builder, copy, value)
            return copy
        self._emit_retain(value)
        # The +1 and the +0 are the same machine pointer; they differ
        # only in what the holder owes, which OmniIR tracked and LLVM has
        # no notion of.
        return value

    def _emit_drop(self, inst: omniir.Inst) -> None:
        value = self._operands(inst)[0]
        class_name = self._value_class_handle(value)
        if class_name is not None:
            # Field-wise, and **no free**: the storage is the frame's.
            self.runtime._emit_value_class_destroy(self.builder, value, class_name)
            return
        self._emit_release(value)

    def _returns_value_class(self, function: "omniir.Function") -> "str | None":
        """The class name if this function returns a value class by
        **sret**, else None.

        A value class is an address while it is a local, and a local's
        address dies with the frame, so `return Point { ... }` cannot
        hand one back: the caller would read bytes that the next call
        overwrites. It is a real bug and it survives casual testing,
        because the dead frame is usually still intact until something
        else uses the stack -- `var r = make()` reads it in time and
        `println(make().x)` does not, which is how this was found.

        So the caller allocates the storage and passes its address as a
        hidden **first** parameter; the function copies into it and
        returns void. C's struct-return ABI, and SILGen's.

        **No `noalias` on the out-pointer.** It is a real claim about the
        caller's storage, it buys nothing this backend can currently use,
        and the one miscompile this project has had came from the IR
        asserting something that was not true -- with LLVM's pipeline now
        on at -O2, a false `noalias` would be acted upon rather than
        ignored.
        """
        if function.is_coroutine:
            # An `async def` returns a *handle*; the value lives in the
            # promise, and that path is already indirect.
            return None
        type_ = function.return_type
        if not isinstance(type_, ClassTypeRef):
            return None
        return None if self._is_ref_class(type_.name) else type_.name

    def _value_class_handle(self, value: ir.Value) -> "str | None":
        """The class name if `value` is a *handle to* a value class —
        `%Class.X*` where `X` is one — else None.

        The inverse question from `_value_class_of`, which asks about the
        bare struct in storage. Both are needed because the two forms
        exist at once: an address while the value is a local, a struct
        where it is stored."""
        class_name = self._class_of(value.type)
        if class_name is None or self._is_ref_class(class_name):
            return None
        return class_name

    # objects ---------------------------------------------------------------------------

    def _emit_class_new(self, inst: omniir.Inst) -> ir.Value:
        class_name = inst.attrs["class"]
        if not self._is_ref_class(class_name):
            # **A value class is always frame storage**, with no ARC
            # header and no `malloc`, whatever `ir/opt.py` concluded
            # about escape: there is nothing to escape, because the value
            # is copied into whatever outlives the frame. That is the
            # entire performance claim of this milestone, so it is also
            # where a regression would hide -- hence the allocation
            # counter is the test rather than the clock.
            #
            # Everything after this point is shared, and must be: the
            # zeroing and the field initialisation below are what make
            # `Point { x: 1, y: 2 }` hold 1 and 2.
            instance = self._value_class_storage(class_name)
        else:
            # D4 — `ir/opt.py` proved this object never leaves the
            # frame, so it is an `alloca` rather than a `malloc`.
            # Everything below is identical either way: a promoted
            # instance carries the same ARC header at the same offset.
            instance = (
                self._stack_allocate_instance(class_name)
                if inst.attrs.get("stack")
                else self._allocate_instance(class_name)
            )
        operands = self._operands(inst)
        struct_type = self._class_types[class_name]
        if len(operands) < len(struct_type.elements):
            # **A class with `__init__` is constructed in two steps**, and
            # this is the gap between them. `class_new` here carries *no*
            # field operands — `Player("Aria", 100)` lowers to an empty
            # `class_new` followed by `call @Player.__init__` — so the
            # payload is whatever the allocator last left there, and
            # `__init__`'s `field_store` releases the previous occupant of
            # every slot it writes. Releasing uninitialized memory
            # decrements a reference count at a garbage address.
            #
            # It is not theoretical and it is not an ASan artifact:
            # `examples/17` segfaults under
            # `MallocNanoZone=0 MallocPreScribble=1`, which is macOS's
            # own allocator filling fresh blocks rather than a sanitizer
            # instrumenting the program. It survived until now only
            # because a fresh page reads as zero and
            # `omni.release(null)` returns immediately — so the bug was
            # invisible to the output diff, to `alloc - free`, and to
            # `leaks`, all three of which pass on it.
            #
            # **Zero the payload, which is Java's model** — fields hold
            # their type's zero before the constructor body runs — and
            # the model `examples/17`'s own comments say Omni's
            # encapsulation follows. One `store zeroinitializer` that
            # LLVM lowers to the best sequence for the layout, on a line
            # the allocation just touched. It is also why this is not
            # "make `__init__`'s stores initializing": a constructor that
            # assigns a field twice on one path *must* release the first
            # value, and only a zeroed slot makes both the first store
            # and the second correct without a definite-assignment
            # analysis to tell them apart.
            self.builder.store(ir.Constant(struct_type, None), instance)
        for index, value in enumerate(operands):
            # `emit_copy_init` rather than a bare store, so a field whose
            # own type is a value class is *copied* into the inline slot
            # rather than having an address written into it. Identical to
            # the store it replaces for every reference-typed field,
            # which is every field until a declaration becomes a value
            # type (`emit_copy_init` retains, and `class_new`'s operands
            # arrive already owned -- see the `consumes` note below).
            self._init_storage(
                self._class_field_ref(self.builder, instance, index),
                value,
                inst,
                index,
            )
        return instance

    def _init_storage(
        self, slot: ir.Value, value: ir.Value, inst: omniir.Inst, index: int
    ) -> None:
        """Write an operand into a fresh storage slot — a class field at
        construction, an enum payload, a closure capture, an
        array-literal element.

        **Whether the write takes over the operand's reference or adds
        one is OmniIR's question, not this backend's**, and
        `consumes_operand` is where the answer lives. `class_new` and
        `enum_new` consume every operand; `array_init` consumes its
        value; `array_push` and `map_set` consume nothing, which is why
        those go through the runtime's own copy instead of here.

        Getting it wrong is a leak rather than a crash, and for a value
        class it is a leak the reference-type path never had: for a
        reference type "consumed" means a plain store, which is already
        what it did, so the bug could only appear once a value class's
        copy started retaining fields. `Regex` leaked 89 objects and
        `Node` 34 in `21_regex.om` -- found by the `alloc == free` oracle
        and by nothing else, since the output was correct throughout.

        The counterpart of `_read_storage`, and one function for the same
        reason: four sites write a fresh storage slot, and four copies of
        this rule would be four chances to get it wrong.
        """
        self._init_payload(slot, value, omniir.consumes_operand(inst, index))

    def _init_payload(self, slot: ir.Value, value: ir.Value, consumed: bool) -> None:
        """`_init_storage` with the answer already in hand.

        Exists because two callers of `_construct_enum` have no OmniIR
        instruction to ask: a weak read building `Some(p)`, and the file
        builtins building `Ok`/`Err`. Both hand over a value whose +1
        they just took — the weak read retains immediately before, and
        the builtins build the string themselves — so both consume, but
        they say so rather than inheriting it from a default nobody
        checks.
        """
        if self._value_class_of(slot.type.pointee) is None:
            if not consumed:
                self._emit_retain(value)
            self.builder.store(value, slot)
            return
        self.runtime.emit_copy_init(self.builder, slot, value, consumed=consumed)

    def _value_class_storage(self, class_name: str) -> ir.Value:
        """One entry-block `alloca` holding a value class's bytes.

        The bare struct, with **no ARC header**: nothing retains or
        releases these bytes, and the frame owns them. `_llvm_type`
        gives `%Class.X*` for a value class precisely so that every
        existing `field_load`, `field_store`, method call and `__init__`
        keeps working on this pointer unchanged -- SILGen's `alloc_stack`
        model, and the reason this milestone is a backend change rather
        than an OmniIR one.

        **In the entry block**, so a value class constructed inside a
        loop is one slot reused rather than a frame that grows per
        iteration. Reuse is sound for the same reason it is for D4's
        promoted objects: the previous occupant was destroyed at the end
        of its scope, and a value that crosses a loop back edge is
        copied into whatever holds it.
        """
        assert self._alloca_builder is not None, "a value class needs an entry block"
        return self._alloca_builder.alloca(
            self._class_types[class_name], name=f"{class_name.lower()}.storage"
        )

    def _is_ref_class(self, class_name: str) -> bool:
        module = self._ir_module
        if module is None:
            return True
        layout = module.classes.get(class_name)
        return True if layout is None else layout.is_ref

    def _non_owning_field_indices(self, class_name: str) -> set[int]:
        module = self._ir_module
        if module is None:
            return set()
        layout = module.classes.get(class_name)
        if layout is None:
            return set()
        non_owning = layout.weak_fields | layout.unowned_fields
        return {
            index
            for index, (name, _) in enumerate(layout.fields)
            if name in non_owning
        }

    def _emit_field_load(self, inst: omniir.Inst) -> ir.Value:
        obj = self._operands(inst)[0]
        class_name = self._class_operand(obj, "field access")
        index = self._field_index(class_name, inst.attrs["field"])
        return self._read_storage(self._class_field_ref(self.builder, obj, index))

    def _read_storage(self, slot: ir.Value, name: str = "") -> ir.Value:
        """The value held in a storage slot, as the IR expects it.

        A load for everything today, and for every reference type ever.
        For a **value class** it is the slot *address* itself, unloaded:
        the storage is the value, `_llvm_type` says a value class is an
        address, and loading would produce a bare struct where the IR
        wants a pointer -- then whoever needed an address again would
        have to take one, handing out a pointer to a temporary.

        The counterpart of `_storage_type`, and the reason it is one
        function: every place that reads storage — a class field, a
        global, an array element, an enum payload, a closure capture —
        has to make the same choice, and five copies of the rule is five
        chances for one to be a load that should not be.
        """
        return self.read_slot(self.builder, slot, name)

    def _emit_field_store(self, inst: omniir.Inst) -> None:
        obj, value = self._operands(inst)
        class_name = self._class_operand(obj, "field assignment")
        index = self._field_index(class_name, inst.attrs["field"])
        # The inherited slot-store convention: retain the new value
        # *before* releasing the old one, so `p.x = p.x` cannot free the
        # value between the two.
        self._store_into_slot(
            self._class_field_ref(self.builder, obj, index), value, initialize=False
        )

    # -- weak / unowned fields (M30) --------------------------------------

    def _construct_enum(
        self,
        layout: omniir.EnumLayout,
        variant: str,
        values,
        *,
        consumed: bool = True,
    ) -> ir.Value:
        """Allocate one enum value of `variant` with `values` as its payload
        — the shared body of `_emit_enum_new`, factored so a weak read can
        build the `Option` it returns."""
        struct = self._variant_struct(layout, variant)
        raw = self.builder.call(
            self.runtime.alloc(),
            [self.runtime.sizeof(self.builder, struct), self._enum_destroy(layout)],
            name="opt",
        )
        typed = self.builder.bitcast(raw, struct.as_pointer())
        self.builder.store(
            ir.Constant(_I64, layout.tag_of(variant)), _gep_field(self.builder, typed, 0)
        )
        for position, value in enumerate(values):
            self._init_payload(
                _gep_field(self.builder, typed, position + 1), value, consumed
            )
        return self.builder.bitcast(raw, self._enum_struct(layout.name).as_pointer())

    def _option_payload_or_null(
        self, value: ir.Value, option_type: Type, target_llvm: ir.Type
    ) -> ir.Value:
        """The target pointer inside an `Option<T>` value — its `Some`
        payload, or a null `T*` when it is `none`. Used to take the target
        out of the value assigned to a weak field."""
        layout = self._enum_layout(option_type)
        assert layout is not None, option_type
        tag = self.builder.load(_gep_field(self.builder, value, 0))
        is_some = self.builder.icmp_signed(
            "==", tag, ir.Constant(_I64, layout.tag_of("Some"))
        )
        some_block = self.builder.append_basic_block("wsome")
        none_block = self.builder.append_basic_block("wnone")
        merge_block = self.builder.append_basic_block("wmerge")
        slot = self.builder.alloca(target_llvm, name="target")
        self.builder.cbranch(is_some, some_block, none_block)

        self.builder.position_at_end(some_block)
        some_struct = self._variant_struct(layout, "Some")
        typed = self.builder.bitcast(value, some_struct.as_pointer())
        self.builder.store(
            self.builder.load(_gep_field(self.builder, typed, 1)), slot
        )
        self.builder.branch(merge_block)

        self.builder.position_at_end(none_block)
        self.builder.store(ir.Constant(target_llvm, None), slot)
        self.builder.branch(merge_block)

        self.builder.position_at_end(merge_block)
        return self.builder.load(slot)

    def _emit_weak_store(self, inst: omniir.Inst) -> None:
        obj, value = self._operands(inst)
        field_name = inst.attrs["field"]
        kind = inst.attrs["kind"]
        class_name = self._class_operand(obj, "weak field assignment")
        index = self._field_index(class_name, field_name)
        slot = self.runtime.struct_field(self.builder, obj, index)
        target_llvm = slot.type.pointee
        if kind == "weak":
            target = self._option_payload_or_null(
                value, inst.operands[1].type, target_llvm
            )
        else:  # unowned — the value is the target pointer itself
            target = value
        target_i8 = self.builder.bitcast(target, _I8_PTR)
        # Point the field weakly at the target, and let go of whatever it
        # pointed at before. Weak-retain first so a self-assignment can't
        # free the target between the two.
        self.builder.call(self.runtime.weak_retain(), [target_i8])
        old = self.builder.load(slot)
        self.builder.call(
            self.runtime.weak_release(), [self.builder.bitcast(old, _I8_PTR)]
        )
        self.builder.store(target, slot)
        # The value we were handed (`Some(root)`, or the `owner` +1) is
        # consumed: dropping it releases the *strong* reference it carried,
        # leaving the field holding the target only weakly.
        self._emit_release(value)

    def _emit_weak_load(self, inst: omniir.Inst) -> ir.Value:
        obj = self._operands(inst)[0]
        field_name = inst.attrs["field"]
        kind = inst.attrs["kind"]
        class_name = self._class_operand(obj, "weak field access")
        index = self._field_index(class_name, field_name)
        raw = self.builder.load(self.runtime.struct_field(self.builder, obj, index))
        raw_i8 = self.builder.bitcast(raw, _I8_PTR)
        alive = self.builder.call(self.runtime.weak_is_alive(), [raw_i8])

        if kind == "unowned":
            # Panics where a weak read would be `none` — the target is gone,
            # and `unowned` trusted that it would not be.
            dead_block = self.builder.append_basic_block("unowned.dead")
            ok_block = self.builder.append_basic_block("unowned.ok")
            self.builder.cbranch(alive, ok_block, dead_block)
            self.builder.position_at_end(dead_block)
            self.runtime.emit_panic(
                self.builder,
                self._string_constant(
                    "error: unowned reference read after its target was deallocated"
                ),
            )
            self.builder.position_at_end(ok_block)
            self._emit_retain(raw)
            return raw

        # weak — build `Some(retain(p))` when alive, `none` otherwise.
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        option_llvm = self._llvm_type(inst.type)
        some_block = self.builder.append_basic_block("weak.some")
        none_block = self.builder.append_basic_block("weak.none")
        merge_block = self.builder.append_basic_block("weak.merge")
        slot = self.builder.alloca(option_llvm, name="weakopt")
        self.builder.cbranch(alive, some_block, none_block)

        self.builder.position_at_end(some_block)
        self._emit_retain(raw)
        self.builder.store(self._construct_enum(layout, "Some", [raw]), slot)
        self.builder.branch(merge_block)

        self.builder.position_at_end(none_block)
        self.builder.store(self._construct_enum(layout, "none", []), slot)
        self.builder.branch(merge_block)

        self.builder.position_at_end(merge_block)
        return self.builder.load(slot)

    # globals -----------------------------------------------------------------------------

    def _emit_global_load(self, inst: omniir.Inst) -> ir.Value:
        return self._read_storage(self._operands(inst)[0])

    def _emit_global_store(self, inst: omniir.Inst) -> None:
        slot, value = self._operands(inst)
        self._store_into_slot(slot, value, initialize=False)

    # arrays ---------------------------------------------------------------------------------

    def _emit_array_new(self, inst: omniir.Inst) -> ir.Value:
        element_type = self._storage_type(inst.attrs["element"])
        operands = self._operands(inst)
        length = operands[0] if operands else ir.Constant(_I64, 0)
        if inst.attrs.get("stack"):
            # D4 — `ir/opt.py` proved the length is a compile-time
            # constant, that nothing grows this array, and that the
            # handle never leaves the frame. Both the handle and the data
            # buffer become entry-block allocas; everything downstream
            # reads the same `{ len, cap, data }`.
            count = inst.operands[0].value if inst.operands else 0
            return self._stack_allocate_array(element_type, int(count))
        return self.builder.call(self.runtime.array_new(element_type), [length])

    def _emit_array_init(self, inst: omniir.Inst) -> None:
        array, index, value = self._operands(inst)
        # Straight into the data buffer: `array_new` already reserved
        # this index, so there is nothing to check and nothing to grow.
        data = self.runtime.array_data(self.builder, array)
        # `emit_copy_init` rather than a bare store: an element slot is
        # storage, so a value-class element is copied into it. Identical
        # to the store it replaces for a reference type, except that it
        # would also retain -- and `array_init`'s operands arrive already
        # owned, so the retain has to be skipped. Hence the slot-write is
        # explicit here and only the value-class case delegates.
        self._init_storage(self.builder.gep(data, [index], inbounds=True), value, inst, 2)

    def _emit_array_push(self, inst: omniir.Inst) -> None:
        array, value = self._operands(inst)
        self.builder.call(
            self.runtime.array_push(self._element_storage(inst.operands[1].type)),
            [array, value],
        )

    def _element_storage(self, type_: Type) -> ir.Type:
        """The storage type of a container element, from the *element's*
        OmniIR type rather than from the lowered value's LLVM type.

        They differ for a value class and only for a value class: the
        lowered value is an address (`%Class.X*`) while the element in
        the buffer is the bare struct (`%Class.X`), and the runtime
        helpers are keyed and mangled on the latter. Reading it off
        `value.type` is what produced `%Array.p.Class_Point*` where
        `%Array.Class_Point*` was wanted — two different arrays for one
        Omni type.
        """
        return self._storage_type(type_)

    def _emit_array_get(self, inst: omniir.Inst) -> ir.Value:
        array, index = self._operands(inst)
        return self.builder.call(
            self.runtime.array_get(self._storage_type(inst.type)), [array, index]
        )

    def _emit_array_at(self, inst: omniir.Inst) -> ir.Value:
        array, index = self._operands(inst)
        data = self.runtime.array_data(self.builder, array)
        return self._read_storage(self.builder.gep(data, [index], inbounds=True))

    def _emit_array_set(self, inst: omniir.Inst) -> None:
        array, index, value = self._operands(inst)
        self.builder.call(
            self.runtime.array_set(self._element_storage(inst.operands[2].type)),
            [array, index, value],
        )

    def _emit_array_len(self, inst: omniir.Inst) -> ir.Value:
        return self.runtime.array_len(self.builder, self._operands(inst)[0])

    def _emit_array_pop(self, inst: omniir.Inst) -> ir.Value:
        array = self._operands(inst)[0]
        element = self._storage_type(inst.type)
        arguments = [array]
        if self._value_class_of(element) is not None:
            # The helper copies the popped element out into storage the
            # caller owns, rather than returning a pointer past the end
            # of the buffer — see `array_pop` for why.
            arguments.append(self._value_class_storage(self._class_of(self._llvm_type(inst.type))))
        return self.builder.call(self.runtime.array_pop(element), arguments)

    def _emit_array_contains(self, inst: omniir.Inst) -> ir.Value:
        """`x in a` — the scan comes from the runtime, the comparison
        from the same type-directed generator `==` uses, so the two
        cannot drift apart about what equality means."""
        array, value = self._operands(inst)
        element = inst.operands[1].type
        return self.builder.call(
            self.runtime.array_contains(
                self._element_storage(element),
                lambda builder, a, b: self._equal_values(builder, element, a, b),
            ),
            [array, value],
        )

    # maps ------------------------------------------------------------------------------------

    def _map_types(self, type_: Type) -> tuple[ir.Type, ir.Type]:
        assert isinstance(type_, MapType)
        return self._storage_type(type_.key), self._storage_type(type_.value)

    def _emit_map_new(self, inst: omniir.Inst) -> ir.Value:
        key_type = self._storage_type(inst.attrs["key"])
        value_type = self._storage_type(inst.attrs["value"])
        return self.builder.call(self.runtime.map_new(key_type, value_type), [])

    def _emit_map_set(self, inst: omniir.Inst) -> None:
        map_value, key, value = self._operands(inst)
        key_type, value_type = self._map_types(inst.operands[0].type)
        self.builder.call(
            self.runtime.map_set(key_type, value_type), [map_value, key, value]
        )

    def _emit_map_get(self, inst: omniir.Inst) -> ir.Value:
        map_value, key = self._operands(inst)
        key_type, value_type = self._map_types(inst.operands[0].type)
        return self.builder.call(self.runtime.map_get(key_type, value_type), [map_value, key])

    def _emit_map_has(self, inst: omniir.Inst) -> ir.Value:
        map_value, key = self._operands(inst)
        key_type, value_type = self._map_types(inst.operands[0].type)
        return self.builder.call(self.runtime.map_has(key_type, value_type), [map_value, key])

    def _emit_map_remove(self, inst: omniir.Inst) -> None:
        map_value, key = self._operands(inst)
        key_type, value_type = self._map_types(inst.operands[0].type)
        self.builder.call(self.runtime.map_remove(key_type, value_type), [map_value, key])

    def _emit_map_keys(self, inst: omniir.Inst) -> ir.Value:
        map_value = self._operands(inst)[0]
        key_type, value_type = self._map_types(inst.operands[0].type)
        return self.builder.call(self.runtime.map_keys(key_type, value_type), [map_value])

    def _emit_map_values(self, inst: omniir.Inst) -> ir.Value:
        map_value = self._operands(inst)[0]
        key_type, value_type = self._map_types(inst.operands[0].type)
        return self.builder.call(self.runtime.map_values(key_type, value_type), [map_value])

    def _emit_map_len(self, inst: omniir.Inst) -> ir.Value:
        return self.runtime.map_len(self.builder, self._operands(inst)[0])

    # strings --------------------------------------------------------------------------------------

    def _emit_str_concat(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self._concat_strings(left, right)

    def _emit_str_append(self, inst: omniir.Inst) -> ir.Value:
        # One call, because the body is a branch, two memcpys and an
        # atomic load — real code, and it belongs next to the other
        # String internals rather than inlined at every `acc = acc + x`
        # in the program.
        return self.builder.call(self.runtime.string_append(), self._operands(inst))

    def _emit_str_cmp(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        # `strcmp` returns negative / zero / positive, so every one of
        # the six relational operators is that result compared against 0.
        comparison = self.builder.call(self._strcmp(), [left, right])
        return self.builder.icmp_signed(inst.attrs["pred"], comparison, ir.Constant(_I32, 0))

    def _emit_str_len(self, inst: omniir.Inst) -> ir.Value:
        # M42 — the cached byte length, measured once. Not `strlen`:
        # `while i < len(s)` rescanned the whole string every iteration
        # and made an ordinary loop accidentally O(n²).
        return self.runtime.string_length(self.builder, self._operands(inst)[0])

    def _emit_str_contains(self, inst: omniir.Inst) -> ir.Value:
        haystack, needle = self._operands(inst)
        found = self.builder.call(self._strstr(), [haystack, needle])
        return self.builder.icmp_unsigned("!=", found, ir.Constant(_I8_PTR, None))

    def _emit_str_index(self, inst: omniir.Inst) -> ir.Value:
        text, index = self._operands(inst)
        return self.builder.call(self.runtime.string_char_at(), [text, index])

    def _emit_to_str(self, inst: omniir.Inst) -> ir.Value:
        op_type = inst.operands[0].type
        value = self._operands(inst)[0]
        if isinstance(op_type, NoneType):
            # M49 -- the unit value renders as `None`, the same text the
            # `Any` box's own `to_string` emits for its `None` tag above.
            # Dispatched on the OmniIR type, not the LLVM one, because
            # the representation is an `i1` and is therefore
            # indistinguishable from a `Bool` by the time
            # `_stringify_value` sees it -- which is exactly how this
            # printed `false` against the interpreter's `None`.
            return self._string_constant("None")
        if isinstance(op_type, SizedIntType):
            # M40 — width and signedness come from the OmniIR type, which
            # the raw i8/i16/… value cannot carry. Widen to i64 and render
            # signed or unsigned, matching the print path.
            if op_type.bits < 64:
                value = (
                    self.builder.sext(value, _I64)
                    if op_type.signed
                    else self.builder.zext(value, _I64)
                )
            return (
                self._stringify_int(value)
                if op_type.signed
                else self._stringify_uint(value)
            )
        return self._stringify_value(value)

    # The String library (M33). Each of these is one call to a helper in
    # `llvm_runtime.py` — the work lives there because it is real code
    # with loops and bounds checks, and because putting it behind a
    # named function means one definition per module however many times
    # a program calls it.

    def _emit_str_split(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_split(), self._operands(inst))

    def _emit_str_join(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_join(), self._operands(inst))

    def _emit_str_trim(self, inst: omniir.Inst) -> ir.Value:
        helper = self.runtime.string_trim(inst.attrs["side"])
        return self.builder.call(helper, self._operands(inst))

    def _emit_str_case(self, inst: omniir.Inst) -> ir.Value:
        helper = self.runtime.string_case(inst.attrs["case"] == "upper")
        return self.builder.call(helper, self._operands(inst))

    def _emit_str_replace(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_replace(), self._operands(inst))

    def _emit_str_repeat(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_repeat(), self._operands(inst))

    def _emit_str_find(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_find(), self._operands(inst))

    def _emit_str_starts_with(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(
            self.runtime.string_has_affix(at_end=False), self._operands(inst)
        )

    def _emit_str_ends_with(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(
            self.runtime.string_has_affix(at_end=True), self._operands(inst)
        )

    def _emit_str_substring(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_substring(), self._operands(inst))

    def _emit_str_chars(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_chars(), self._operands(inst))

    def _emit_str_is_int(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_is_int(), self._operands(inst))

    def _emit_str_to_int(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_to_int(), self._operands(inst))

    def _emit_str_is_float(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_is_float(), self._operands(inst))

    def _emit_str_to_float(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.string_to_float(), self._operands(inst))

    # calls -------------------------------------------------------------------------------------------

    def _emit_call(self, inst: omniir.Inst) -> ir.Value | None:
        callee = inst.operands[0]
        assert isinstance(callee, omniir.FuncRef)
        target = self._functions_by_name.get(callee.func_name)
        if target is None:
            # Every synthesized helper now has its own opcode, so a
            # `call` naming something the module does not define is a
            # real missing function rather than a per-class helper to
            # conjure. `Point.__eq__` used to arrive here as a symbol
            # that this re-parsed to decide what to build; `value_eq`
            # carries the type instead.
            raise LLVMCodegenError(
                f"the native backend doesn't support calling "
                f"'{callee.func_name}' yet"
            )
        ir_callee = self._ir_module.functions.get(callee.func_name) if self._ir_module else None
        arguments = self._operands(inst)[1:]
        sret_class = (
            self._returns_value_class(ir_callee) if ir_callee is not None else None
        )
        if sret_class is not None:
            # The caller owns the result's storage. Frame storage, in the
            # entry block, so a call inside a loop reuses one slot -- the
            # previous result was copied into whatever holds it (or
            # destroyed) before the next iteration reaches here.
            out = self._value_class_storage(sret_class)
            self.builder.call(target, [out, *arguments])
            return out
        result = self.builder.call(target, arguments)
        if ir_callee is not None and ir_callee.is_coroutine:
            return self._drive_to_completion(result, ir_callee)
        return None if isinstance(result.type, ir.VoidType) else result

    def _drive_to_completion(
        self, handle: ir.Value, function: omniir.Function
    ) -> ir.Value | None:
        """Run a called `async def` to its result and hand that back.

        In M28b there is nothing to drive: with no `spawn`, a coroutine
        reaches its final suspend on the initial call, so the value is
        already in the promise. This reads it out and destroys the frame.

        That is not a shortcut around the scheduler — it is what
        `omni run` does. spec/06 is explicit that a directly called async
        function has already run to completion by the time `await` sees
        it, and that *real concurrency only comes from `spawn`*. When
        M28c adds `spawn`, a coroutine can suspend before its final one,
        and this becomes "resume until done, running other ready tasks in
        between".
        """
        # The initial suspend means the callee has not run yet. Entering
        # it eagerly is what `await coro` does in asyncio, and what
        # spec/06 describes for a directly called async function.
        self.builder.call(self.runtime.coro("resume"), [handle])
        # It may have suspended on a task of its own rather than
        # finished, so the scheduler runs until it is done.
        self.builder.call(self.runtime.await_blocking(), [handle])
        value = self._read_promise(handle, function.return_type)
        # Destroying resumes the coroutine at its cleanup path, which
        # releases the frame. Done *after* the value is read: the promise
        # lives in the frame.
        self.builder.call(self.runtime.coro("destroy"), [handle])
        return value

    def _read_promise(self, handle: ir.Value, return_type: Type) -> ir.Value | None:
        if isinstance(return_type, omniir.VoidType):
            return None
        promise = self.builder.call(
            self.runtime.coro("promise"),
            [handle, ir.Constant(_I32, _PROMISE_ALIGN), ir.Constant(_I1, 0)],
            name="coro.promise",
        )
        value_type = self._llvm_type(return_type)
        struct_ptr = self.builder.bitcast(
            promise, ir.LiteralStructType([_I8_PTR, value_type]).as_pointer()
        )
        loaded = self.builder.load(_gep_field(self.builder, struct_ptr, 1), name="coro.result")
        loaded.align = _PROMISE_ALIGN
        return loaded

    # -- M28c: spawn and await ------------------------------------------

    def _emit_spawn(self, inst: omniir.Inst) -> ir.Value:
        """`spawn f(args)` — start nothing, schedule everything.

        The call returns at `f`'s initial suspend, so the handle names a
        coroutine that has not executed a single instruction. Wrapping it
        in a `Task` and putting it on the ready queue is exactly what
        `asyncio.create_task` does, in that order.
        """
        callee = inst.operands[0]
        assert isinstance(callee, omniir.FuncRef)
        target = self._functions_by_name[callee.func_name]
        handle = self.builder.call(target, self._operands(inst)[1:], name="task.handle")
        task = self.runtime.task_new(self.builder, handle)
        self.builder.call(self.runtime.sched_enqueue(), [handle])
        return task

    def _emit_await(self, inst: omniir.Inst) -> ir.Value | None:
        """`await t` — park in the task's waiter slot and yield.

        **This is where a coroutine earns its name.** Blocking here
        instead would serialise the very tasks `spawn` exists to
        interleave, and would print in a different order than `omni run`
        does; ADR #37 has the four-line program that shows it.

        The block is split in two: everything after the `await` belongs
        to a *resumption*, which LLVM reaches by an entirely different
        route than the code before it.
        """
        assert self._coroutine is not None, "await outside a coroutine"
        task = self._operands(inst)[0]
        handle = self.runtime.task_handle(self.builder, task)

        function = self.builder.function
        suspend = function.append_basic_block("await.suspend")
        ready = function.append_basic_block("await.ready")
        already = self.builder.call(self.runtime.coro("done"), [handle], name="await.done")
        self.builder.cbranch(already, ready, suspend)

        # Not finished: record who to wake, then yield to the scheduler.
        self.builder = ir.IRBuilder(suspend)
        self.builder.store(
            self._coroutine.handle, self.runtime.coro_waiter_slot(self.builder, handle)
        )
        state = self.builder.call(
            self.runtime.coro("suspend"),
            [self.runtime.token_none(), ir.Constant(_I1, 0)],
            name="await.state",
        )
        switch = self.builder.switch(state, self._coroutine.suspend_block)
        switch.add_case(ir.Constant(_I8, 0), ready)
        switch.add_case(ir.Constant(_I8, 1), self._coroutine.cleanup_block)

        self.builder = ir.IRBuilder(ready)
        return self._read_promise(handle, inst.type)

    # -- M48: randomness -----------------------------------------------------

    def _emit_random_bytes(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        err_slot = self.builder.alloca(_I8_PTR, name="rand.err")
        bytes_ = self.builder.call(
            self.runtime.random_bytes(), [self._operands(inst)[0], err_slot]
        )
        return self._io_result(
            layout,
            self.builder.icmp_unsigned(
                "!=", bytes_, ir.Constant(bytes_.type, None)
            ),
            lambda: [bytes_],
            lambda: [self.builder.load(err_slot)],
        )

    # -- M47: the process and its environment -------------------------------
    #
    # The six mutations all return null-or-message, so each is one line
    # through `_message_result` — the `Result` is built by the helper
    # `write_file` and `mkdir` already share rather than per call.

    def _emit_getenv(self, inst: omniir.Inst) -> ir.Value:
        """`getenv(name) -> Option<String>`.

        Null means absent, which is `none` — not an `Err`. An absent
        variable is an answer, and the one place a `Result` would be
        actively harmful is here, where every caller would unwrap an
        error that only ever means what `none` already says.
        """
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        value = self.builder.call(
            self.runtime.env_get(), [self._operands(inst)[0]], name="env"
        )
        return self._optional(
            layout,
            self.builder.icmp_unsigned("!=", value, ir.Constant(_I8_PTR, None)),
            lambda: [value],
        )

    def _emit_setenv(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.env_set(), self._operands(inst)
        )

    def _emit_unsetenv(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.env_unset(), self._operands(inst)
        )

    def _emit_chdir(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.change_directory(), self._operands(inst)
        )

    def _emit_remove_file(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.remove_file(), self._operands(inst)
        )

    def _emit_rmdir(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.remove_directory(), self._operands(inst)
        )

    def _emit_rename(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.rename_path(), self._operands(inst)
        )

    def _emit_environ(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.env_all(), [], name="environ")

    def _emit_cwd(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        err_slot = self.builder.alloca(_I8_PTR, name="io.err")
        path = self.builder.call(self.runtime.working_directory(), [err_slot])
        return self._io_result(
            layout,
            self.builder.icmp_unsigned("!=", path, ir.Constant(_I8_PTR, None)),
            lambda: [path],
            lambda: [self.builder.load(err_slot)],
        )

    def _emit_pid(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.process_id(), [], name="pid")

    # -- M46: the clocks ---------------------------------------------------

    def _emit_now_ns(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.clock_read("realtime"), [], name="now")

    def _emit_monotonic_ns(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(
            self.runtime.clock_read("monotonic"), [], name="mono"
        )

    def _emit_sleep_ns(self, inst: omniir.Inst) -> None:
        self.builder.call(
            self.runtime.sleep_nanoseconds(), [self._operands(inst)[0]]
        )
        return None

    # -- structural equality ----------------------------------------------
    #
    # `==` on anything that is a pointer at runtime -- a class instance,
    # an enum box (so `Option` and `Result` too), an Array, a Map -- is a
    # structural walk, matching `values.equals` in the reference
    # interpreter. Comparing the pointers instead would compile, run,
    # and quietly answer a different question.
    #
    # **One generator, driven by the OmniIR type**, recursing on that
    # type's own components. What this replaced encoded the type in a
    # synthetic symbol name that the backend parsed back out of the
    # string (`Point.__eq__`), which meant it could only ever name the
    # one shape someone had thought to spell -- and `Bool`, `Option`,
    # `Result`, `Array` and `Map` were all shapes nobody had, so `==` on
    # each of them was a compile error in the native backend while the
    # interpreter compared them happily. Five two-runtime divergences
    # from one missing abstraction. Here, listing a type in the
    # lowering's `_is_composite` is the whole change, because the walk is
    # derived from the type rather than written out per shape.
    #
    # Recursion terminates on a **recursive** type -- `std/json.om`'s
    # `Json` holds `Array<Json>` and `Map<String, Json>` -- because
    # `define_helper` registers the function before building its body,
    # so the inner request finds the outer function already there. The
    # same property `_enum_destroy` relies on for the same reason.

    def _emit_value_eq(self, inst: omniir.Inst) -> ir.Value:
        left, right = self._operands(inst)
        return self.builder.call(
            self._equality(inst.operands[0].type), [left, right], name="eq"
        )

    def _equality(self, type_: Type) -> ir.Function:
        """`i1 (T, T)` answering `a == b` structurally for `type_`."""
        llvm = self._llvm_type(type_)
        return self.runtime.define_helper(
            f"omni.eq.{mangle_type(llvm)}",
            ir.FunctionType(_I1, [llvm, llvm]),
            lambda fn, builder: self._build_equality(fn, builder, type_),
        )

    def _equal_values(
        self, builder: ir.IRBuilder, type_: Type, left: ir.Value, right: ir.Value
    ) -> ir.Value:
        """`left == right` as an `i1` -- inline for a scalar, a call to
        the per-type helper for anything with parts.

        Every composite goes through `_equality` rather than being
        expanded here, so a type that contains itself produces one
        function that calls itself instead of an infinite expansion.
        """
        if isinstance(type_, StringType):
            result = builder.call(self._strcmp(), [left, right])
            return builder.icmp_signed("==", result, ir.Constant(_I32, 0))
        if isinstance(type_, FloatType):
            # `oeq`, so two NaNs are unequal -- which is what Python's
            # `==` does in the reference interpreter, and what IEEE 754
            # says.
            return builder.fcmp_ordered("oeq", left, right)
        if isinstance(type_, (IntType, SizedIntType, BoolType)):
            return builder.icmp_signed("==", left, right)
        return builder.call(self._equality(type_), [left, right])

    def _build_equality(self, fn: ir.Function, builder: ir.IRBuilder, type_: Type) -> None:
        left, right = fn.args
        left.name, right.name = "a", "b"
        enum = self._enum_layout(type_)
        if isinstance(type_, ClassTypeRef):
            self._build_class_equality(fn, builder, type_.name, left, right)
        elif enum is not None:
            self._build_enum_equality(fn, builder, enum, left, right)
        elif isinstance(type_, ArrayType):
            self._build_array_equality(fn, builder, type_, left, right)
        elif isinstance(type_, MapType):
            self._build_map_equality(fn, builder, type_, left, right)
        elif isinstance(type_, AnyType):
            self._build_any_equality(fn, builder, left, right)
        else:
            raise LLVMCodegenError(
                f"the native backend can't compare {type_} values yet"
            )

    def _build_class_equality(
        self,
        fn: ir.Function,
        builder: ir.IRBuilder,
        class_name: str,
        left: ir.Value,
        right: ir.Value,
    ) -> None:
        """Field by field, in layout order, short-circuiting on the first
        difference -- matching `values.equals`, which compares the class
        name and then the whole field mapping.

        Field *types* come from the `ir.ClassLayout` rather than from the
        LLVM struct, because the recursion needs the Omni type: an `i8*`
        field could be a String or an object, and the two compare
        differently. The version this replaced read the LLVM struct's
        elements and so had to refuse any field whose type was a
        container -- `class Bag { items: Array<Int> }` could not be
        compared at all. It can now, for free, because the walk recurses
        on the field's declared type.
        """
        layout = self._layouts[class_name]
        unequal = fn.append_basic_block(name="unequal")
        for index, (_, field_type) in enumerate(layout.fields):
            same = self._equal_values(
                builder,
                field_type,
                self.read_slot(builder, self._class_field_ref(builder, left, index)),
                self.read_slot(builder, self._class_field_ref(builder, right, index)),
            )
            ok = fn.append_basic_block(name=f"field{index}.ok")
            builder.cbranch(same, ok, unequal)
            builder.position_at_end(ok)
        builder.ret(ir.Constant(_I1, 1))
        builder.position_at_end(unequal)
        builder.ret(ir.Constant(_I1, 0))

    def _build_enum_equality(
        self,
        fn: ir.Function,
        builder: ir.IRBuilder,
        layout: omniir.EnumLayout,
        left: ir.Value,
        right: ir.Value,
    ) -> None:
        """Same variant, then equal payloads -- which is `values.equals`
        on an `EnumInstance`, and on `Some`/`none` and `Ok`/`Err`, since
        those are enums the language spells rather than the programmer.

        Two variants with no payload are equal once their tags are, so
        `none == none` is one `icmp` and never reaches the switch.
        """
        unequal = fn.append_basic_block(name="unequal")
        equal = fn.append_basic_block(name="equal")
        tag_left = builder.load(_gep_field(builder, left, 0), name="tag.a")
        tag_right = builder.load(_gep_field(builder, right, 0), name="tag.b")
        matched = fn.append_basic_block(name="same.tag")
        builder.cbranch(
            builder.icmp_signed("==", tag_left, tag_right), matched, unequal
        )
        builder.position_at_end(matched)

        carrying = [
            (index, variant, fields)
            for index, (variant, fields) in enumerate(layout.variants)
            if fields
        ]
        if carrying:
            switch = builder.switch(tag_left, equal)
            for index, variant, fields in carrying:
                block = fn.append_basic_block(name=f"{variant}.payload")
                switch.add_case(ir.Constant(_I64, index), block)
                arm = ir.IRBuilder(block)
                struct = self._variant_struct(layout, variant).as_pointer()
                typed_left = arm.bitcast(left, struct)
                typed_right = arm.bitcast(right, struct)
                for position, field in enumerate(fields):
                    same = self._equal_values(
                        arm,
                        field,
                        self.read_slot(arm, _gep_field(arm, typed_left, position + 1)),
                        self.read_slot(arm, _gep_field(arm, typed_right, position + 1)),
                    )
                    ok = fn.append_basic_block(name=f"{variant}.{position}.ok")
                    arm.cbranch(same, ok, unequal)
                    arm = ir.IRBuilder(ok)
                arm.branch(equal)
        else:
            builder.branch(equal)

        builder.position_at_end(equal)
        builder.ret(ir.Constant(_I1, 1))
        builder.position_at_end(unequal)
        builder.ret(ir.Constant(_I1, 0))

    def _build_array_equality(
        self,
        fn: ir.Function,
        builder: ir.IRBuilder,
        type_: ArrayType,
        left: ir.Value,
        right: ir.Value,
    ) -> None:
        """Equal lengths, then element by element -- Python's own list
        `==`, which is what the reference interpreter ends up calling.

        Length first, so two arrays of different sizes cost one load
        each and no loop at all.
        """
        element = type_.element
        unequal = fn.append_basic_block(name="unequal")
        sized = fn.append_basic_block(name="same.len")
        length = self.runtime.array_len(builder, left)
        builder.cbranch(
            builder.icmp_signed("==", length, self.runtime.array_len(builder, right)),
            sized,
            unequal,
        )

        builder.position_at_end(sized)
        data_left = self.runtime.array_data(builder, left)
        data_right = self.runtime.array_data(builder, right)
        cursor = builder.alloca(_I64, name="i")
        builder.store(ir.Constant(_I64, 0), cursor)
        cond = fn.append_basic_block(name="eq.cond")
        body = fn.append_basic_block(name="eq.body")
        step = fn.append_basic_block(name="eq.step")
        equal = fn.append_basic_block(name="equal")
        builder.branch(cond)

        builder.position_at_end(cond)
        index = builder.load(cursor)
        builder.cbranch(builder.icmp_signed("<", index, length), body, equal)

        builder.position_at_end(body)
        at = builder.load(cursor)
        same = self._equal_values(
            builder,
            element,
            self.read_slot(builder, builder.gep(data_left, [at], inbounds=True)),
            self.read_slot(builder, builder.gep(data_right, [at], inbounds=True)),
        )
        builder.cbranch(same, step, unequal)

        builder.position_at_end(step)
        builder.store(builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
        builder.branch(cond)

        builder.position_at_end(equal)
        builder.ret(ir.Constant(_I1, 1))
        builder.position_at_end(unequal)
        builder.ret(ir.Constant(_I1, 0))

    def _build_any_equality(
        self, fn: ir.Function, builder: ir.IRBuilder, left: ir.Value, right: ir.Value
    ) -> None:
        """Same tag, then the payload compared as that tag's type.

        The tag has to be compared first and the payload *per tag*,
        because the box stores every scalar in one `i64` slot: an `Int`
        1 and a `Bool` true are the same bits there. Comparing the words
        directly would make `true == 1` answer true, which is the one
        thing `values.equals` opens by ruling out — Python's own
        `bool`-is-an-`int` quirk, which the reference interpreter guards
        against explicitly and the native backend must agree with.
        """
        unequal = fn.append_basic_block(name="unequal")
        equal = fn.append_basic_block(name="equal")
        tag = builder.load(_gep_field(builder, left, 0), name="tag.a")
        matched = fn.append_basic_block(name="same.tag")
        builder.cbranch(
            builder.icmp_signed(
                "==", tag, builder.load(_gep_field(builder, right, 0), name="tag.b")
            ),
            matched,
            unequal,
        )

        builder.position_at_end(matched)
        word_left = builder.load(_gep_field(builder, left, 1), name="word.a")
        word_right = builder.load(_gep_field(builder, right, 1), name="word.b")
        # `None` carries no information, so two `None`s are equal as soon
        # as their tags are -- the default arm, reached without touching
        # the payload word.
        switch = builder.switch(tag, equal)
        for index, name in enumerate(omniir.ANY_TAGS):
            if name == "None":
                continue
            block = fn.append_basic_block(name=f"any.{name}")
            switch.add_case(ir.Constant(_I64, index), block)
            arm = ir.IRBuilder(block)
            if name == "String":
                a = arm.inttoptr(word_left, _I8_PTR)
                b = arm.inttoptr(word_right, _I8_PTR)
                same = arm.icmp_signed(
                    "==", arm.call(self._strcmp(), [a, b]), ir.Constant(_I32, 0)
                )
            elif name == "Float":
                same = arm.fcmp_ordered(
                    "oeq", arm.bitcast(word_left, _F64), arm.bitcast(word_right, _F64)
                )
            else:
                # `Int` is the whole word; `Bool` was zero-extended into
                # it, so comparing the words compares the bits that mean
                # anything either way.
                same = arm.icmp_signed("==", word_left, word_right)
            arm.cbranch(same, equal, unequal)

        builder.position_at_end(equal)
        builder.ret(ir.Constant(_I1, 1))
        builder.position_at_end(unequal)
        builder.ret(ir.Constant(_I1, 0))

    def _build_map_equality(
        self,
        fn: ir.Function,
        builder: ir.IRBuilder,
        type_: MapType,
        left: ir.Value,
        right: ir.Value,
    ) -> None:
        """Equal counts, then every key of the left present in the right
        with an equal value.

        That is sufficient *because* the counts are equal and keys are
        unique: a key the right has and the left does not would make the
        right's count larger. Checking containment in one direction only
        is what makes this O(n) rather than O(n^2), and it is also what
        Python's `dict.__eq__` does.

        Iterating the left's entry array directly, skipping the dead
        slots, rather than materialising `keys()` -- an allocation, and a
        set of retains and releases, to answer a question.
        """
        key_storage = self._storage_type(type_.key)
        value_storage = self._storage_type(type_.value)
        unequal = fn.append_basic_block(name="unequal")
        sized = fn.append_basic_block(name="same.count")
        builder.cbranch(
            builder.icmp_signed(
                "==",
                self.runtime.map_len(builder, left),
                self.runtime.map_len(builder, right),
            ),
            sized,
            unequal,
        )

        builder.position_at_end(sized)
        entries = builder.load(self.runtime.struct_field(builder, left, 3))
        entry_len = builder.load(self.runtime.struct_field(builder, left, 1))
        other_entries = builder.load(self.runtime.struct_field(builder, right, 3))
        cursor = builder.alloca(_I64, name="i")
        builder.store(ir.Constant(_I64, 0), cursor)
        cond = fn.append_basic_block(name="eq.cond")
        body = fn.append_basic_block(name="eq.body")
        live = fn.append_basic_block(name="eq.live")
        found = fn.append_basic_block(name="eq.found")
        step = fn.append_basic_block(name="eq.step")
        equal = fn.append_basic_block(name="equal")
        builder.branch(cond)

        builder.position_at_end(cond)
        index = builder.load(cursor)
        builder.cbranch(builder.icmp_signed("<", index, entry_len), body, equal)

        def entry_field(b, table, at, field):
            return self.runtime.struct_field(b, b.gep(table, [at], inbounds=True), field)

        builder.position_at_end(body)
        at = builder.load(cursor)
        # Field 3 is the slot's live flag: a Map's entry array keeps dead
        # slots, and comparing one would read a key that is not there.
        builder.cbranch(
            builder.load(entry_field(builder, entries, at, 3)), live, step
        )

        builder.position_at_end(live)
        at = builder.load(cursor)
        key = self.read_slot(builder, entry_field(builder, entries, at, 0))
        slot = builder.call(
            self.runtime.map_lookup(key_storage, value_storage), [right, key]
        )
        builder.cbranch(
            builder.icmp_signed(">=", slot, ir.Constant(_I64, 0)), found, unequal
        )

        builder.position_at_end(found)
        at = builder.load(cursor)
        same = self._equal_values(
            builder,
            type_.value,
            self.read_slot(builder, entry_field(builder, entries, at, 1)),
            self.read_slot(builder, entry_field(builder, other_entries, slot, 1)),
        )
        builder.cbranch(same, step, unequal)

        builder.position_at_end(step)
        builder.store(builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
        builder.branch(cond)

        builder.position_at_end(equal)
        builder.ret(ir.Constant(_I1, 1))
        builder.position_at_end(unequal)
        builder.ret(ir.Constant(_I1, 0))

    # -- M38: the program's arguments -------------------------------------

    def _argc_global(self) -> ir.GlobalVariable:
        return self._io_global("omni.argc", _I32)

    def _argv_global(self) -> ir.GlobalVariable:
        return self._io_global("omni.argv", _I8_PTR.as_pointer())

    def _io_global(self, name: str, type_: ir.Type) -> ir.GlobalVariable:
        existing = self.module.globals.get(name)
        if existing is not None:
            return existing
        # Process-wide state: `main` stores `argc`/`argv` once and every
        # module's `args` reads them, so the entry object defines them
        # and the rest declare them. ADR #84 -- two `internal` copies
        # would hand one reader the pair `main` never filled in, and a
        # module-level `let first = args` is legal, so that reader can
        # be another module's initializer.
        return self.runtime.runtime_state_global(
            name, type_, ir.Constant(type_, None)
        )

    def _emit_args(self, inst: omniir.Inst) -> ir.Value:
        """`args` — `main`'s `argv[1:]` as a fresh `Array<String>`.

        `argv[0]` is dropped, matching the interpreter, where `args`
        holds what was written after the program and never the program
        itself. Each element is *copied* into an ARC string rather than
        pointed at: `argv`'s own storage is the C runtime's, outside the
        refcount graph, and an Omni String that aliased it could not be
        released like every other one.
        """
        return self.builder.call(
            self.runtime.build_args(),
            [
                self.builder.load(self._argc_global()),
                self.builder.load(self._argv_global()),
            ],
            name="args",
        )

    # -- M38: file I/O ----------------------------------------------------

    def _emit_read_file(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        path = self._operands(inst)[0]
        err_slot = self.builder.alloca(_I8_PTR, name="io.err")
        contents = self.builder.call(self.runtime.read_file(), [path, err_slot])
        return self._io_result(
            layout,
            self.builder.icmp_unsigned("!=", contents, ir.Constant(_I8_PTR, None)),
            lambda: [contents],
            lambda: [self.builder.load(err_slot)],
        )

    # M44 — the rest of the filesystem. Each `Result` is built here
    # rather than by a runtime helper, for `_emit_read_file`'s reason:
    # the enum layout is a backend fact and a helper returning one would
    # be a second place that knows it.

    def _emit_exists(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.path_exists(), self._operands(inst))

    def _emit_is_dir(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.path_is_dir(), self._operands(inst))

    def _emit_file_size(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        path = self._operands(inst)[0]
        err_slot = self.builder.alloca(_I8_PTR, name="io.err")
        size = self.builder.call(self.runtime.file_size(), [path, err_slot])
        return self._io_result(
            layout,
            self.builder.icmp_signed(">=", size, ir.Constant(_I64, 0)),
            lambda: [size],
            lambda: [self.builder.load(err_slot)],
        )

    def _emit_mkdir(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.make_directory(), self._operands(inst)
        )

    def _emit_append_file(self, inst: omniir.Inst) -> ir.Value:
        return self._message_result(
            inst, self.runtime.append_file(), self._operands(inst)
        )

    def _message_result(self, inst: omniir.Inst, helper, operands) -> ir.Value:
        """`Result<Bool, String>` from a helper that returns null or a
        message — `write_file`'s shape, shared by `mkdir` and
        `append_file`.

        `Ok` carries `true` rather than a unit, because `None` is not a
        type an Omni program can write in an annotation and these are
        declared as `Result<Bool, String>` for that reason.
        """
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        message = self.builder.call(helper, operands)
        return self._io_result(
            layout,
            self.builder.icmp_unsigned("==", message, ir.Constant(_I8_PTR, None)),
            lambda: [ir.Constant(_I1, 1)],
            lambda: [message],
        )

    def _emit_list_dir(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        path = self._operands(inst)[0]
        err_slot = self.builder.alloca(_I8_PTR, name="io.err")
        names = self.builder.call(self.runtime.list_directory(), [path, err_slot])
        return self._io_result(
            layout,
            self.builder.icmp_unsigned(
                "!=", names, ir.Constant(names.type, None)
            ),
            lambda: [names],
            lambda: [self.builder.load(err_slot)],
        )

    def _emit_byte_at(self, inst: omniir.Inst) -> ir.Value:
        text, index = self._operands(inst)
        return self.builder.call(self.runtime.string_byte_at(), [text, index])

    def _emit_from_byte(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(
            self.runtime.string_from_byte(), self._operands(inst)
        )

    def _emit_array_sort_with(self, inst: omniir.Inst) -> None:
        array, comparator = self._operands(inst)
        element = self.runtime.array_element_type(array.type)
        assert element is not None, array.type
        self.builder.call(
            self.runtime.array_sort_with(element),
            [
                array,
                self._comparator_thunk(inst.operands[1].type, element),
                self.builder.bitcast(comparator, _I8_PTR),
            ],
        )
        return None

    def _comparator_thunk(
        self, comparator_type: Type, element: ir.Type
    ) -> ir.Function:
        """`i1 (i8* closure, i8* a, i8* b)` around one comparator type.

        **This exists so that `llvm_runtime` cannot be wrong about a
        calling convention it does not implement.** The sort runs in
        generated code that has only the element's *storage* type; how a
        value of an Omni type crosses a call is a different question,
        answered by `_llvm_type`, and the first version of the sort
        answered it a second time and got value classes wrong — a
        bitcast between function-pointer types is always legal, so
        nothing caught it until it segfaulted. See
        `RuntimeHelpers.comparator_thunk_type`.

        Here the call is built from the comparator's own OmniIR
        parameter types, by the code that owns them, and it is an
        ordinary typed call rather than a bitcast — so a mistake is an
        LLVM verifier error at build time instead of a crash at run
        time.
        """
        assert isinstance(comparator_type, FunctionType), comparator_type
        params = tuple(comparator_type.params)
        assert len(params) == 2, params
        name = f"omni.sort.thunk.{mangle_type(element)}"
        existing = self.module.globals.get(name)
        if isinstance(existing, ir.Function):
            return existing

        thunk = ir.Function(self.module, self.runtime.comparator_thunk_type(), name)
        thunk.linkage = self.code_linkage()
        closure, left, right = thunk.args
        closure.name, left.name, right.name = "closure", "a", "b"
        builder = ir.IRBuilder(thunk.append_basic_block("entry"))

        def unpack(address: ir.Value, param: Type) -> ir.Value:
            """One element address, in the shape the comparator declared.

            Exactly two shapes are possible and both are checked: the
            parameter is the element itself (load it) or a pointer to
            the element (hand the address over — a value class, which is
            an address everywhere it is passed). Anything else means
            `_llvm_type` has grown a case this thunk has not been taught,
            and that is an assertion rather than a guess, because
            guessing here is the bug this function was written to make
            impossible.
            """
            wanted = self._llvm_type(param)
            if wanted == element:
                return builder.load(builder.bitcast(address, element.as_pointer()))
            assert wanted == element.as_pointer(), (
                f"a comparator parameter of {param} crosses as {wanted}, which is "
                f"neither {element} nor a pointer to it — teach this thunk how to "
                f"unpack it rather than letting the call be built on a guess"
            )
            return builder.bitcast(address, wanted)

        code = builder.load(
            builder.bitcast(closure, _I8_PTR.as_pointer()), name="code"
        )
        signature = ir.FunctionType(
            _I1,
            [
                self._closure_prefix_type().as_pointer(),
                *(self._llvm_type(param) for param in params),
            ],
        )
        target = builder.bitcast(code, signature.as_pointer())
        answer = builder.call(
            target,
            [
                builder.bitcast(closure, self._closure_prefix_type().as_pointer()),
                unpack(left, params[0]),
                unpack(right, params[1]),
            ],
        )
        builder.ret(answer)
        return thunk

    def _emit_read_line(self, inst: omniir.Inst) -> ir.Value:
        """`Some(line)` or `none`, from a pointer that is null at EOF.

        The same shape as `_emit_read_file`'s `Result`, and for the same
        reason: the enum layout is a backend fact, so it is built here
        rather than by a runtime helper that would be a second place
        knowing it.
        """
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        line = self.builder.call(self.runtime.stdin_read_line(), [])
        return self._optional(
            layout,
            self.builder.icmp_unsigned("!=", line, ir.Constant(_I8_PTR, None)),
            lambda: [line],
        )

    def _emit_read_all(self, inst: omniir.Inst) -> ir.Value:
        return self.builder.call(self.runtime.stdin_read_all(), [])

    def _optional(self, layout, some_flag: ir.Value, some_values) -> ir.Value:
        """Branch on `some_flag` and build `Some(...)` or `none`.

        `none` carries no payload, which is what keeps this from being
        `_io_result` with different variant names.
        """
        some_block = self.builder.append_basic_block("opt.some")
        none_block = self.builder.append_basic_block("opt.none")
        merge = self.builder.append_basic_block("opt.merge")
        slot = self.builder.alloca(
            self._enum_struct(layout.name).as_pointer(), name="opt.result"
        )
        self.builder.cbranch(some_flag, some_block, none_block)

        self.builder.position_at_end(some_block)
        self.builder.store(self._construct_enum(layout, "Some", some_values()), slot)
        self.builder.branch(merge)

        self.builder.position_at_end(none_block)
        self.builder.store(self._construct_enum(layout, "none", []), slot)
        self.builder.branch(merge)

        self.builder.position_at_end(merge)
        return self.builder.load(slot)

    def _emit_write_file(self, inst: omniir.Inst) -> ir.Value:
        layout = self._enum_layout(inst.type)
        assert layout is not None, inst.type
        path, contents = self._operands(inst)
        message = self.builder.call(self.runtime.write_file(), [path, contents])
        return self._io_result(
            layout,
            self.builder.icmp_unsigned("==", message, ir.Constant(_I8_PTR, None)),
            # `Result<None, String>` — `Ok` carries the unit payload, which
            # `_llvm_type` gives one bit (see there).
            lambda: [ir.Constant(_I1, 0)],
            lambda: [message],
        )

    def _io_result(self, layout, ok_flag: ir.Value, ok_values, err_values) -> ir.Value:
        """Branch on `ok_flag` and build `Ok(...)` or `Err(...)`, joining
        the two through an alloca. Shared by both file builtins, which
        differ only in what they carry."""
        ok_block = self.builder.append_basic_block("io.ok")
        err_block = self.builder.append_basic_block("io.err")
        merge = self.builder.append_basic_block("io.merge")
        slot = self.builder.alloca(
            self._enum_struct(layout.name).as_pointer(), name="io.result"
        )
        self.builder.cbranch(ok_flag, ok_block, err_block)

        self.builder.position_at_end(ok_block)
        self.builder.store(self._construct_enum(layout, "Ok", ok_values()), slot)
        self.builder.branch(merge)

        self.builder.position_at_end(err_block)
        self.builder.store(self._construct_enum(layout, "Err", err_values()), slot)
        self.builder.branch(merge)

        self.builder.position_at_end(merge)
        return self.builder.load(slot)

    def _emit_print(self, inst: omniir.Inst) -> None:
        operands = self._operands(inst)
        if len(operands) != 1:
            raise LLVMCodegenError(
                "the native backend's print/println only supports a single argument so far"
            )
        value = operands[0]
        op_type = inst.operands[0].type
        if isinstance(op_type, NoneType):
            # M49 — `println(None)` prints `None`. Checked against the
            # OmniIR type before the LLVM dispatch below, because the
            # unit value *is* an `i1` and so would otherwise fall into
            # `_print_bool` and print `false` against the interpreter's
            # `None`. Same reason, same fix, as `_emit_to_str`.
            self.builder.call(self._puts(), [self._string_constant("None")])
            return
        if isinstance(op_type, SizedIntType):
            # M40 — widen to i64 for the print helper, sign- or
            # zero-extending by the type's own signedness, then print
            # signed (`%lld`) or unsigned (`%llu`) to match. A `UInt64` is
            # already i64 and needs no extension, only the unsigned format.
            if op_type.bits < 64:
                value = (
                    self.builder.sext(value, _I64)
                    if op_type.signed
                    else self.builder.zext(value, _I64)
                )
            if op_type.signed:
                self._print_int(value)
            else:
                self._print_uint(value)
            return
        if value.type == _I64:
            self._print_int(value)
        elif value.type == _I1:
            self._print_bool(value)
        elif value.type == _F64:
            self._print_float(value)
        elif value.type == _I8_PTR:
            self.builder.call(self._puts(), [value])
        else:
            # M38 — an `Any` renders through its tag, unquoted at the top
            # level exactly as a String does (`println(x)` where `x`
            # holds "hi" prints `hi`, not `"hi"`).
            rendered = self._stringify_dynamic(value) or self._stringify_container(value)
            if rendered is None:
                raise LLVMCodegenError(
                    "the native backend's print/println only supports String, Int, "
                    "Bool, Float, Array, Map and Any values so far"
                )
            self.builder.call(self._puts(), [rendered])
            # The rendering is a +1 String the IR never named, so it is
            # released here rather than by a `drop`: printing a
            # container must not leak the text it printed.
            self._emit_release(rendered)

    # terminators ---------------------------------------------------------------------------------------

    def _emit_br(self, inst: omniir.Inst) -> None:
        self._materialize_edge_arguments(inst)
        self.builder.branch(self._blocks[id(inst.successors()[0])])

    def _emit_cond_br(self, inst: omniir.Inst) -> None:
        self._materialize_edge_arguments(inst)
        condition = self._values[id(inst.operands[0])]
        then_block, else_block = inst.successors()
        self.builder.cbranch(
            condition, self._blocks[id(then_block)], self._blocks[id(else_block)]
        )

    def _emit_ret(self, inst: omniir.Inst) -> None:
        if self._coroutine is not None:
            # A coroutine does not return its value; it stores it in the
            # frame's promise and falls into the final suspend, where the
            # frame stays alive until the caller has read it out.
            if inst.operands:
                # Field 1 is the value; field 0 is the waiter the
                # scheduler reads. See `_promise_type`.
                self.builder.store(
                    self._value(inst.operands[0]),
                    _gep_field(self.builder, self._coroutine.promise, 1),
                )
            self.builder.branch(self._coroutine.final_block)
            return
        if not inst.operands:
            if self.builder.function.name == "main":
                # `main`'s reported counters go out just before it
                # returns, and only when instrumenting.
                self._emit_stat_report()
            self.builder.ret_void()
            return
        if self._sret_slot is not None:
            # **Into the caller's storage, then `ret void`.** This is the
            # whole reason the hidden parameter exists: the value being
            # returned is an address into *this* frame, which stops
            # existing the moment this function returns.
            #
            # Whether that is a **move or a copy** is decided by the
            # operand's ownership, and getting it wrong is a leak rather
            # than a crash. OmniIR emits no `drop` for a value it hands
            # to `ret`: `class_new`'s result is `[owned]` and the `+1`
            # its managed fields hold is the one the caller receives. So
            # an owned operand *moves* -- a raw struct copy, taking no
            # new reference, exactly as `array_pop` transfers. Retaining
            # there left `BitSet { words: ... }` one Array over, which
            # the `alloc == free` oracle caught and nothing else would.
            #
            # A **borrowed** operand is the other case and needs a real
            # copy: `return p` on a parameter, or `return self.inner`,
            # leaves the source alive, so the caller's storage owes its
            # own reference to every managed field.
            source = self._value(inst.operands[0])
            if inst.operands[0].ownership is omniir.Ownership.OWNED:
                self.builder.store(self.builder.load(source), self._sret_slot)
            else:
                self.runtime.emit_copy_init(self.builder, self._sret_slot, source)
            self.builder.ret_void()
            return
        value = self._value(inst.operands[0])
        if self.builder.function.name == "main":
            self._emit_stat_report()
        self.builder.ret(value)

    def _emit_exit(self, inst: omniir.Inst) -> None:
        code = self._value(inst.operands[0])
        self.builder.call(self._exit(), [self.builder.trunc(code, _I32)])
        self.builder.unreachable()

    def _emit_panic(self, inst: omniir.Inst) -> None:
        """The message arrives already built — the lowering folds it out
        of `to_str`/`str_concat`, so the wording lives next to the
        interpreter's rather than in two backends. All that is left here
        is to write it and stop the process."""
        self.runtime.emit_panic(self.builder, self._value(inst.operands[0]))

    def _emit_unreachable(self, inst: omniir.Inst) -> None:
        self.builder.unreachable()


def compile_typed_program(
    typed: TypedProgram,
    module_name: str = "omni_module",
    instrument: bool = False,
    optimize: bool = True,
    unit_role: str = "whole",
    imports: "Sequence[object]" = (),
    init_symbol: "str | None" = None,
    init_calls: "Sequence[str]" = (),
    unit_prefix: str = "",
) -> ir.Module:
    """Type-checked program -> OmniIR -> LLVM module.

    **Verified on both sides of the optimiser.** The first
    `verify_module` is about the lowering; the second is about D3, and
    the two are separate so that a ownership mistake is attributed to
    whichever produced it rather than reported against the lowering that
    had already got it right. `optimize=False` exists for the same
    reason — a miscompile has to be bisectable to the pass, and ADR #30
    requires before-and-after numbers, which means a "before" that can
    still be built.
    """
    try:
        omni_module = lower_program(
            typed,
            module_name,
            imports=imports,
            init_symbol=init_symbol,
            init_calls=init_calls,
        )
    except LoweringError as exc:
        # The lowering's messages are worded to match what the backend
        # has always said for the same gap, so they are re-raised
        # unchanged rather than wrapped.
        raise LLVMCodegenError(str(exc)) from None
    omniir.verify_module(omni_module)
    if optimize:
        omniir.optimize_module(omni_module)
        omniir.verify_module(omni_module)
    return IRToLLVM(
        module_name=module_name,
        instrument=instrument,
        unit_role=unit_role,
        unit_prefix=unit_prefix,
    ).compile_ir_module(omni_module)
