"""Phase C, M25 — the generated-IR runtime layer beneath `llvm_codegen`.

Holds three things, in dependency order:

1. The shared LLVM type constants (`_I64`, `_I8_PTR`, …) and
   `LLVMCodegenError`. They live here, not in `llvm_codegen.py`, purely
   so this module can stay the *lower* layer: it never imports
   `llvm_codegen` (it only ever receives a codegen instance), so there
   is no import cycle. `llvm_codegen` re-exports both, so every
   existing `from .llvm_codegen import LLVMCodegenError` still works.
2. `mangle_type` — the type-name mangling that makes one *monomorphized*
   helper per concrete element type (`omni.array.push.i64`,
   `omni.array.push.p.i8`, …), the same strategy Rust uses for `Vec<T>`:
   elements are stored unboxed and contiguous, with no per-element
   indirection and no dynamic dispatch.
3. `RuntimeHelpers` — builds and caches the LLVM *functions this backend
   defines itself* (bounds-checked access, growth, container display),
   as opposed to the libc externs it merely declares. Deliberately
   generated IR rather than a separate C runtime library: `omni build`
   stays "one object file + a `cc` link" with no new build inputs, which
   is what docs/roadmap.md's toolchain-distribution section needs.

**The trap this module has to get right:** a helper can be requested in
the middle of lowering an expression, and building its body repositions
the codegen's `self.builder`. Every helper body is therefore built
inside `_building`, which saves and restores the codegen's builder,
scope chain, and loop stack. Without that, defining a helper silently
corrupts whatever function was mid-lowering.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager

from llvmlite import ir

_I1 = ir.IntType(1)
_I8 = ir.IntType(8)
_I8_PTR = _I8.as_pointer()
_I32 = ir.IntType(32)
_I64 = ir.IntType(64)
_F64 = ir.DoubleType()


class _TokenType(ir.Type):
    """LLVM's `token` — the type `llvm.coro.id` hands back.

    llvmlite's IR builder has no `TokenType`, because nothing it was
    written for needed one. A token is opaque by design: it cannot be
    stored, phi'd, or bitcast, and exists only to tie an intrinsic to
    the one that produced it. So the entire implementation is its
    spelling.
    """

    def _to_string(self) -> str:
        return "token"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _TokenType)

    def __hash__(self) -> int:
        return hash("token")


_TOKEN = _TokenType()


class _TokenNone(ir.Value):
    """The literal `token none`, for the coroutine intrinsics that take a
    token they do not need — `llvm.coro.suspend`'s save token at a final
    suspend, and `llvm.coro.end`'s result token."""

    def __init__(self) -> None:
        self.type = _TOKEN

    def get_reference(self) -> str:
        return "none"

# M26b-2 — the refcount a *string literal*'s header is born with.
#
# A literal lives in the module's data section for the whole run, so it
# must never be freed however unbalanced the counting around it gets.
# The cheapest way to say that is to start it so high that `release` can
# never walk it down to zero: 2^62 releases at one per nanosecond is
# roughly 146 years, and no other value in the program ever approaches
# it.
#
# The alternative is CPython's: an explicit immortal *check* at the top
# of retain and release (PEP 683). It was built and A/B timed against
# this, rather than argued about — see ADR #32 and docs/references.md
# §1.3. The check cost +0.95% on `rc_churn`, where a fifth of all
# releases land on literals, and **+10.9% on `word_frequency`**, where
# most strings are heap strings and the branch is pure overhead.
#
# The reason generalizes: the counter's cache line is loaded either way,
# so the early-out skips only a subtract and a store into a line already
# in L1, while adding a branch to the common path. The only price of
# saturation is that literal globals must be writable rather than
# `constant`.
#
# That trade flips when refcounts become atomic (see the biased-RC work
# in docs/roadmap.md): the skipped work becomes a *contended atomic
# read-modify-write* on a line shared by every thread, which is exactly
# what PEP 683 exists to avoid, and the branch then pays for itself. If
# that day comes, copy PEP 683's form precisely — mark with the top two
# bits, test only the top one — because this count drifts downward (one
# unmatched release per destroyed instance holding a literal), so an
# equality test against a fixed sentinel would be wrong.
# M30 shrank the strong count from `i64` to `i32` (the header now packs a
# second `i32` weak count into the same 16 bytes), so the immortal value a
# literal is born with has to fit `i32` while still being unreachable by
# `release`: 2^30 unmatched releases would take ~34 years at one per
# nanosecond, and no real program produces a fraction of that against one
# literal. The drift-downward reasoning above is unchanged.
IMMORTAL_REFCOUNT = 1 << 30


class LLVMCodegenError(Exception):
    """A construct outside the native backend's currently-supported
    subset was encountered. Distinct from `OmniError`: the source
    program already parsed and type-checked successfully — this is
    strictly a codegen-coverage limitation, not a program error."""


def mangle_type(ty: ir.Type) -> str:
    """A short, stable, valid-symbol-name spelling of an LLVM type, used
    to name one monomorphized helper per element type."""
    if isinstance(ty, ir.IntType):
        return f"i{ty.width}"
    if isinstance(ty, ir.DoubleType):
        return "f64"
    if isinstance(ty, ir.PointerType):
        return f"p.{mangle_type(ty.pointee)}"
    if isinstance(ty, ir.IdentifiedStructType):
        return ty.name.replace(".", "_")
    raise LLVMCodegenError(f"the native backend has no runtime representation for {ty}")


# Every Array starts with room for at least this many elements, so a
# freshly built array survives a few `push`es without a realloc.
_MIN_ARRAY_CAPACITY = 4


#: The host is the target, so this is a question about the target.
IS_WINDOWS = sys.platform == "win32"


def declare_c(module: ir.Module, name: str, fn_type: ir.FunctionType) -> ir.Function:
    """Declare a libc symbol, or hand back the declaration already there.

    A module has exactly one `strlen`. Omni's own runtime declares a
    handful of libc symbols for its internals, and M41 let a *program*
    declare one too (`extern def strlen(s: String) -> Int from "libc"`)
    — so whichever side gets there first wins and the other reuses it.

    Disagreeing signatures are refused rather than merged: two
    declarations of one symbol with different types is an ABI mismatch,
    and it would show up as corrupted arguments at runtime rather than
    as anything the linker complains about.
    """
    existing = module.globals.get(name)
    if isinstance(existing, ir.Function):
        if existing.ftype != fn_type:
            raise LLVMCodegenError(
                f"'{name}' is declared as '{fn_type}' and also as "
                f"'{existing.ftype}' — a program has only one '{name}', so the two "
                f"signatures have to agree"
            )
        return existing
    return ir.Function(module, fn_type, name=name)


class RuntimeHelpers:
    def __init__(self, codegen) -> None:
        self.cg = codegen
        self.module = codegen.module
        self._fns: dict[str, ir.Function] = {}
        self._array_structs: dict[str, ir.IdentifiedStructType] = {}
        self._array_struct_names: set[str] = set()
        self._map_structs: dict[str, ir.IdentifiedStructType] = {}
        self._map_struct_names: set[str] = set()
        self._panic_fn: ir.Function | None = None
        #: `(buffer, filled, cursor)` for standard input, created once.
        #: There is exactly one stdin, so its state is module globals
        #: rather than something a caller could hold two of.
        self._stdin_globals: tuple | None = None
        #: `omni.array.oob` / `omni.string.oob`, by slug — see
        #: `array_out_of_range` for why an out-of-range message is built
        #: in a function of its own.
        self._oob_fns: dict[str, ir.Function] = {}
        #: `omni.overflow.*`, by key — see `_overflow_panic`. Same
        #: reason as `_oob_fns`, at the far more common site.
        self._overflow_fns: dict[str, ir.Function] = {}
        #: The interned one-byte Strings — see `_byte_string_table`.
        self._byte_strings: "ir.GlobalVariable | None" = None
        # M26b (ARC) — the shared object header; see `header_type`.
        self._header_type: ir.IdentifiedStructType | None = None
        # D1 (benchmarks) — dynamic counters, only when instrumenting.
        self._stat_globals: dict[str, ir.GlobalVariable] = {}
        # M28c — the task scheduler's ready queue.
        self._sched_globals: dict[str, ir.GlobalVariable] = {}
        self._task_type: ir.IdentifiedStructType | None = None

    # -- infrastructure -------------------------------------------------

    @contextmanager
    def _building(self, fn: ir.Function):
        """Builds `fn`'s body with the codegen's own builder (so codegen
        helpers like `_stringify_int`/`_concat_strings` can be reused
        verbatim), restoring whatever it was mid-lowering afterwards."""
        # **Every piece of per-function builder state belongs here.**
        # `_alloca_builder` was added for value types and left out of
        # this tuple, and the result was exactly the bug the next
        # paragraph warns about, in mirror image: a value class's
        # `alloca` landed in whichever *runtime helper* happened to be
        # defined last -- `omni.int.multiply`, in the first program that
        # failed -- and the enclosing function then used an undefined
        # value. LLVM's verifier caught it; nothing else would have.
        saved = (
            self.cg.builder,
            self.cg._entry_builder,
            self.cg._alloca_builder,
            self.cg._body_block,
        )
        # The same alloca-only-entry-block structure ordinary functions
        # get (see `LLVMCodegen._begin_function_body`): a helper that
        # reuses a codegen formatter such as `_stringify_float` would
        # otherwise have that formatter's buffer `alloca` land in the
        # *enclosing* function's entry block, where it is out of scope.
        #
        # `_scopes`, `_loop_stack` and `_owned_temporaries` were saved
        # here too until D2d's cleanup: they were the AST tree walk's
        # state, and a helper built mid-statement had to avoid draining
        # or displacing the enclosing statement's ARC temporaries. All
        # three are gone — `ir/lower.py` owns scoping, loop targets and
        # cleanups now, and it has finished running before this module
        # emits a single helper.
        self.cg._begin_function_body(fn)
        try:
            yield self.cg.builder
        finally:
            self.cg._finish_function_body()
            (
                self.cg.builder,
                self.cg._entry_builder,
                self.cg._alloca_builder,
                self.cg._body_block,
            ) = saved

    # -- M28: coroutine intrinsics ---------------------------------------
    #
    # Declared, never defined: LLVM's own `CoroSplit` pass replaces every
    # one of them, which is why `compile_to_object` runs a pass pipeline
    # at all (ADR #37). An object file emitted without it references
    # `llvm.coro.*` symbols that do not exist.
    #
    # `llvm.coro.end` returns **void** in LLVM 22, not the `i1` the
    # documentation and every tutorial show. Getting it wrong fails as
    # "Intrinsic has incorrect return type!", which names neither the
    # expected type nor the offending argument.

    _CORO_SIGNATURES = {
        "llvm.coro.id": (_TOKEN, [_I32, _I8_PTR, _I8_PTR, _I8_PTR]),
        "llvm.coro.size.i64": (_I64, []),
        "llvm.coro.begin": (_I8_PTR, [_TOKEN, _I8_PTR]),
        "llvm.coro.suspend": (_I8, [_TOKEN, _I1]),
        "llvm.coro.end": (ir.VoidType(), [_I8_PTR, _I1, _TOKEN]),
        "llvm.coro.free": (_I8_PTR, [_TOKEN, _I8_PTR]),
        "llvm.coro.promise": (_I8_PTR, [_I8_PTR, _I32, _I1]),
        "llvm.coro.destroy": (ir.VoidType(), [_I8_PTR]),
        "llvm.coro.resume": (ir.VoidType(), [_I8_PTR]),
        "llvm.coro.done": (_I1, [_I8_PTR]),
    }

    def coro(self, name: str) -> ir.Function:
        full = f"llvm.coro.{name}"
        fn = self._fns.get(full)
        if fn is None:
            return_type, param_types = self._CORO_SIGNATURES[full]
            fn = ir.Function(self.module, ir.FunctionType(return_type, param_types), name=full)
            self._fns[full] = fn
        return fn

    @staticmethod
    def token_none() -> _TokenNone:
        return _TokenNone()

    def _get_or_define(
        self, name: str, fn_type: ir.FunctionType, build, *, inline: bool = False
    ) -> ir.Function:
        fn = self._fns.get(name)
        if fn is not None:
            return fn
        fn = ir.Function(self.module, fn_type, name=name)
        fn.linkage = self.cg.code_linkage()
        if inline:
            # `alwaysinline` for helpers that are a *code-size* device
            # rather than a call: the checked-arithmetic ones expand to
            # an instruction and a branch, and a real call for that would
            # cost more than the check it exists to perform.
            #
            # **That claim is only true while the panic path stays out of
            # line**, and for a while it was not: each of these carried
            # its overflow message inline, so `alwaysinline` forced about
            # 130 instructions into every `+`, `-` and `*` in the
            # program. `alwaysinline` ignores the cost model, so nothing
            # pushed back. See `_overflow_panic`, and keep any new
            # `inline=True` helper's failure path behind a `cold
            # noreturn` call.
            #
            # `alwaysinline` rather than relying on the pipeline's own
            # inliner: LLVM runs the AlwaysInliner even at O0, which is
            # what made these free back when the pipeline ran at O0 on
            # purpose (ADR #36). The pipeline now runs at O2 (ADR #65) so
            # the ordinary inliner would reach them too, but keeping the
            # attribute means they stay free if the level is ever lowered
            # again — verified in
            # test_checked_arithmetic_is_inlined_even_at_o0, not assumed.
            fn.attributes.add("alwaysinline")
        # Registered *before* its body is built, so a helper that ends up
        # needing itself resolves to the same function instead of
        # recursing forever while being defined.
        self._fns[name] = fn
        with self._building(fn) as builder:
            build(fn, builder)
        return fn

    def _declare(self, name: str, fn_type: ir.FunctionType) -> ir.Function:
        """An external declaration with no body — an LLVM intrinsic or a
        libc symbol. Distinct from `_get_or_define`, which builds a body
        and marks the result `internal`; doing either to `llvm.sqrt.f64`
        would give the module a private, empty definition of it."""
        fn = self._fns.get(name)
        if fn is None:
            fn = ir.Function(self.module, fn_type, name=name)
            self._fns[name] = fn
        return fn

    def define_helper(self, name: str, fn_type: ir.FunctionType, build) -> ir.Function:
        """Public form of `_get_or_define`, for helpers whose bodies need
        metadata this module deliberately doesn't own — M26's per-class
        display and structural-equality functions, which are driven by
        the codegen's class table. They still get the builder
        save/restore and the define-once caching every helper here
        relies on."""
        return self._get_or_define(name, fn_type, build)

    def struct_field(self, builder: ir.IRBuilder, struct_ptr: ir.Value, index: int) -> ir.Value:
        return self._field(builder, struct_ptr, index)

    # -- ARC: the object header (M26b) ------------------------------------
    #
    # Every ARC-managed heap object is allocated by `omni.alloc`, which
    # puts a `%omni.Header` immediately *behind* the payload and hands
    # back a pointer to the payload itself. Placing the header behind
    # rather than in front is the choice that makes this milestone
    # tractable: every existing pointer type, every `getelementptr`
    # field index, and every libc call (`strlen`, `strcmp`, `puts`)
    # keeps working untouched — `%Class.Point` stays exactly the user's
    # own fields, with no index shifting anywhere.
    #
    # `retain`/`release` are deliberately *type-erased* (`i8*`), so the
    # whole program shares one pair of them. All per-type knowledge sits
    # in the header's `destroy` function pointer: a minimal
    # vtable-for-destruction, and the only dynamic dispatch reference
    # counting actually needs.
    #
    # The refcount is updated **non-atomically**. That is safe today and
    # is the fastest possible form (Rust's `Rc`, not `Arc`): this backend
    # is single-threaded — `async def` and `spawn` are both rejected by
    # `_declare_function`, so no second thread can exist to race. ADR #16
    # locks in that these must become atomic before native threads land;
    # routing every refcount change through exactly these two functions
    # is what keeps that a two-line change rather than an audit. See
    # docs/roadmap.md, where it is recorded as a blocking prerequisite of
    # native threads/async rather than a footnote.

    def header_type(self) -> ir.IdentifiedStructType:
        # M30 — `{ i32 strong, i32 weak, destroy* }`, Rust's `RcBox`
        # layout. Two `i32`s where M26b had one `i64`, so the header stays
        # **16 bytes** and no object grows: `strong` is the reference count
        # every managed value already had, `weak` is the count of `weak`/
        # `unowned` fields pointing at it. The destructor runs at
        # `strong == 0`; the storage goes back only at `strong == 0 &&
        # weak == 0`, so a live weak reference keeps the allocation (a
        # deliberate zombie — see `weak_release`). Overflowing 2^31 is a
        # check, not a wrap, the way every other Omni limit is, and 2^31 is
        # the bound Swift already ships against. See ADR #50.
        if self._header_type is None:
            struct = self.module.context.get_identified_type("omni.Header")
            struct.set_body(
                _I32, _I32, ir.FunctionType(ir.VoidType(), [_I8_PTR]).as_pointer()
            )
            self._header_type = struct
        return self._header_type

    def destroy_fn_type(self) -> ir.Type:
        return ir.FunctionType(ir.VoidType(), [_I8_PTR]).as_pointer()

    def _header_of(self, builder: ir.IRBuilder, payload: ir.Value) -> ir.Value:
        """The header sitting immediately behind `payload` (an `i8*`)."""
        header_ptr_ty = self.header_type().as_pointer()
        as_headers = builder.bitcast(payload, header_ptr_ty)
        return builder.gep(as_headers, [ir.Constant(_I64, -1)])

    def alloc(self) -> ir.Function:
        """`omni.alloc(payload_size, destroy) -> i8*` — allocates
        `sizeof(header) + payload_size`, writes `{refcount = 1, destroy}`,
        and returns a pointer to the payload."""

        def build(fn, builder):
            payload_size, destroy = fn.args
            payload_size.name, destroy.name = "payload_size", "destroy"
            self.bump_stat(builder, "alloc")
            header_size = self._sizeof(builder, self.header_type())
            base = builder.call(self.cg._malloc(), [builder.add(header_size, payload_size)])
            header = builder.bitcast(base, self.header_type().as_pointer())
            # `{ strong = 1, weak = 0, destroy }` — M30.
            builder.store(ir.Constant(_I32, 1), self._field(builder, header, 0))
            builder.store(ir.Constant(_I32, 0), self._field(builder, header, 1))
            builder.store(destroy, self._field(builder, header, 2))
            builder.ret(builder.gep(base, [header_size], inbounds=True))

        return self._get_or_define(
            "omni.alloc",
            ir.FunctionType(_I8_PTR, [_I64, self.destroy_fn_type()]),
            build,
        )

    def retain(self) -> ir.Function:
        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            self.bump_stat(builder, "retain")
            bump_block = fn.append_basic_block(name="bump")
            done_block = fn.append_basic_block(name="done")
            builder.cbranch(self._is_null(builder, payload), done_block, bump_block)

            builder.position_at_end(bump_block)
            count_slot = self._field(builder, self._header_of(builder, payload), 0)
            # **`monotonic`, which is LLVM's spelling of relaxed, and
            # that is the correct ordering rather than a cheap one.** A
            # retain publishes nothing: the caller already holds a
            # reference, so the object is already reachable and already
            # visible to it. All that is needed is that no two increments
            # lose each other. This is exactly `Arc::clone`'s
            # `Relaxed`.
            builder.atomic_rmw("add", count_slot, ir.Constant(_I32, 1), "monotonic")
            builder.branch(done_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            "omni.retain", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def release(self) -> ir.Function:
        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            self.bump_stat(builder, "release")
            drop_block = fn.append_basic_block(name="drop")
            destroy_block = fn.append_basic_block(name="destroy")
            free_block = fn.append_basic_block(name="free")
            done_block = fn.append_basic_block(name="done")
            builder.cbranch(self._is_null(builder, payload), done_block, drop_block)

            builder.position_at_end(drop_block)
            header = self._header_of(builder, payload)
            count_slot = self._field(builder, header, 0)
            # **`release` on the decrement.** Everything this thread
            # wrote to the object must be visible to whichever thread
            # ends up running the destructor — which may be another one.
            # `atomic_rmw` returns the value *before* the operation, so
            # the test is against `previous - 1`.
            previous = builder.atomic_rmw(
                "sub", count_slot, ir.Constant(_I32, 1), "release"
            )
            remaining = builder.sub(previous, ir.Constant(_I32, 1))
            builder.cbranch(
                builder.icmp_signed("<=", remaining, ir.Constant(_I32, 0)),
                destroy_block,
                done_block,
            )

            # M30 — the destructor runs when the *strong* count hits zero:
            # the object is logically dead, its fields released, whatever it
            # owned freed. The storage itself is handed back only once no
            # `weak` reference points at it either, so a weak read after
            # this can still see `strong == 0` and answer `none` rather than
            # dereferencing freed memory. When a weak reference does
            # outlive the object, `weak_release` is what finally frees it.
            builder.position_at_end(destroy_block)
            # **An acquire fence before the destructor runs**, pairing
            # with the `release` above. Without it this thread could run
            # a destructor that reads fields another thread wrote before
            # dropping *its* reference, and not see those writes. Rust's
            # `Arc::drop` has the same fence for the same reason, and
            # RustBelt found a real data race in `Arc` that everyone
            # believed correct — so this is the one place in the runtime
            # where the ordering is load-bearing rather than defensive.
            builder.fence("acquire")
            destroy = builder.load(self._field(builder, header, 2))
            builder.call(destroy, [payload])
            builder.cbranch(
                builder.icmp_signed(
                    "<=",
                    builder.load_atomic(
                        self._field(builder, header, 1), "monotonic", 4
                    ),
                    ir.Constant(_I32, 0),
                ),
                free_block,
                done_block,
            )

            builder.position_at_end(free_block)
            # M42 — a String's allocation starts 8 bytes before its
            # header, where its cached length lives. `destroy` is already
            # in a register from the block above, so recognising one
            # costs a compare on the path that runs once per object.
            builder.call(
                self.cg._free(), [self._allocation_base(builder, payload, destroy)]
            )
            # Counted here and nowhere else: this is the *only* place an
            # ARC-managed object's storage goes back, so `alloc - free`
            # at exit is exactly the number still live. See STAT_NAMES.
            self.bump_stat(builder, "free")
            builder.branch(done_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            "omni.release", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    # -- weak references (M30) ---------------------------------------------
    #
    # A `weak`/`unowned` field does not keep its target alive: it bumps the
    # header's second count (`weak`) instead of `strong`. The destructor
    # still runs when `strong` hits zero — the object is logically dead —
    # but the *storage* is kept until `weak` also hits zero, so a weak read
    # can observe `strong == 0` and answer `none` (or, for `unowned`,
    # panic) rather than dereferencing freed memory. This is Rust's
    # `RcBox`/`Weak`, and it is why the header carries two counts.

    def weak_retain(self) -> ir.Function:
        """`+1` on the *weak* count — a `weak`/`unowned` field now points
        here, so the storage must outlive the object's own death."""

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            bump_block = fn.append_basic_block(name="wbump")
            done_block = fn.append_basic_block(name="done")
            builder.cbranch(self._is_null(builder, payload), done_block, bump_block)
            builder.position_at_end(bump_block)
            weak_slot = self._field(builder, self._header_of(builder, payload), 1)
            builder.atomic_rmw("add", weak_slot, ir.Constant(_I32, 1), "monotonic")
            builder.branch(done_block)
            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            "omni.weak_retain", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def weak_release(self) -> ir.Function:
        """`-1` on the *weak* count. Frees the storage only when **both**
        counts are zero — the destructor has already run (in `release`, at
        `strong == 0`), so this never runs it again; it only hands back the
        allocation the dead object was still occupying for this weak
        reference's sake."""

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            drop_block = fn.append_basic_block(name="wdrop")
            maybe_free = fn.append_basic_block(name="wmaybe_free")
            free_block = fn.append_basic_block(name="wfree")
            done_block = fn.append_basic_block(name="done")
            builder.cbranch(self._is_null(builder, payload), done_block, drop_block)

            builder.position_at_end(drop_block)
            header = self._header_of(builder, payload)
            weak_slot = self._field(builder, header, 1)
            previous = builder.atomic_rmw(
                "sub", weak_slot, ir.Constant(_I32, 1), "release"
            )
            remaining = builder.sub(previous, ir.Constant(_I32, 1))
            builder.cbranch(
                builder.icmp_signed("<=", remaining, ir.Constant(_I32, 0)),
                maybe_free,
                done_block,
            )

            builder.position_at_end(maybe_free)
            builder.fence("acquire")
            builder.cbranch(
                builder.icmp_signed(
                    "<=",
                    builder.load_atomic(
                        self._field(builder, header, 0), "monotonic", 4
                    ),
                    ir.Constant(_I32, 0),
                ),
                free_block,
                done_block,
            )

            builder.position_at_end(free_block)
            # The same base calculation `release` does. A String can
            # never be a weak target — the checker restricts `weak`/
            # `unowned` to class types — so this branch is never taken
            # for one; it is written the same way regardless, because an
            # invariant held only by a *different* module is the kind
            # that quietly stops being true.
            builder.call(
                self.cg._free(),
                [
                    self._allocation_base(
                        builder, payload, builder.load(self._field(builder, header, 2))
                    )
                ],
            )
            self.bump_stat(builder, "free")
            builder.branch(done_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            "omni.weak_release", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def weak_is_alive(self) -> ir.Function:
        """Whether a weak target is still strong-referenced — `strong > 0`.
        A weak read returns `none` (and an `unowned` read panics) when this
        is false. Null is treated as dead."""

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            alive_block = fn.append_basic_block(name="check")
            dead_block = fn.append_basic_block(name="dead")
            done_block = fn.append_basic_block(name="done")
            result = builder.alloca(_I1, name="alive")
            builder.cbranch(self._is_null(builder, payload), dead_block, alive_block)
            builder.position_at_end(dead_block)
            builder.store(ir.Constant(_I1, 0), result)
            builder.branch(done_block)
            builder.position_at_end(alive_block)
            strong = builder.load(self._field(builder, self._header_of(builder, payload), 0))
            builder.store(builder.icmp_signed(">", strong, ir.Constant(_I32, 0)), result)
            builder.branch(done_block)
            builder.position_at_end(done_block)
            builder.ret(builder.load(result))

        return self._get_or_define(
            "omni.weak_is_alive", ir.FunctionType(_I1, [_I8_PTR]), build
        )

    # -- instrumentation (D1) ---------------------------------------------

    #: `free` is not just another metric — it is a **leak oracle**.
    #:
    #: `omni.alloc` is the only place an ARC-managed object is created and
    #: the dealloc arm of `omni.release` is the only place one goes back,
    #: so `alloc - free` at exit is precisely the number of Omni objects
    #: still live. Nonzero means a leak, on any platform, with no
    #: external tool.
    #:
    #: That last part is the point. Every leak test in this project was
    #: `pytest.skip`ped without macOS `leaks`, and Apple's ASan refuses
    #: `detect_leaks=1` (docs/references.md §6.4) — so a Linux or Windows
    #: run proved nothing about memory at all. This counter is also
    #: *more precise* than `leaks`: it counts Omni's own objects and is
    #: blind to libc's allocations, so there is no noise to interpret.
    #:
    #: `panicked` is not a metric either — it is the flag that keeps the
    #: oracle honest about the one case where a nonzero count is *not* a
    #: leak. A panic abandons whatever the program was holding, by
    #: design, so `alloc - free` at that point is a real number of live
    #: objects and reporting it as a bug would be wrong. Recording that
    #: the report came from a panic lets the gate say which of the two it
    #: is, instead of skipping panicking programs entirely (M31).
    STAT_NAMES = ("alloc", "free", "retain", "release", "boundscheck", "panicked")

    def runtime_state_global(
        self, name: str, type_: ir.Type, initializer
    ) -> ir.GlobalVariable:
        """A global holding process-wide runtime state. ADR #84.

        There is one stdin, one scheduler and one set of counters per
        *process*, not per object file. Whole-program builds keep these
        `internal`; when the program is split across objects exactly one
        of them defines each, and the others get an `external`
        declaration -- a `GlobalVariable` with no initializer, which is
        what LLVM spells `external global`.

        Every such global goes through here rather than setting its own
        linkage, because the failure mode for getting one wrong is not a
        link error. Two stdin buffers over one fd silently drop input;
        two scheduler queues silently drop tasks.
        """
        variable = ir.GlobalVariable(self.module, type_, name=name)
        if self.cg.defines_runtime_state:
            variable.linkage = self.cg.state_linkage()
            variable.initializer = initializer
        else:
            # Declared, not defined -- and the missing initializer is
            # half of that. `external` *with* one does not even parse.
            variable.linkage = self.cg.declaration_linkage()
        return variable

    def stat_global(self, name: str) -> ir.GlobalVariable:
        counter = self._stat_globals.get(name)
        if counter is None:
            counter = self.runtime_state_global(
                f"omni.stat.{name}", _I64, ir.Constant(_I64, 0)
            )
            self._stat_globals[name] = counter
        return counter

    def bump_stat(self, builder: ir.IRBuilder, name: str) -> None:
        """Increments a dynamic counter, but only when the codegen was
        asked to instrument. Off by default, so an ordinary build emits
        nothing at all — the counters exist to make "RC operations per
        allocation" a measured number rather than a claim (see
        `interpreter/benchmarks/`)."""
        if not self.cg.instrument:
            return
        counter = self.stat_global(name)
        builder.store(builder.add(builder.load(counter), ir.Constant(_I64, 1)), counter)

    @staticmethod
    def _is_null(builder: ir.IRBuilder, pointer: ir.Value) -> ir.Value:
        return builder.icmp_unsigned("==", pointer, ir.Constant(pointer.type, None))

    def no_op_destroy(self) -> ir.Function:
        """The destructor for an object that owns nothing — a class whose
        fields are all scalars, or an array of scalars whose data buffer
        is freed by its own destructor instead."""

        def build(fn, builder):
            fn.args[0].name = "payload"
            builder.ret_void()

        return self._get_or_define(
            "omni.destroy.noop", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    #: M42 — a String allocation carries one extra word *in front of*
    #: its ARC header:
    #:
    #:     [ i64 len_cache ][ header(16) ][ bytes... NUL ]
    #:                                      ^ the i8* Omni holds
    #:
    #: The header still sits immediately behind the characters, so
    #: `_header_of`, `retain`, `release`'s counting and every weak
    #: operation are untouched — and the pointer is still an ordinary
    #: `i8*` that `strlen`, `strcmp`, `puts` and `printf("%s")` accept.
    #: Only the *base* of the allocation moves, which matters in exactly
    #: one place: `free`.
    STRING_PREFIX_SIZE = 8

    #: The sentinel meaning "not measured yet". `len(s)` fills it on
    #: first ask and reads it thereafter, which is what turns
    #: `while i < len(s)` from quadratic into linear.
    STRING_LEN_UNKNOWN = -1

    def string_destroy(self) -> ir.Function:
        """The destructor a String carries — and, more importantly, the
        **tag** that tells `release` its allocation started 8 bytes
        earlier than everyone else's.

        A String owns nothing, so the body is empty exactly as
        `omni.destroy.noop` is. It is a separate function only so the
        free path can recognise one by pointer identity, which costs a
        compare against a value that is already in a register there.

        Nothing chooses this tag at a call site: `string_alloc` writes
        the prefix and this pointer together, so the layout and the tag
        cannot disagree. Literals are the other producer, and they are
        immortal — never freed — so their tag only ever matters for
        finding the cached length.
        """

        def build(fn, builder):
            fn.args[0].name = "payload"
            builder.ret_void()

        return self._get_or_define(
            "omni.destroy.string", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def _allocation_base(
        self, builder: ir.IRBuilder, payload: ir.Value, destroy: ir.Value
    ) -> ir.Value:
        """The pointer `malloc` handed out for `payload` — `p - 16` for
        every object, and `p - 24` for a String, whose length cache sits
        in front of its header. One compare, on the free path only."""
        header = builder.bitcast(self._header_of(builder, payload), _I8_PTR)
        is_string = builder.icmp_unsigned(
            "==",
            builder.bitcast(destroy, _I8_PTR),
            builder.bitcast(self.string_destroy(), _I8_PTR),
        )
        shifted = builder.gep(
            header, [ir.Constant(_I64, -self.STRING_PREFIX_SIZE)], inbounds=True
        )
        return builder.select(is_string, shifted, header)

    def emit_retain(self, builder: ir.IRBuilder, value: ir.Value) -> None:
        builder.call(self.retain(), [builder.bitcast(value, _I8_PTR)])

    def emit_release(self, builder: ir.IRBuilder, value: ir.Value) -> None:
        builder.call(self.release(), [builder.bitcast(value, _I8_PTR)])

    # -- ARC through a storage slot --------------------------------------
    #
    # Three operations cover every site that writes a value into storage
    # it does not itself own — an array element, a map entry, a class
    # field, a named slot: initialise an empty slot, overwrite a live
    # one, destroy a slot's contents without touching the slot.
    #
    # They are a named trio because a **value class** makes them stop
    # being one-liners. Today each is "retain then store", "retain, store,
    # release the old" and "release the old", because every managed value
    # is exactly one pointer and one header. A value class is a struct
    # stored *inline*, so copying it is field-wise and recursive — one
    # retain per managed field, at every depth — and destroying it
    # likewise. Routing all nine of those sites through three functions
    # now means the recursion arrives in three places instead of nine,
    # and that it arrives as a change to a function with a name rather
    # than to nine open-coded retain/release pairs.
    #
    # Everything is keyed on `slot.type.pointee`. The *storage* type is
    # the only thing that decides what a write owes, which is why the
    # slot, not the value, is the argument that is always present: for a
    # value class the value is an address and the slot is the struct, and
    # only the slot says which of the two kinds of class this is.
    #
    # See docs/value-types.md.

    def value_param(self, storage_type: ir.Type) -> ir.Type:
        """How a value of `storage_type` crosses a runtime helper's
        signature — as itself, or as a pointer to itself.

        Every type today is passed as itself. A **value class** is
        passed and returned as an **address**, for the same reason it is
        an address as a local: the bytes live in storage that somebody
        owns, and the helpers that write them (`array_set`, `array_push`,
        `map_set`) have to copy rather than take, while the helpers that
        read them (`array_get`, `map_get`) have to hand back the
        *interior* address so that `a[i].x = v` writes the element
        rather than a copy of it.

        The exception is `array_pop`, which is documented at its own
        definition: an interior pointer into a buffer whose length just
        shrank is only valid until the next push, so its caller copies
        out instead.
        """
        if self.cg._value_class_of(storage_type) is not None:
            return storage_type.as_pointer()
        return storage_type

    def emit_copy_init(
        self,
        builder: ir.IRBuilder,
        slot: ir.Value,
        value: ir.Value,
        *,
        consumed: bool = False,
    ) -> None:
        """Initialise an *empty* storage slot from `value`.

        Empty means nothing lives there yet — a freshly pushed array
        element, a new map entry, a field in `__init__`, a slot at its
        declaration. Nothing is released, because there is nothing there
        to release, and releasing whatever bits happen to be in the slot
        is how an uninitialised-memory bug reads as a double free.

        **`consumed` says whether this write takes over the value's
        existing +1** rather than adding one — `consumes_operand` is
        OmniIR's answer for every instruction, and the caller passes it
        rather than this guessing. For a value class a consumed write is
        a **move**: the bytes copy and the managed fields keep the single
        reference they already had. Retaining there instead leaks one
        object per managed field, which is what `Regex` and `Node` did
        in `21_regex.om` before this parameter existed.
        """
        class_name = self.cg._value_class_of(slot.type.pointee)
        if class_name is not None:
            if consumed:
                # A move: the whole struct, and not one retain. The
                # operand's storage is dead or about to be, and the
                # reference its fields hold is the one this slot keeps.
                builder.store(builder.load(value), slot)
            else:
                self._emit_value_class_copy(builder, slot, value, class_name)
            return
        if consumed:
            builder.store(value, slot)
            return
        assert slot.type.pointee == value.type, (
            f"a {value.type} into a slot of {slot.type.pointee}: "
            "the storage type decides what the write owes, so the two "
            "cannot differ without one of them being wrong"
        )
        if self.cg.is_managed(value.type):
            self.emit_retain(builder, value)
        builder.store(value, slot)

    def emit_copy_assign(
        self, builder: ir.IRBuilder, slot: ir.Value, value: ir.Value
    ) -> None:
        """Overwrite a *live* storage slot with a copy of `value`.

        The new value is retained **before** the old one is released, so
        `a[i] = a[i]`, `m[k] = m[k]` and `p.x = p.x` cannot free the
        value between the two operations. Every site that writes over
        something live shares that ordering from here."""
        class_name = self.cg._value_class_of(slot.type.pointee)
        if class_name is not None:
            self._emit_value_class_assign(builder, slot, value, class_name)
            return
        assert slot.type.pointee == value.type, (
            f"a {value.type} into a slot of {slot.type.pointee}"
        )
        if not self.cg.is_managed(value.type):
            builder.store(value, slot)
            return
        # The retain comes first — before the old value is even read —
        # which is the order that still makes sense once a value class
        # arrives, where the copy *is* the store and there is nothing to
        # sequence a retain after.
        self.emit_retain(builder, value)
        previous = builder.load(slot)
        builder.store(value, slot)
        self.emit_release(builder, previous)

    def emit_destroy(self, builder: ir.IRBuilder, slot: ir.Value) -> None:
        """Release whatever a storage slot owns, leaving the slot itself
        alone: the storage belongs to the container, the object or the
        frame, and this call only settles the slot's *contents*."""
        class_name = self.cg._value_class_of(slot.type.pointee)
        if class_name is not None:
            self._emit_value_class_destroy(builder, slot, class_name)
            return
        if self.cg.is_managed(slot.type.pointee):
            self.emit_release(builder, builder.load(slot))

    # The value-class halves of the three above.
    #
    # **One struct copy plus a reference sweep**, rather than a
    # field-by-field copy: the whole struct moves in a single
    # load/store that LLVM lowers to the best sequence for the layout,
    # and only the fields that *owe* a reference are then walked. A
    # field-by-field copy would write every field twice for the managed
    # ones and add an instruction per scalar for nothing.
    #
    # `value` is an **address** in all three (a value class is a pointer
    # to its storage while it is a local -- SILGen's `alloc_stack`
    # model), and `slot` is a pointer to the bare struct in storage. They
    # therefore have *different* LLVM types, which is why the assertion
    # in `emit_copy_init` only guards the reference-type path.

    def _emit_value_class_copy(self, builder, slot, value, class_name: str) -> None:
        builder.store(builder.load(value), slot)
        self._emit_value_class_retain_fields(builder, slot, class_name)

    def _emit_value_class_assign(self, builder, slot, value, class_name: str) -> None:
        """Overwrite a live slot, **retaining before releasing**.

        The order is what makes `p = p` and `a[i] = a[i]` correct when
        the source and the slot are the same address: the sweep takes
        each managed field to 2, the destroy brings it back to 1, and
        the struct copy writes the same bytes back. Destroying first
        would release fields the copy then re-stores, leaving dangling
        pointers at a refcount that says they are live."""
        self._emit_value_class_retain_fields(builder, value, class_name)
        self._emit_value_class_destroy(builder, slot, class_name)
        builder.store(builder.load(value), slot)

    def _emit_value_class_destroy(self, builder, slot, class_name: str) -> None:
        """Release what the struct's fields own. **The storage itself is
        not freed** -- it belongs to the frame, the container or the
        object that holds it, and that is the whole difference between
        this and a `ref class`'s destructor."""
        struct_type = self.cg._class_types[class_name]
        for index, element in enumerate(struct_type.elements):
            if not self.cg.owes_destroy(element):
                continue
            # `emit_destroy` dispatches again, so a nested value-class
            # field recurses and a managed one is released.
            self.emit_destroy(builder, self.cg._class_field_ref(builder, slot, index))

    def _emit_value_class_retain_fields(self, builder, slot, class_name: str) -> None:
        """One reference taken per field that owes one, at every depth.

        Called after the bytes are already in place, so a nested
        value-class field needs only its *own* managed fields swept --
        its bytes came across with the struct copy.
        """
        struct_type = self.cg._class_types[class_name]
        assert not self.cg._non_owning_field_indices(class_name), (
            f"'{class_name}' is a value class with a weak/unowned field, "
            "which M6 rejects: there is no header to hold a weak count in"
        )
        for index, element in enumerate(struct_type.elements):
            if not self.cg.owes_destroy(element):
                continue
            field = self.cg._class_field_ref(builder, slot, index)
            nested = self.cg._value_class_of(element)
            if nested is not None:
                self._emit_value_class_retain_fields(builder, field, nested)
            else:
                self.emit_retain(builder, builder.load(field))

    def string_alloc(
        self,
        builder: ir.IRBuilder,
        byte_count: ir.Value,
        known_length: "ir.Value | None" = None,
    ) -> ir.Value:
        """One ARC-managed character buffer of `byte_count` bytes,
        including its NUL terminator, at refcount 1.

        The header sits *behind* the bytes, exactly as it does for every
        other managed object, so the value handed back is still an
        ordinary `i8*` pointing at the first character. That is the whole
        reason M26b-2 is a contained change rather than a rewrite: every
        `strlen`, `strcmp`, `strstr`, `puts` and `printf("%s")` in this
        backend keeps working on it untouched, and a String stays one
        pointer wide.

        M42 — and one word in front of the header holds the **cached
        byte length**, born as `STRING_LEN_UNKNOWN`. `len(s)` measures
        once with `strlen` and remembers; every ask after that is a
        load. An Omni String is immutable, so the cache can never go
        stale.

        Deliberately lazy rather than written by each producer. There
        are seventeen places that allocate a String, and several of them
        — `snprintf` into a fixed 24-byte buffer, `read` into a
        file-sized one — do not know the final length when they ask for
        the memory. A design where each call site reports its own length
        would be seventeen chances to report it wrongly, and a wrong
        length here is a silently truncated string rather than a crash.
        Measuring on demand means a new producer needs to know nothing
        about the cache at all.

        **`known_length` is the one exception, and it is safe for a
        specific reason.** Lazy measurement makes `acc = acc + c` in a
        loop quadratic all over again: every concatenation leaves its
        result's length unknown, so the *next* one `strlen`s it. That is
        the same bug M42 fixed for `len(s)`, reintroduced one level up,
        and it was most of what remained of `word_frequency` after
        interning.

        The reason passing a length is safe *here* and would not be in
        general: `_concat_strings` derives the length and the allocation
        size from the same two cached lengths. If the length were wrong
        the buffer would be the wrong size too, so a mismatch cannot be
        silent — it would be an out-of-bounds write, which the sanitizer
        and scribbling-allocator oracles both catch. A producer that does
        not know its length still passes nothing and still gets the
        sentinel.
        """
        prefix = ir.Constant(_I64, self.STRING_PREFIX_SIZE)
        header_size = self._sizeof(builder, self.header_type())
        self.bump_stat(builder, "alloc")
        base = builder.call(
            self.cg._malloc(),
            [builder.add(builder.add(prefix, header_size), byte_count)],
        )
        builder.store(
            known_length
            if known_length is not None
            else ir.Constant(_I64, self.STRING_LEN_UNKNOWN),
            builder.bitcast(base, _I64.as_pointer()),
        )
        header = builder.bitcast(
            builder.gep(base, [prefix], inbounds=True), self.header_type().as_pointer()
        )
        builder.store(ir.Constant(_I32, 1), self._field(builder, header, 0))
        builder.store(ir.Constant(_I32, 0), self._field(builder, header, 1))
        builder.store(self.string_destroy(), self._field(builder, header, 2))
        return builder.gep(
            base, [builder.add(prefix, header_size)], inbounds=True
        )

    def _malloc_usable_size(self) -> ir.Function:
        """The allocator's own answer to "how big is this block really?"

        `malloc` rounds every request up to a size class, and the slack
        is already paid for. Reading it back is what lets `+=` on a
        String append in place **without any String growing a capacity
        field** — the alternative was an extra word in front of every
        String, which is a memory tax on every program to speed up one
        pattern.

        Spelled `malloc_size` on Darwin, `_msize` on Windows and
        `malloc_usable_size` on glibc and musl. The host is the target
        (`cmd_build` shells out to the host's own `cc`), so picking by
        `sys.platform` here is picking for the target — the same
        reasoning, and the same shape, as `_libc_errno`.

        Getting this wrong on Windows did **not** fail in one place.
        Every String append reads it, so `ld.lld: undefined symbol:
        malloc_usable_size` was most of a 259-failure run: a program
        that concatenates two strings would not link.
        """
        import sys

        # Through `IS_WINDOWS`, not `sys.platform`, so there is one
        # answer in this file to "is the target Windows" — and so a test
        # can ask what a Windows build would name without being one.
        if IS_WINDOWS:
            name = "_msize"
        else:
            name = "malloc_size" if sys.platform == "darwin" else "malloc_usable_size"
        return self._declare(name, ir.FunctionType(_I64, [_I8_PTR]))

    def string_capacity(self, builder: ir.IRBuilder, payload: ir.Value) -> ir.Value:
        """How many payload bytes this String's allocation can hold.

        Includes the NUL terminator's byte, so a String of `n`
        characters needs a capacity of `n + 1`.
        """
        # `_sizeof` rather than a written-down 16, so this and
        # `string_alloc` cannot disagree about where a String's bytes
        # begin. It folds to a constant, so the GEP is still free.
        offset = builder.add(
            ir.Constant(_I64, self.STRING_PREFIX_SIZE),
            self._sizeof(builder, self.header_type()),
        )
        base = builder.gep(payload, [builder.neg(offset)], inbounds=True)
        total = builder.call(self._malloc_usable_size(), [base])
        return builder.sub(total, offset)

    def string_append(self) -> ir.Function:
        """`omni.string.append(left, right) -> i8*`, **consuming `left`**.

        `acc = acc + piece` is how every program builds a string, and it
        was O(n²): each `+` allocated a new buffer and copied the whole
        accumulator into it, so building `n` bytes copied `n²/2`. M42
        and ADR #68 removed the *rescanning* from that loop and left the
        copying, which is the larger half.

        This removes the copying, when it can. Two conditions, both
        checked at runtime rather than assumed by an analysis:

        1. **`left` is uniquely referenced.** The caller has already
           taken the accumulator's `+1` out of its variable (the `+1`
           this function consumes), so a strong count of exactly 1 means
           nothing else in the program can see the buffer and nothing
           can observe it changing. This is `Arc::get_mut`'s check and
           it is read with `acquire` for the same reason: a count of 1
           has to mean every write another thread made to the object is
           visible here before this one mutates it.

           It also excludes a literal and an interned one-byte String
           for free, without a second test: both are born at
           `IMMORTAL_REFCOUNT`, which is not 1. Appending into a
           literal's static storage would be a disaster, and the
           uniqueness check is what makes it impossible rather than
           something a separate check has to remember.

        2. **The allocation is already big enough**, as the allocator
           reports it (`string_capacity`). No String grows a field for
           this.

        When both hold, the right operand is copied onto the end and the
        cached length is updated — no allocation, no copy of the
        accumulator. When either fails, the behaviour is exactly the old
        `+`: a fresh buffer, both halves copied in, and the old one
        released.

        **The fresh buffer is over-allocated to twice the accumulator**,
        which is what makes the whole loop amortised O(n) rather than
        merely cheaper: each reallocation doubles the headroom, so the
        number of reallocations building `n` bytes is O(log n) and the
        bytes copied across all of them is O(n). The extra capacity is
        invisible — the cached length still says how long the String is,
        and the NUL still terminates it.
        """

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"
            left_len = self.string_length(builder, left)
            right_len = self.string_length(builder, right)
            joined = builder.add(left_len, right_len)
            needed = builder.add(joined, ir.Constant(_I64, 1))

            in_place = fn.append_basic_block("append.in_place")
            fresh = fn.append_basic_block("append.fresh")
            check_capacity = fn.append_basic_block("append.capacity")

            strong = builder.load_atomic(
                self._field(builder, self._header_of(builder, left), 0),
                "acquire",
                4,
            )
            builder.cbranch(
                builder.icmp_unsigned("==", strong, ir.Constant(_I32, 1)),
                check_capacity,
                fresh,
            )

            builder.position_at_end(check_capacity)
            capacity = self.string_capacity(builder, left)
            builder.cbranch(
                builder.icmp_signed(">=", capacity, needed), in_place, fresh
            )

            builder.position_at_end(in_place)
            # **`memmove`, not `memcpy`, and this is not caution.**
            # `s = s + s` reads the buffer it is writing into: the
            # destination starts `left_len` bytes in, the source at
            # zero, and `right_len + 1` bytes are copied — so the
            # regions overlap by one byte, the original's NUL sitting
            # exactly where the copy's first byte goes. `memcpy` is
            # undefined there, and it *happened* to give the right
            # answer on this libc at this size, which is the worst way
            # for a bug to behave. Found by reading the code, not by a
            # failing test.
            builder.call(
                self.cg._memmove(),
                [
                    builder.gep(left, [left_len], inbounds=True),
                    right,
                    # +1 carries the right operand's NUL, which becomes
                    # the result's terminator.
                    builder.add(right_len, ir.Constant(_I64, 1)),
                ],
            )
            builder.store(
                joined,
                builder.gep(
                    builder.bitcast(left, _I64.as_pointer()), [ir.Constant(_I64, -3)]
                ),
            )
            builder.ret(left)

            builder.position_at_end(fresh)
            doubled = builder.add(
                builder.mul(left_len, ir.Constant(_I64, 2)), ir.Constant(_I64, 1)
            )
            bigger = builder.icmp_signed(">", doubled, needed)
            request = builder.select(bigger, doubled, needed)
            buf = self.string_alloc(builder, request, known_length=joined)
            builder.call(self.cg._memcpy(), [buf, left, left_len])
            builder.call(
                self.cg._memcpy(),
                [
                    builder.gep(buf, [left_len], inbounds=True),
                    right,
                    builder.add(right_len, ir.Constant(_I64, 1)),
                ],
            )
            # The `+1` this function was given. Released here rather than
            # by the caller, which is what `consumes=(0,)` on the opcode
            # promises: after `str_append` the operand must not be
            # dropped again.
            builder.call(self.release(), [left])
            builder.ret(buf)

        return self._get_or_define(
            "omni.string.append",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR]),
            build,
        )

    def string_length(self, builder: ir.IRBuilder, payload: ir.Value) -> ir.Value:
        """`len(s)` — O(1) after the first ask.

        Before M42 this was a bare `strlen`, so `while i < len(s)`
        rescanned the whole string every iteration and an ordinary loop
        was accidentally O(n²). The cache makes the first call O(n) and
        every one after it a load.
        """
        return builder.call(self._string_length_fn(), [payload])

    def _string_length_fn(self) -> ir.Function:
        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "s"
            slot = builder.gep(
                builder.bitcast(payload, _I64.as_pointer()), [ir.Constant(_I64, -3)]
            )
            cached = builder.load(slot)
            measure = fn.append_basic_block("len.measure")
            done = fn.append_basic_block("len.done")
            builder.cbranch(
                builder.icmp_signed(">=", cached, ir.Constant(_I64, 0)), done, measure
            )

            builder.position_at_end(measure)
            measured = builder.call(self.cg._strlen(), [payload])
            builder.store(measured, slot)
            builder.ret(measured)

            builder.position_at_end(done)
            builder.ret(cached)

        return self._get_or_define(
            "omni.string.len", ir.FunctionType(_I64, [_I8_PTR]), build
        )

    def heap_alloc(self, builder: ir.IRBuilder, ptr_type: ir.Type, destroy: ir.Value) -> ir.Value:
        """One ARC-managed heap cell sized for `ptr_type`'s pointee,
        starting at refcount 1 and owned by whoever asked for it."""
        payload = builder.call(
            self.alloc(), [self._sizeof(builder, ptr_type.pointee), destroy]
        )
        return builder.bitcast(payload, ptr_type)

    @staticmethod
    def _field(builder: ir.IRBuilder, struct_ptr: ir.Value, index: int) -> ir.Value:
        return builder.gep(
            struct_ptr, [ir.Constant(_I32, 0), ir.Constant(_I32, index)], inbounds=True
        )

    def sizeof(self, builder: ir.IRBuilder, ty: ir.Type) -> ir.Value:
        """Public form of `_sizeof`, for the enum lowering, which needs
        the size of a struct this module does not itself build."""
        return self._sizeof(builder, ty)

    @staticmethod
    def _sizeof(builder: ir.IRBuilder, ty: ir.Type) -> ir.Value:
        """`sizeof(ty)` as an i64 — the standard "GEP one past a null
        pointer, then ptrtoint" trick. LLVM constant-folds it away
        entirely; no target-data object is needed, so this stays correct
        on every target triple without the codegen having to know one."""
        one_past = builder.gep(ir.Constant(ty.as_pointer(), None), [ir.Constant(_I32, 1)])
        return builder.ptrtoint(one_past, _I64)

    def _malloc_as(self, builder: ir.IRBuilder, byte_count: ir.Value, ptr_type: ir.Type) -> ir.Value:
        raw = builder.call(self.cg._malloc(), [byte_count])
        return builder.bitcast(raw, ptr_type)

    # -- runtime failures ------------------------------------------------

    # -- M28c: the task scheduler ----------------------------------------
    #
    # A single-threaded FIFO ready queue, which is what `asyncio`'s event
    # loop is for a program with no I/O: `_ready` is a deque, each turn
    # pops the callbacks queued when it started, and a task that finishes
    # schedules whoever was awaiting it. Matching that ordering is not a
    # stylistic choice — it is what makes a native binary's output
    # byte-identical to `omni run`'s, which is this project's bar.
    #
    # The queue holds raw coroutine handles. "Who is waiting on this
    # one" lives at offset 0 of every coroutine's promise (see
    # `IRToLLVM._promise_type`), so the scheduler needs to know nothing
    # about what any task returns.

    def sched_global(self, name: str, type_: ir.Type, initializer) -> ir.GlobalVariable:
        key = f"omni.sched.{name}"
        variable = self._sched_globals.get(key)
        if variable is None:
            variable = self.runtime_state_global(key, type_, initializer)
            self._sched_globals[key] = variable
        return variable

    def _queue_slots(self) -> ir.GlobalVariable:
        return self.sched_global("slots", _I8_PTR.as_pointer(), ir.Constant(_I8_PTR.as_pointer(), None))

    def _queue_head(self) -> ir.GlobalVariable:
        return self.sched_global("head", _I64, ir.Constant(_I64, 0))

    def _queue_tail(self) -> ir.GlobalVariable:
        return self.sched_global("tail", _I64, ir.Constant(_I64, 0))

    def _queue_cap(self) -> ir.GlobalVariable:
        return self.sched_global("cap", _I64, ir.Constant(_I64, 0))

    def sched_enqueue(self) -> ir.Function:
        """`omni.sched.enqueue(handle)` — the ready queue's push.

        A grow-only vector rather than a ring buffer: `head` only ever
        moves forward, so the storage is bounded by the number of
        *scheduling events* in the program rather than by the number of
        tasks alive at once. Cheap, and it keeps the pop side to two
        loads and a store. If that ever matters it becomes a ring, but
        it should be made to matter by a benchmark first.
        """

        def build(fn, builder):
            handle = fn.args[0]
            handle.name = "handle"
            tail = builder.load(self._queue_tail())
            cap = builder.load(self._queue_cap())
            grow = builder.append_basic_block("grow")
            store = builder.append_basic_block("store")
            builder.cbranch(builder.icmp_signed("<", tail, cap), store, grow)

            builder.position_at_end(grow)
            doubled = builder.mul(cap, ir.Constant(_I64, 2))
            new_cap = builder.select(
                builder.icmp_signed("==", cap, ir.Constant(_I64, 0)),
                ir.Constant(_I64, 8),
                doubled,
            )
            pointer_size = self._sizeof(builder, _I8_PTR)
            resized = builder.call(
                self.cg._realloc(),
                [
                    builder.bitcast(builder.load(self._queue_slots()), _I8_PTR),
                    builder.mul(new_cap, pointer_size),
                ],
            )
            builder.store(builder.bitcast(resized, _I8_PTR.as_pointer()), self._queue_slots())
            builder.store(new_cap, self._queue_cap())
            builder.branch(store)

            builder.position_at_end(store)
            slots = builder.load(self._queue_slots())
            builder.store(handle, builder.gep(slots, [tail]))
            builder.store(builder.add(tail, ir.Constant(_I64, 1)), self._queue_tail())
            builder.ret_void()

        return self._get_or_define(
            "omni.sched.enqueue", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def sched_step(self) -> ir.Function:
        """`omni.sched.step() -> i1` — run one ready task, if there is
        one. Returns whether it did.

        Resuming a coroutine runs it to its next suspension or to its
        end. If that end has been reached and something was waiting on
        it, the waiter goes back on the queue — which is `asyncio`
        scheduling a future's callbacks when it completes.
        """

        def build(fn, builder):
            head = builder.load(self._queue_head())
            tail = builder.load(self._queue_tail())
            empty = builder.append_basic_block("empty")
            run = builder.append_basic_block("run")
            builder.cbranch(builder.icmp_signed("<", head, tail), run, empty)

            builder.position_at_end(empty)
            builder.ret(ir.Constant(_I1, 0))

            builder.position_at_end(run)
            slots = builder.load(self._queue_slots())
            handle = builder.load(builder.gep(slots, [head]))
            builder.store(builder.add(head, ir.Constant(_I64, 1)), self._queue_head())
            builder.call(self.coro("resume"), [handle])

            done = builder.append_basic_block("done")
            finished = builder.call(self.coro("done"), [handle])
            builder.cbranch(finished, done, self._ret_true_block(builder))

            builder.position_at_end(done)
            waiter = builder.load(self.coro_waiter_slot(builder, handle))
            wake = builder.append_basic_block("wake")
            builder.cbranch(
                builder.icmp_unsigned("!=", waiter, ir.Constant(_I8_PTR, None)),
                wake,
                self._ret_true_block(builder),
            )
            builder.position_at_end(wake)
            builder.call(self.sched_enqueue(), [waiter])
            builder.branch(self._ret_true_block(builder))

        return self._get_or_define("omni.sched.step", ir.FunctionType(_I1, []), build)

    def _ret_true_block(self, builder: ir.IRBuilder) -> ir.Block:
        """One shared `ret i1 true` for `sched_step`'s several ways of
        having done some work."""
        for block in builder.function.blocks:
            if block.name == "ran":
                return block
        block = builder.function.append_basic_block("ran")
        ir.IRBuilder(block).ret(ir.Constant(_I1, 1))
        return block

    def await_blocking(self) -> ir.Function:
        """`omni.task.await_blocking(handle)` — drive the scheduler until
        `handle` has finished.

        The entry point for synchronous code: top-level statements and
        any non-async caller. Inside an `async def` the caller suspends
        instead, which is what makes sibling tasks interleave; blocking
        here would serialise them and is why this is *not* what `await`
        lowers to.

        An empty queue with the task still unfinished is a real deadlock
        — every task is waiting and nothing can make progress — so it
        panics rather than spinning.
        """

        def build(fn, builder):
            handle = fn.args[0]
            handle.name = "handle"
            check = builder.append_basic_block("check")
            step = builder.append_basic_block("step")
            stuck = builder.append_basic_block("stuck")
            out = builder.append_basic_block("out")
            builder.branch(check)

            builder.position_at_end(check)
            finished = builder.call(self.coro("done"), [handle])
            builder.cbranch(finished, out, step)

            builder.position_at_end(step)
            progressed = builder.call(self.sched_step(), [])
            builder.cbranch(progressed, check, stuck)

            builder.position_at_end(stuck)
            self.emit_panic(
                builder,
                self.cg._string_constant(
                    "error: deadlock — every task is waiting and none can run"
                ),
            )

            builder.position_at_end(out)
            builder.ret_void()

        return self._get_or_define(
            "omni.task.await_blocking", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def task_type(self) -> ir.IdentifiedStructType:
        """`%omni.Task = { i8* handle }` — the machine form of `Task<T>`.

        A wrapper rather than the bare coroutine handle, and the reason
        is ownership. A `Task<T>` is an ordinary Omni value: bound to a
        `let`, released at scope exit, counted by the same ARC as
        everything else. Making it the handle itself would mean reference
        counting a coroutine *frame*, whose header LLVM also uses, and
        whose reclamation has to go through `llvm.coro.destroy` so the
        cleanup path runs — not through a plain `free`.

        It would also assume the handle and the frame pointer are the
        same address. They are, in LLVM's switched-resume ABI, but
        `llvm.coro.free` exists precisely so a compiler need not know
        that, and depending on it would be a bet on an ABI detail to save
        sixteen bytes per task.
        """
        if self._task_type is None:
            self._task_type = self.module.context.get_identified_type("omni.Task")
            self._task_type.set_body(_I8_PTR)
        return self._task_type

    def task_destroy(self) -> ir.Function:
        """A `Task`'s destructor: destroying it destroys the coroutine.

        Reached through the ordinary ARC path, so a spawned task that
        goes out of scope reclaims its frame with no special case
        anywhere — including one that never ran, which
        `llvm.coro.destroy` handles from the initial suspend just as
        well as from the final one.
        """

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            task = builder.bitcast(payload, self.task_type().as_pointer())
            handle = builder.load(self._field(builder, task, 0))

            # **The M28d guardrail.** Structured concurrency (ADR #7)
            # says an `async def` joins every task it spawned before it
            # returns, so a task that is dropped unfinished should have
            # been run first. M28c does not implement the join yet, and
            # the wrong thing to do about that is nothing: the task
            # would simply never run, and the program would print
            # something `omni run` does not.
            #
            # A loud stop beats a quiet different answer. This module's
            # standard is "fail clearly, not silently", and it applies to
            # a missing feature exactly as it applies to a missing case.
            # M28d deletes this check by making the situation
            # unreachable.
            unfinished = builder.append_basic_block("task.unfinished")
            reclaim = builder.append_basic_block("task.reclaim")
            builder.cbranch(builder.call(self.coro("done"), [handle]), reclaim, unfinished)

            builder.position_at_end(unfinished)
            self.emit_panic(
                builder,
                self.cg._string_constant(
                    "error: a spawned task was dropped before it finished — joining "
                    "unawaited tasks at scope exit is not implemented natively yet "
                    "(await it, or use 'omni run')"
                ),
            )

            builder.position_at_end(reclaim)
            builder.call(self.coro("destroy"), [handle])
            builder.ret_void()

        return self._get_or_define(
            "omni.task.destroy", ir.FunctionType(ir.VoidType(), [_I8_PTR]), build
        )

    def task_new(self, builder: ir.IRBuilder, handle: ir.Value) -> ir.Value:
        task = self.heap_alloc(builder, self.task_type().as_pointer(), self.task_destroy())
        builder.store(handle, self._field(builder, task, 0))
        return task

    def task_handle(self, builder: ir.IRBuilder, task: ir.Value) -> ir.Value:
        return builder.load(self._field(builder, task, 0))

    def coro_waiter_slot(self, builder: ir.IRBuilder, handle: ir.Value) -> ir.Value:
        """Field 0 of `handle`'s promise — see `IRToLLVM._promise_type`.
        Typed `i8**` and reached without knowing what the coroutine
        returns, which is the entire point of putting it first."""
        promise = builder.call(
            self.coro("promise"), [handle, ir.Constant(_I32, 8), ir.Constant(_I1, 0)]
        )
        return builder.bitcast(promise, _I8_PTR.as_pointer())

    def panic(self) -> ir.Function:
        """`omni.panic(msg)` — writes `msg` and a newline to fd 2, then
        exits 1, matching how `omni run` reports an `OmniRuntimeError`
        (cli.py prints `str(exc)` to stderr and returns 1). Uses POSIX
        `write` rather than `fprintf(stderr, …)` because the `stderr`
        FILE* global is spelled differently per platform (`__stderrp` on
        macOS), and this needs no per-target special-casing."""
        if self._panic_fn is None:
            fn_type = ir.FunctionType(ir.VoidType(), [_I8_PTR])
            fn = ir.Function(self.module, fn_type, name="omni.panic")
            fn.linkage = self.cg.code_linkage()
            fn.attributes.add("noreturn")
            self._panic_fn = fn
            with self._building(fn) as builder:
                message = fn.args[0]
                message.name = "message"
                length = builder.call(self.cg._strlen(), [message])
                stderr_fd = ir.Constant(_I32, 2)
                builder.call(self.cg._write(), [stderr_fd, message, length])
                newline = self.cg._string_constant("\n")
                builder.call(self.cg._write(), [stderr_fd, newline, ir.Constant(_I64, 1)])
                # The message arrives at +1 and dies here — every caller
                # folds it out of `str_concat`/`build_message`, and the
                # one exception (a bare literal, from a panic whose
                # wording has no runtime part) has an immortal count, so
                # releasing it is a no-op by construction. Without this
                # the panic's own message counted as an abandoned object
                # and every panicking program's live count started at
                # one, which is compiler-made noise in a number that is
                # only worth reporting if it is the program's own.
                self.emit_release(builder, message)
                # A panic does not unwind (spec/07), so whatever this
                # function was holding is abandoned. The counters go out
                # anyway, with `panicked` set: without them the leak
                # oracle sees no report at all and a panicking program
                # has to be excluded from the gate, which is how a real
                # leak in one would go unnoticed. See STAT_NAMES.
                self.bump_stat(builder, "panicked")
                self.cg._emit_stat_report()
                builder.call(self.cg._exit(), [ir.Constant(_I32, 1)])
                builder.unreachable()
        return self._panic_fn

    def emit_panic(self, builder: ir.IRBuilder, message: ir.Value) -> None:
        """Calls `omni.panic` and terminates the current block. `message`
        is an `i8*` — usually built with the codegen's own
        `_concat_strings`/`_stringify_int`, so the wording matches
        `interpreter.py`'s exactly and native stderr stays diffable
        against `omni run`."""
        builder.call(self.panic(), [message])
        builder.unreachable()

    # -- Array<T> ---------------------------------------------------------

    def array_type(self, elem_type: ir.Type) -> ir.IdentifiedStructType:
        """`%Array.<T> = { i64 len, i64 cap, <T>* data }` — one named
        struct per element type. The handle callers pass around is a
        pointer to this header, which is what gives Omni arrays their
        reference semantics (`var b = a` aliases `a`, exactly as a shared
        Python list does in the reference interpreter)."""
        key = mangle_type(elem_type)
        struct = self._array_structs.get(key)
        if struct is None:
            struct = self.module.context.get_identified_type(f"Array.{key}")
            struct.set_body(_I64, _I64, elem_type.as_pointer())
            self._array_structs[key] = struct
            self._array_struct_names.add(struct.name)
        return struct

    def array_ptr_type(self, elem_type: ir.Type) -> ir.Type:
        return self.array_type(elem_type).as_pointer()

    def array_element_type(self, ty: ir.Type) -> ir.Type | None:
        """The element type if `ty` is an Omni array handle, else None —
        how the codegen decides whether a value is an array without
        threading Omni-level types through every lowering path."""
        if not isinstance(ty, ir.PointerType):
            return None
        pointee = ty.pointee
        if not isinstance(pointee, ir.IdentifiedStructType):
            return None
        if pointee.name not in self._array_struct_names:
            return None
        return pointee.elements[2].pointee

    def array_len(self, builder: ir.IRBuilder, array: ir.Value) -> ir.Value:
        """Inlined rather than a helper call — `len(a)` is a single load."""
        return builder.load(self._field(builder, array, 0), name="len")

    def array_data(self, builder: ir.IRBuilder, array: ir.Value) -> ir.Value:
        return builder.load(self._field(builder, array, 2), name="data")

    def array_destroy(self, elem_type: ir.Type, free_data: bool = True) -> ir.Function:
        """The `destroy` an array's header points at: releases every
        element it owns (only if the element type is itself ARC-managed),
        then frees the `data` buffer — which the array owns outright and
        which therefore needs no refcount of its own.

        **`free_data=False` is D4's stack-promoted array** (ADR #59). A
        promoted array's buffer is an `alloca` in the frame, so handing
        it to `free` would abort; its elements still have to be released
        on time, which is the half of the destructor that is not about
        storage. A separate function rather than a runtime flag, so the
        hot path stays branch-free and the two cannot be confused at a
        call site — the header's `destroy` pointer already is the
        per-type dispatch this needs.
        """

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            array = builder.bitcast(payload, self.array_ptr_type(elem_type))
            data = self.array_data(builder, array)
            if self.cg.owes_destroy(elem_type):
                length = self.array_len(builder, array)
                cursor = builder.alloca(_I64, name="i")
                builder.store(ir.Constant(_I64, 0), cursor)
                cond_block = fn.append_basic_block(name="drop.cond")
                body_block = fn.append_basic_block(name="drop.body")
                done_block = fn.append_basic_block(name="drop.done")
                builder.branch(cond_block)

                builder.position_at_end(cond_block)
                index = builder.load(cursor)
                builder.cbranch(builder.icmp_signed("<", index, length), body_block, done_block)

                builder.position_at_end(body_block)
                self.emit_destroy(builder, builder.gep(data, [index], inbounds=True))
                builder.store(builder.add(index, ir.Constant(_I64, 1)), cursor)
                builder.branch(cond_block)

                builder.position_at_end(done_block)
            if free_data:
                builder.call(self.cg._free(), [builder.bitcast(data, _I8_PTR)])
            builder.ret_void()

        suffix = "" if free_data else ".stack"
        return self._get_or_define(
            f"omni.array.destroy{suffix}.{mangle_type(elem_type)}",
            ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            build,
        )

    def array_new(self, elem_type: ir.Type) -> ir.Function:
        """`omni.array.new.<T>(n)` — allocates an array of length `n`
        with its elements left *uninitialized*, for the caller to fill
        in directly. That makes an array literal a single allocation
        plus N stores, with no per-element push/bounds-check overhead."""
        arr_ptr_ty = self.array_ptr_type(elem_type)

        def build(fn, builder):
            count = fn.args[0]
            count.name = "count"
            minimum = ir.Constant(_I64, _MIN_ARRAY_CAPACITY)
            capacity = builder.select(
                builder.icmp_signed("<", count, minimum), minimum, count, name="cap"
            )
            array = self.heap_alloc(builder, arr_ptr_ty, self.array_destroy(elem_type))
            data = self._malloc_as(
                builder,
                builder.mul(capacity, self._sizeof(builder, elem_type)),
                elem_type.as_pointer(),
            )
            builder.store(count, self._field(builder, array, 0))
            builder.store(capacity, self._field(builder, array, 1))
            builder.store(data, self._field(builder, array, 2))
            builder.ret(array)

        return self._get_or_define(
            f"omni.array.new.{mangle_type(elem_type)}",
            ir.FunctionType(arr_ptr_ty, [_I64]),
            build,
        )

    def array_reserve(self, elem_type: ir.Type) -> ir.Function:
        """Amortised O(1) growth — capacity doubles, so N pushes cost
        O(N) total reallocation work, same as Rust's `Vec`."""

        def build(fn, builder):
            array, needed = fn.args
            array.name, needed.name = "array", "needed"
            capacity = builder.load(self._field(builder, array, 1), name="cap")

            grow_block = fn.append_basic_block(name="grow")
            done_block = fn.append_basic_block(name="done")
            builder.cbranch(
                builder.icmp_signed("<=", needed, capacity), done_block, grow_block
            )

            builder.position_at_end(grow_block)
            doubled = builder.mul(capacity, ir.Constant(_I64, 2))
            new_capacity = builder.select(
                builder.icmp_signed("<", doubled, needed), needed, doubled, name="newcap"
            )
            old_data = self.array_data(builder, array)
            raw = builder.call(
                self.cg._realloc(),
                [
                    builder.bitcast(old_data, _I8_PTR),
                    builder.mul(new_capacity, self._sizeof(builder, elem_type)),
                ],
            )
            builder.store(
                builder.bitcast(raw, elem_type.as_pointer()), self._field(builder, array, 2)
            )
            builder.store(new_capacity, self._field(builder, array, 1))
            builder.branch(done_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.reserve.{mangle_type(elem_type)}",
            ir.FunctionType(ir.VoidType(), [self.array_ptr_type(elem_type), _I64]),
            build,
        )

    def array_out_of_range(self) -> ir.Function:
        """`omni.array.oob(index, length)` — builds the message and
        panics. **Out of line, and that is the entire point.**

        The message is four concatenations, two integer formatters and
        a `malloc` plus two `memcpy` calls each: around a hundred
        instructions. Built inline in `_emit_bounds_check`, it made
        `omni.array.get` about that long too, which is far past LLVM's
        inlining threshold — so **every array access stayed an opaque
        function call.** That cost far more than the check it protected:

        - the bounds check was invisible to LLVM, so it could not be
          hoisted or eliminated;
        - `x[i]` in `matrix`'s innermost loop could not be seen as
          loop-invariant, so LICM could not lift it out;
        - the loop could not be vectorised, because a call may do
          anything;
        - and every element access paid call overhead.

        With the message building moved here, the check is a compare and
        a branch to a `noreturn` call, the accessor is a handful of
        instructions, and all four recover at once.

        One function per program rather than one per element type: the
        wording does not name the type and both arguments are plain
        `i64`. `noreturn` is what lets a caller treat the branch as a
        dead end rather than a second loop exit, and `cold` keeps it out
        of the hot path's cache lines.
        """
        return self._out_of_range("array", "Array")

    def string_out_of_range(self) -> ir.Function:
        """`omni.string.oob(index, length)` — `s[i]`'s half of the same
        split, and needed for the same reason twice over.

        `string_char_at` is `alwaysinline` now that it allocates nothing
        (see `_byte_string_table`), and `alwaysinline` ignores the cost
        model. So an inline message builder would not merely *discourage*
        inlining as it did for `omni.array.get` — it would be forced into
        **every** `s[i]` site in the program, a hundred instructions each
        for a path that ends in `exit`. Out of line, `s[i]` inlines to a
        compare, a branch, a `zext` and a `getelementptr`.
        """
        return self._out_of_range("string", "String")

    def _out_of_range(self, slug: str, noun: str) -> ir.Function:
        """`omni.<slug>.oob(index, length)`, one per program — the
        wording is the only thing that differs between the Array and
        String forms, and both arguments are plain `i64`."""
        existing = self._oob_fns.get(slug)
        if existing is None:
            fn_type = ir.FunctionType(ir.VoidType(), [_I64, _I64])
            fn = ir.Function(self.module, fn_type, name=f"omni.{slug}.oob")
            fn.linkage = self.cg.code_linkage()
            fn.attributes.add("noreturn")
            fn.attributes.add("cold")
            self._oob_fns[slug] = fn
            with self._building(fn) as builder:
                index, length = fn.args
                index.name, length.name = "index", "length"
                self.emit_panic(
                    builder,
                    self.cg.build_message(
                        "error: index ",
                        self.cg._stringify_int(index),
                        f" out of range for {noun} of length ",
                        self.cg._stringify_int(length),
                    ),
                )
            existing = self._oob_fns[slug]
        return existing

    def _emit_bounds_check(self, fn, builder, array, index) -> None:
        """Panics unless `0 <= index < len`, with `interpreter.py`'s own
        `_read_index` wording.

        Bounds checks are not optional in Omni: being safe out of the box
        is the point. What *was* optional is their cost, and nearly all
        of it was the message this no longer builds here — see
        `array_out_of_range`. What remains is one compare against the
        length and a branch to a `cold noreturn` call.

        **One compare, not two.** `index < 0 || index >= length` as
        signed comparisons is two compares and an `or`; the single
        unsigned comparison `index >=u length` rejects both halves at
        once, because a negative index reinterprets as a huge unsigned
        value. Standard practice, and it matters because this expands at
        every array access in the program.
        """
        self.bump_stat(builder, "boundscheck")
        length = self.array_len(builder, array)
        too_low = builder.icmp_signed("<", index, ir.Constant(_I64, 0))
        too_high = builder.icmp_signed(">=", index, length)
        out_of_range = builder.or_(too_low, too_high)

        fail_block = fn.append_basic_block(name="oob")
        ok_block = fn.append_basic_block(name="in_range")
        builder.cbranch(out_of_range, fail_block, ok_block)

        builder.position_at_end(fail_block)
        builder.call(self.array_out_of_range(), [index, length])
        builder.unreachable()

        builder.position_at_end(ok_block)

    def array_get(self, elem_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            array, index = fn.args
            array.name, index.name = "array", "index"
            self._emit_bounds_check(fn, builder, array, index)
            data = self.array_data(builder, array)
            # **The interior address for a value class**, which is what
            # makes `a[i].x = v` write the element in the buffer rather
            # than a copy of it that is then discarded. The caller copies
            # when it needs an independent value, exactly as it does for
            # a field read.
            builder.ret(
                self.cg.read_slot(builder, builder.gep(data, [index], inbounds=True))
            )

        return self._get_or_define(
            f"omni.array.get.{mangle_type(elem_type)}",
            ir.FunctionType(
                self.value_param(elem_type), [self.array_ptr_type(elem_type), _I64]
            ),
            build,
        )

    def array_set(self, elem_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            array, index, value = fn.args
            array.name, index.name, value.name = "array", "index", "value"
            self._emit_bounds_check(fn, builder, array, index)
            data = self.array_data(builder, array)
            self.emit_copy_assign(
                builder, builder.gep(data, [index], inbounds=True), value
            )
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.set.{mangle_type(elem_type)}",
            ir.FunctionType(
                ir.VoidType(),
                [self.array_ptr_type(elem_type), _I64, self.value_param(elem_type)],
            ),
            build,
        )

    def array_push(self, elem_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            array, value = fn.args
            array.name, value.name = "array", "value"
            length = self.array_len(builder, array)
            next_length = builder.add(length, ir.Constant(_I64, 1))
            builder.call(self.array_reserve(elem_type), [array, next_length])
            data = self.array_data(builder, array)
            # The array takes its own strong reference to the element.
            self.emit_copy_init(
                builder, builder.gep(data, [length], inbounds=True), value
            )
            builder.store(next_length, self._field(builder, array, 0))
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.push.{mangle_type(elem_type)}",
            ir.FunctionType(
                ir.VoidType(), [self.array_ptr_type(elem_type), self.value_param(elem_type)]
            ),
            build,
        )

    def array_pop(self, elem_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            array = fn.args[0]
            array.name = "array"
            length = self.array_len(builder, array)

            empty_block = fn.append_basic_block(name="empty")
            ok_block = fn.append_basic_block(name="nonempty")
            builder.cbranch(
                builder.icmp_signed("==", length, ir.Constant(_I64, 0)), empty_block, ok_block
            )

            builder.position_at_end(empty_block)
            self.emit_panic(
                builder, self.cg._string_constant("error: 'pop' called on an empty Array")
            )

            builder.position_at_end(ok_block)
            last = builder.sub(length, ir.Constant(_I64, 1))
            builder.store(last, self._field(builder, array, 0))
            data = self.array_data(builder, array)
            # Ownership *transfers* to the caller: the array gives up its
            # strong reference and the caller receives one, so the
            # refcount is unchanged and there is no retain/release pair.
            slot = builder.gep(data, [last], inbounds=True)
            if self.cg._value_class_of(elem_type) is not None:
                # **Unlike `array_get`, this one does not hand back an
                # interior address.** The length has just been
                # decremented, so the slot is past the end and the next
                # `push` overwrites it — a caller that held the pointer
                # across one would read someone else's element. The
                # transfer is still a transfer and still takes no
                # reference: the caller's slot inherits the one the array
                # gave up, which is why this is a raw struct copy and not
                # `emit_copy_init`.
                out = fn.args[1]
                out.name = "out"
                builder.store(builder.load(slot), out)
                builder.ret(out)
            else:
                builder.ret(builder.load(slot))

        return self._get_or_define(
            f"omni.array.pop.{mangle_type(elem_type)}",
            ir.FunctionType(
                self.value_param(elem_type),
                [self.array_ptr_type(elem_type)]
                + ([elem_type.as_pointer()] if self.cg._value_class_of(elem_type) else []),
            ),
            build,
        )

    def array_contains(self, elem_type: ir.Type, compare) -> ir.Function:
        """Backs `x in a` — a linear scan, which is what `in` on an
        unsorted sequence is in every language.

        **`compare` is supplied by the caller**, as
        `(builder, a, b) -> i1`, because deciding how two values compare
        needs the *Omni* type and this module only has the LLVM one. An
        `i8*` here could be a String or an object; a `%Class.P*` could be
        a value class or a handle.

        It used to call `cg.emit_equals`, which dispatches on the LLVM
        type, and a comment here asserted that this "already compares two
        class handles structurally". It did not: `emit_equals` knows
        `i8*`, `f64` and the integer types, so `x in a` failed to compile
        for **every** composite element type — an Array of Arrays, of
        class instances, of `Option`s, of `Any` — each of which the
        reference interpreter handled. Four two-runtime divergences
        behind one wrong comment.

        Scalars still compare inline, so nothing about `1 in nums` got
        slower; a composite emits a call to the per-type helper that
        `==` uses, so `in` and `==` cannot disagree about what equality
        means. See ADR #76.

        **Why the cache key stays sound.** This helper is defined once
        per `elem_type` and the first caller's `compare` is the one
        baked in, so the key is only valid while the comparison is a
        function of the *LLVM* type. It is: the one pair of Omni types
        that share a storage type here is `Int` and `Int64` (both
        `i64`, as are the signed and unsigned 64-bit forms), and all of
        them compare with the same `icmp eq` — equality is
        sign-agnostic. Every composite gets a distinct identified
        struct, so nothing else collides. A future scalar type that
        maps onto an existing width with a *different* comparison would
        break this, and would need the key widened rather than the
        comparison passed, so it is written down here.
        """

        def build(fn, builder):
            array, needle = fn.args
            array.name, needle.name = "array", "needle"
            length = self.array_len(builder, array)
            data = self.array_data(builder, array)
            index_slot = builder.alloca(_I64, name="i")
            builder.store(ir.Constant(_I64, 0), index_slot)

            cond_block = fn.append_basic_block(name="scan.cond")
            body_block = fn.append_basic_block(name="scan.body")
            found_block = fn.append_basic_block(name="scan.found")
            next_block = fn.append_basic_block(name="scan.next")
            missing_block = fn.append_basic_block(name="scan.missing")
            builder.branch(cond_block)

            builder.position_at_end(cond_block)
            index = builder.load(index_slot)
            builder.cbranch(
                builder.icmp_signed("<", index, length), body_block, missing_block
            )

            builder.position_at_end(body_block)
            # `read_slot` rather than a load: a value class's handle is
            # its address, so for one the slot *is* the value.
            element = self.cg.read_slot(
                builder, builder.gep(data, [index], inbounds=True)
            )
            builder.cbranch(
                compare(builder, element, needle), found_block, next_block
            )

            builder.position_at_end(next_block)
            builder.store(builder.add(index, ir.Constant(_I64, 1)), index_slot)
            builder.branch(cond_block)

            builder.position_at_end(found_block)
            builder.ret(ir.Constant(_I1, 1))

            builder.position_at_end(missing_block)
            builder.ret(ir.Constant(_I1, 0))

        return self._get_or_define(
            f"omni.array.contains.{mangle_type(elem_type)}",
            ir.FunctionType(
                _I1, [self.array_ptr_type(elem_type), self.value_param(elem_type)]
            ),
            build,
        )

    def array_str(self, elem_type: ir.Type) -> ir.Function:
        """`[1, 2, 3]` — matching `interpreter.py`'s `_stringify`, which
        renders elements with `_repr` (so nested Strings are quoted)."""

        def build(fn, builder):
            array = fn.args[0]
            array.name = "array"
            length = self.array_len(builder, array)
            data = self.array_data(builder, array)
            result_slot = builder.alloca(_I8_PTR, name="result")
            builder.store(self.cg._string_constant("["), result_slot)
            index_slot = builder.alloca(_I64, name="i")
            builder.store(ir.Constant(_I64, 0), index_slot)

            cond_block = fn.append_basic_block(name="str.cond")
            body_block = fn.append_basic_block(name="str.body")
            sep_block = fn.append_basic_block(name="str.sep")
            elem_block = fn.append_basic_block(name="str.elem")
            done_block = fn.append_basic_block(name="str.done")
            builder.branch(cond_block)

            builder.position_at_end(cond_block)
            index = builder.load(index_slot)
            builder.cbranch(builder.icmp_signed("<", index, length), body_block, done_block)

            builder.position_at_end(body_block)
            builder.cbranch(
                builder.icmp_signed(">", index, ir.Constant(_I64, 0)), sep_block, elem_block
            )

            builder.position_at_end(sep_block)
            # `fold_strings`, not `_concat_strings`: the accumulator this
            # replaces is a +1 buffer nobody else holds, and before
            # M26b-2 each iteration abandoned one. Rendering a
            # 2000-element array leaked 4000 buffers.
            builder.store(
                self.cg.fold_strings(
                    builder.load(result_slot), self.cg._string_constant(", ")
                ),
                result_slot,
            )
            builder.branch(elem_block)

            builder.position_at_end(elem_block)
            element = self.cg.read_slot(
                builder, builder.gep(data, [builder.load(index_slot)], inbounds=True)
            )
            builder.store(
                self.cg.fold_strings(
                    builder.load(result_slot), self.cg.repr_value(element)
                ),
                result_slot,
            )
            builder.store(builder.add(builder.load(index_slot), ir.Constant(_I64, 1)), index_slot)
            builder.branch(cond_block)

            builder.position_at_end(done_block)
            builder.ret(
                self.cg.fold_strings(builder.load(result_slot), self.cg._string_constant("]"))
            )

        return self._get_or_define(
            f"omni.array.str.{mangle_type(elem_type)}",
            ir.FunctionType(_I8_PTR, [self.array_ptr_type(elem_type)]),
            build,
        )

    # -- Map<K, V> --------------------------------------------------------
    #
    # A real insertion-ordered hash table, in the shape CPython's dict
    # and Swift's Dictionary both use: a compact, append-ordered
    # `entries` array holding the actual key/value pairs, plus a
    # separate open-addressed `index` table of i64 slots pointing into
    # it. That buys three things at once, which is why it was chosen
    # over the far smaller linear-scan association list:
    #
    #   * O(1) average lookup/insert/delete, not O(n).
    #   * Insertion order preserved for free, so printing, `keys`,
    #     `values`, and `for k in m` all match the reference
    #     interpreter's Python-dict ordering exactly.
    #   * Linear probing over a compact array is cache-friendly — one
    #     probe sequence touches consecutive i64s, not a linked chain.
    #
    # Index slots hold an entry index, or one of two negative markers:
    # EMPTY (never used — ends a probe) and TOMBSTONE (freed by
    # `remove` — must *not* end a probe, or it would cut a chain and
    # hide later keys). Tombstones are reclaimed on the next rehash,
    # which also compacts dead entries out of `entries` while preserving
    # the order of the survivors.

    _MAP_INITIAL_ENTRY_CAPACITY = 8
    _MAP_INITIAL_INDEX_CAPACITY = 16
    _INDEX_EMPTY = -1
    _INDEX_TOMBSTONE = -2
    # Knuth's golden-ratio multiplier, then an xor-shift fold, so that
    # low-entropy keys (0, 1, 2, … — overwhelmingly the common case)
    # don't all collide into neighbouring slots.
    _GOLDEN_RATIO_64 = 0x9E3779B97F4A7C15 - (1 << 64)
    _FNV_OFFSET_BASIS = 0xCBF29CE484222325 - (1 << 64)
    _FNV_PRIME = 0x100000001B3

    def map_entry_type(self, key_type: ir.Type, value_type: ir.Type) -> ir.IdentifiedStructType:
        name = f"MapEntry.{mangle_type(key_type)}.{mangle_type(value_type)}"
        struct = self._map_structs.get(name)
        if struct is None:
            struct = self.module.context.get_identified_type(name)
            struct.set_body(key_type, value_type, _I64, _I1)
            self._map_structs[name] = struct
        return struct

    def map_type(self, key_type: ir.Type, value_type: ir.Type) -> ir.IdentifiedStructType:
        """`%Map.<K>.<V> = { count, entry_len, entry_cap, entries*,
        index_cap, index* }`. As with Array, the handle callers pass
        around is a pointer to this header, giving Maps the same
        reference semantics the reference interpreter's dicts have."""
        name = f"Map.{mangle_type(key_type)}.{mangle_type(value_type)}"
        struct = self._map_structs.get(name)
        if struct is None:
            struct = self.module.context.get_identified_type(name)
            struct.set_body(
                _I64,
                _I64,
                _I64,
                self.map_entry_type(key_type, value_type).as_pointer(),
                _I64,
                _I64.as_pointer(),
            )
            self._map_structs[name] = struct
            self._map_struct_names.add(struct.name)
        return struct

    def map_ptr_type(self, key_type: ir.Type, value_type: ir.Type) -> ir.Type:
        return self.map_type(key_type, value_type).as_pointer()

    def map_key_value_types(self, ty: ir.Type):
        """`(K, V)` if `ty` is an Omni map handle, else None."""
        if not isinstance(ty, ir.PointerType):
            return None
        pointee = ty.pointee
        if not isinstance(pointee, ir.IdentifiedStructType):
            return None
        if pointee.name not in self._map_struct_names:
            return None
        entry = pointee.elements[3].pointee
        return entry.elements[0], entry.elements[1]

    def map_len(self, builder: ir.IRBuilder, mapping: ir.Value) -> ir.Value:
        return builder.load(self._field(builder, mapping, 0), name="count")

    def _map_suffix(self, key_type: ir.Type, value_type: ir.Type) -> str:
        return f"{mangle_type(key_type)}.{mangle_type(value_type)}"

    def _entry_field(self, builder, entries, entry_index, field):
        entry = builder.gep(entries, [entry_index], inbounds=True)
        return self._field(builder, entry, field)

    # -- hashing ----------------------------------------------------------

    def _mix64(self, builder: ir.IRBuilder, value: ir.Value) -> ir.Value:
        mixed = builder.mul(value, ir.Constant(_I64, self._GOLDEN_RATIO_64))
        return builder.xor(mixed, builder.lshr(mixed, ir.Constant(_I64, 32)))

    def map_hash(self, key_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            key = fn.args[0]
            key.name = "key"
            if key_type == _I8_PTR:
                # FNV-1a over the bytes — cheap, well-distributed, and
                # needs no table.
                hash_slot = builder.alloca(_I64, name="hash")
                builder.store(ir.Constant(_I64, self._FNV_OFFSET_BASIS), hash_slot)
                cursor_slot = builder.alloca(_I8_PTR, name="cursor")
                builder.store(key, cursor_slot)

                cond_block = fn.append_basic_block(name="fnv.cond")
                body_block = fn.append_basic_block(name="fnv.body")
                done_block = fn.append_basic_block(name="fnv.done")
                builder.branch(cond_block)

                builder.position_at_end(cond_block)
                byte = builder.load(builder.load(cursor_slot))
                builder.cbranch(
                    builder.icmp_signed("==", byte, ir.Constant(_I8, 0)), done_block, body_block
                )

                builder.position_at_end(body_block)
                folded = builder.xor(builder.load(hash_slot), builder.zext(byte, _I64))
                builder.store(builder.mul(folded, ir.Constant(_I64, self._FNV_PRIME)), hash_slot)
                builder.store(
                    builder.gep(builder.load(cursor_slot), [ir.Constant(_I64, 1)], inbounds=True),
                    cursor_slot,
                )
                builder.branch(cond_block)

                builder.position_at_end(done_block)
                builder.ret(builder.load(hash_slot))
                return

            if key_type == _F64:
                # Bit pattern, so equal doubles hash equally.
                raw = builder.bitcast(key, _I64)
            elif isinstance(key_type, ir.IntType):
                raw = builder.zext(key, _I64) if key_type.width < 64 else key
            else:
                raise LLVMCodegenError(
                    f"the native backend can't use {key_type} as a Map key yet"
                )
            builder.ret(self._mix64(builder, raw))

        return self._get_or_define(
            f"omni.map.hash.{mangle_type(key_type)}",
            ir.FunctionType(_I64, [key_type]),
            build,
        )

    # -- probing ----------------------------------------------------------

    def map_find_slot(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """Returns the index-table slot this key occupies, or the slot it
        should be inserted into. The caller distinguishes the two by
        reading `index[slot]`: >= 0 means found. A tombstone encountered
        mid-probe is remembered as the best insertion point but does not
        stop the scan, so a key inserted after an earlier removal is
        still reachable."""

        def build(fn, builder):
            mapping, key, key_hash = fn.args
            mapping.name, key.name, key_hash.name = "map", "key", "hash"
            index = builder.load(self._field(builder, mapping, 5), name="index")
            entries = builder.load(self._field(builder, mapping, 3), name="entries")
            mask = builder.sub(
                builder.load(self._field(builder, mapping, 4)), ir.Constant(_I64, 1)
            )
            slot_slot = builder.alloca(_I64, name="slot")
            builder.store(builder.and_(key_hash, mask), slot_slot)
            free_slot = builder.alloca(_I64, name="first_free")
            builder.store(ir.Constant(_I64, self._INDEX_EMPTY), free_slot)

            probe_block = fn.append_basic_block(name="probe")
            empty_block = fn.append_basic_block(name="probe.empty")
            used_block = fn.append_basic_block(name="probe.used")
            tomb_block = fn.append_basic_block(name="probe.tomb")
            live_block = fn.append_basic_block(name="probe.live")
            hit_block = fn.append_basic_block(name="probe.hit")
            next_block = fn.append_basic_block(name="probe.next")
            builder.branch(probe_block)

            builder.position_at_end(probe_block)
            slot = builder.load(slot_slot)
            entry_index = builder.load(builder.gep(index, [slot], inbounds=True))
            builder.cbranch(
                builder.icmp_signed("==", entry_index, ir.Constant(_I64, self._INDEX_EMPTY)),
                empty_block,
                used_block,
            )

            # An empty slot ends the probe: the key isn't present. Prefer
            # a tombstone seen earlier, so removals don't leave the table
            # permanently sparser than it needs to be.
            builder.position_at_end(empty_block)
            first_free = builder.load(free_slot)
            builder.ret(
                builder.select(
                    builder.icmp_signed("==", first_free, ir.Constant(_I64, self._INDEX_EMPTY)),
                    slot,
                    first_free,
                )
            )

            builder.position_at_end(used_block)
            builder.cbranch(
                builder.icmp_signed("<", entry_index, ir.Constant(_I64, 0)),
                tomb_block,
                live_block,
            )

            builder.position_at_end(tomb_block)
            already = builder.icmp_signed(
                "==", builder.load(free_slot), ir.Constant(_I64, self._INDEX_EMPTY)
            )
            builder.store(builder.select(already, slot, builder.load(free_slot)), free_slot)
            builder.branch(next_block)

            builder.position_at_end(live_block)
            stored_hash = builder.load(self._entry_field(builder, entries, entry_index, 2))
            stored_key = builder.load(self._entry_field(builder, entries, entry_index, 0))
            # The cached hash is checked first: it rejects almost every
            # non-matching key with one integer compare, so the real
            # (possibly `strcmp`-based) comparison runs only on a true
            # hash match.
            same = builder.and_(
                builder.icmp_signed("==", stored_hash, key_hash),
                self.cg.emit_equals(stored_key, key),
            )
            builder.cbranch(same, hit_block, next_block)

            builder.position_at_end(hit_block)
            builder.ret(slot)

            builder.position_at_end(next_block)
            builder.store(
                builder.and_(builder.add(builder.load(slot_slot), ir.Constant(_I64, 1)), mask),
                slot_slot,
            )
            builder.branch(probe_block)

        return self._get_or_define(
            f"omni.map.find_slot.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(_I64, [self.map_ptr_type(key_type, value_type), key_type, _I64]),
            build,
        )

    def map_lookup(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """The entry index for a key, or -1 if it isn't present."""

        def build(fn, builder):
            mapping, key = fn.args
            mapping.name, key.name = "map", "key"
            key_hash = builder.call(self.map_hash(key_type), [key])
            slot = builder.call(
                self.map_find_slot(key_type, value_type), [mapping, key, key_hash]
            )
            index = builder.load(self._field(builder, mapping, 5))
            entry_index = builder.load(builder.gep(index, [slot], inbounds=True))
            builder.ret(
                builder.select(
                    builder.icmp_signed("<", entry_index, ir.Constant(_I64, 0)),
                    ir.Constant(_I64, -1),
                    entry_index,
                )
            )

        return self._get_or_define(
            f"omni.map.lookup.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(_I64, [self.map_ptr_type(key_type, value_type), key_type]),
            build,
        )

    # -- construction and growth ------------------------------------------

    def _fill_index(self, fn, builder, index, count, label: str) -> None:
        """Sets `count` index slots to EMPTY."""
        cursor = builder.alloca(_I64, name=f"{label}.i")
        builder.store(ir.Constant(_I64, 0), cursor)
        cond_block = fn.append_basic_block(name=f"{label}.cond")
        body_block = fn.append_basic_block(name=f"{label}.body")
        done_block = fn.append_basic_block(name=f"{label}.done")
        builder.branch(cond_block)

        builder.position_at_end(cond_block)
        position = builder.load(cursor)
        builder.cbranch(builder.icmp_signed("<", position, count), body_block, done_block)

        builder.position_at_end(body_block)
        builder.store(
            ir.Constant(_I64, self._INDEX_EMPTY), builder.gep(index, [position], inbounds=True)
        )
        builder.store(builder.add(position, ir.Constant(_I64, 1)), cursor)
        builder.branch(cond_block)

        builder.position_at_end(done_block)

    def map_destroy(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """The `destroy` a map's header points at: releases the managed
        keys and values of its *live* entries (dead ones already released
        theirs at `remove`), then frees the two buffers it owns."""

        def build(fn, builder):
            payload = fn.args[0]
            payload.name = "payload"
            mapping = builder.bitcast(payload, self.map_ptr_type(key_type, value_type))
            entries = builder.load(self._field(builder, mapping, 3))
            if self.cg.owes_destroy(key_type) or self.cg.owes_destroy(value_type):
                entry_len = builder.load(self._field(builder, mapping, 1))
                cursor = builder.alloca(_I64, name="i")
                builder.store(ir.Constant(_I64, 0), cursor)
                cond_block = fn.append_basic_block(name="drop.cond")
                body_block = fn.append_basic_block(name="drop.body")
                live_block = fn.append_basic_block(name="drop.live")
                step_block = fn.append_basic_block(name="drop.step")
                done_block = fn.append_basic_block(name="drop.done")
                builder.branch(cond_block)

                builder.position_at_end(cond_block)
                index = builder.load(cursor)
                builder.cbranch(builder.icmp_signed("<", index, entry_len), body_block, done_block)

                builder.position_at_end(body_block)
                builder.cbranch(
                    builder.load(self._entry_field(builder, entries, index, 3)),
                    live_block,
                    step_block,
                )

                builder.position_at_end(live_block)
                if self.cg.owes_destroy(key_type):
                    self.emit_destroy(builder, self._entry_field(builder, entries, index, 0))
                if self.cg.owes_destroy(value_type):
                    self.emit_destroy(builder, self._entry_field(builder, entries, index, 1))
                builder.branch(step_block)

                builder.position_at_end(step_block)
                builder.store(builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
                builder.branch(cond_block)

                builder.position_at_end(done_block)
            builder.call(self.cg._free(), [builder.bitcast(entries, _I8_PTR)])
            builder.call(
                self.cg._free(),
                [builder.bitcast(builder.load(self._field(builder, mapping, 5)), _I8_PTR)],
            )
            builder.ret_void()

        return self._get_or_define(
            f"omni.map.destroy.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            build,
        )

    def map_new(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        map_ptr_ty = self.map_ptr_type(key_type, value_type)
        entry_ty = self.map_entry_type(key_type, value_type)

        def build(fn, builder):
            mapping = self.heap_alloc(
                builder, map_ptr_ty, self.map_destroy(key_type, value_type)
            )
            entry_cap = ir.Constant(_I64, self._MAP_INITIAL_ENTRY_CAPACITY)
            index_cap = ir.Constant(_I64, self._MAP_INITIAL_INDEX_CAPACITY)
            entries = self._malloc_as(
                builder,
                builder.mul(entry_cap, self._sizeof(builder, entry_ty)),
                entry_ty.as_pointer(),
            )
            index = self._malloc_as(
                builder,
                builder.mul(index_cap, self._sizeof(builder, _I64)),
                _I64.as_pointer(),
            )
            builder.store(ir.Constant(_I64, 0), self._field(builder, mapping, 0))
            builder.store(ir.Constant(_I64, 0), self._field(builder, mapping, 1))
            builder.store(entry_cap, self._field(builder, mapping, 2))
            builder.store(entries, self._field(builder, mapping, 3))
            builder.store(index_cap, self._field(builder, mapping, 4))
            builder.store(index, self._field(builder, mapping, 5))
            self._fill_index(fn, builder, index, index_cap, "init")
            builder.ret(mapping)

        return self._get_or_define(
            f"omni.map.new.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(map_ptr_ty, []),
            build,
        )

    def map_rehash(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """Compacts dead entries out of `entries` (preserving the order
        of the survivors), then rebuilds the index table at a capacity
        that keeps occupancy under 2/3. This is what reclaims tombstones;
        without it a long-running insert/remove cycle would fill the
        index with them and degrade every probe."""
        entry_ty = self.map_entry_type(key_type, value_type)

        def build(fn, builder):
            mapping = fn.args[0]
            mapping.name = "map"
            entries = builder.load(self._field(builder, mapping, 3))
            entry_len = builder.load(self._field(builder, mapping, 1))

            # -- compact: slide live entries down over the dead ones.
            read = builder.alloca(_I64, name="read")
            write = builder.alloca(_I64, name="write")
            builder.store(ir.Constant(_I64, 0), read)
            builder.store(ir.Constant(_I64, 0), write)

            scan_cond = fn.append_basic_block(name="compact.cond")
            scan_body = fn.append_basic_block(name="compact.body")
            scan_keep = fn.append_basic_block(name="compact.keep")
            scan_next = fn.append_basic_block(name="compact.next")
            scan_done = fn.append_basic_block(name="compact.done")
            builder.branch(scan_cond)

            builder.position_at_end(scan_cond)
            read_at = builder.load(read)
            builder.cbranch(builder.icmp_signed("<", read_at, entry_len), scan_body, scan_done)

            builder.position_at_end(scan_body)
            live = builder.load(self._entry_field(builder, entries, read_at, 3))
            builder.cbranch(live, scan_keep, scan_next)

            builder.position_at_end(scan_keep)
            write_at = builder.load(write)
            builder.store(
                builder.load(builder.gep(entries, [read_at], inbounds=True)),
                builder.gep(entries, [write_at], inbounds=True),
            )
            builder.store(builder.add(write_at, ir.Constant(_I64, 1)), write)
            builder.branch(scan_next)

            builder.position_at_end(scan_next)
            builder.store(builder.add(read_at, ir.Constant(_I64, 1)), read)
            builder.branch(scan_cond)

            builder.position_at_end(scan_done)
            live_count = builder.load(write)
            builder.store(live_count, self._field(builder, mapping, 1))

            # -- resize the index table: smallest power of two that keeps
            # (live + 1) under a 2/3 load factor, never below the initial
            # capacity.
            needed = builder.mul(
                builder.add(live_count, ir.Constant(_I64, 1)), ir.Constant(_I64, 3)
            )
            capacity = builder.alloca(_I64, name="newcap")
            builder.store(ir.Constant(_I64, self._MAP_INITIAL_INDEX_CAPACITY), capacity)

            grow_cond = fn.append_basic_block(name="cap.cond")
            grow_body = fn.append_basic_block(name="cap.body")
            grow_done = fn.append_basic_block(name="cap.done")
            builder.branch(grow_cond)

            builder.position_at_end(grow_cond)
            builder.cbranch(
                builder.icmp_signed(
                    "<", builder.mul(builder.load(capacity), ir.Constant(_I64, 2)), needed
                ),
                grow_body,
                grow_done,
            )

            builder.position_at_end(grow_body)
            builder.store(builder.mul(builder.load(capacity), ir.Constant(_I64, 2)), capacity)
            builder.branch(grow_cond)

            builder.position_at_end(grow_done)
            new_capacity = builder.load(capacity)
            index = builder.bitcast(
                builder.call(
                    self.cg._realloc(),
                    [
                        builder.bitcast(builder.load(self._field(builder, mapping, 5)), _I8_PTR),
                        builder.mul(new_capacity, self._sizeof(builder, _I64)),
                    ],
                ),
                _I64.as_pointer(),
            )
            builder.store(index, self._field(builder, mapping, 5))
            builder.store(new_capacity, self._field(builder, mapping, 4))
            self._fill_index(fn, builder, index, new_capacity, "clear")

            # -- reinsert every surviving entry. Every slot in the probe
            # chain is EMPTY or live here (tombstones were just cleared),
            # so this is a plain "first free slot" scan.
            mask = builder.sub(new_capacity, ir.Constant(_I64, 1))
            cursor = builder.alloca(_I64, name="reinsert.i")
            builder.store(ir.Constant(_I64, 0), cursor)

            re_cond = fn.append_basic_block(name="reinsert.cond")
            re_body = fn.append_basic_block(name="reinsert.body")
            re_probe = fn.append_basic_block(name="reinsert.probe")
            re_place = fn.append_basic_block(name="reinsert.place")
            re_step = fn.append_basic_block(name="reinsert.step")
            re_done = fn.append_basic_block(name="reinsert.done")
            builder.branch(re_cond)

            builder.position_at_end(re_cond)
            entry_index = builder.load(cursor)
            builder.cbranch(builder.icmp_signed("<", entry_index, live_count), re_body, re_done)

            builder.position_at_end(re_body)
            slot_slot = builder.alloca(_I64, name="reinsert.slot")
            builder.store(
                builder.and_(
                    builder.load(self._entry_field(builder, entries, entry_index, 2)), mask
                ),
                slot_slot,
            )
            builder.branch(re_probe)

            builder.position_at_end(re_probe)
            slot = builder.load(slot_slot)
            occupant = builder.load(builder.gep(index, [slot], inbounds=True))
            builder.cbranch(
                builder.icmp_signed("==", occupant, ir.Constant(_I64, self._INDEX_EMPTY)),
                re_place,
                re_step,
            )

            builder.position_at_end(re_step)
            builder.store(builder.and_(builder.add(slot, ir.Constant(_I64, 1)), mask), slot_slot)
            builder.branch(re_probe)

            builder.position_at_end(re_place)
            builder.store(entry_index, builder.gep(index, [builder.load(slot_slot)], inbounds=True))
            builder.store(builder.add(entry_index, ir.Constant(_I64, 1)), cursor)
            builder.branch(re_cond)

            builder.position_at_end(re_done)
            builder.ret_void()

        return self._get_or_define(
            f"omni.map.rehash.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(ir.VoidType(), [self.map_ptr_type(key_type, value_type)]),
            build,
        )

    def map_reserve(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """Makes room for one more insertion. The index-occupancy test
        counts `entry_len` (live entries *plus* tombstoned ones), not
        `count` — a probe stops only at an EMPTY slot, so it is the
        non-empty slot total that has to stay under the load factor."""
        entry_ty = self.map_entry_type(key_type, value_type)

        def build(fn, builder):
            mapping = fn.args[0]
            mapping.name = "map"
            entry_len = builder.load(self._field(builder, mapping, 1))
            index_cap = builder.load(self._field(builder, mapping, 4))

            rehash_block = fn.append_basic_block(name="reserve.rehash")
            entries_block = fn.append_basic_block(name="reserve.entries")
            builder.cbranch(
                builder.icmp_signed(
                    ">=",
                    builder.mul(builder.add(entry_len, ir.Constant(_I64, 1)), ir.Constant(_I64, 3)),
                    builder.mul(index_cap, ir.Constant(_I64, 2)),
                ),
                rehash_block,
                entries_block,
            )

            builder.position_at_end(rehash_block)
            builder.call(self.map_rehash(key_type, value_type), [mapping])
            builder.branch(entries_block)

            builder.position_at_end(entries_block)
            # Re-read: a rehash compacts `entry_len` downwards.
            current_len = builder.load(self._field(builder, mapping, 1))
            entry_cap = builder.load(self._field(builder, mapping, 2))
            grow_block = fn.append_basic_block(name="reserve.grow")
            done_block = fn.append_basic_block(name="reserve.done")
            builder.cbranch(
                builder.icmp_signed("<", current_len, entry_cap), done_block, grow_block
            )

            builder.position_at_end(grow_block)
            new_cap = builder.mul(entry_cap, ir.Constant(_I64, 2))
            builder.store(
                builder.bitcast(
                    builder.call(
                        self.cg._realloc(),
                        [
                            builder.bitcast(
                                builder.load(self._field(builder, mapping, 3)), _I8_PTR
                            ),
                            builder.mul(new_cap, self._sizeof(builder, entry_ty)),
                        ],
                    ),
                    entry_ty.as_pointer(),
                ),
                self._field(builder, mapping, 3),
            )
            builder.store(new_cap, self._field(builder, mapping, 2))
            builder.branch(done_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            f"omni.map.reserve.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(ir.VoidType(), [self.map_ptr_type(key_type, value_type)]),
            build,
        )

    # -- operations --------------------------------------------------------

    def map_set(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            mapping, key, value = fn.args
            mapping.name, key.name, value.name = "map", "key", "value"
            # Reserved first: a rehash moves entries and invalidates
            # slots, so the probe below has to run against the final
            # table.
            builder.call(self.map_reserve(key_type, value_type), [mapping])
            key_hash = builder.call(self.map_hash(key_type), [key])
            slot = builder.call(
                self.map_find_slot(key_type, value_type), [mapping, key, key_hash]
            )
            index = builder.load(self._field(builder, mapping, 5))
            entries = builder.load(self._field(builder, mapping, 3))
            existing = builder.load(builder.gep(index, [slot], inbounds=True))

            update_block = fn.append_basic_block(name="set.update")
            insert_block = fn.append_basic_block(name="set.insert")
            builder.cbranch(
                builder.icmp_signed(">=", existing, ir.Constant(_I64, 0)),
                update_block,
                insert_block,
            )

            # An existing key keeps its position, so insertion order is
            # unchanged by reassignment — matching a Python dict.
            builder.position_at_end(update_block)
            # The key isn't touched: the map already owns the equal key
            # it stored the first time.
            self.emit_copy_assign(
                builder, self._entry_field(builder, entries, existing, 1), value
            )
            builder.ret_void()

            builder.position_at_end(insert_block)
            entry_len = builder.load(self._field(builder, mapping, 1))
            self.emit_copy_init(
                builder, self._entry_field(builder, entries, entry_len, 0), key
            )
            self.emit_copy_init(
                builder, self._entry_field(builder, entries, entry_len, 1), value
            )
            builder.store(key_hash, self._entry_field(builder, entries, entry_len, 2))
            builder.store(ir.Constant(_I1, 1), self._entry_field(builder, entries, entry_len, 3))
            builder.store(entry_len, builder.gep(index, [slot], inbounds=True))
            builder.store(
                builder.add(entry_len, ir.Constant(_I64, 1)), self._field(builder, mapping, 1)
            )
            builder.store(
                builder.add(
                    builder.load(self._field(builder, mapping, 0)), ir.Constant(_I64, 1)
                ),
                self._field(builder, mapping, 0),
            )
            builder.ret_void()

        return self._get_or_define(
            f"omni.map.set.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(
                ir.VoidType(),
                [
                    self.map_ptr_type(key_type, value_type),
                    key_type,
                    self.value_param(value_type),
                ],
            ),
            build,
        )

    def map_get(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            mapping, key = fn.args
            mapping.name, key.name = "map", "key"
            entry_index = builder.call(self.map_lookup(key_type, value_type), [mapping, key])

            missing_block = fn.append_basic_block(name="get.missing")
            found_block = fn.append_basic_block(name="get.found")
            builder.cbranch(
                builder.icmp_signed("<", entry_index, ir.Constant(_I64, 0)),
                missing_block,
                found_block,
            )

            builder.position_at_end(missing_block)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: key ", self.cg.repr_value(key), " not found in Map"
                ),
            )

            builder.position_at_end(found_block)
            entries = builder.load(self._field(builder, mapping, 3))
            # The interior address for a value class, so `m[k].x = v`
            # writes the entry — same reasoning as `array_get`.
            builder.ret(
                self.cg.read_slot(
                    builder, self._entry_field(builder, entries, entry_index, 1)
                )
            )

        return self._get_or_define(
            f"omni.map.get.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(
                self.value_param(value_type),
                [self.map_ptr_type(key_type, value_type), key_type],
            ),
            build,
        )

    def map_has(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        def build(fn, builder):
            mapping, key = fn.args
            mapping.name, key.name = "map", "key"
            entry_index = builder.call(self.map_lookup(key_type, value_type), [mapping, key])
            builder.ret(builder.icmp_signed(">=", entry_index, ir.Constant(_I64, 0)))

        return self._get_or_define(
            f"omni.map.has.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(_I1, [self.map_ptr_type(key_type, value_type), key_type]),
            build,
        )

    def map_remove(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """Removing a key that isn't present is a no-op, matching
        `builtins.py`'s `_map_remove`."""

        def build(fn, builder):
            mapping, key = fn.args
            mapping.name, key.name = "map", "key"
            key_hash = builder.call(self.map_hash(key_type), [key])
            slot = builder.call(
                self.map_find_slot(key_type, value_type), [mapping, key, key_hash]
            )
            index = builder.load(self._field(builder, mapping, 5))
            entry_index = builder.load(builder.gep(index, [slot], inbounds=True))

            done_block = fn.append_basic_block(name="remove.absent")
            erase_block = fn.append_basic_block(name="remove.erase")
            builder.cbranch(
                builder.icmp_signed("<", entry_index, ir.Constant(_I64, 0)),
                done_block,
                erase_block,
            )

            builder.position_at_end(erase_block)
            entries = builder.load(self._field(builder, mapping, 3))
            # The map drops the strong references it held on this entry
            # now, rather than leaving them for `map_destroy` — a dead
            # entry is skipped there, and holding on would keep the key
            # and value alive for the map's whole remaining lifetime.
            if self.cg.owes_destroy(key_type):
                self.emit_destroy(
                    builder, self._entry_field(builder, entries, entry_index, 0)
                )
            if self.cg.owes_destroy(value_type):
                self.emit_destroy(
                    builder, self._entry_field(builder, entries, entry_index, 1)
                )
            builder.store(
                ir.Constant(_I1, 0), self._entry_field(builder, entries, entry_index, 3)
            )
            # A tombstone, not EMPTY: clearing the slot outright would
            # break any probe chain that runs through it, hiding keys
            # inserted after this one.
            builder.store(
                ir.Constant(_I64, self._INDEX_TOMBSTONE),
                builder.gep(index, [slot], inbounds=True),
            )
            builder.store(
                builder.sub(
                    builder.load(self._field(builder, mapping, 0)), ir.Constant(_I64, 1)
                ),
                self._field(builder, mapping, 0),
            )
            builder.ret_void()

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            f"omni.map.remove.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(ir.VoidType(), [self.map_ptr_type(key_type, value_type), key_type]),
            build,
        )

    def _map_projection(
        self, key_type: ir.Type, value_type: ir.Type, field: int, name: str
    ) -> ir.Function:
        """Shared by `keys` and `values` — walks live entries in
        insertion order into a fresh Array."""
        projected_type = key_type if field == 0 else value_type

        def build(fn, builder):
            mapping = fn.args[0]
            mapping.name = "map"
            result = builder.call(self.array_new(projected_type), [ir.Constant(_I64, 0)])
            entries = builder.load(self._field(builder, mapping, 3))
            entry_len = builder.load(self._field(builder, mapping, 1))
            cursor = builder.alloca(_I64, name="i")
            builder.store(ir.Constant(_I64, 0), cursor)

            cond_block = fn.append_basic_block(name=f"{name}.cond")
            body_block = fn.append_basic_block(name=f"{name}.body")
            take_block = fn.append_basic_block(name=f"{name}.take")
            step_block = fn.append_basic_block(name=f"{name}.step")
            done_block = fn.append_basic_block(name=f"{name}.done")
            builder.branch(cond_block)

            builder.position_at_end(cond_block)
            entry_index = builder.load(cursor)
            builder.cbranch(builder.icmp_signed("<", entry_index, entry_len), body_block, done_block)

            builder.position_at_end(body_block)
            builder.cbranch(
                builder.load(self._entry_field(builder, entries, entry_index, 3)),
                take_block,
                step_block,
            )

            builder.position_at_end(take_block)
            builder.call(
                self.array_push(projected_type),
                [result, builder.load(self._entry_field(builder, entries, entry_index, field))],
            )
            builder.branch(step_block)

            builder.position_at_end(step_block)
            builder.store(builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
            builder.branch(cond_block)

            builder.position_at_end(done_block)
            builder.ret(result)

        return self._get_or_define(
            f"omni.map.{name}.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(
                self.array_ptr_type(projected_type), [self.map_ptr_type(key_type, value_type)]
            ),
            build,
        )

    def map_keys(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        return self._map_projection(key_type, value_type, 0, "keys")

    def map_values(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        return self._map_projection(key_type, value_type, 1, "values")

    def map_str(self, key_type: ir.Type, value_type: ir.Type) -> ir.Function:
        """`{"a": 1, "b": 2}` — matching `interpreter.py`'s `_stringify`,
        which renders both keys and values with `_repr`."""

        def build(fn, builder):
            mapping = fn.args[0]
            mapping.name = "map"
            entries = builder.load(self._field(builder, mapping, 3))
            entry_len = builder.load(self._field(builder, mapping, 1))
            result_slot = builder.alloca(_I8_PTR, name="result")
            builder.store(self.cg._string_constant("{"), result_slot)
            cursor = builder.alloca(_I64, name="i")
            builder.store(ir.Constant(_I64, 0), cursor)
            emitted = builder.alloca(_I1, name="emitted")
            builder.store(ir.Constant(_I1, 0), emitted)

            cond_block = fn.append_basic_block(name="mstr.cond")
            body_block = fn.append_basic_block(name="mstr.body")
            live_block = fn.append_basic_block(name="mstr.live")
            sep_block = fn.append_basic_block(name="mstr.sep")
            pair_block = fn.append_basic_block(name="mstr.pair")
            step_block = fn.append_basic_block(name="mstr.step")
            done_block = fn.append_basic_block(name="mstr.done")
            builder.branch(cond_block)

            builder.position_at_end(cond_block)
            entry_index = builder.load(cursor)
            builder.cbranch(builder.icmp_signed("<", entry_index, entry_len), body_block, done_block)

            builder.position_at_end(body_block)
            builder.cbranch(
                builder.load(self._entry_field(builder, entries, entry_index, 3)),
                live_block,
                step_block,
            )

            builder.position_at_end(live_block)
            builder.cbranch(builder.load(emitted), sep_block, pair_block)

            builder.position_at_end(sep_block)
            builder.store(
                self.cg.fold_strings(
                    builder.load(result_slot), self.cg._string_constant(", ")
                ),
                result_slot,
            )
            builder.branch(pair_block)

            builder.position_at_end(pair_block)
            at = builder.load(cursor)
            rendered_key = self.cg.repr_value(
                self.cg.read_slot(builder, self._entry_field(builder, entries, at, 0))
            )
            rendered_value = self.cg.repr_value(
                self.cg.read_slot(builder, self._entry_field(builder, entries, at, 1))
            )
            pair = self.cg.fold_strings(
                self.cg.fold_strings(rendered_key, self.cg._string_constant(": ")),
                rendered_value,
            )
            builder.store(
                self.cg.fold_strings(builder.load(result_slot), pair), result_slot
            )
            builder.store(ir.Constant(_I1, 1), emitted)
            builder.branch(step_block)

            builder.position_at_end(step_block)
            builder.store(builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
            builder.branch(cond_block)

            builder.position_at_end(done_block)
            builder.ret(
                self.cg.fold_strings(builder.load(result_slot), self.cg._string_constant("}"))
            )

        return self._get_or_define(
            f"omni.map.str.{self._map_suffix(key_type, value_type)}",
            ir.FunctionType(_I8_PTR, [self.map_ptr_type(key_type, value_type)]),
            build,
        )

    # -- String as a container ---------------------------------------------
    #
    # `len(s)`, `s[i]`, and `sub in s` -- the read-only String operations
    # `interpreter.py` already supports (character access only: no
    # `s[i] = "x"`, no slicing, since Omni has no separate Char type).

    def string_byte_at(self) -> ir.Function:
        """`byte_at(s, i)` — the byte's *value*, bounds-checked.

        `s[i]`'s twin: same index check, same wording, and it hands back
        the number instead of the interned one-byte String. Nothing is
        allocated and nothing is retained, because an `Int` is not
        managed — which makes this the cheaper of the two when a program
        wants the value rather than a String.
        """

        def build(fn, builder):
            text, index = fn.args
            text.name, index.name = "text", "index"
            length = self.string_length(builder, text)
            out_of_range = builder.or_(
                builder.icmp_signed("<", index, ir.Constant(_I64, 0)),
                builder.icmp_signed(">=", index, length),
            )
            fail_block = fn.append_basic_block(name="oob")
            ok_block = fn.append_basic_block(name="in_range")
            builder.cbranch(out_of_range, fail_block, ok_block)

            builder.position_at_end(fail_block)
            builder.call(self.string_out_of_range(), [index, length])
            builder.unreachable()

            builder.position_at_end(ok_block)
            byte = builder.load(builder.gep(text, [index], inbounds=True))
            # **`zext`, never `sext`.** A byte is 0..255; sign-extending
            # 0x80 would give -128 and every byte above 127 would come
            # out negative — the same bug ADR #68 pinned for `s[i]`'s
            # table index, one function over.
            builder.ret(builder.zext(byte, _I64))

        return self._get_or_define(
            "omni.string.byte_at", ir.FunctionType(_I64, [_I8_PTR, _I64]), build
        )

    def string_from_byte(self) -> ir.Function:
        """`from_byte(v)` — the interned one-byte String for `v`.

        **Allocates nothing**: ADR #68 already interned all 256 one-byte
        Strings for `s[i]`, and this is the same table reached from the
        other direction. So building a UTF-8 sequence byte by byte costs
        the appends and not one allocation per byte.

        Retained for the reason `s[i]` retains — the caller releases
        what it was handed, and a shared entry returned without a retain
        is a net -1 on an immortal count, which ADR #68 records as
        reaching zero in a long enough run.

        Byte 0 is refused. An Omni String is NUL-terminated and cannot
        hold a NUL (ADR #43), so a String made from byte 0 would be a
        String whose `len` disagreed between the two runtimes — the one
        thing this backend must never produce.
        """

        def build(fn, builder):
            value = fn.args[0]
            value.name = "value"
            bad = builder.or_(
                builder.icmp_signed("<", value, ir.Constant(_I64, 1)),
                builder.icmp_signed(">", value, ir.Constant(_I64, 255)),
            )
            fail_block = fn.append_basic_block(name="bad")
            ok_block = fn.append_basic_block(name="ok")
            builder.cbranch(bad, fail_block, ok_block)

            builder.position_at_end(fail_block)
            builder.call(self.from_byte_out_of_range(), [value])
            builder.unreachable()

            builder.position_at_end(ok_block)
            interned = self._interned_byte_string(
                builder, builder.trunc(value, _I8)
            )
            self.emit_retain(builder, interned)
            builder.ret(interned)

        return self._get_or_define(
            "omni.string.from_byte", ir.FunctionType(_I8_PTR, [_I64]), build
        )

    def from_byte_out_of_range(self) -> ir.Function:
        """`from_byte`'s refusal, out of line.

        A `cold noreturn` function of its own for `string_out_of_range`'s
        reason (ADR #67): the message is concatenations and an integer
        formatter, and inlining that into every `from_byte` site would
        make a one-instruction table read carry a hundred instructions
        for a path that ends in `exit`.
        """
        existing = self._fns.get("omni.string.from_byte.bad")
        if existing is not None:
            return existing
        fn_type = ir.FunctionType(ir.VoidType(), [_I64])
        fn = ir.Function(self.module, fn_type, name="omni.string.from_byte.bad")
        fn.linkage = self.cg.code_linkage()
        fn.attributes.add("noreturn")
        fn.attributes.add("cold")
        self._fns["omni.string.from_byte.bad"] = fn
        with self._building(fn) as builder:
            value = fn.args[0]
            value.name = "value"
            zero = fn.append_basic_block("zero")
            other = fn.append_basic_block("other")
            builder.cbranch(
                builder.icmp_signed("==", value, ir.Constant(_I64, 0)), zero, other
            )

            builder.position_at_end(zero)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: 'from_byte' cannot make a String from byte 0 — an "
                    "Omni String is NUL-terminated and cannot hold one",
                ),
            )

            builder.position_at_end(other)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: 'from_byte' expects a byte value from 1 to 255, got ",
                    self.cg._stringify_int(value),
                ),
            )
        return fn

    def string_char_at(self) -> ir.Function:
        """`s[i]` — the shared one-byte String for that byte,
        bounds-checked with `interpreter.py`'s own `_read_index`
        wording.

        Allocates nothing (`_byte_string_table`) and panics out of line
        (`string_out_of_range`), which together leave it small enough to
        inline at every index site."""

        def build(fn, builder):
            text, index = fn.args
            text.name, index.name = "text", "index"
            # M42 — the cached length, not `strlen`. `text` is a String
            # *value*, so it has the prefix; this is the other half of
            # the quadratic that `len` was, because a scan over `s[i]`
            # bounds-checked by rescanning the whole string every
            # iteration.
            length = self.string_length(builder, text)
            out_of_range = builder.or_(
                builder.icmp_signed("<", index, ir.Constant(_I64, 0)),
                builder.icmp_signed(">=", index, length),
            )

            fail_block = fn.append_basic_block(name="oob")
            ok_block = fn.append_basic_block(name="in_range")
            builder.cbranch(out_of_range, fail_block, ok_block)

            builder.position_at_end(fail_block)
            # Out of line, and load-bearing here: this function is
            # `alwaysinline`. See `string_out_of_range`.
            builder.call(self.string_out_of_range(), [index, length])
            builder.unreachable()

            builder.position_at_end(ok_block)
            # **Interned, not allocated.** See `_byte_string_table`.
            byte = builder.load(builder.gep(text, [index], inbounds=True))
            interned = self._interned_byte_string(builder, byte)
            # **Retained, because this function returns +1.**
            #
            # Every caller releases what `s[i]` handed it, so returning
            # the shared entry *without* a retain makes each index a net
            # -1 on that entry's count — and a count that only ever
            # decreases is not immortal, just slow to die. At
            # `IMMORTAL_REFCOUNT` that is a billion indexes of the same
            # byte, which a long-running scan reaches: the count hits
            # zero, `release` runs the destructor and then `free` on a
            # `__DATA` address.
            #
            # Not theoretical — verified by shrinking the constant so the
            # drift is reachable in a short run, at which point a scan
            # loop aborts exactly there. `tests/test_llvm_codegen.py`
            # pins the retain for that reason.
            #
            # A literal never had this problem because nothing hands one
            # out per operation. CPython does the same thing here, for
            # the same reason: `Py_INCREF` on the cached singleton before
            # returning it.
            self.emit_retain(builder, interned)
            builder.ret(interned)

        return self._get_or_define(
            "omni.string.char_at",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I64]),
            build,
            inline=True,
        )

    #: One immortal String per possible byte value. 256 of them, so an
    #: index is a shift rather than a bounds-checked lookup.
    _BYTE_STRINGS = 256

    def _byte_string_table(self) -> ir.GlobalVariable:
        """A static table of the 256 one-byte Strings, so that `s[i]`
        allocates nothing.

        **This was the single largest cost in `word_frequency`.** `s[i]`
        returned a freshly `malloc`ed length-1 String, and a
        character-at-a-time scan does that once per character — often
        twice, since `if s[i] == sep { } else { acc = acc + s[i] }` reads
        it on both paths. Measured on that benchmark: 756,000 allocations
        for 292,000 character iterations, about 2.6 per character, and
        90% of the program's runtime was in the one function doing it.

        Every language with a `String`-valued index does this. CPython
        caches the latin-1 singletons, so `s[i]` for a byte under 256
        returns a shared object; V8 keeps a single-character string
        cache. The languages that do *not* need a cache are the ones
        whose index yields a scalar instead — Rust's `as_bytes()[i]`,
        Go's `s[i]`, Java's `charAt` — which is a different language
        design, not an option here: Omni's `s[i]` is a `String` and
        changing that would break every program that uses it.

        **Why this is safe rather than a lifetime trick.** Omni's string
        *literals* already work exactly this way: a static
        `{ i64 len, header, bytes }` whose header is born
        `IMMORTAL_REFCOUNT`-strong, so it can be retained and released
        as freely as any heap String and can never be freed (M26b-2).
        These entries are built with the same layout and the same
        immortal count, so every existing retain, release, `len`, compare
        and print path works on one without knowing it is interned.

        **Immortal is not the same as unbalanced, and that distinction
        is load-bearing here.** `release` decrements unconditionally —
        there is no immortality check, because ADR #32 measured a branch
        in `retain`/`release` at +10.9% and rejected it. So an immortal
        count survives only while retains and releases *pair up*. A
        literal's do: nothing hands one out per operation. An interned
        byte is handed out once per `s[i]`, and the caller releases it,
        so `string_char_at` must retain before returning or the count
        walks down to zero and the entry is `free`d. See the retain
        there, and the test that pins it.

        The table costs 8 KiB of `__DATA` and is emitted only in a module
        that indexes a string.
        """
        if self._byte_strings is None:
            header_ty = self.header_type()
            # `{ i64 len, header, [2 x i8] }` -- the literal layout, so
            # `string_length` reads the cached 1 and `_header_of` finds
            # the header at the same negative offset it always does.
            entry_ty = ir.LiteralStructType([_I64, header_ty, ir.ArrayType(_I8, 2)])
            table_ty = ir.ArrayType(entry_ty, self._BYTE_STRINGS)
            table = ir.GlobalVariable(self.module, table_ty, name="omni.str.bytes")
            table.linkage = "private"
            table.align = 8
            # **Not `constant`**, for the same reason a literal is not:
            # release writes to the count. Immortal means the write is
            # harmless, not that it does not happen.
            table.global_constant = False
            table.initializer = ir.Constant(
                table_ty,
                [
                    ir.Constant(
                        entry_ty,
                        [
                            ir.Constant(_I64, 1),
                            ir.Constant(
                                header_ty,
                                [
                                    ir.Constant(_I32, IMMORTAL_REFCOUNT),
                                    ir.Constant(_I32, 0),
                                    self.string_destroy(),
                                ],
                            ),
                            ir.Constant(ir.ArrayType(_I8, 2), bytearray([b, 0])),
                        ],
                    )
                    for b in range(self._BYTE_STRINGS)
                ],
            )
            self._byte_strings = table
        return self._byte_strings

    def _interned_byte_string(self, builder: ir.IRBuilder, byte: ir.Value) -> ir.Value:
        """The shared one-byte String for `byte`, as an ordinary `i8*`
        pointing at its characters — the same thing a literal's
        `_string_constant` hands back."""
        table = self._byte_string_table()
        # Zero-extended: the index is a *byte value*, so it must land in
        # 0..255 and never be sign-extended into a negative index. A
        # signed widening here is how a table like this reads out of
        # bounds for every byte above 0x7F.
        slot = builder.zext(byte, _I64)
        return builder.gep(
            table,
            [ir.Constant(_I32, 0), slot, ir.Constant(_I32, 2), ir.Constant(_I32, 0)],
            inbounds=True,
        )

    # -- loop shapes, for the helpers below --------------------------------
    #
    # These exist because M33 added seventeen helpers and most of them
    # are one of two loops. Written once, they are also written once to
    # get wrong: the `&&` in `_scan_while` short-circuits, which is the
    # difference between `trim` on an all-whitespace string and reading
    # one byte past the end of it.

    @staticmethod
    def _alloca(builder: ir.IRBuilder, ty: ir.Type, name: str) -> ir.Value:
        """A stack slot for a helper's own cursor. Never inside a loop —
        an `alloca` that runs per iteration grows the frame without
        bound — and always dead by the time the helper returns, so no
        ARC bookkeeping applies to it."""
        return builder.alloca(ty, name=name)

    @staticmethod
    def _count_loop(fn, builder: ir.IRBuilder, label: str, cursor, limit, body) -> None:
        """`while *cursor < limit { body }`, with `body` responsible for
        advancing the cursor. `body` may create blocks of its own; the
        builder is wherever it left off when the back edge is emitted."""
        cond_block = fn.append_basic_block(f"{label}.cond")
        body_block = fn.append_basic_block(f"{label}.body")
        done_block = fn.append_basic_block(f"{label}.done")
        builder.branch(cond_block)

        builder.position_at_end(cond_block)
        builder.cbranch(
            builder.icmp_signed("<", builder.load(cursor), limit), body_block, done_block
        )

        builder.position_at_end(body_block)
        body(builder)
        builder.branch(cond_block)

        builder.position_at_end(done_block)

    @staticmethod
    def _scan_while(fn, builder: ir.IRBuilder, label: str, guard, predicate, step) -> None:
        """`while guard() && predicate() { step() }`, **short-circuiting**.

        The two are separate blocks rather than one `and_`, because
        `predicate` dereferences the position `guard` is checking. Fused
        into a single condition, `trim("   ")` would read the byte after
        the last one it consumed.
        """
        cond_block = fn.append_basic_block(f"{label}.cond")
        test_block = fn.append_basic_block(f"{label}.test")
        body_block = fn.append_basic_block(f"{label}.body")
        done_block = fn.append_basic_block(f"{label}.done")
        builder.branch(cond_block)

        builder.position_at_end(cond_block)
        builder.cbranch(guard(builder), test_block, done_block)

        builder.position_at_end(test_block)
        builder.cbranch(predicate(builder), body_block, done_block)

        builder.position_at_end(body_block)
        step(builder)
        builder.branch(cond_block)

        builder.position_at_end(done_block)

    # -- The String library (M33) ------------------------------------------
    #
    # Seventeen functions, and one rule they all obey: **every buffer
    # they produce comes from `string_alloc`**. Not `strdup`, not
    # `strtok`, not a bare `malloc`. A libc-allocated buffer has no Omni
    # header, so nothing can release it and nothing counts it — the
    # precise shape of the leak M26b-2 spent a milestone closing. libc
    # still does the *reading* (`strlen`, `strstr`, `memcpy`, `memcmp`),
    # because reading allocates nothing.
    #
    # Second rule: arguments are borrowed and results are +1, the
    # convention every other producer in this backend already follows.
    # Strings are immutable, so none of these helpers can observe a
    # caller's argument changing underneath it and none needs to retain.

    def string_copy(self, builder: ir.IRBuilder, source: ir.Value, length: ir.Value) -> ir.Value:
        """`length` bytes from `source` as a fresh, NUL-terminated,
        ARC-managed String at +1.

        The primitive under `substring`, `trim`, `split` and `chars`:
        each of them is a pair of offsets plus this. Written once so the
        NUL and the `+1` byte in the allocation cannot be got wrong in
        four places.
        """
        buffer = self.string_alloc(builder, builder.add(length, ir.Constant(_I64, 1)))
        builder.call(self.cg._memcpy(), [buffer, source, length])
        builder.store(ir.Constant(_I8, 0), builder.gep(buffer, [length], inbounds=True))
        return buffer

    def _empty_string(self, builder: ir.IRBuilder) -> ir.Value:
        """A fresh, owned `""`.

        Allocated rather than shared with the module's string constants,
        because callers release what these helpers hand back and an
        immortal literal handed out here would make one code path's
        ownership differ from the others'. One byte.
        """
        buffer = self.string_alloc(builder, ir.Constant(_I64, 1))
        builder.store(ir.Constant(_I8, 0), builder.gep(buffer, [ir.Constant(_I64, 0)], inbounds=True))
        return buffer

    @staticmethod
    def _is_ascii_whitespace(builder: ir.IRBuilder, char: ir.Value) -> ir.Value:
        """The six characters spec/09 names, and no others.

        Deliberately not `isspace()`: that is locale-dependent, and a
        locale that considers one more byte to be whitespace would make
        `trim` mean something different from what the reference
        interpreter does.
        """
        result = None
        for code in (0x20, 0x09, 0x0A, 0x0D, 0x0B, 0x0C):
            here = builder.icmp_unsigned("==", char, ir.Constant(_I8, code))
            result = here if result is None else builder.or_(result, here)
        return result

    def string_trim(self, side: str) -> ir.Function:
        """`trim`/`trim_start`/`trim_end` — one helper per side, all
        three from one builder, because the difference is which of two
        scans runs."""
        cut_start = side in ("both", "start")
        cut_end = side in ("both", "end")

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            length = builder.call(self.cg._strlen(), [text])
            begin = self._alloca(builder, _I64, "begin")
            finish = self._alloca(builder, _I64, "finish")
            builder.store(ir.Constant(_I64, 0), begin)
            builder.store(length, finish)

            if cut_start:
                self._scan_while(
                    fn,
                    builder,
                    "trim.front",
                    lambda b: b.icmp_signed("<", b.load(begin), b.load(finish)),
                    lambda b: self._is_ascii_whitespace(
                        b, b.load(b.gep(text, [b.load(begin)], inbounds=True))
                    ),
                    lambda b: b.store(b.add(b.load(begin), ir.Constant(_I64, 1)), begin),
                )
            if cut_end:
                self._scan_while(
                    fn,
                    builder,
                    "trim.back",
                    lambda b: b.icmp_signed("<", b.load(begin), b.load(finish)),
                    lambda b: self._is_ascii_whitespace(
                        b,
                        b.load(
                            b.gep(
                                text,
                                [b.sub(b.load(finish), ir.Constant(_I64, 1))],
                                inbounds=True,
                            )
                        ),
                    ),
                    lambda b: b.store(b.sub(b.load(finish), ir.Constant(_I64, 1)), finish),
                )

            start = builder.load(begin)
            builder.ret(
                self.string_copy(
                    builder,
                    builder.gep(text, [start], inbounds=True),
                    builder.sub(builder.load(finish), start),
                )
            )

        return self._get_or_define(
            f"omni.string.trim.{side}", ir.FunctionType(_I8_PTR, [_I8_PTR]), build
        )

    def string_case(self, to_upper: bool) -> ir.Function:
        """`upper`/`lower`, **ASCII only** — bytes outside `a`–`z` /
        `A`–`Z` pass through untouched.

        A table-free mapping, which is the whole reason spec/09 commits
        to ASCII: a Unicode-correct version is a table plus a locale
        model plus a one-to-many expansion (`ß` -> `SS`), and shipping a
        wrong half of that would be worse than documenting the limit.
        """
        low, high = ("a", "z") if to_upper else ("A", "Z")
        delta = -32 if to_upper else 32

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            length = builder.call(self.cg._strlen(), [text])
            buffer = self.string_alloc(builder, builder.add(length, ir.Constant(_I64, 1)))
            index = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), index)

            def body(b):
                position = b.load(index)
                char = b.load(b.gep(text, [position], inbounds=True))
                in_range = b.and_(
                    b.icmp_unsigned(">=", char, ir.Constant(_I8, ord(low))),
                    b.icmp_unsigned("<=", char, ir.Constant(_I8, ord(high))),
                )
                shifted = b.add(char, ir.Constant(_I8, delta))
                b.store(
                    b.select(in_range, shifted, char),
                    b.gep(buffer, [position], inbounds=True),
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), index)

            self._count_loop(fn, builder, "case", index, length, body)
            builder.store(
                ir.Constant(_I8, 0), builder.gep(buffer, [length], inbounds=True)
            )
            builder.ret(buffer)

        return self._get_or_define(
            f"omni.string.{'upper' if to_upper else 'lower'}",
            ir.FunctionType(_I8_PTR, [_I8_PTR]),
            build,
        )

    def string_find(self) -> ir.Function:
        """The byte offset of the first occurrence, or **-1**.

        The sentinel stops here: `ir/lower.py` turns it into the `Option`
        spec/09 promises. Keeping the runtime in machine terms is what
        makes this a `strstr` and a pointer subtraction rather than an
        allocation, and it means the helper knows nothing about enum
        layouts.
        """

        def build(fn, builder):
            text, needle = fn.args
            text.name, needle.name = "text", "needle"
            hit = builder.call(self.cg._strstr(), [text, needle])
            missing = fn.append_basic_block("find.missing")
            found = fn.append_basic_block("find.found")
            builder.cbranch(self._is_null(builder, hit), missing, found)

            builder.position_at_end(missing)
            builder.ret(ir.Constant(_I64, -1))

            builder.position_at_end(found)
            builder.ret(
                builder.sub(
                    builder.ptrtoint(hit, _I64), builder.ptrtoint(text, _I64)
                )
            )

        return self._get_or_define(
            "omni.string.find", ir.FunctionType(_I64, [_I8_PTR, _I8_PTR]), build
        )

    def string_has_affix(self, at_end: bool) -> ir.Function:
        """`starts_with`/`ends_with` — a length check and one `memcmp`.

        Not `find(s, p) == Some(0)`: that is O(len(s)) where this is
        O(len(p)), and the difference matters to a lexer testing a dozen
        keyword prefixes per token.
        """

        def build(fn, builder):
            text, affix = fn.args
            text.name, affix.name = "text", "affix"
            text_length = builder.call(self.cg._strlen(), [text])
            affix_length = builder.call(self.cg._strlen(), [affix])

            too_short = fn.append_basic_block("affix.too_short")
            compare = fn.append_basic_block("affix.compare")
            builder.cbranch(
                builder.icmp_signed(">", affix_length, text_length), too_short, compare
            )

            builder.position_at_end(too_short)
            builder.ret(ir.Constant(_I1, 0))

            builder.position_at_end(compare)
            offset = (
                builder.sub(text_length, affix_length) if at_end else ir.Constant(_I64, 0)
            )
            same = builder.call(
                self.cg._memcmp(),
                [builder.gep(text, [offset], inbounds=True), affix, affix_length],
            )
            builder.ret(builder.icmp_signed("==", same, ir.Constant(_I32, 0)))

        return self._get_or_define(
            f"omni.string.{'ends_with' if at_end else 'starts_with'}",
            ir.FunctionType(_I1, [_I8_PTR, _I8_PTR]),
            build,
        )

    def string_substring(self) -> ir.Function:
        """`substring(s, start, end)` — half-open and bounds-checked,
        with `interpreter.py`'s own wording on the failure."""

        def build(fn, builder):
            text, start, end = fn.args
            text.name, start.name, end.name = "text", "start", "end"
            length = builder.call(self.cg._strlen(), [text])
            bad = builder.or_(
                builder.icmp_signed("<", start, ir.Constant(_I64, 0)),
                builder.or_(
                    builder.icmp_signed("<", end, start),
                    builder.icmp_signed(">", end, length),
                ),
            )

            fail_block = fn.append_basic_block("substring.bad")
            ok_block = fn.append_basic_block("substring.ok")
            builder.cbranch(bad, fail_block, ok_block)

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: substring ",
                    self.cg._stringify_int(start),
                    "..",
                    self.cg._stringify_int(end),
                    " out of range for String of length ",
                    self.cg._stringify_int(length),
                ),
            )

            builder.position_at_end(ok_block)
            builder.ret(
                self.string_copy(
                    builder,
                    builder.gep(text, [start], inbounds=True),
                    builder.sub(end, start),
                )
            )

        return self._get_or_define(
            "omni.string.substring", ir.FunctionType(_I8_PTR, [_I8_PTR, _I64, _I64]), build
        )

    def string_repeat(self) -> ir.Function:
        """`repeat(s, n)` — one allocation of the final size, then `n`
        copies. A negative count panics rather than quietly meaning
        zero: Rust's `str::repeat` takes an unsigned count, and a
        runtime refusal is the closest a signed `Int` can get to that."""

        def build(fn, builder):
            text, count = fn.args
            text.name, count.name = "text", "count"

            fail_block = fn.append_basic_block("repeat.negative")
            ok_block = fn.append_basic_block("repeat.ok")
            builder.cbranch(
                builder.icmp_signed("<", count, ir.Constant(_I64, 0)), fail_block, ok_block
            )

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: 'repeat' expects a non-negative count, got ",
                    self.cg._stringify_int(count),
                ),
            )

            builder.position_at_end(ok_block)
            length = builder.call(self.cg._strlen(), [text])
            total = builder.mul(length, count)
            buffer = self.string_alloc(builder, builder.add(total, ir.Constant(_I64, 1)))
            index = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), index)

            def body(b):
                position = b.load(index)
                b.call(
                    self.cg._memcpy(),
                    [
                        b.gep(buffer, [b.mul(position, length)], inbounds=True),
                        text,
                        length,
                    ],
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), index)

            self._count_loop(fn, builder, "repeat", index, count, body)
            builder.store(ir.Constant(_I8, 0), builder.gep(buffer, [total], inbounds=True))
            builder.ret(buffer)

        return self._get_or_define(
            "omni.string.repeat", ir.FunctionType(_I8_PTR, [_I8_PTR, _I64]), build
        )

    def string_count(self) -> ir.Function:
        """How many non-overlapping occurrences of `needle` are in
        `text`. Shared by `split` and `replace`, both of which need the
        count before they can size their single allocation — which is
        what keeps each of them one allocation rather than a growing
        buffer that reallocates."""

        def build(fn, builder):
            text, needle = fn.args
            text.name, needle.name = "text", "needle"
            needle_length = builder.call(self.cg._strlen(), [needle])
            cursor = self._alloca(builder, _I8_PTR, "cursor")
            total = self._alloca(builder, _I64, "total")
            builder.store(text, cursor)
            builder.store(ir.Constant(_I64, 0), total)

            head = fn.append_basic_block("count.head")
            body = fn.append_basic_block("count.body")
            done = fn.append_basic_block("count.done")
            builder.branch(head)

            builder.position_at_end(head)
            hit = builder.call(self.cg._strstr(), [builder.load(cursor), needle])
            builder.cbranch(self._is_null(builder, hit), done, body)

            builder.position_at_end(body)
            builder.store(builder.add(builder.load(total), ir.Constant(_I64, 1)), total)
            builder.store(builder.gep(hit, [needle_length], inbounds=True), cursor)
            builder.branch(head)

            builder.position_at_end(done)
            builder.ret(builder.load(total))

        return self._get_or_define(
            "omni.string.count", ir.FunctionType(_I64, [_I8_PTR, _I8_PTR]), build
        )

    def string_replace(self) -> ir.Function:
        """`replace(s, from, to)` — every occurrence, left to right,
        non-overlapping, in one allocation of the exact final size."""

        def build(fn, builder):
            text, target, replacement = fn.args
            text.name, target.name, replacement.name = "text", "target", "replacement"
            target_length = builder.call(self.cg._strlen(), [target])

            fail_block = fn.append_basic_block("replace.empty")
            ok_block = fn.append_basic_block("replace.ok")
            builder.cbranch(
                builder.icmp_signed("==", target_length, ir.Constant(_I64, 0)),
                fail_block,
                ok_block,
            )

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg._string_constant(
                    "error: 'replace' needs a non-empty string to replace"
                ),
            )

            builder.position_at_end(ok_block)
            length = builder.call(self.cg._strlen(), [text])
            replacement_length = builder.call(self.cg._strlen(), [replacement])
            occurrences = builder.call(self.string_count(), [text, target])
            total = builder.add(
                length,
                builder.mul(
                    occurrences, builder.sub(replacement_length, target_length)
                ),
            )
            buffer = self.string_alloc(builder, builder.add(total, ir.Constant(_I64, 1)))

            read = self._alloca(builder, _I8_PTR, "read")
            write = self._alloca(builder, _I8_PTR, "write")
            builder.store(text, read)
            builder.store(buffer, write)

            head = fn.append_basic_block("replace.head")
            copy = fn.append_basic_block("replace.copy")
            tail = fn.append_basic_block("replace.tail")
            builder.branch(head)

            builder.position_at_end(head)
            hit = builder.call(self.cg._strstr(), [builder.load(read), target])
            builder.cbranch(self._is_null(builder, hit), tail, copy)

            builder.position_at_end(copy)
            # The run before the match, then the replacement in its place.
            run = builder.sub(
                builder.ptrtoint(hit, _I64), builder.ptrtoint(builder.load(read), _I64)
            )
            builder.call(
                self.cg._memcpy(), [builder.load(write), builder.load(read), run]
            )
            after_run = builder.gep(builder.load(write), [run], inbounds=True)
            builder.call(
                self.cg._memcpy(), [after_run, replacement, replacement_length]
            )
            builder.store(
                builder.gep(after_run, [replacement_length], inbounds=True), write
            )
            builder.store(builder.gep(hit, [target_length], inbounds=True), read)
            builder.branch(head)

            builder.position_at_end(tail)
            remaining = builder.sub(
                builder.add(builder.ptrtoint(text, _I64), length),
                builder.ptrtoint(builder.load(read), _I64),
            )
            builder.call(
                self.cg._memcpy(), [builder.load(write), builder.load(read), remaining]
            )
            builder.store(ir.Constant(_I8, 0), builder.gep(buffer, [total], inbounds=True))
            builder.ret(buffer)

        return self._get_or_define(
            "omni.string.replace",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR, _I8_PTR]),
            build,
        )

    def string_split(self) -> ir.Function:
        """`split(s, sep)` — an `Array<String>` of every piece, including
        the empty ones.

        Two passes: count the separators, then allocate the array at its
        exact final length and fill it. The pieces are stored **directly**
        rather than pushed, so each one's `+1` from `string_copy` becomes
        the array's own reference with no retain/release pair in between
        — the same move an array literal makes.
        """
        array_ptr = self.array_ptr_type(_I8_PTR)

        def build(fn, builder):
            text, separator = fn.args
            text.name, separator.name = "text", "separator"
            separator_length = builder.call(self.cg._strlen(), [separator])

            fail_block = fn.append_basic_block("split.empty")
            ok_block = fn.append_basic_block("split.ok")
            builder.cbranch(
                builder.icmp_signed("==", separator_length, ir.Constant(_I64, 0)),
                fail_block,
                ok_block,
            )

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg._string_constant("error: 'split' needs a non-empty separator"),
            )

            builder.position_at_end(ok_block)
            pieces = builder.add(
                builder.call(self.string_count(), [text, separator]),
                ir.Constant(_I64, 1),
            )
            array = builder.call(self.array_new(_I8_PTR), [pieces])
            data = self.array_data(builder, array)

            read = self._alloca(builder, _I8_PTR, "read")
            slot = self._alloca(builder, _I64, "slot")
            builder.store(text, read)
            builder.store(ir.Constant(_I64, 0), slot)

            head = fn.append_basic_block("split.head")
            piece = fn.append_basic_block("split.piece")
            tail = fn.append_basic_block("split.tail")
            builder.branch(head)

            builder.position_at_end(head)
            hit = builder.call(self.cg._strstr(), [builder.load(read), separator])
            builder.cbranch(self._is_null(builder, hit), tail, piece)

            builder.position_at_end(piece)
            run = builder.sub(
                builder.ptrtoint(hit, _I64), builder.ptrtoint(builder.load(read), _I64)
            )
            builder.store(
                self.string_copy(builder, builder.load(read), run),
                builder.gep(data, [builder.load(slot)], inbounds=True),
            )
            builder.store(builder.add(builder.load(slot), ir.Constant(_I64, 1)), slot)
            builder.store(builder.gep(hit, [separator_length], inbounds=True), read)
            builder.branch(head)

            builder.position_at_end(tail)
            rest = builder.load(read)
            builder.store(
                self.string_copy(builder, rest, builder.call(self.cg._strlen(), [rest])),
                builder.gep(data, [builder.load(slot)], inbounds=True),
            )
            builder.ret(array)

        return self._get_or_define(
            "omni.string.split", ir.FunctionType(array_ptr, [_I8_PTR, _I8_PTR]), build
        )

    def string_chars(self) -> ir.Function:
        """`chars(s)` — one length-1 String per **byte**.

        Bytes, not characters, and spec/09 says so: an Omni String is a
        byte array, so a multi-byte UTF-8 character comes back as its
        individual bytes. Pretending otherwise would need a second string
        representation, which is its own milestone.
        """
        array_ptr = self.array_ptr_type(_I8_PTR)

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            length = builder.call(self.cg._strlen(), [text])
            array = builder.call(self.array_new(_I8_PTR), [length])
            data = self.array_data(builder, array)
            index = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), index)

            def body(b):
                position = b.load(index)
                b.store(
                    self.string_copy(
                        b, b.gep(text, [position], inbounds=True), ir.Constant(_I64, 1)
                    ),
                    b.gep(data, [position], inbounds=True),
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), index)

            self._count_loop(fn, builder, "chars", index, length, body)
            builder.ret(array)

        return self._get_or_define(
            "omni.string.chars", ir.FunctionType(array_ptr, [_I8_PTR]), build
        )

    def string_join(self) -> ir.Function:
        """`join(parts, sep)` — total the lengths, allocate once, copy.

        The separator goes *between* pieces, so an empty array is `""`
        and a one-element array is that element: `n - 1` separators, not
        `n`, which is the off-by-one this shape exists to make obvious.
        """
        array_ptr = self.array_ptr_type(_I8_PTR)

        def build(fn, builder):
            parts, separator = fn.args
            parts.name, separator.name = "parts", "separator"
            count = self.array_len(builder, parts)
            data = self.array_data(builder, parts)

            empty_block = fn.append_basic_block("join.empty")
            ok_block = fn.append_basic_block("join.ok")
            builder.cbranch(
                builder.icmp_signed("==", count, ir.Constant(_I64, 0)), empty_block, ok_block
            )

            builder.position_at_end(empty_block)
            builder.ret(self._empty_string(builder))

            builder.position_at_end(ok_block)
            separator_length = builder.call(self.cg._strlen(), [separator])
            total = self._alloca(builder, _I64, "total")
            index = self._alloca(builder, _I64, "i")
            builder.store(
                builder.mul(
                    builder.sub(count, ir.Constant(_I64, 1)), separator_length
                ),
                total,
            )
            builder.store(ir.Constant(_I64, 0), index)

            def measure(b):
                position = b.load(index)
                element = b.load(b.gep(data, [position], inbounds=True))
                b.store(
                    b.add(b.load(total), b.call(self.cg._strlen(), [element])), total
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), index)

            self._count_loop(fn, builder, "join.measure", index, count, measure)

            size = builder.load(total)
            buffer = self.string_alloc(builder, builder.add(size, ir.Constant(_I64, 1)))
            write = self._alloca(builder, _I8_PTR, "write")
            builder.store(buffer, write)
            builder.store(ir.Constant(_I64, 0), index)

            def copy(b):
                position = b.load(index)
                first = fn.append_basic_block("join.first")
                separated = fn.append_basic_block("join.separated")
                b.cbranch(
                    b.icmp_signed("==", position, ir.Constant(_I64, 0)), first, separated
                )

                b.position_at_end(separated)
                b.call(self.cg._memcpy(), [b.load(write), separator, separator_length])
                b.store(b.gep(b.load(write), [separator_length], inbounds=True), write)
                b.branch(first)

                b.position_at_end(first)
                element = b.load(b.gep(data, [position], inbounds=True))
                element_length = b.call(self.cg._strlen(), [element])
                b.call(self.cg._memcpy(), [b.load(write), element, element_length])
                b.store(b.gep(b.load(write), [element_length], inbounds=True), write)
                b.store(b.add(position, ir.Constant(_I64, 1)), index)

            self._count_loop(fn, builder, "join.copy", index, count, copy)
            builder.store(ir.Constant(_I8, 0), builder.gep(buffer, [size], inbounds=True))
            builder.ret(buffer)

        return self._get_or_define(
            "omni.string.join", ir.FunctionType(_I8_PTR, [array_ptr, _I8_PTR]), build
        )

    # -- parsing (M33) -----------------------------------------------------
    #
    # Split into "does it parse?" and "what is it?", so that neither
    # needs an in-band sentinel — every `Int` is a legitimate result of
    # `to_int`, so there is no value left over to mean failure. The
    # lowering branches on the first and calls the second only on the
    # arm where it means something, so a string that does not parse is
    # scanned exactly once.
    #
    # The grammar is written out here rather than delegated to `strtol`
    # and `strtod`, and that is the whole point: `strtod` accepts
    # `"inf"`, `"nan"` and `"0x1p3"`, `strtol` accepts a leading `0x` and
    # surrounding whitespace, and both stop early rather than rejecting
    # trailing junk. spec/09 promises a strict grammar, and a promise two
    # implementations keep by accident is not one.

    def string_is_int(self) -> ir.Function:
        """An optional `+`/`-`, then one or more ASCII digits, then the
        end of the string — and a value that fits in `Int`.

        The range check is part of *parsing*, not a separate concern: a
        64-bit accumulator that wraps would make `to_int` answer
        confidently and wrongly, which is worse than `none`. Accumulated
        **negatively**, because `-9223372036854775808` has no positive
        counterpart to overflow through.
        """

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            cursor = self._alloca(builder, _I64, "i")
            accumulator = self._alloca(builder, _I64, "acc")
            ok = self._alloca(builder, _I1, "ok")
            builder.store(ir.Constant(_I64, 0), accumulator)
            builder.store(ir.Constant(_I1, 1), ok)

            first = builder.load(builder.gep(text, [ir.Constant(_I64, 0)], inbounds=True))
            negative = builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("-")))
            signed = builder.or_(
                negative, builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("+")))
            )
            builder.store(
                builder.select(signed, ir.Constant(_I64, 1), ir.Constant(_I64, 0)), cursor
            )

            length = builder.call(self.cg._strlen(), [text])
            digits = builder.sub(length, builder.load(cursor))
            empty_block = fn.append_basic_block("int.empty")
            scan_block = fn.append_basic_block("int.scan")
            builder.cbranch(
                builder.icmp_signed("<=", digits, ir.Constant(_I64, 0)),
                empty_block,
                scan_block,
            )

            builder.position_at_end(empty_block)
            builder.ret(ir.Constant(_I1, 0))

            builder.position_at_end(scan_block)

            def body(b):
                position = b.load(cursor)
                char = b.load(b.gep(text, [position], inbounds=True))
                is_digit = b.and_(
                    b.icmp_unsigned(">=", char, ir.Constant(_I8, ord("0"))),
                    b.icmp_unsigned("<=", char, ir.Constant(_I8, ord("9"))),
                )
                digit = b.zext(b.sub(char, ir.Constant(_I8, ord("0"))), _I64)
                # acc = acc * 10 - digit, with both steps checked. The
                # multiply is guarded against the lowest representable
                # value rather than performed and inspected, because
                # signed overflow in LLVM is undefined, not wrapping.
                current = b.load(accumulator)
                limit = ir.Constant(_I64, -922337203685477580)  # INT64_MIN / 10
                room = b.icmp_signed(">=", current, limit)
                scaled = b.mul(b.select(room, current, ir.Constant(_I64, 0)), ir.Constant(_I64, 10))
                fits = b.icmp_signed(">=", scaled, b.add(ir.Constant(_I64, -9223372036854775808), digit))
                b.store(b.sub(scaled, digit), accumulator)
                b.store(
                    b.and_(b.load(ok), b.and_(is_digit, b.and_(room, fits))), ok
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), cursor)

            self._count_loop(fn, builder, "int.digits", cursor, length, body)

            # A positive result is the negated accumulator, so
            # `"9223372036854775808"` — one past the maximum — has to be
            # rejected here rather than at the end of the loop.
            positive_fits = builder.or_(
                negative,
                builder.icmp_signed(
                    "!=", builder.load(accumulator), ir.Constant(_I64, -9223372036854775808)
                ),
            )
            builder.ret(builder.and_(builder.load(ok), positive_fits))

        return self._get_or_define(
            "omni.string.is_int", ir.FunctionType(_I1, [_I8_PTR]), build
        )

    def string_to_int(self) -> ir.Function:
        """The value of a string `string_is_int` has already accepted.

        Called only on that arm, so it needs no validation and no
        failure answer — which is exactly why the pair exists.
        """

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            cursor = self._alloca(builder, _I64, "i")
            accumulator = self._alloca(builder, _I64, "acc")
            builder.store(ir.Constant(_I64, 0), accumulator)

            first = builder.load(builder.gep(text, [ir.Constant(_I64, 0)], inbounds=True))
            negative = builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("-")))
            signed = builder.or_(
                negative, builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("+")))
            )
            builder.store(
                builder.select(signed, ir.Constant(_I64, 1), ir.Constant(_I64, 0)), cursor
            )
            length = builder.call(self.cg._strlen(), [text])

            def body(b):
                position = b.load(cursor)
                char = b.load(b.gep(text, [position], inbounds=True))
                digit = b.zext(b.sub(char, ir.Constant(_I8, ord("0"))), _I64)
                b.store(
                    b.sub(b.mul(b.load(accumulator), ir.Constant(_I64, 10)), digit),
                    accumulator,
                )
                b.store(b.add(position, ir.Constant(_I64, 1)), cursor)

            self._count_loop(fn, builder, "toint.digits", cursor, length, body)
            value = builder.load(accumulator)
            builder.ret(builder.select(negative, value, builder.neg(value)))

        return self._get_or_define(
            "omni.string.to_int", ir.FunctionType(_I64, [_I8_PTR]), build
        )

    def string_is_float(self) -> ir.Function:
        """An optional sign, digits with at most one `.`, and an optional
        `e`/`E` exponent with its own optional sign — the grammar spec/09
        documents, and nothing else.

        A single left-to-right pass with a small state machine, rather
        than a call to `strtod` followed by a check of where it stopped:
        `strtod` accepts three notations this grammar does not, and
        "reject whatever strtod accepted that we did not mean" is a
        harder thing to keep in step with the reference interpreter than
        the grammar itself.
        """

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            length = builder.call(self.cg._strlen(), [text])
            cursor = self._alloca(builder, _I64, "i")
            mantissa_digits = self._alloca(builder, _I64, "mantissa")
            exponent_digits = self._alloca(builder, _I64, "exponent")
            seen_dot = self._alloca(builder, _I1, "dot")
            seen_e = self._alloca(builder, _I1, "e")
            ok = self._alloca(builder, _I1, "ok")
            for slot, value in (
                (mantissa_digits, ir.Constant(_I64, 0)),
                (exponent_digits, ir.Constant(_I64, 0)),
                (seen_dot, ir.Constant(_I1, 0)),
                (seen_e, ir.Constant(_I1, 0)),
                (ok, ir.Constant(_I1, 1)),
            ):
                builder.store(value, slot)

            first = builder.load(builder.gep(text, [ir.Constant(_I64, 0)], inbounds=True))
            signed = builder.or_(
                builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("-"))),
                builder.icmp_unsigned("==", first, ir.Constant(_I8, ord("+"))),
            )
            builder.store(
                builder.select(signed, ir.Constant(_I64, 1), ir.Constant(_I64, 0)), cursor
            )

            def body(b):
                position = b.load(cursor)
                char = b.load(b.gep(text, [position], inbounds=True))
                in_exponent = b.load(seen_e)

                is_digit = b.and_(
                    b.icmp_unsigned(">=", char, ir.Constant(_I8, ord("0"))),
                    b.icmp_unsigned("<=", char, ir.Constant(_I8, ord("9"))),
                )
                is_dot = b.icmp_unsigned("==", char, ir.Constant(_I8, ord(".")))
                is_e = b.or_(
                    b.icmp_unsigned("==", char, ir.Constant(_I8, ord("e"))),
                    b.icmp_unsigned("==", char, ir.Constant(_I8, ord("E"))),
                )
                is_sign = b.or_(
                    b.icmp_unsigned("==", char, ir.Constant(_I8, ord("-"))),
                    b.icmp_unsigned("==", char, ir.Constant(_I8, ord("+"))),
                )

                # A digit counts toward whichever part is being read.
                b.store(
                    b.select(
                        b.and_(is_digit, b.not_(in_exponent)),
                        b.add(b.load(mantissa_digits), ir.Constant(_I64, 1)),
                        b.load(mantissa_digits),
                    ),
                    mantissa_digits,
                )
                b.store(
                    b.select(
                        b.and_(is_digit, in_exponent),
                        b.add(b.load(exponent_digits), ir.Constant(_I64, 1)),
                        b.load(exponent_digits),
                    ),
                    exponent_digits,
                )

                # A `.` is legal once, and only before any `e`.
                dot_ok = b.and_(is_dot, b.and_(b.not_(b.load(seen_dot)), b.not_(in_exponent)))
                b.store(b.or_(b.load(seen_dot), is_dot), seen_dot)
                # An `e` is legal once, and only after at least one
                # mantissa digit.
                e_ok = b.and_(
                    is_e,
                    b.and_(
                        b.not_(in_exponent),
                        b.icmp_signed(">", b.load(mantissa_digits), ir.Constant(_I64, 0)),
                    ),
                )
                # A sign is legal only immediately after the `e`.
                sign_ok = b.and_(
                    is_sign,
                    b.and_(
                        in_exponent,
                        b.icmp_signed("==", b.load(exponent_digits), ir.Constant(_I64, 0)),
                    ),
                )
                sign_ok = b.and_(
                    sign_ok,
                    b.icmp_unsigned(
                        "==",
                        b.load(b.gep(text, [b.sub(position, ir.Constant(_I64, 1))], inbounds=True)),
                        ir.Constant(_I8, ord("e")),
                    ),
                )
                b.store(b.or_(b.load(seen_e), is_e), seen_e)

                allowed = b.or_(is_digit, b.or_(dot_ok, b.or_(e_ok, sign_ok)))
                b.store(b.and_(b.load(ok), allowed), ok)
                b.store(b.add(position, ir.Constant(_I64, 1)), cursor)

            self._count_loop(fn, builder, "float.scan", cursor, length, body)

            # At least one mantissa digit, and — if an exponent was
            # started — at least one exponent digit.
            has_mantissa = builder.icmp_signed(
                ">", builder.load(mantissa_digits), ir.Constant(_I64, 0)
            )
            exponent_ok = builder.or_(
                builder.not_(builder.load(seen_e)),
                builder.icmp_signed(">", builder.load(exponent_digits), ir.Constant(_I64, 0)),
            )
            builder.ret(
                builder.and_(builder.load(ok), builder.and_(has_mantissa, exponent_ok))
            )

        return self._get_or_define(
            "omni.string.is_float", ir.FunctionType(_I1, [_I8_PTR]), build
        )

    def string_to_float(self) -> ir.Function:
        """The value of a string `string_is_float` has already accepted.

        `strtod` does the conversion, and only the conversion: the
        grammar was checked one instruction ago, so every notation
        `strtod` accepts beyond it is already unreachable. Correct
        rounding of a decimal literal to the nearest double is a hard
        problem with a right answer in libc, and reimplementing it here
        would be a way to be subtly wrong for no gain.
        """

        def build(fn, builder):
            text = fn.args[0]
            text.name = "text"
            end = self._alloca(builder, _I8_PTR, "end")
            builder.ret(builder.call(self.cg._strtod(), [text, end]))

        return self._get_or_define(
            "omni.string.to_float", ir.FunctionType(_F64, [_I8_PTR]), build
        )

    # -- numbers (M34) -----------------------------------------------------

    def intrinsic(self, name: str, arity: int = 1) -> ir.Function:
        """An `llvm.*.f64` intrinsic, declared on demand.

        Declared by hand rather than through llvmlite's
        `declare_intrinsic`, which knows only a fixed list and spells the
        overloaded ones differently across versions. These four are all
        `double -> double` (or `(double, double) -> double`), so one
        helper covers them.
        """
        return self._declare(f"llvm.{name}.f64", ir.FunctionType(_F64, [_F64] * arity))

    def int_abs(self) -> ir.Function:
        """`abs` on an `Int`, with the one case that has no answer.

        `-9223372036854775808` has no positive counterpart in 64 bits.
        C's `llabs` calls that undefined and Rust's `i64::abs` panics; a
        two's-complement negate would return the *same negative number*,
        which is the one outcome that is silently wrong. spec/09 says it
        panics, so it panics.
        """

        def build(fn, builder):
            value = fn.args[0]
            value.name = "value"
            fail_block = fn.append_basic_block("abs.overflow")
            ok_block = fn.append_basic_block("abs.ok")
            builder.cbranch(
                builder.icmp_signed(
                    "==", value, ir.Constant(_I64, -9223372036854775808)
                ),
                fail_block,
                ok_block,
            )

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg._string_constant(
                    "error: 'abs' overflows: there is no positive Int for "
                    "-9223372036854775808"
                ),
            )

            builder.position_at_end(ok_block)
            negative = builder.icmp_signed("<", value, ir.Constant(_I64, 0))
            builder.ret(builder.select(negative, builder.neg(value), value))

        return self._get_or_define(
            "omni.int.abs", ir.FunctionType(_I64, [_I64]), build
        )

    #: `+`, `-`, `*` and unary `-`, and the LLVM intrinsic that checks
    #: each. Every one returns `{i64, i1}` — the wrapped result and an
    #: overflow flag — so the check is a flag test the hardware already
    #: computed, not a re-derivation of it.
    _CHECKED_ARITH = {
        "+": ("sadd", "add"),
        "-": ("ssub", "subtract"),
        "*": ("smul", "multiply"),
    }

    def _overflow_panic(
        self, key: str, parts: tuple, *, unsigned: bool = False
    ) -> ir.Function:
        """`omni.overflow.<key>(…)` — an overflow message, built out of
        line. `parts` is the wording with `None` where each `i64`
        argument's digits go.

        **This is ADR #67's finding at the site where it costs most.**
        That ADR moved the array bounds check's message out of
        `omni.array.get` because the message made the accessor too big to
        inline. Checked arithmetic has the identical problem and one
        worse property: `omni.int.multiply` and friends are
        `alwaysinline`, which ignores the cost model entirely. So the
        message was not merely discouraging inlining — it was being
        **forced into every `+`, `-` and `*` in the program**, around 130
        instructions apiece for a path that ends in `exit`.

        `_get_or_define`'s own docstring says these helpers "expand to an
        instruction and a branch". With the message inline that was not
        true, and `matrix`'s `multiply` was the proof: it carried four
        copies of the message builder, whose register pressure pushed the
        innermost loop's allocation around and left a two-byte-longer
        loop body straddling a fetch boundary.

        Out of line, the claim becomes true — the helper really is the
        `with.overflow` intrinsic, a flag test, and a `cold noreturn`
        call on the edge that never fires.
        """
        existing = self._overflow_fns.get(key)
        if existing is None:
            arity = sum(1 for part in parts if part is None)
            fn = ir.Function(
                self.module,
                ir.FunctionType(ir.VoidType(), [_I64] * arity),
                name=f"omni.overflow.{key}",
            )
            fn.linkage = self.cg.code_linkage()
            fn.attributes.add("noreturn")
            fn.attributes.add("cold")
            self._overflow_fns[key] = fn
            with self._building(fn) as builder:
                for i, arg in enumerate(fn.args):
                    arg.name = ("left", "right")[i] if arity == 2 else "value"
                render = self.cg._stringify_uint if unsigned else self.cg._stringify_int
                remaining = iter(fn.args)
                self.emit_panic(
                    builder,
                    self.cg.build_message(
                        *(
                            render(next(remaining)) if part is None else part
                            for part in parts
                        )
                    ),
                )
            existing = self._overflow_fns[key]
        return existing

    def int_arith(self, op: str) -> ir.Function:
        """`+`, `-` and `*` on two `Int`s, checked.

        Before M39 these were a bare `add`/`sub`/`mul`, so a compiled
        program wrapped silently while `omni run` — backed by a Python
        `int`, which has no range — printed a value no Omni `Int` can
        hold. Two runtimes, two different wrong answers.

        Wrapping is what C, Go, Java and release-mode Rust do, and it is
        free. It is also the one outcome that is **silently** wrong, and
        Omni already refuses every other integer overflow it can produce
        — `INT_MIN / -1`, `abs(INT_MIN)`, and a `floor` result too large
        for an Int all panic. Leaving `+`/`-`/`*` to wrap made the
        language disagree with itself: `abs(x)` panicked where `0 - x`,
        the same computation, quietly returned a negative "absolute
        value". Panicking is the completion of a rule Omni already had,
        not a new one. See docs/decisions.md ADR #45.

        The cost is a flag test and a branch that never falls through in
        a correct program — `jo`, which every predictor gets right. D9 is
        the milestone that removes it where a range is already known.
        """
        intrinsic_stem, verb = self._CHECKED_ARITH[op]

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"

            checker = self._declare(
                f"llvm.{intrinsic_stem}.with.overflow.i64",
                ir.FunctionType(ir.LiteralStructType([_I64, _I1]), [_I64, _I64]),
            )
            pair = builder.call(checker, (left, right))
            result = builder.extract_value(pair, 0)
            overflowed = builder.extract_value(pair, 1)

            fail_block = fn.append_basic_block("arith.overflow")
            ok_block = fn.append_basic_block("arith.ok")
            builder.cbranch(overflowed, fail_block, ok_block)

            builder.position_at_end(fail_block)
            builder.call(
                self._overflow_panic(
                    f"int.{verb}",
                    (
                        f"error: overflow in '{op}': ",
                        None,
                        f" {op} ",
                        None,
                        " does not fit in an Int",
                    ),
                ),
                (left, right),
            )
            builder.unreachable()

            builder.position_at_end(ok_block)
            builder.ret(result)

        return self._get_or_define(
            f"omni.int.{verb}", ir.FunctionType(_I64, [_I64, _I64]), build, inline=True
        )

    def int_arith_sized(self, op: str, bits: int, signed: bool) -> ir.Function:
        """`+`, `-`, `*` on a sized integer (`Int8`..`UInt64`), checked at
        its own width (M40).

        Before M40 a sized operation was a bare `add`/`sub`/`mul`, the one
        place Omni integer arithmetic still wrapped — and it wrapped
        *differently* from `omni run`, which held the value in a Python
        `int` with no range at all: `Int8` 100 + 50 was -106 natively and
        150 under the interpreter. This applies M39's rule at 8/16/32/64
        bits, signed and unsigned: the `{s,u}{add,sub,mul}.with.overflow`
        intrinsic computes the result and an overflow flag in one, and the
        flag test panics rather than returns a value no value of that type
        can hold. After this, no Omni integer arithmetic is unchecked."""
        stem = {"+": "add", "-": "sub", "*": "mul"}[op]
        prefix = "s" if signed else "u"
        ity = ir.IntType(bits)
        typename = f"{'Int' if signed else 'UInt'}{bits}"

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"
            checker = self._declare(
                f"llvm.{prefix}{stem}.with.overflow.i{bits}",
                ir.FunctionType(ir.LiteralStructType([ity, _I1]), [ity, ity]),
            )
            pair = builder.call(checker, (left, right))
            result = builder.extract_value(pair, 0)
            overflowed = builder.extract_value(pair, 1)

            fail_block = fn.append_basic_block("sarith.overflow")
            ok_block = fn.append_basic_block("sarith.ok")
            builder.cbranch(overflowed, fail_block, ok_block)

            builder.position_at_end(fail_block)
            if signed:
                lext, rext = builder.sext(left, _I64), builder.sext(right, _I64)
            else:
                lext, rext = builder.zext(left, _I64), builder.zext(right, _I64)
            builder.call(
                self._overflow_panic(
                    f"{typename}.{stem}",
                    (
                        f"error: overflow in '{op}': ",
                        None,
                        f" {op} ",
                        None,
                        f" does not fit in {typename}",
                    ),
                    unsigned=not signed,
                ),
                (lext, rext),
            )
            builder.unreachable()

            builder.position_at_end(ok_block)
            builder.ret(result)

        return self._get_or_define(
            f"omni.sint.{prefix}{stem}.{bits}",
            ir.FunctionType(ity, [ity, ity]),
            build,
            inline=True,
        )

    def int_divide_sized(self, op: str, bits: int, signed: bool) -> ir.Function:
        """`/` and `%` on a sized integer, checked at its own width (M40).

        The same two divisors `int_divide` refuses for a plain `Int` —
        zero, and (signed only) the type's minimum over `-1` — refused
        here at 8/16/32/64 bits. Unsigned division has no overflow, so it
        needs only the zero check."""
        symbol = "div" if op == "/" else "mod"
        prefix = "s" if signed else "u"
        ity = ir.IntType(bits)
        typename = f"{'Int' if signed else 'UInt'}{bits}"

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"
            zero_block = fn.append_basic_block("sdiv.by_zero")
            checked = fn.append_basic_block("sdiv.checked")
            builder.cbranch(
                builder.icmp_unsigned("==", right, ir.Constant(ity, 0)), zero_block, checked
            )
            builder.position_at_end(zero_block)
            self.emit_panic(
                builder, self.cg._string_constant(f"error: division by zero in '{op}'")
            )
            builder.position_at_end(checked)
            if not signed:
                builder.ret(
                    builder.udiv(left, right) if op == "/" else builder.urem(left, right)
                )
                return
            int_min = -(2 ** (bits - 1))
            overflow_block = fn.append_basic_block("sdiv.overflow")
            ok_block = fn.append_basic_block("sdiv.ok")
            builder.cbranch(
                builder.and_(
                    builder.icmp_signed("==", left, ir.Constant(ity, int_min)),
                    builder.icmp_signed("==", right, ir.Constant(ity, -1)),
                ),
                overflow_block,
                ok_block,
            )
            builder.position_at_end(overflow_block)
            if op == "%":
                builder.ret(ir.Constant(ity, 0))  # `MIN % -1` is 0, as for plain Int
            else:
                builder.call(
                    self._overflow_panic(
                        f"{typename}.{symbol}",
                        (
                            f"error: overflow in '{op}': ",
                            None,
                            f" {op} -1 does not fit in {typename}",
                        ),
                    ),
                    (builder.sext(left, _I64),),
                )
                builder.unreachable()
            builder.position_at_end(ok_block)
            builder.ret(builder.sdiv(left, right) if op == "/" else builder.srem(left, right))

        return self._get_or_define(
            f"omni.sint.{prefix}{symbol}.{bits}",
            ir.FunctionType(ity, [ity, ity]),
            build,
            inline=True,
        )

    def int_negate(self) -> ir.Function:
        """Unary `-` on an `Int`, checked.

        `-INT_MIN` is the same overflow `abs(INT_MIN)` already refuses,
        reached by a different spelling. Lowered as `0 - x` so it shares
        `int_arith`'s wording rather than inventing a second phrasing for
        the same failure.
        """

        def build(fn, builder):
            value = fn.args[0]
            value.name = "value"
            builder.ret(
                builder.call(self.int_arith("-"), (ir.Constant(_I64, 0), value))
            )

        return self._get_or_define(
            "omni.int.negate", ir.FunctionType(_I64, [_I64]), build, inline=True
        )

    #: One past the largest `Int`, exactly representable as a Float. The
    #: range test is half-open at the top and closed at the bottom for
    #: that reason: `-2**63` *is* an Int, `2**63` is not.
    _INT_MAX_AS_FLOAT = 9223372036854775808.0

    def float_to_int(self, mode: str) -> ir.Function:
        """`floor`/`ceil`/`round` — round the Float, then narrow.

        The narrowing is checked. LLVM's `fptosi` on a value out of the
        target's range produces **poison**, not a trap and not a clamped
        number, and poison propagating into an array index is precisely
        the class of bug this language exists to not have. `nan` and the
        infinities fall out of the range test on their own, because no
        comparison against `nan` is true.

        `round` is `llvm.round`, which breaks ties **away from zero** —
        C's rule and Rust's, not Python's round-half-to-even. The
        reference interpreter implements the same rule by hand rather
        than calling Python's `round`.
        """

        def build(fn, builder):
            value = fn.args[0]
            value.name = "value"
            rounded = builder.call(self.intrinsic(mode), [value], name="rounded")

            in_range = builder.and_(
                builder.fcmp_ordered(
                    ">=", rounded, ir.Constant(_F64, -self._INT_MAX_AS_FLOAT)
                ),
                builder.fcmp_ordered(
                    "<", rounded, ir.Constant(_F64, self._INT_MAX_AS_FLOAT)
                ),
            )
            fail_block = fn.append_basic_block("narrow.out_of_range")
            ok_block = fn.append_basic_block("narrow.ok")
            builder.cbranch(in_range, ok_block, fail_block)

            builder.position_at_end(fail_block)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    f"error: '{mode}' result ",
                    self.cg._stringify_float(rounded),
                    " does not fit in an Int",
                ),
            )

            builder.position_at_end(ok_block)
            builder.ret(builder.fptosi(rounded, _I64))

        return self._get_or_define(
            f"omni.float.{mode}", ir.FunctionType(_I64, [_F64]), build
        )

    def int_divide(self, op: str) -> ir.Function:
        """`/` and `%` on two `Int`s, with the two divisors that have no
        answer refused rather than trapped.

        `sdiv`/`srem` by zero, and `INT_MIN / -1`, are both **undefined
        behaviour** in LLVM — on x86 they raise SIGFPE, so before this a
        compiled Omni program died on signal 8 with no message where
        `omni run` printed `error: division by zero in '/'` and exited 1.
        A language whose pitch is that it is safer than C++ cannot ship
        the C behaviour for the most common arithmetic mistake there is.

        The cost is one compare and one not-taken branch per division,
        which is what every checked language pays and what D9 is the
        milestone to remove where the divisor is a known non-zero
        constant.
        """
        symbol = "div" if op == "/" else "mod"

        def build(fn, builder):
            left, right = fn.args
            left.name, right.name = "left", "right"

            zero_block = fn.append_basic_block("div.by_zero")
            checked = fn.append_basic_block("div.checked")
            builder.cbranch(
                builder.icmp_signed("==", right, ir.Constant(_I64, 0)),
                zero_block,
                checked,
            )

            builder.position_at_end(zero_block)
            self.emit_panic(
                builder,
                self.cg._string_constant(f"error: division by zero in '{op}'"),
            )

            builder.position_at_end(checked)
            overflow_block = fn.append_basic_block("div.overflow")
            ok_block = fn.append_basic_block("div.ok")
            builder.cbranch(
                builder.and_(
                    builder.icmp_signed(
                        "==", left, ir.Constant(_I64, -9223372036854775808)
                    ),
                    builder.icmp_signed("==", right, ir.Constant(_I64, -1)),
                ),
                overflow_block,
                ok_block,
            )

            builder.position_at_end(overflow_block)
            if op == "%":
                # `INT_MIN % -1` is **0**, and 0 is an Int. Only the
                # *quotient* overflows here; the remainder is exact, and
                # -1 divides every integer. x86's `idiv` traps anyway
                # because it computes both at once, and LLVM calls
                # `srem` undefined for the same reason — but that is a
                # statement about the instruction, not about the
                # arithmetic. Java and Go both specify 0; Rust panics,
                # which its own `checked_rem` documents as the quotient's
                # overflow leaking into an operation that did not have
                # one. The branch is already here to dodge the trap, so
                # answering costs nothing over refusing. ADR #45.
                builder.ret(ir.Constant(_I64, 0))
            else:
                builder.call(
                    self._overflow_panic(
                        f"int.{symbol}",
                        (
                            f"error: overflow in '{op}': ",
                            None,
                            f" {op} -1 is not an Int",
                        ),
                    ),
                    (left,),
                )
                builder.unreachable()

            builder.position_at_end(ok_block)
            builder.ret(
                builder.sdiv(left, right) if op == "/" else builder.srem(left, right)
            )

        return self._get_or_define(
            f"omni.int.{symbol}", ir.FunctionType(_I64, [_I64, _I64]), build, inline=True
        )

    # -- Array ordering (M34) ----------------------------------------------

    def float_sort_key(self) -> ir.Function:
        """IEEE 754 totalOrder, as a signed integer key — with every
        `nan` folded to one maximal value.

        `<` is not a total order on Float — it says nothing about `nan`
        and calls `-0.0` and `0.0` equal — so an array containing either
        has no single correct sorted form under `<`, and two
        implementations could disagree while both being right. The
        transform is the one Rust's `f64::total_cmp` uses: reinterpret
        the bits, then flip the sign bit for positives and every other
        bit for negatives, turning sign-magnitude into two's complement.

        **`nan` is deliberately handled outside totalOrder.** totalOrder
        reads a `nan`'s sign bit, and IEEE 754 leaves the sign of a `nan`
        produced by an invalid operation **unspecified**. `0.0 / 0.0` is
        a *negative* `nan` when x86 computes it and a *positive* one when
        LLVM's constant folder does — so this backend sorted the same
        array two ways depending on whether the expression was folded,
        which `stress/numerics.om` caught. One key for every `nan`, above
        every number including `inf`, makes the answer independent of a
        bit the standard does not pin down.
        """

        def build(fn, builder):
            value = fn.args[0]
            value.name = "value"
            bits = builder.bitcast(value, _I64)
            # (bits >> 63) as an arithmetic shift is 0 or -1; masking off
            # the sign bit gives 0 or 0x7fff_ffff_ffff_ffff.
            mask = builder.and_(
                builder.ashr(bits, ir.Constant(_I64, 63)),
                ir.Constant(_I64, 0x7FFFFFFFFFFFFFFF),
            )
            ordered = builder.xor(bits, mask)
            # `fcmp uno x, x` is true only for a nan.
            is_nan = builder.fcmp_unordered("uno", value, value)
            builder.ret(
                builder.select(
                    is_nan, ir.Constant(_I64, 0x7FFFFFFFFFFFFFFF), ordered
                )
            )

        return self._get_or_define(
            "omni.float.sort_key", ir.FunctionType(_I64, [_F64]), build
        )

    def _order_less(self, order: str):
        """`a < b` for one element ordering, as a callable taking a
        builder and two loaded elements."""
        if order == "int":
            return lambda b, x, y: b.icmp_signed("<", x, y)
        if order == "float":
            key = self.float_sort_key()
            return lambda b, x, y: b.icmp_signed(
                "<", b.call(key, [x]), b.call(key, [y])
            )
        # Byte order, via `strcmp`, which is what String comparison
        # already means everywhere else in this backend.
        return lambda b, x, y: b.icmp_signed(
            "<", b.call(self.cg._strcmp(), [x, y]), ir.Constant(_I32, 0)
        )

    def _element_type(self, order: str) -> ir.Type:
        return {"int": _I64, "float": _F64}.get(order, _I8_PTR)

    def array_reverse(self, elem_type: ir.Type) -> ir.Function:
        """In place, by swapping ends inward.

        No reference counting: a reversal is a permutation of the same
        elements within the same array, so every count is unchanged. That
        is worth stating, because the obvious "build a new array and
        release the old" implementation would touch every one of them.
        """

        def build(fn, builder):
            array = fn.args[0]
            array.name = "array"
            data = self.array_data(builder, array)
            low = self._alloca(builder, _I64, "low")
            high = self._alloca(builder, _I64, "high")
            builder.store(ir.Constant(_I64, 0), low)
            builder.store(
                builder.sub(self.array_len(builder, array), ir.Constant(_I64, 1)), high
            )

            cond_block = fn.append_basic_block("reverse.cond")
            body_block = fn.append_basic_block("reverse.body")
            done_block = fn.append_basic_block("reverse.done")
            builder.branch(cond_block)

            builder.position_at_end(cond_block)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(low), builder.load(high)),
                body_block,
                done_block,
            )

            builder.position_at_end(body_block)
            left_slot = builder.gep(data, [builder.load(low)], inbounds=True)
            right_slot = builder.gep(data, [builder.load(high)], inbounds=True)
            left_value = builder.load(left_slot)
            builder.store(builder.load(right_slot), left_slot)
            builder.store(left_value, right_slot)
            builder.store(builder.add(builder.load(low), ir.Constant(_I64, 1)), low)
            builder.store(builder.sub(builder.load(high), ir.Constant(_I64, 1)), high)
            builder.branch(cond_block)

            builder.position_at_end(done_block)
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.reverse.{mangle_type(elem_type)}",
            ir.FunctionType(ir.VoidType(), [self.array_ptr_type(elem_type)]),
            build,
        )

    # Introsort: quicksort, with a heapsort fallback once recursion goes
    # deeper than `2·log2(n)`, and insertion sort for short runs.
    #
    # The fallback is the whole point and is why this is not a plain
    # quicksort. Quicksort's O(n^2) worst case is not a theoretical
    # curiosity — it is reachable by an input a user can supply, and for
    # a `sort` in a standard library that is a denial-of-service surface,
    # the same argument that makes M37's regex a Thompson NFA. Introsort
    # keeps quicksort's constant factor and caps the worst case at
    # O(n log n). It is what libstdc++'s `std::sort` and Rust's
    # `sort_unstable` both ship.
    #
    # Emitted per (element type, ordering) pair, so `Array<Int>` gets a
    # sort that compares two `i64`s with one instruction rather than
    # calling through a comparator. M35's comparator version will need
    # the indirect call; this one does not, and should not pay for it.

    # -- sorting with a comparator ----------------------------------------
    #
    # **A separate, stable merge sort — the introsort above is untouched.**
    # Two reasons, and neither is implementation convenience.
    #
    # *Stability is what makes the two runtimes agree.* With a natural
    # ordering, two equal elements are indistinguishable and an unstable
    # sort is unobservable. With a *comparator*, two elements can compare
    # equal while being different values — people with the same age —
    # and then the order of those is observable. Introsort would put
    # them one way and the interpreter's sort another, and the oracle
    # that holds this project together would be comparing two correct
    # answers and calling one wrong. Any two stable sorts with the same
    # comparator produce the same permutation, so stability makes the
    # agreement structural rather than a coincidence to be tested for.
    #
    # *And it is the split Rust and Python already ship.* Rust has
    # `sort` (stable, allocates) beside `sort_unstable` (introsort, in
    # place); Python's `sorted` is stable. `sort` here stays the fast
    # unstable one and `sort_with` is the stable one, which is the same
    # bargain: O(n) scratch memory in exchange for a defined answer.
    #
    # **A comparator cannot corrupt memory, however wrong it is.** Every
    # bound in the merge below is index arithmetic over the run being
    # merged — `lo`, `mid`, `hi` are computed before any comparison and
    # never from one — so an inconsistent comparator produces a wrong
    # *order* and nothing else. That is Rust's guarantee ("may panic,
    # but will not otherwise be unsafe") rather than C++'s, where a
    # comparator that is not a strict weak ordering runs `std::sort` off
    # the end of the array.

    @staticmethod
    def _min(builder: ir.IRBuilder, a: ir.Value, b: ir.Value) -> ir.Value:
        return builder.select(builder.icmp_signed("<", a, b), a, b)

    @staticmethod
    def _move_element(
        builder: ir.IRBuilder,
        src: ir.Value,
        from_index: ir.Value,
        dst: ir.Value,
        to_index: ir.Value,
    ) -> None:
        """Copy one element between two buffers of the same element type.

        A load and a store of the **storage** type, so a value class
        moves as its bytes. No refcount changes: a sort is a
        permutation, so every element ends up referenced exactly once
        either way — the same reason the introsort's `_swap` retains
        nothing.
        """
        builder.store(
            builder.load(builder.gep(src, [from_index], inbounds=True)),
            builder.gep(dst, [to_index], inbounds=True),
        )

    def comparator_thunk_type(self) -> ir.FunctionType:
        """`i1 (i8* closure, i8* a, i8* b)` — **the one signature the
        sort ever calls.**

        This module deliberately does **not** know how a comparator's
        operands cross a call boundary, and that is the fix for a real
        bug rather than a stylistic preference.

        The first version of this sort built the comparator's signature
        here, from the element type, and bitcast the closure's code
        pointer to it. For an `Int` that is right. For a **value class**
        it is not: a value class is an *address* everywhere it is passed
        and a bare struct only where it is stored (docs/value-types.md),
        so the call passed a struct where the comparator had declared a
        pointer. A bitcast between two function-pointer types is always
        legal, so LLVM's verifier accepted it, every type-level test
        passed, and it segfaulted the moment it ran.

        **The defect was not the wrong rule; it was having a second copy
        of the rule at all.** The authority on how a value of an Omni
        type crosses a call is the OmniIR type and `_llvm_type`, which
        live in `llvm_from_ir`. So this signature is fixed and opaque —
        three pointers — and `llvm_from_ir` generates a small typed
        *thunk* with exactly this shape that unpacks the two addresses
        and calls the real comparator. The thunk's call is built from
        the OmniIR parameter types by the code that owns them, which is
        the only place that can be right, and it is an ordinary typed
        call that LLVM checks.

        What that buys: this file can no longer be wrong about a calling
        convention it does not implement, and a future element kind —
        an enum payload, a packed struct — needs no change here at all.
        """
        return ir.FunctionType(_I1, [_I8_PTR, _I8_PTR, _I8_PTR])

    def _call_comparator(
        self,
        builder: ir.IRBuilder,
        thunk: ir.Value,
        closure: ir.Value,
        left: ir.Value,
        right: ir.Value,
    ) -> ir.Value:
        """`thunk(closure, &left, &right)` — addresses, never values.

        Passing the elements *by address* is what keeps the element type
        out of this call: an `Int` and a 200-byte struct are both one
        pointer here, and the thunk is where that becomes the right
        shape. It also means a large element is never copied to be
        compared.
        """
        return builder.call(
            thunk,
            [
                closure,
                builder.bitcast(left, _I8_PTR),
                builder.bitcast(right, _I8_PTR),
            ],
        )

    def sort_merge_run(self, elem: ir.Type) -> ir.Function:
        """`merge(src, dst, lo, mid, hi, cmp)` — two sorted runs into one.

        `src[lo..mid)` and `src[mid..hi)` are already sorted; the result
        lands in `dst[lo..hi)`.

        **The tie rule is the whole of stability**: the right run's head
        is taken only when it is *strictly* less than the left's, so
        equal elements keep the order they arrived in. Reversing that
        comparison would be a sort that is still correct and no longer
        stable, and nothing but this comment and a test would notice.
        """

        def build(fn, builder):
            src, dst, lo, mid, hi, thunk, closure = fn.args
            for arg, name in zip(
                fn.args, ("src", "dst", "lo", "mid", "hi", "thunk", "cmp")
            ):
                arg.name = name
            a = self._alloca(builder, _I64, "a")
            b = self._alloca(builder, _I64, "b")
            k = self._alloca(builder, _I64, "k")
            builder.store(lo, a)
            builder.store(mid, b)
            builder.store(lo, k)

            both = fn.append_basic_block("merge.both")
            pick = fn.append_basic_block("merge.pick")
            take_left = fn.append_basic_block("merge.left")
            take_right = fn.append_basic_block("merge.right")
            step = fn.append_basic_block("merge.step")
            drain_left = fn.append_basic_block("merge.drain.left")
            drain_left_body = fn.append_basic_block("merge.drain.left.body")
            drain_right = fn.append_basic_block("merge.drain.right")
            drain_right_body = fn.append_basic_block("merge.drain.right.body")
            done = fn.append_basic_block("merge.done")
            builder.branch(both)

            builder.position_at_end(both)
            builder.cbranch(
                builder.and_(
                    builder.icmp_signed("<", builder.load(a), mid),
                    builder.icmp_signed("<", builder.load(b), hi),
                ),
                pick,
                drain_left,
            )

            builder.position_at_end(pick)
            # Both operands by address, so this comparison is the same
            # three pointers whatever the element is. The *move* below
            # copies the whole element in its storage shape.
            builder.cbranch(
                self._call_comparator(
                    builder,
                    thunk,
                    closure,
                    builder.gep(src, [builder.load(b)], inbounds=True),
                    builder.gep(src, [builder.load(a)], inbounds=True),
                ),
                take_right,
                take_left,
            )

            builder.position_at_end(take_left)
            self._move_element(builder, src, builder.load(a), dst, builder.load(k))
            builder.store(builder.add(builder.load(a), ir.Constant(_I64, 1)), a)
            builder.branch(step)

            builder.position_at_end(take_right)
            self._move_element(builder, src, builder.load(b), dst, builder.load(k))
            builder.store(builder.add(builder.load(b), ir.Constant(_I64, 1)), b)
            builder.branch(step)

            builder.position_at_end(step)
            builder.store(builder.add(builder.load(k), ir.Constant(_I64, 1)), k)
            builder.branch(both)

            builder.position_at_end(drain_left)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(a), mid),
                drain_left_body,
                drain_right,
            )

            builder.position_at_end(drain_left_body)
            self._move_element(
                builder, src, builder.load(a), dst, builder.load(k)
            )
            builder.store(builder.add(builder.load(a), ir.Constant(_I64, 1)), a)
            builder.store(builder.add(builder.load(k), ir.Constant(_I64, 1)), k)
            builder.branch(drain_left)

            builder.position_at_end(drain_right)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(b), hi),
                drain_right_body,
                done,
            )

            builder.position_at_end(drain_right_body)
            self._move_element(
                builder, src, builder.load(b), dst, builder.load(k)
            )
            builder.store(builder.add(builder.load(b), ir.Constant(_I64, 1)), b)
            builder.store(builder.add(builder.load(k), ir.Constant(_I64, 1)), k)
            builder.branch(drain_right)

            builder.position_at_end(done)
            builder.ret_void()

        return self._get_or_define(
            f"omni.sort.merge.{mangle_type(elem)}",
            ir.FunctionType(
                ir.VoidType(),
                [
                    elem.as_pointer(),
                    elem.as_pointer(),
                    _I64,
                    _I64,
                    _I64,
                    self.comparator_thunk_type().as_pointer(),
                    _I8_PTR,
                ],
            ),
            build,
        )

    def array_sort_with(self, elem: ir.Type) -> ir.Function:
        """`sort_with(arr, less)` — bottom-up stable merge sort, in place.

        Bottom-up rather than recursive: no call per subrange and no
        stack depth proportional to the input, which is the same reason
        the introsort above caps its recursion.

        Scratch is **one** buffer of `n` elements, and the passes
        alternate between it and the array's own storage, so the whole
        sort is two buffers however many passes it takes. The result is
        copied back only when the last pass left it in the scratch.

        Keyed on the **element type** rather than on a named ordering:
        `sort` needs one of three orderings it knows how to emit inline,
        and this one needs nothing but the element's size and the
        closure, so it works for a class or an enum as readily as for an
        `Int`.
        """
        merge = self.sort_merge_run(elem)

        def build(fn, builder):
            array, thunk, closure = fn.args
            array.name, thunk.name, closure.name = "array", "thunk", "cmp"
            length = self.array_len(builder, array)
            done = fn.append_basic_block("sw.done")
            work = fn.append_basic_block("sw.work")
            builder.cbranch(
                builder.icmp_signed("<", length, ir.Constant(_I64, 2)), done, work
            )

            builder.position_at_end(work)
            data = self.array_data(builder, array)
            span = builder.mul(length, self._sizeof(builder, elem))
            scratch_bytes = builder.call(self.cg._malloc(), [span])
            scratch = builder.bitcast(scratch_bytes, elem.as_pointer())

            source = self._alloca(builder, elem.as_pointer(), "source")
            target = self._alloca(builder, elem.as_pointer(), "target")
            width = self._alloca(builder, _I64, "width")
            builder.store(data, source)
            builder.store(scratch, target)
            builder.store(ir.Constant(_I64, 1), width)

            passes = fn.append_basic_block("sw.pass")
            runs = fn.append_basic_block("sw.runs")
            run_body = fn.append_basic_block("sw.run")
            pass_done = fn.append_basic_block("sw.pass.done")
            settle = fn.append_basic_block("sw.settle")
            copy_back = fn.append_basic_block("sw.copyback")
            reclaim = fn.append_basic_block("sw.free")
            builder.branch(passes)

            builder.position_at_end(passes)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(width), length), runs, settle
            )

            builder.position_at_end(runs)
            cursor = self._alloca(builder, _I64, "cursor")
            builder.store(ir.Constant(_I64, 0), cursor)
            builder.branch(run_body)

            builder.position_at_end(run_body)
            at = builder.load(cursor)
            keep_going = fn.append_basic_block("sw.run.body")
            builder.cbranch(
                builder.icmp_signed("<", at, length), keep_going, pass_done
            )

            builder.position_at_end(keep_going)
            step = builder.load(width)
            double = builder.mul(step, ir.Constant(_I64, 2))
            # **Every bound here is computed before any comparison.** An
            # inconsistent comparator can therefore reorder elements
            # wrongly and can never move an index out of the run.
            middle = self._min(builder, builder.add(at, step), length)
            end = self._min(builder, builder.add(at, double), length)
            builder.call(
                merge,
                [
                    builder.load(source),
                    builder.load(target),
                    at,
                    middle,
                    end,
                    thunk,
                    closure,
                ],
            )
            builder.store(builder.add(at, double), cursor)
            builder.branch(run_body)

            builder.position_at_end(pass_done)
            held = builder.load(source)
            builder.store(builder.load(target), source)
            builder.store(held, target)
            builder.store(
                builder.mul(builder.load(width), ir.Constant(_I64, 2)), width
            )
            builder.branch(passes)

            builder.position_at_end(settle)
            builder.cbranch(
                builder.icmp_unsigned(
                    "!=",
                    builder.bitcast(builder.load(source), _I8_PTR),
                    builder.bitcast(data, _I8_PTR),
                ),
                copy_back,
                reclaim,
            )

            builder.position_at_end(copy_back)
            builder.call(
                self.cg._memcpy(),
                [
                    builder.bitcast(data, _I8_PTR),
                    builder.bitcast(builder.load(source), _I8_PTR),
                    span,
                ],
            )
            builder.branch(reclaim)

            builder.position_at_end(reclaim)
            # The scratch is plain storage, not an ARC object: the sort
            # is a permutation, so no element's refcount changed and
            # nothing in here owns anything.
            builder.call(self.cg._free(), [scratch_bytes])
            builder.branch(done)

            builder.position_at_end(done)
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.sort_with.{mangle_type(elem)}",
            ir.FunctionType(
                ir.VoidType(),
                [
                    self.array_ptr_type(elem),
                    self.comparator_thunk_type().as_pointer(),
                    _I8_PTR,
                ],
            ),
            build,
        )

    def _sort_helper(self, order: str, suffix: str, extra: list, build) -> ir.Function:
        elem = self._element_type(order)
        return self._get_or_define(
            f"omni.sort.{suffix}.{order}",
            ir.FunctionType(ir.VoidType(), [elem.as_pointer()] + extra),
            build,
        )

    def _swap(self, builder: ir.IRBuilder, data: ir.Value, i: ir.Value, j: ir.Value) -> None:
        left_slot = builder.gep(data, [i], inbounds=True)
        right_slot = builder.gep(data, [j], inbounds=True)
        held = builder.load(left_slot)
        builder.store(builder.load(right_slot), left_slot)
        builder.store(held, right_slot)

    def sort_insertion(self, order: str) -> ir.Function:
        """`insertion(data, low, high)` — inclusive bounds.

        Used for runs of 16 or fewer, where its lack of overhead beats
        quicksort's partitioning. libstdc++ and Rust both do the same;
        the threshold is theirs.
        """
        less = self._order_less(order)

        def build(fn, builder):
            data, low, high = fn.args
            data.name, low.name, high.name = "data", "low", "high"
            i = self._alloca(builder, _I64, "i")
            j = self._alloca(builder, _I64, "j")
            builder.store(builder.add(low, ir.Constant(_I64, 1)), i)

            outer_cond = fn.append_basic_block("ins.outer")
            outer_body = fn.append_basic_block("ins.outer.body")
            inner_cond = fn.append_basic_block("ins.inner")
            inner_body = fn.append_basic_block("ins.inner.body")
            outer_next = fn.append_basic_block("ins.next")
            done = fn.append_basic_block("ins.done")

            builder.branch(outer_cond)
            builder.position_at_end(outer_cond)
            builder.cbranch(
                builder.icmp_signed("<=", builder.load(i), high), outer_body, done
            )

            builder.position_at_end(outer_body)
            builder.store(builder.load(i), j)
            builder.branch(inner_cond)

            builder.position_at_end(inner_cond)
            position = builder.load(j)
            # `j > low && data[j] < data[j-1]`, short-circuited: the
            # second test reads `data[j-1]`, which only exists once the
            # first holds.
            in_range = builder.icmp_signed(">", position, low)
            guard = fn.append_basic_block("ins.inner.guard")
            builder.cbranch(in_range, guard, outer_next)

            builder.position_at_end(guard)
            previous = builder.sub(position, ir.Constant(_I64, 1))
            builder.cbranch(
                less(
                    builder,
                    builder.load(builder.gep(data, [position], inbounds=True)),
                    builder.load(builder.gep(data, [previous], inbounds=True)),
                ),
                inner_body,
                outer_next,
            )

            builder.position_at_end(inner_body)
            self._swap(builder, data, position, previous)
            builder.store(previous, j)
            builder.branch(inner_cond)

            builder.position_at_end(outer_next)
            builder.store(builder.add(builder.load(i), ir.Constant(_I64, 1)), i)
            builder.branch(outer_cond)

            builder.position_at_end(done)
            builder.ret_void()

        return self._sort_helper(order, "insertion", [_I64, _I64], build)

    def sort_sift_down(self, order: str) -> ir.Function:
        """One step of heapsort: push `root` down until the max-heap
        property holds again, over `data[low .. low+count-1]`."""
        less = self._order_less(order)

        def build(fn, builder):
            data, low, root_arg, count = fn.args
            data.name, low.name, root_arg.name, count.name = "data", "low", "root", "count"
            root = self._alloca(builder, _I64, "r")
            builder.store(root_arg, root)

            cond_block = fn.append_basic_block("sift.cond")
            body_block = fn.append_basic_block("sift.body")
            right_block = fn.append_basic_block("sift.right")
            check_block = fn.append_basic_block("sift.check")
            swap_block = fn.append_basic_block("sift.swap")
            done = fn.append_basic_block("sift.done")
            largest = self._alloca(builder, _I64, "largest")

            builder.branch(cond_block)
            builder.position_at_end(cond_block)
            current = builder.load(root)
            child = builder.add(builder.mul(current, ir.Constant(_I64, 2)), ir.Constant(_I64, 1))
            builder.cbranch(builder.icmp_signed("<", child, count), body_block, done)

            builder.position_at_end(body_block)
            builder.store(current, largest)
            # left child
            self._take_larger(builder, data, low, largest, child, less)
            builder.branch(right_block)

            builder.position_at_end(right_block)
            sibling = builder.add(child, ir.Constant(_I64, 1))
            has_right = fn.append_basic_block("sift.has_right")
            builder.cbranch(
                builder.icmp_signed("<", sibling, count), has_right, check_block
            )
            builder.position_at_end(has_right)
            self._take_larger(builder, data, low, largest, sibling, less)
            builder.branch(check_block)

            builder.position_at_end(check_block)
            winner = builder.load(largest)
            builder.cbranch(
                builder.icmp_signed("==", winner, builder.load(root)), done, swap_block
            )

            builder.position_at_end(swap_block)
            self._swap(
                builder,
                data,
                builder.add(low, builder.load(root)),
                builder.add(low, winner),
            )
            builder.store(winner, root)
            builder.branch(cond_block)

            builder.position_at_end(done)
            builder.ret_void()

        return self._sort_helper(order, "sift", [_I64, _I64, _I64], build)

    @staticmethod
    def _take_larger(builder, data, low, largest, candidate, less) -> None:
        """`if data[low+largest] < data[low+candidate] { largest = candidate }`."""
        current = builder.load(
            builder.gep(data, [builder.add(low, builder.load(largest))], inbounds=True)
        )
        other = builder.load(
            builder.gep(data, [builder.add(low, candidate)], inbounds=True)
        )
        builder.store(
            builder.select(less(builder, current, other), candidate, builder.load(largest)),
            largest,
        )

    def sort_heap(self, order: str) -> ir.Function:
        """Heapsort over `data[low .. high]`, inclusive — introsort's
        guaranteed-O(n log n) fallback."""
        sift = self.sort_sift_down(order)

        def build(fn, builder):
            data, low, high = fn.args
            data.name, low.name, high.name = "data", "low", "high"
            count = builder.add(builder.sub(high, low), ir.Constant(_I64, 1))
            cursor = self._alloca(builder, _I64, "i")

            # Build the heap: sift every internal node, bottom up.
            builder.store(
                builder.sub(
                    builder.sdiv(count, ir.Constant(_I64, 2)), ir.Constant(_I64, 1)
                ),
                cursor,
            )
            build_cond = fn.append_basic_block("heap.build")
            build_body = fn.append_basic_block("heap.build.body")
            drain_init = fn.append_basic_block("heap.drain.init")
            builder.branch(build_cond)

            builder.position_at_end(build_cond)
            builder.cbranch(
                builder.icmp_signed(">=", builder.load(cursor), ir.Constant(_I64, 0)),
                build_body,
                drain_init,
            )
            builder.position_at_end(build_body)
            builder.call(sift, [data, low, builder.load(cursor), count])
            builder.store(builder.sub(builder.load(cursor), ir.Constant(_I64, 1)), cursor)
            builder.branch(build_cond)

            # Drain: swap the max to the end, shrink, sift.
            builder.position_at_end(drain_init)
            builder.store(builder.sub(count, ir.Constant(_I64, 1)), cursor)
            drain_cond = fn.append_basic_block("heap.drain")
            drain_body = fn.append_basic_block("heap.drain.body")
            done = fn.append_basic_block("heap.done")
            builder.branch(drain_cond)

            builder.position_at_end(drain_cond)
            builder.cbranch(
                builder.icmp_signed(">", builder.load(cursor), ir.Constant(_I64, 0)),
                drain_body,
                done,
            )
            builder.position_at_end(drain_body)
            end = builder.load(cursor)
            self._swap(builder, data, low, builder.add(low, end))
            builder.call(sift, [data, low, ir.Constant(_I64, 0), end])
            builder.store(builder.sub(end, ir.Constant(_I64, 1)), cursor)
            builder.branch(drain_cond)

            builder.position_at_end(done)
            builder.ret_void()

        return self._sort_helper(order, "heap", [_I64, _I64], build)

    #: Runs at or below this length go to insertion sort instead of being
    #: partitioned further — libstdc++'s threshold.
    _SORT_INSERTION_THRESHOLD = 16

    def sort_intro(self, order: str) -> ir.Function:
        """`intro(data, low, high, depth)` — quicksort with a
        median-of-three pivot, falling back to heapsort at `depth == 0`.

        Recursion is on the *smaller* side only; the larger side is
        looped on in place. That caps stack depth at O(log n) regardless
        of how the partitions fall, which matters because the fallback
        bounds comparisons but not frames.
        """
        less = self._order_less(order)
        insertion = self.sort_insertion(order)
        heap = self.sort_heap(order)
        elem = self._element_type(order)

        def build(fn, builder):
            data, low_arg, high_arg, depth_arg = fn.args
            data.name = "data"
            low = self._alloca(builder, _I64, "low")
            high = self._alloca(builder, _I64, "high")
            depth = self._alloca(builder, _I64, "depth")
            builder.store(low_arg, low)
            builder.store(high_arg, high)
            builder.store(depth_arg, depth)

            loop = fn.append_basic_block("intro.loop")
            small = fn.append_basic_block("intro.small")
            not_small = fn.append_basic_block("intro.not_small")
            deep = fn.append_basic_block("intro.deep")
            partition = fn.append_basic_block("intro.partition")
            done = fn.append_basic_block("intro.done")
            builder.branch(loop)

            builder.position_at_end(loop)
            span = builder.sub(builder.load(high), builder.load(low))
            builder.cbranch(
                builder.icmp_signed(
                    "<", span, ir.Constant(_I64, self._SORT_INSERTION_THRESHOLD)
                ),
                small,
                not_small,
            )

            builder.position_at_end(small)
            builder.call(insertion, [data, builder.load(low), builder.load(high)])
            builder.branch(done)

            builder.position_at_end(not_small)
            builder.cbranch(
                builder.icmp_signed("<=", builder.load(depth), ir.Constant(_I64, 0)),
                deep,
                partition,
            )

            builder.position_at_end(deep)
            builder.call(heap, [data, builder.load(low), builder.load(high)])
            builder.branch(done)

            builder.position_at_end(partition)
            builder.store(builder.sub(builder.load(depth), ir.Constant(_I64, 1)), depth)
            pivot = self._median_of_three(fn, builder, data, low, high, less, elem)

            # Hoare-style partition into [low..store) and [store..high].
            i = self._alloca(builder, _I64, "i")
            store = self._alloca(builder, _I64, "store")
            builder.store(builder.load(low), i)
            builder.store(builder.load(low), store)

            scan_cond = fn.append_basic_block("intro.scan")
            scan_body = fn.append_basic_block("intro.scan.body")
            scan_take = fn.append_basic_block("intro.scan.take")
            scan_step = fn.append_basic_block("intro.scan.step")
            scan_done = fn.append_basic_block("intro.scan.done")
            builder.branch(scan_cond)

            builder.position_at_end(scan_cond)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(i), builder.load(high)),
                scan_body,
                scan_done,
            )

            builder.position_at_end(scan_body)
            here = builder.load(i)
            builder.cbranch(
                less(builder, builder.load(builder.gep(data, [here], inbounds=True)), pivot),
                scan_take,
                scan_step,
            )

            # Smaller than the pivot: move it into the left half.
            builder.position_at_end(scan_take)
            self._swap(builder, data, here, builder.load(store))
            builder.store(builder.add(builder.load(store), ir.Constant(_I64, 1)), store)
            builder.branch(scan_step)

            builder.position_at_end(scan_step)
            builder.store(builder.add(builder.load(i), ir.Constant(_I64, 1)), i)
            builder.branch(scan_cond)

            builder.position_at_end(scan_done)
            # The pivot was parked at `high`; put it between the halves.
            self._swap(builder, data, builder.load(store), builder.load(high))
            split = builder.load(store)

            # Recurse into the smaller half, loop on the larger.
            left_span = builder.sub(split, builder.load(low))
            right_span = builder.sub(builder.load(high), split)
            left_smaller = fn.append_basic_block("intro.left_smaller")
            right_smaller = fn.append_basic_block("intro.right_smaller")
            builder.cbranch(
                builder.icmp_signed("<", left_span, right_span),
                left_smaller,
                right_smaller,
            )

            builder.position_at_end(left_smaller)
            builder.call(
                fn,
                [
                    data,
                    builder.load(low),
                    builder.sub(split, ir.Constant(_I64, 1)),
                    builder.load(depth),
                ],
            )
            builder.store(builder.add(split, ir.Constant(_I64, 1)), low)
            builder.branch(loop)

            builder.position_at_end(right_smaller)
            builder.call(
                fn,
                [
                    data,
                    builder.add(split, ir.Constant(_I64, 1)),
                    builder.load(high),
                    builder.load(depth),
                ],
            )
            builder.store(builder.sub(split, ir.Constant(_I64, 1)), high)
            builder.branch(loop)

            builder.position_at_end(done)
            builder.ret_void()

        return self._sort_helper(order, "intro", [_I64, _I64, _I64], build)

    def _median_of_three(self, fn, builder, data, low, high, less, elem) -> ir.Value:
        """Sorts `data[low]`, `data[mid]`, `data[high]` between
        themselves and parks the median at `high` as the pivot.

        Median-of-three is what turns an already-sorted input — the
        commonest real one — from quicksort's worst case into its best.
        """
        first = builder.load(low)
        last = builder.load(high)
        middle = builder.add(
            first, builder.sdiv(builder.sub(last, first), ir.Constant(_I64, 2))
        )
        for left, right in ((first, middle), (middle, last), (first, middle)):
            swap_block = fn.append_basic_block("median.swap")
            after = fn.append_basic_block("median.after")
            builder.cbranch(
                less(
                    builder,
                    builder.load(builder.gep(data, [right], inbounds=True)),
                    builder.load(builder.gep(data, [left], inbounds=True)),
                ),
                swap_block,
                after,
            )
            builder.position_at_end(swap_block)
            self._swap(builder, data, left, right)
            builder.branch(after)
            builder.position_at_end(after)
        # `data[middle]` is now the median; park it at `high`.
        self._swap(builder, data, middle, last)
        return builder.load(builder.gep(data, [last], inbounds=True))

    def array_sort(self, order: str) -> ir.Function:
        """`sort(arr)` — the entry point: compute the depth limit, then
        introsort. Arrays of 0 or 1 elements are already sorted."""
        intro = self.sort_intro(order)
        elem = self._element_type(order)

        def build(fn, builder):
            array = fn.args[0]
            array.name = "array"
            length = self.array_len(builder, array)
            done = fn.append_basic_block("sort.done")
            work = fn.append_basic_block("sort.work")
            builder.cbranch(
                builder.icmp_signed("<", length, ir.Constant(_I64, 2)), done, work
            )

            builder.position_at_end(work)
            # depth limit = 2 * floor(log2(length)), the introsort
            # constant. `log2` is the position of the highest set bit,
            # which `ctlz` gives directly.
            leading = builder.call(
                self._ctlz(), [length, ir.Constant(_I1, 1)], name="lz"
            )
            log2 = builder.sub(ir.Constant(_I64, 63), leading)
            builder.call(
                intro,
                [
                    self.array_data(builder, array),
                    ir.Constant(_I64, 0),
                    builder.sub(length, ir.Constant(_I64, 1)),
                    builder.mul(log2, ir.Constant(_I64, 2)),
                ],
            )
            builder.branch(done)

            builder.position_at_end(done)
            builder.ret_void()

        return self._get_or_define(
            f"omni.array.sort.{order}",
            ir.FunctionType(ir.VoidType(), [self.array_ptr_type(elem)]),
            build,
        )

    def _ctlz(self) -> ir.Function:
        return self._declare("llvm.ctlz.i64", ir.FunctionType(_I64, [_I64, _I1]))

    # -- M38: file I/O ----------------------------------------------------
    #
    # POSIX `open`/`read`/`write`/`close`, not `fopen`/`fread` — the same
    # choice `panic` made for the same reason: a FILE* means touching a
    # platform global (`__stderrp` on macOS, `stderr` on glibc) and the
    # descriptor calls need no such thing. The error text is
    # `strerror(errno)`, which is exactly the string Python's
    # `OSError.strerror` carries, so `omni run` and a compiled binary
    # report an unreadable file with the same words.

    #: `O_RDONLY`; and the flags `write_file` opens with —
    #: `O_WRONLY|O_CREAT|O_TRUNC`. These three have the same values on
    #: every platform Omni targets (0x001/0x200/0x400 on Darwin and BSD,
    #: 0x001/0x040/0x200 on Linux — and *those differ*, so they are
    #: resolved from the host's own `os` module rather than hardcoded).
    @staticmethod
    def _open_flags() -> tuple[int, int]:
        import os

        # Windows opens files in text mode unless told otherwise, which
        # rewrites newlines and stops at a Ctrl-Z byte.
        binary = getattr(os, "O_BINARY", 0)
        return os.O_RDONLY | binary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | binary

    def _libc_errno(self) -> ir.Function:
        """The platform's `int *errno(void)` thunk. `errno` is a macro in
        C, so there is no symbol by that name to declare — the real one
        is `__error` on Darwin, `_errno` on Windows and
        `__errno_location` on glibc/musl. The
        host is the target (`cmd_build` shells out to the host's own
        `cc`), so picking by `sys.platform` here is picking for the
        target."""
        import sys

        name = {"darwin": "__error", "win32": "_errno"}.get(sys.platform, "__errno_location")
        return self._declare(name, ir.FunctionType(_I32.as_pointer(), []))

    def strerror_now(self, builder: ir.IRBuilder) -> ir.Value:
        """`strerror(errno)` as a fresh +1 Omni String. Copied out of
        libc's static buffer rather than pointed at: the buffer is
        overwritten by the next failing call, and an Omni String must
        outlive that."""
        errno = builder.load(builder.call(self._libc_errno(), []))
        text = builder.call(
            self._declare("strerror", ir.FunctionType(_I8_PTR, [_I32])), [errno]
        )
        length = builder.call(self.cg._strlen(), [text])
        buf = self.string_alloc(builder, builder.add(length, ir.Constant(_I64, 1)))
        builder.call(self.cg._strcpy(), [buf, text])
        return buf

    def _open(self) -> ir.Function:
        # Variadic in C (`open(path, flags, ...)`), but the mode argument
        # is only read when O_CREAT is set, and both call sites pass it.
        return self._declare("_open" if IS_WINDOWS else "open", ir.FunctionType(_I32, [_I8_PTR, _I32, _I32]))

    def _close(self) -> ir.Function:
        return self._declare("_close" if IS_WINDOWS else "close", ir.FunctionType(_I32, [_I32]))

    def _read(self) -> ir.Function:
        if IS_WINDOWS:
            return self.windows_io("_read")
        return self._declare("read", ir.FunctionType(_I64, [_I32, _I8_PTR, _I64]))

    def _lseek(self) -> ir.Function:
        # Windows' plain `lseek` takes and returns a 32-bit offset.
        name = "_lseeki64" if IS_WINDOWS else "lseek"
        return self._declare(name, ir.FunctionType(_I64, [_I32, _I64, _I32]))

    def windows_io(self, name: str) -> ir.Function:
        """POSIX `read`/`write` in terms of Windows' `_read`/`_write`.

        The Windows pair count in 32 bits: declared with the POSIX
        signature, a failing call's -1 comes back as 4294967295 and
        reads as success. This loops over chunks that fit, and returns
        the bytes transferred, or -1 if nothing was.
        """

        def build(fn, builder):
            fd, buf, count = fn.args
            crt = self._declare(name, ir.FunctionType(_I32, [_I32, _I8_PTR, _I32]))
            entry = builder.block
            loop = fn.append_basic_block("io.loop")
            call = fn.append_basic_block("io.call")
            more = fn.append_basic_block("io.more")
            stop = fn.append_basic_block("io.stop")
            done = fn.append_basic_block("io.done")
            zero, limit = ir.Constant(_I64, 0), ir.Constant(_I64, 1 << 30)
            builder.branch(loop)

            builder.position_at_end(loop)
            total = builder.phi(_I64, name="total")
            total.add_incoming(zero, entry)
            left = builder.sub(count, total)
            builder.cbranch(builder.icmp_signed(">", left, zero), call, done)

            builder.position_at_end(call)
            chunk = builder.select(builder.icmp_signed("<", left, limit), left, limit)
            got = builder.sext(
                builder.call(
                    crt, [fd, builder.gep(buf, [total], inbounds=True), builder.trunc(chunk, _I32)]
                ),
                _I64,
            )
            builder.cbranch(builder.icmp_signed(">", got, zero), more, stop)

            builder.position_at_end(more)
            total.add_incoming(builder.add(total, got), more)
            builder.branch(loop)

            # 0 is end of file and negative is an error; either way,
            # anything already transferred is the answer.
            builder.position_at_end(stop)
            nothing_yet = builder.icmp_signed("==", total, zero)
            builder.ret(builder.select(nothing_yet, got, total))

            builder.position_at_end(done)
            builder.ret(total)

        return self._get_or_define(
            f"omni.io{name}", ir.FunctionType(_I64, [_I32, _I8_PTR, _I64]), build
        )

    def emit_windows_startup(self, builder: ir.IRBuilder) -> None:
        """Make a Windows process treat text the way every other platform
        already does, first thing in `main`.

        Bare newlines on stdin, stdout and stderr, UTF-8 file names, and
        a console that reads the program's UTF-8 as UTF-8 — without the
        last, `println("é")` prints two wrong characters.

        **stdin is in the list, and was not.** Left in text mode it
        swallows every `\r`, so a program reading `a\r\nbb\r\n` from a
        pipe saw two bytes fewer than `omni run` did and `read_all`
        answered 7 where the interpreter said 9. The first Windows CI
        run caught it. Input and output are the same rule: a compiled
        program moves the bytes it was given.
        """
        import os

        i32 = lambda value: ir.Constant(_I32, value)  # noqa: E731
        setmode = self._declare("_setmode", ir.FunctionType(_I32, [_I32, _I32]))
        for fd in (0, 1, 2):
            builder.call(setmode, [i32(fd), i32(os.O_BINARY)])
        setlocale = self._declare("setlocale", ir.FunctionType(_I8_PTR, [_I32, _I8_PTR]))
        lc_ctype = i32(2)
        text = ir.Constant(ir.ArrayType(_I8, 7), bytearray(b".UTF-8\0"))
        utf8 = ir.GlobalVariable(self.module, text.type, name="omni.utf8_locale")
        utf8.linkage, utf8.global_constant, utf8.initializer = "internal", True, text
        builder.call(setlocale, [lc_ctype, builder.bitcast(utf8, _I8_PTR)])
        set_console_cp = self._declare("SetConsoleOutputCP", ir.FunctionType(_I32, [_I32]))
        builder.call(set_console_cp, [i32(65001)])

    # -- standard input ---------------------------------------------------
    #
    # **`read(2)` on descriptor 0 with our own buffer, not `getline`.**
    # `getline` would be a dozen lines instead of a hundred, and it is
    # the wrong dozen: it needs a `FILE*`, which means touching a
    # platform global (`__stdinp` on Darwin, `stdin` on glibc) and
    # mixing stdio's buffer with the descriptor reads the rest of this
    # file does. The comment above `_open_flags` already records that
    # choice for output; this is the same choice for input.
    #
    # One syscall per 64 KiB rather than one per line is the whole point
    # of the buffer: a line reader that calls `read(2)` per byte is
    # correct and unusably slow, which is why every stdio in existence
    # buffers here.

    #: Bytes per `read(2)`. Mirrors `builtins.STDIN_BUFFER_BYTES`, which
    #: the interpreter does not need (Python buffers for it) but which is
    #: asserted equal by a test so the two cannot drift.
    STDIN_BUFFER_BYTES = 65536

    def _stdin_state(self) -> tuple[ir.GlobalVariable, ir.GlobalVariable, ir.GlobalVariable]:
        """The buffer, how many bytes are in it, and how far we have read.

        Module globals rather than a struct passed around: there is
        exactly one standard input, and a reader that took its state as
        an argument would let a caller invent a second one.
        """
        if self._stdin_globals is None:
            buffer_ty = ir.ArrayType(_I8, self.STDIN_BUFFER_BYTES)
            buf = self.runtime_state_global(
                "omni.stdin.buffer", buffer_ty, ir.Constant(buffer_ty, None)
            )
            filled = self.runtime_state_global(
                "omni.stdin.filled", _I64, ir.Constant(_I64, 0)
            )
            cursor = self.runtime_state_global(
                "omni.stdin.cursor", _I64, ir.Constant(_I64, 0)
            )
            self._stdin_globals = (buf, filled, cursor)
        return self._stdin_globals

    def _stdin_buffer_start(self, builder: ir.IRBuilder) -> ir.Value:
        buf, _, _ = self._stdin_state()
        return builder.gep(
            buf, [ir.Constant(_I64, 0), ir.Constant(_I64, 0)], inbounds=True
        )

    def _stdin_refill(self) -> ir.Function:
        """Bytes available, refilling from descriptor 0 when empty.

        Returns 0 only at end of input. A short read is not end of
        input — a pipe hands over what it has — so only a 0 from
        `read(2)` ends the stream, and a negative return (a real I/O
        error) is reported the same way, because a reader that cannot
        read has nothing further to hand back and `read_line` has no
        `Err` to put it in.
        """

        def build(fn, builder):
            _, filled, cursor = self._stdin_state()
            available = builder.sub(builder.load(filled), builder.load(cursor))
            have = fn.append_basic_block("stdin.have")
            refill = fn.append_basic_block("stdin.refill")
            builder.cbranch(
                builder.icmp_signed(">", available, ir.Constant(_I64, 0)), have, refill
            )

            builder.position_at_end(have)
            builder.ret(available)

            builder.position_at_end(refill)
            got = builder.call(
                self._read(),
                [
                    ir.Constant(_I32, 0),
                    self._stdin_buffer_start(builder),
                    ir.Constant(_I64, self.STDIN_BUFFER_BYTES),
                ],
            )
            empty = builder.append_basic_block("stdin.empty")
            refilled = builder.append_basic_block("stdin.refilled")
            builder.cbranch(
                builder.icmp_signed("<=", got, ir.Constant(_I64, 0)), empty, refilled
            )

            builder.position_at_end(empty)
            builder.store(ir.Constant(_I64, 0), filled)
            builder.store(ir.Constant(_I64, 0), cursor)
            builder.ret(ir.Constant(_I64, 0))

            builder.position_at_end(refilled)
            builder.store(got, filled)
            builder.store(ir.Constant(_I64, 0), cursor)
            builder.ret(got)

        return self._get_or_define(
            "omni.stdin.refill", ir.FunctionType(_I64, []), build
        )

    def _append_bytes(self) -> ir.Function:
        """`omni.string.append_bytes(acc, ptr, n)` -> a +1 String.

        `acc` may be null, meaning "nothing accumulated yet", and is
        **consumed** either way. Separate from `string_append` because
        that one takes two Strings and what arrives here is a range of
        raw bytes inside a buffer that is about to be overwritten.

        Grows geometrically, for ADR #73's reason: a line longer than
        one buffer would otherwise copy the whole accumulator per
        refill.
        """

        def build(fn, builder):
            acc, source, count = fn.args
            acc.name, source.name, count.name = "acc", "source", "count"
            fresh = fn.append_basic_block("ab.fresh")
            extend = fn.append_basic_block("ab.extend")
            builder.cbranch(self._is_null(builder, acc), fresh, extend)

            builder.position_at_end(fresh)
            first = self.string_alloc(
                builder, builder.add(count, ir.Constant(_I64, 1)), known_length=count
            )
            builder.call(self.cg._memcpy(), [first, source, count])
            builder.store(
                ir.Constant(_I8, 0), builder.gep(first, [count], inbounds=True)
            )
            builder.ret(first)

            builder.position_at_end(extend)
            held = self.string_length(builder, acc)
            total = builder.add(held, count)
            needed = builder.add(total, ir.Constant(_I64, 1))
            capacity = self.string_capacity(builder, acc)
            strong = builder.load_atomic(
                self._field(builder, self._header_of(builder, acc), 0), "acquire", 4
            )
            in_place = fn.append_basic_block("ab.in_place")
            reallocate = fn.append_basic_block("ab.realloc")
            builder.cbranch(
                builder.and_(
                    builder.icmp_unsigned("==", strong, ir.Constant(_I32, 1)),
                    builder.icmp_signed(">=", capacity, needed),
                ),
                in_place,
                reallocate,
            )

            builder.position_at_end(in_place)
            builder.call(
                self.cg._memcpy(),
                [builder.gep(acc, [held], inbounds=True), source, count],
            )
            builder.store(
                ir.Constant(_I8, 0), builder.gep(acc, [total], inbounds=True)
            )
            builder.store(
                total,
                builder.gep(
                    builder.bitcast(acc, _I64.as_pointer()), [ir.Constant(_I64, -3)]
                ),
            )
            builder.ret(acc)

            builder.position_at_end(reallocate)
            doubled = builder.add(
                builder.mul(held, ir.Constant(_I64, 2)), ir.Constant(_I64, 1)
            )
            request = builder.select(
                builder.icmp_signed(">", doubled, needed), doubled, needed
            )
            grown = self.string_alloc(builder, request, known_length=total)
            builder.call(self.cg._memcpy(), [grown, acc, held])
            builder.call(
                self.cg._memcpy(),
                [builder.gep(grown, [held], inbounds=True), source, count],
            )
            builder.store(
                ir.Constant(_I8, 0), builder.gep(grown, [total], inbounds=True)
            )
            builder.call(self.release(), [acc])
            builder.ret(grown)

        return self._get_or_define(
            "omni.string.append_bytes",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR, _I64]),
            build,
        )

    def stdin_read_line(self) -> ir.Function:
        """`omni.stdin.read_line()` -> a +1 String, or null at end of input.

        Scans the buffer for `\n`, accumulating across refills so a line
        longer than the buffer is still one String. The terminator is
        **not** included — and a `\r` immediately before it is dropped
        too, so a CRLF file read on a Unix host does not hand back a
        stray carriage return that then fails every comparison.

        A final line with no terminator is returned; only "end of input
        with nothing accumulated" is null.
        """

        def build(fn, builder):
            _, filled, cursor = self._stdin_state()
            acc = self._alloca(builder, _I8_PTR, "acc")
            builder.store(ir.Constant(_I8_PTR, None), acc)

            top = fn.append_basic_block("line.top")
            scan = fn.append_basic_block("line.scan")
            tail = fn.append_basic_block("line.tail")
            exhausted = fn.append_basic_block("line.exhausted")
            found = fn.append_basic_block("line.found")
            builder.branch(top)

            builder.position_at_end(top)
            available = builder.call(self._stdin_refill(), [])
            builder.cbranch(
                builder.icmp_signed("==", available, ir.Constant(_I64, 0)),
                exhausted,
                scan,
            )

            # `memchr` rather than a byte loop: it is vectorised in every
            # libc, and this is the one hot path of reading input.
            builder.position_at_end(scan)
            start = builder.gep(
                self._stdin_buffer_start(builder), [builder.load(cursor)], inbounds=True
            )
            hit = builder.call(
                self._memchr(), [start, ir.Constant(_I32, 10), available]
            )
            builder.cbranch(self._is_null(builder, hit), tail, found)

            # No newline in what is buffered: take all of it and refill.
            # A line longer than the buffer therefore costs one append
            # per 64 KiB, and `_append_bytes` grows geometrically, so a
            # very long line is still linear overall.
            builder.position_at_end(tail)
            builder.store(
                builder.call(
                    self._append_bytes(), [builder.load(acc), start, available]
                ),
                acc,
            )
            builder.store(builder.load(filled), cursor)
            builder.branch(top)

            builder.position_at_end(found)
            # Bytes up to but not including the newline, less a trailing
            # `\r` if one is there.
            span = builder.ptrtoint(hit, _I64)
            span = builder.sub(span, builder.ptrtoint(start, _I64))
            trimmed = self._drop_trailing_cr(builder, start, span)
            builder.store(
                builder.call(
                    self._append_bytes(), [builder.load(acc), start, trimmed]
                ),
                acc,
            )
            builder.store(
                builder.add(
                    builder.load(cursor), builder.add(span, ir.Constant(_I64, 1))
                ),
                cursor,
            )
            builder.ret(builder.load(acc))

            builder.position_at_end(exhausted)
            # Null only when nothing at all was accumulated; a last line
            # without a terminator is a line.
            builder.ret(builder.load(acc))

        return self._get_or_define(
            "omni.stdin.read_line", ir.FunctionType(_I8_PTR, []), build
        )

    def _drop_trailing_cr(self, builder, start, span) -> ir.Value:
        """`span` less one if the byte before the newline is `\r`."""
        has = builder.icmp_signed(">", span, ir.Constant(_I64, 0))
        last_index = builder.select(has, builder.sub(span, ir.Constant(_I64, 1)), ir.Constant(_I64, 0))
        last = builder.load(builder.gep(start, [last_index], inbounds=True))
        is_cr = builder.and_(
            has, builder.icmp_unsigned("==", last, ir.Constant(_I8, 13))
        )
        return builder.select(is_cr, builder.sub(span, ir.Constant(_I64, 1)), span)

    def stdin_read_all(self) -> ir.Function:
        """`omni.stdin.read_all()` -> every remaining byte, as a +1 String.

        Always a String, never null: "nothing left" and "an empty
        input" are the same thing to a caller about to parse the whole
        of it.
        """

        def build(fn, builder):
            _, filled, cursor = self._stdin_state()
            acc = self._alloca(builder, _I8_PTR, "acc")
            builder.store(
                self.string_alloc(
                    builder, ir.Constant(_I64, 1), known_length=ir.Constant(_I64, 0)
                ),
                acc,
            )
            builder.store(
                ir.Constant(_I8, 0), builder.gep(builder.load(acc), [ir.Constant(_I64, 0)], inbounds=True)
            )

            top = fn.append_basic_block("all.top")
            take = fn.append_basic_block("all.take")
            done = fn.append_basic_block("all.done")
            builder.branch(top)

            builder.position_at_end(top)
            available = builder.call(self._stdin_refill(), [])
            builder.cbranch(
                builder.icmp_signed("==", available, ir.Constant(_I64, 0)), done, take
            )

            builder.position_at_end(take)
            start = builder.gep(
                self._stdin_buffer_start(builder), [builder.load(cursor)], inbounds=True
            )
            builder.store(
                builder.call(
                    self._append_bytes(), [builder.load(acc), start, available]
                ),
                acc,
            )
            builder.store(builder.load(filled), cursor)
            builder.branch(top)

            builder.position_at_end(done)
            builder.ret(builder.load(acc))

        return self._get_or_define(
            "omni.stdin.read_all", ir.FunctionType(_I8_PTR, []), build
        )

    def _memchr(self) -> ir.Function:
        return self._declare(
            "memchr", ir.FunctionType(_I8_PTR, [_I8_PTR, _I32, _I64])
        )

    def read_file(self) -> ir.Function:
        """`omni.io.read_file(path, err*)` -> the contents as a +1 String,
        or null with a +1 `strerror` message written through `err`.

        Sized by `lseek` to the end and back, then read in one call: a
        regular file is the only thing a compiler's driver reads, and one
        allocation of the right size beats a growing buffer for it. A
        short read (a pipe, a file truncated underneath us) is not an
        error — the bytes actually read are the contents, and the
        terminator goes after them rather than at the size `lseek`
        promised.
        """

        def build(fn, builder):
            path, err_out = fn.args
            path.name, err_out.name = "path", "err"
            o_rdonly, _ = self._open_flags()
            fd = builder.call(
                self._open(), [path, ir.Constant(_I32, o_rdonly), ir.Constant(_I32, 0)]
            )
            failed = builder.append_basic_block("io.failed")
            opened = builder.append_basic_block("io.opened")
            builder.cbranch(
                builder.icmp_signed("<", fd, ir.Constant(_I32, 0)), failed, opened
            )

            builder.position_at_end(failed)
            builder.store(self.strerror_now(builder), err_out)
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(opened)
            size = builder.call(
                self._lseek(), [fd, ir.Constant(_I64, 0), ir.Constant(_I32, 2)]  # SEEK_END
            )
            # A negative size means the descriptor isn't seekable; treat
            # it as empty rather than allocating a nonsense length.
            size = builder.select(
                builder.icmp_signed("<", size, ir.Constant(_I64, 0)),
                ir.Constant(_I64, 0),
                size,
            )
            builder.call(self._lseek(), [fd, ir.Constant(_I64, 0), ir.Constant(_I32, 0)])
            buf = self.string_alloc(builder, builder.add(size, ir.Constant(_I64, 1)))
            got = builder.call(self._read(), [fd, buf, size])
            got = builder.select(
                builder.icmp_signed("<", got, ir.Constant(_I64, 0)),
                ir.Constant(_I64, 0),
                got,
            )
            builder.store(
                ir.Constant(_I8, 0), builder.gep(buf, [got], inbounds=True)
            )
            builder.call(self._close(), [fd])
            # An Omni String contains no NUL byte (spec/09), and this is
            # the one place a file could smuggle one in. `strlen` stops
            # at the first NUL, so a short answer means the bytes held
            # one — the same check the interpreter makes with `"\0" in
            # text`, and the reason the two runtimes agree about `len`.
            # See ADR #55.
            embedded = builder.append_basic_block("io.binary")
            clean = builder.append_basic_block("io.text")
            builder.cbranch(
                builder.icmp_signed(
                    "!=", builder.call(self.cg._strlen(), [buf]), got
                ),
                embedded,
                clean,
            )

            builder.position_at_end(embedded)
            self.emit_release(builder, buf)
            builder.store(
                self.cg.build_message(
                    self.cg.emit_retain_for_message(builder, path),
                    " contains a NUL byte, so it is not text — an Omni String is "
                    "NUL-terminated and cannot hold one",
                ),
                err_out,
            )
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(clean)
            builder.ret(buf)

        return self._get_or_define(
            "omni.io.read_file",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR.as_pointer()]),
            build,
        )

    # -- M44: the rest of the filesystem ----------------------------------
    #
    # **Chosen to avoid `struct stat` entirely.** The obvious way to
    # answer "does this exist", "is it a directory" and "how big is it"
    # is one `stat` call, and `struct stat`'s layout differs between
    # Darwin and glibc — so reading `st_mode` or `st_size` would mean
    # hardcoding a field offset per platform, which is a silent wrong
    # answer when it is wrong rather than a link error.
    #
    # Each of these uses an interface whose *whole* result is a scalar or
    # an opaque pointer instead:
    #
    #   exists     `access(path, F_OK)`      -> int
    #   is_dir     `opendir(path)`           -> DIR*, opaque
    #   file_size  `open` + `lseek(SEEK_END)`-> off_t
    #
    # `list_dir` is the one that cannot avoid a struct, and its comment
    # says what that costs.

    #: `F_OK` — "does the name exist", with no permission check. 0 on
    #: every POSIX platform, and unlike `O_*` it is not worth resolving
    #: from the host because POSIX fixes it.
    _F_OK = 0

    def _access(self) -> ir.Function:
        return self._declare("access", ir.FunctionType(_I32, [_I8_PTR, _I32]))

    @staticmethod
    def _inode64(name: str) -> str:
        """The symbol that means the 64-bit-inode ABI, for `name`.

        **One rule, one copy.** `_readdir`'s docstring explains why the
        symbol and not the struct decides the layout; this is the only
        place that decision is written down, so the declarations below
        and the test that measures them against this machine's libc
        cannot drift apart. The test imports this.
        """
        import platform
        import sys

        if sys.platform == "darwin" and platform.machine() == "x86_64":
            return name + "$INODE64"
        return name

    def _opendir(self) -> ir.Function:
        """`opendir`, matching `_readdir`'s ABI.

        The pairing is deliberate. Reading the name at offset 21 from an
        entry a *plain* `opendir`'s handle produced does in fact work on
        this machine, measured over 300 entries long enough to refill
        the library's buffer several times — the conversion happens in
        `readdir`, not in the handle. But that is an implementation
        detail holding it up, and a C program never asks the question:
        the header renames both calls together. So this does too.

        `closedir` has no `$INODE64` alias (checked with `dlsym`: it is
        absent), because it never touches a `dirent`.
        """
        return self._declare(
            self._inode64("opendir"), ir.FunctionType(_I8_PTR, [_I8_PTR])
        )

    def _readdir(self) -> ir.Function:
        """`readdir`, naming the variant whose layout we rely on.

        **On Darwin the symbol decides the struct**, and getting this
        wrong is silent. `struct dirent` there has two ABIs:

        - the **legacy** one, which plain `readdir` fills: a 4-byte
          `d_ino`, 2-byte `d_reclen`, 1-byte `d_type`, 1-byte
          `d_namlen`, **name at offset 8**;
        - the **64-bit-inode** one the headers have used since 10.6,
          which `readdir$INODE64` fills: an 8-byte `d_ino`, 8-byte
          `d_seekoff`, 2-byte `d_reclen`, 2-byte `d_namlen`, 1-byte
          `d_type`, **name at offset 21**.

        A C program gets the second, because the header renames the
        call; LLVM IR that declares plain `readdir` gets the **first**.
        So IR that declares `readdir` and reads at 21 is not reading
        the name one byte late — it is reading **past the record
        entirely**, because the legacy records are packed end to end
        (12 bytes for `.`, 12 for `..`, 20 for a 10-character name) and
        offset 21 lands inside the *next* one.

        Which is exactly what happened, and it is worth writing down
        because the symptom looks nothing like the cause. Measured on
        a directory holding one file, `abcdef.txt`:

            entry `.`          -> offset 21 reads "."
            entry `..`         -> offset 21 reads "bcdef.txt"
            entry `abcdef.txt` -> offset 21 reads ""

        `list_dir` therefore dropped the first two as dot entries, kept
        `bcdef.txt` from the `..` record, and would have kept an empty
        name from the real one. A name off by a character, sourced from
        a neighbouring entry.

        Both of the first two probes agreed with the wrong answer.
        `offsetof(struct dirent, d_name)` said 21 — correctly, because
        C gets the renamed symbol. And a byte dump looked right because
        `d_type` for a regular file is 8, a backspace, which ate the
        quote in front of the name in the terminal. Only a probe that
        `dlsym`ed both symbols and printed hex settled it.

        arm64 Darwin never had the legacy ABI, so there is no
        `$INODE64` alias there and plain `readdir` already means the
        64-bit layout. Hence: the symbol varies by architecture, the
        *offset* does not.
        """
        return self._declare(
            self._inode64("readdir"), ir.FunctionType(_I8_PTR, [_I8_PTR])
        )

    # -- M48: randomness -----------------------------------------------------

    def _getentropy(self) -> ir.Function:
        if IS_WINDOWS:
            return self._windows_getentropy()
        return self._declare("getentropy", ir.FunctionType(_I32, [_I8_PTR, _I64]))

    def _windows_getentropy(self) -> ir.Function:
        """`getentropy` in terms of `BCryptGenRandom`.

        Windows has no `getentropy`, and no `/dev/urandom` to fall back
        to. `BCryptGenRandom` with `BCRYPT_USE_SYSTEM_PREFERRED_RNG` is
        what CPython's `os.urandom` and Rust's `getrandom` both call
        there; `bcrypt` is in the link line for it.

        It answers an `NTSTATUS`, not an `errno`, so a failure here
        would otherwise be reported with whatever `errno` was left over
        from an unrelated call. `_set_errno(EIO)` makes the message the
        caller prints say the same thing every time.
        """

        def build(fn, builder):
            buffer, length = fn.args
            buffer.name, length.name = "buf", "len"
            bcrypt = self._declare(
                "BCryptGenRandom",
                ir.FunctionType(_I32, [_I8_PTR, _I8_PTR, _I32, _I32]),
            )
            status = builder.call(
                bcrypt,
                [
                    ir.Constant(_I8_PTR, None),
                    buffer,
                    builder.trunc(length, _I32),
                    ir.Constant(_I32, 2),  # BCRYPT_USE_SYSTEM_PREFERRED_RNG
                ],
            )
            ok = fn.append_basic_block("rand.ok")
            bad = fn.append_basic_block("rand.bad")
            builder.cbranch(
                builder.icmp_signed("==", status, ir.Constant(_I32, 0)), ok, bad
            )

            builder.position_at_end(ok)
            builder.ret(ir.Constant(_I32, 0))

            builder.position_at_end(bad)
            set_errno = self._declare("_set_errno", ir.FunctionType(_I32, [_I32]))
            builder.call(set_errno, [ir.Constant(_I32, 5)])  # EIO
            builder.ret(ir.Constant(_I32, -1))

        return self._get_or_define(
            "omni.rand.getentropy", ir.FunctionType(_I32, [_I8_PTR, _I64]), build
        )

    def random_bytes(self) -> ir.Function:
        """`random_bytes(n)` -> an `Array<i64>` of byte values, or null
        with a `strerror` message written through `err`.

        **`getentropy` refuses more than 256 bytes at a time.** It
        answers `EINVAL` for 257, measured — so a single call for a
        larger request does not return short, it fails outright, and a
        loop is not an optimisation but the only correct shape. 256 is
        the POSIX-documented maximum any implementation must support,
        and both Darwin and glibc enforce exactly it.

        `getentropy` rather than `getrandom`: `getrandom` is Linux-only
        (absent on Darwin, measured with `dlsym`), while `getentropy` is
        on both, so one symbol serves and there is no per-platform
        fallback whose untaken branch nothing would ever test.
        """
        elem = _I64
        chunk = 256

        def build(fn, builder):
            count, err_slot = fn.args
            count.name, err_slot.name = "n", "err"

            negative = fn.append_basic_block("rand.negative")
            ok = fn.append_basic_block("rand.ok")
            builder.cbranch(
                builder.icmp_signed("<", count, ir.Constant(_I64, 0)), negative, ok
            )

            builder.position_at_end(negative)
            builder.store(
                self.cg.build_message("cannot draw a negative number of bytes"),
                err_slot,
            )
            builder.ret(ir.Constant(self.array_ptr_type(elem), None))

            builder.position_at_end(ok)
            # A byte buffer for the draw, then widened into the array's
            # i64 elements. libc's `malloc`, so libc's `free` -- not
            # `omni.alloc`, whose memory carries a header and is
            # reclaimed by `release`.
            scratch = builder.call(
                self.cg._malloc(),
                [builder.add(count, ir.Constant(_I64, 1))],
                name="rand.buf",
            )
            cursor = self._alloca(builder, _I64, "drawn")
            builder.store(ir.Constant(_I64, 0), cursor)

            loop = fn.append_basic_block("rand.loop")
            draw = fn.append_basic_block("rand.draw")
            failed = fn.append_basic_block("rand.failed")
            fill = fn.append_basic_block("rand.fill")
            builder.branch(loop)

            builder.position_at_end(loop)
            drawn = builder.load(cursor)
            builder.cbranch(
                builder.icmp_signed("<", drawn, count), draw, fill
            )

            builder.position_at_end(draw)
            drawn = builder.load(cursor)
            remaining = builder.sub(count, drawn)
            take = builder.select(
                builder.icmp_signed("<", remaining, ir.Constant(_I64, chunk)),
                remaining,
                ir.Constant(_I64, chunk),
            )
            status = builder.call(
                self._getentropy(),
                [builder.gep(scratch, [drawn], inbounds=True), take],
            )
            builder.cbranch(
                builder.icmp_signed("!=", status, ir.Constant(_I32, 0)),
                failed,
                fn.append_basic_block("rand.step"),
            )
            step = fn.basic_blocks[-1]

            builder.position_at_end(failed)
            builder.store(self.strerror_now(builder), err_slot)
            builder.call(self.cg._free(), [scratch])
            builder.ret(ir.Constant(self.array_ptr_type(elem), None))

            builder.position_at_end(step)
            builder.store(
                builder.add(builder.load(cursor), take), cursor
            )
            builder.branch(loop)

            builder.position_at_end(fill)
            array = builder.call(self.array_new(elem), [count], name="bytes")
            data = self.array_data(builder, array)
            index = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), index)
            copy = fn.append_basic_block("rand.copy")
            body = fn.append_basic_block("rand.body")
            done = fn.append_basic_block("rand.done")
            builder.branch(copy)

            builder.position_at_end(copy)
            at = builder.load(index)
            builder.cbranch(builder.icmp_signed("<", at, count), body, done)

            builder.position_at_end(body)
            at = builder.load(index)
            byte = builder.load(builder.gep(scratch, [at], inbounds=True))
            builder.store(
                builder.zext(byte, elem),
                builder.gep(data, [at], inbounds=True),
            )
            builder.store(builder.add(at, ir.Constant(_I64, 1)), index)
            builder.branch(copy)

            builder.position_at_end(done)
            builder.call(self.cg._free(), [scratch])
            builder.ret(array)

        return self._get_or_define(
            "omni.random.bytes",
            ir.FunctionType(
                self.array_ptr_type(elem), [_I64, _I8_PTR.as_pointer()]
            ),
            build,
        )

    # -- M47: the process and its environment -------------------------------
    #
    # Each mutation returns **null on success or a +1 `strerror` message**,
    # which is the convention `write_file` and `mkdir` already use, so
    # `llvm_from_ir._message_result` builds the `Result` for all of them
    # without a per-call case.

    def _getenv_raw(self) -> ir.Function:
        return self._declare("getenv", ir.FunctionType(_I8_PTR, [_I8_PTR]))

    def _setenv_raw(self) -> ir.Function:
        if IS_WINDOWS:
            return self._windows_putenv("omni.env.setenv", unset=False)
        return self._declare(
            "setenv", ir.FunctionType(_I32, [_I8_PTR, _I8_PTR, _I32])
        )

    def _unsetenv_raw(self) -> ir.Function:
        if IS_WINDOWS:
            return self._windows_putenv("omni.env.unsetenv", unset=True)
        return self._declare("unsetenv", ir.FunctionType(_I32, [_I8_PTR]))

    def _windows_putenv(self, name: str, *, unset: bool) -> ir.Function:
        """`setenv`/`unsetenv` in terms of `_putenv_s`.

        Windows' C runtime has neither POSIX name. `_putenv_s(name, "")`
        is how it removes a variable, which is also why `setenv` has to
        go through the same call rather than two different ones.

        The shim keeps POSIX's signature and POSIX's answer — 0 or -1,
        where `_putenv_s` returns an `errno_t` — so the call sites, and
        the `errno` message they build on failure, are the ones every
        platform uses.
        """
        signature = (
            ir.FunctionType(_I32, [_I8_PTR])
            if unset
            else ir.FunctionType(_I32, [_I8_PTR, _I8_PTR, _I32])
        )

        def build(fn, builder):
            putenv = self._declare(
                "_putenv_s", ir.FunctionType(_I32, [_I8_PTR, _I8_PTR])
            )
            if unset:
                (key,) = fn.args
                key.name = "name"
                # `_putenv_s(name, "")` is how Windows removes one.
                value = self.cg._string_constant("")
            else:
                key, value, overwrite = fn.args
                key.name, value.name, overwrite.name = "name", "value", "overwrite"
                # POSIX: `overwrite == 0` leaves an existing value alone.
                # The one call site passes 1, but a shim that silently
                # ignored the argument would be a trap for the next one.
                keep = fn.append_basic_block("env.keep")
                write = fn.append_basic_block("env.write")
                existing = builder.call(self._getenv_raw(), [key])
                builder.cbranch(
                    builder.and_(
                        builder.icmp_signed("==", overwrite, ir.Constant(_I32, 0)),
                        builder.icmp_unsigned(
                            "!=", existing, ir.Constant(_I8_PTR, None)
                        ),
                    ),
                    keep,
                    write,
                )
                builder.position_at_end(keep)
                builder.ret(ir.Constant(_I32, 0))
                builder.position_at_end(write)
            status = builder.call(putenv, [key, value])
            builder.ret(
                builder.select(
                    builder.icmp_signed("==", status, ir.Constant(_I32, 0)),
                    ir.Constant(_I32, 0),
                    ir.Constant(_I32, -1),
                )
            )

        return self._get_or_define(name, signature, build)

    def _getcwd_raw(self) -> ir.Function:
        # `getcwd(NULL, 0)` mallocs a buffer of the right size. A BSD/GNU
        # extension rather than POSIX, present on both targets (measured
        # with a probe), and the alternative is guessing a PATH_MAX that
        # is wrong for a deep tree.
        return self._declare("getcwd", ir.FunctionType(_I8_PTR, [_I8_PTR, _I64]))

    def _chdir_raw(self) -> ir.Function:
        return self._declare("chdir", ir.FunctionType(_I32, [_I8_PTR]))

    def _unlink_raw(self) -> ir.Function:
        return self._declare("unlink", ir.FunctionType(_I32, [_I8_PTR]))

    def _rmdir_raw(self) -> ir.Function:
        return self._declare("rmdir", ir.FunctionType(_I32, [_I8_PTR]))

    def _rename_raw(self) -> ir.Function:
        return self._declare("rename", ir.FunctionType(_I32, [_I8_PTR, _I8_PTR]))

    def _getpid_raw(self) -> ir.Function:
        return self._declare("getpid", ir.FunctionType(_I32, []))

    def _environ_global(self) -> ir.GlobalVariable:
        """libc's `char **environ`.

        Reachable as a plain symbol in a main executable on Darwin and
        glibc — checked with `dlsym`, which found it directly, so the
        Darwin-only `_NSGetEnviron()` indirection (needed only inside a
        shared library) is not required here.

        **Windows exports no such symbol.** Its C runtime offers
        `__p__environ()`, a function answering `char ***`, which is the
        supported spelling and what the `_environ` macro expands to;
        `_environ` itself did not link. `_environ_pointer` hides the
        difference, so `env_all` loads one pointer either way.
        """
        existing = self.module.globals.get("environ")
        if existing is not None:
            return existing
        g = ir.GlobalVariable(self.module, _I8_PTR.as_pointer(), "environ")
        g.linkage = "external"
        return g

    def _environ_pointer(self, builder: ir.IRBuilder) -> ir.Value:
        """`char **`, the first entry of the environment block."""
        if not IS_WINDOWS:
            return builder.load(self._environ_global())
        p_environ = self._declare(
            "__p__environ", ir.FunctionType(_I8_PTR.as_pointer().as_pointer(), [])
        )
        return builder.load(builder.call(p_environ, []))

    def _errno_message_if(
        self, builder: ir.IRBuilder, fn: ir.Function, failed: ir.Value, tag: str
    ) -> None:
        """`ret null` when `failed` is false, else `ret strerror(errno)`."""
        bad = fn.append_basic_block(f"{tag}.err")
        good = fn.append_basic_block(f"{tag}.ok")
        builder.cbranch(failed, bad, good)
        builder.position_at_end(good)
        builder.ret(ir.Constant(_I8_PTR, None))
        builder.position_at_end(bad)
        builder.ret(self.strerror_now(builder))

    def env_get(self) -> ir.Function:
        """`getenv(name)` -> a fresh +1 String, or null when absent.

        **Copied, not pointed at.** `getenv(3)` hands back a pointer
        into the environment block, which `setenv` may reallocate and
        `unsetenv` may free — so an Omni String pointing at it would
        change, or dangle, under the value that holds it. The same
        reasoning as `strerror_now`.
        """

        def build(fn, builder):
            name = fn.args[0]
            name.name = "name"
            raw = builder.call(self._getenv_raw(), [name])
            absent = fn.append_basic_block("env.absent")
            present = fn.append_basic_block("env.present")
            builder.cbranch(
                builder.icmp_unsigned("==", raw, ir.Constant(_I8_PTR, None)),
                absent,
                present,
            )
            builder.position_at_end(absent)
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(present)
            length = builder.call(self.cg._strlen(), [raw])
            buf = self.string_alloc(
                builder, builder.add(length, ir.Constant(_I64, 1)),
                known_length=length,
            )
            builder.call(self.cg._strcpy(), [buf, raw])
            builder.ret(buf)

        return self._get_or_define(
            "omni.env.get", ir.FunctionType(_I8_PTR, [_I8_PTR]), build
        )

    def env_set(self) -> ir.Function:
        """`setenv(name, value)` -> null, or a message.

        The name is validated here rather than left to libc, because
        both runtimes must refuse the same inputs: an empty name and a
        name containing `=` are `EINVAL` from `setenv(3)`, while
        CPython's `os.environ` raises for its own reasons at its own
        times. Refusing explicitly is what makes the two agree.
        """

        def build(fn, builder):
            name, value = fn.args
            name.name, value.name = "name", "value"
            length = self.string_length(builder, name)
            bad = fn.append_basic_block("setenv.bad")
            check = fn.append_basic_block("setenv.check")
            builder.cbranch(
                builder.icmp_signed("==", length, ir.Constant(_I64, 0)), bad, check
            )

            builder.position_at_end(bad)
            builder.ret(
                self.cg.build_message(
                    "is not a usable environment variable name"
                )
            )

            builder.position_at_end(check)
            # An `=` anywhere in the name is the other EINVAL.
            found = builder.call(
                self._declare(
                    "strchr", ir.FunctionType(_I8_PTR, [_I8_PTR, _I32])
                ),
                [name, ir.Constant(_I32, ord("="))],
            )
            has_equals = fn.append_basic_block("setenv.equals")
            go = fn.append_basic_block("setenv.go")
            builder.cbranch(
                builder.icmp_unsigned("!=", found, ir.Constant(_I8_PTR, None)),
                has_equals,
                go,
            )
            builder.position_at_end(has_equals)
            builder.ret(
                self.cg.build_message(
                    "is not a usable environment variable name"
                )
            )

            builder.position_at_end(go)
            status = builder.call(
                self._setenv_raw(), [name, value, ir.Constant(_I32, 1)]
            )
            self._errno_message_if(
                builder,
                fn,
                builder.icmp_signed("!=", status, ir.Constant(_I32, 0)),
                "setenv",
            )

        return self._get_or_define(
            "omni.env.set", ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR]), build
        )

    def env_unset(self) -> ir.Function:
        """`unsetenv(name)` -> null, or a message.

        Removing a name that is not there is **success**: the caller
        wanted it gone and it is gone, which is `unsetenv(3)`'s own
        behaviour and the reasoning behind `mkdir -p`.
        """

        def build(fn, builder):
            name = fn.args[0]
            name.name = "name"
            length = self.string_length(builder, name)
            bad = fn.append_basic_block("unsetenv.bad")
            go = fn.append_basic_block("unsetenv.go")
            builder.cbranch(
                builder.icmp_signed("==", length, ir.Constant(_I64, 0)), bad, go
            )
            builder.position_at_end(bad)
            builder.ret(
                self.cg.build_message(
                    "is not a usable environment variable name"
                )
            )
            builder.position_at_end(go)
            status = builder.call(self._unsetenv_raw(), [name])
            self._errno_message_if(
                builder,
                fn,
                builder.icmp_signed("!=", status, ir.Constant(_I32, 0)),
                "unsetenv",
            )

        return self._get_or_define(
            "omni.env.unset", ir.FunctionType(_I8_PTR, [_I8_PTR]), build
        )

    def env_all(self) -> ir.Function:
        """`environ()` -> a `Map<String, String>` snapshot.

        Walks libc's `environ` to the NULL terminator, splitting each
        entry at its **first** `=`. First, not last: a value may contain
        `=` (`FLAGS=-DA=1`) while a name may not, so splitting anywhere
        else would move characters from the value into the name.

        An entry with no `=` at all is skipped rather than stored with
        an empty value — it is not a variable, and inventing one would
        put a key in the Map that `getenv` cannot find.
        """
        key_type = _I8_PTR
        value_type = _I8_PTR

        def build(fn, builder):
            table = builder.call(self.map_new(key_type, value_type), [])
            block = self._environ_pointer(builder)
            cursor = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), cursor)

            top = fn.append_basic_block("env.top")
            body = fn.append_basic_block("env.body")
            store = fn.append_basic_block("env.store")
            step = fn.append_basic_block("env.step")
            done = fn.append_basic_block("env.done")
            builder.branch(top)

            builder.position_at_end(top)
            entry = builder.load(
                builder.gep(block, [builder.load(cursor)], inbounds=True)
            )
            builder.cbranch(
                builder.icmp_unsigned("!=", entry, ir.Constant(_I8_PTR, None)),
                body,
                done,
            )

            builder.position_at_end(body)
            split = builder.call(
                self._declare("strchr", ir.FunctionType(_I8_PTR, [_I8_PTR, _I32])),
                [entry, ir.Constant(_I32, ord("="))],
            )
            builder.cbranch(
                builder.icmp_unsigned("!=", split, ir.Constant(_I8_PTR, None)),
                store,
                step,
            )

            builder.position_at_end(store)
            name_len = builder.sub(
                builder.ptrtoint(split, _I64), builder.ptrtoint(entry, _I64)
            )
            key = self.string_alloc(
                builder, builder.add(name_len, ir.Constant(_I64, 1)),
                known_length=name_len,
            )
            builder.call(self.cg._memcpy(), [key, entry, name_len])
            builder.store(
                ir.Constant(_I8, 0),
                builder.gep(key, [name_len], inbounds=True),
            )
            after = builder.gep(split, [ir.Constant(_I64, 1)], inbounds=True)
            value_len = builder.call(self.cg._strlen(), [after])
            value = self.string_alloc(
                builder, builder.add(value_len, ir.Constant(_I64, 1)),
                known_length=value_len,
            )
            builder.call(self.cg._strcpy(), [value, after])
            builder.call(
                self.map_set(key_type, value_type), [table, key, value]
            )
            # `map_set` takes its own references, so the +1 each of these
            # was built with is handed over and released.
            self.emit_release(builder, key)
            self.emit_release(builder, value)
            builder.branch(step)

            builder.position_at_end(step)
            builder.store(
                builder.add(builder.load(cursor), ir.Constant(_I64, 1)), cursor
            )
            builder.branch(top)

            builder.position_at_end(done)
            builder.ret(table)

        return self._get_or_define(
            "omni.env.all",
            ir.FunctionType(self.map_ptr_type(key_type, value_type), []),
            build,
        )

    def working_directory(self) -> ir.Function:
        """`cwd()` -> a fresh +1 String, or null with a message via `err`.

        `getcwd(NULL, 0)` returns a `malloc`ed buffer, which has to be
        copied into an Omni String and then `free`d — it is libc's
        allocation, not `omni.alloc`'s, so releasing it would hand the
        wrong pointer to the wrong deallocator.
        """

        def build(fn, builder):
            err_slot = fn.args[0]
            err_slot.name = "err"
            raw = builder.call(
                self._getcwd_raw(), [ir.Constant(_I8_PTR, None), ir.Constant(_I64, 0)]
            )
            bad = fn.append_basic_block("cwd.err")
            good = fn.append_basic_block("cwd.ok")
            builder.cbranch(
                builder.icmp_unsigned("==", raw, ir.Constant(_I8_PTR, None)),
                bad,
                good,
            )

            builder.position_at_end(bad)
            builder.store(self.strerror_now(builder), err_slot)
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(good)
            length = builder.call(self.cg._strlen(), [raw])
            buf = self.string_alloc(
                builder, builder.add(length, ir.Constant(_I64, 1)),
                known_length=length,
            )
            builder.call(self.cg._strcpy(), [buf, raw])
            builder.call(self.cg._free(), [raw])
            builder.ret(buf)

        return self._get_or_define(
            "omni.process.cwd",
            ir.FunctionType(_I8_PTR, [_I8_PTR.as_pointer()]),
            build,
        )

    def _one_arg_mutation(self, name: str, raw) -> ir.Function:
        """`chdir` / `unlink` / `rmdir` — one path, null or a message."""

        def build(fn, builder):
            path = fn.args[0]
            path.name = "path"
            status = builder.call(raw(), [path])
            self._errno_message_if(
                builder,
                fn,
                builder.icmp_signed("!=", status, ir.Constant(_I32, 0)),
                name,
            )

        return self._get_or_define(
            f"omni.process.{name}", ir.FunctionType(_I8_PTR, [_I8_PTR]), build
        )

    def change_directory(self) -> ir.Function:
        return self._one_arg_mutation("chdir", self._chdir_raw)

    def remove_file(self) -> ir.Function:
        """`unlink(2)`, which refuses a directory for us — `rmdir` is
        the one for those."""
        return self._one_arg_mutation("unlink", self._unlink_raw)

    def remove_directory(self) -> ir.Function:
        """`rmdir(2)` — one *empty* directory, never a tree.

        Not recursive, deliberately: `rm -rf` behind a short name is an
        unbounded delete, and the usual mistake destroys everything
        reachable. A caller that wants a tree walks it with `list_dir`
        and can see the recursion in its own code.
        """
        return self._one_arg_mutation("rmdir", self._rmdir_raw)

    def rename_path(self) -> ir.Function:
        """`rename(2)` — atomic within one filesystem, `EXDEV` across."""

        def build(fn, builder):
            source, destination = fn.args
            source.name, destination.name = "from", "to"
            status = builder.call(self._rename_raw(), [source, destination])
            self._errno_message_if(
                builder,
                fn,
                builder.icmp_signed("!=", status, ir.Constant(_I32, 0)),
                "rename",
            )

        return self._get_or_define(
            "omni.process.rename",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR]),
            build,
        )

    def process_id(self) -> ir.Function:
        """`getpid(2)` widened to `i64`. Cannot fail."""

        def build(fn, builder):
            builder.ret(
                builder.sext(builder.call(self._getpid_raw(), []), _I64)
            )

        return self._get_or_define(
            "omni.process.pid", ir.FunctionType(_I64, []), build
        )

    # -- M46: the clocks ---------------------------------------------------
    #
    # Two readings, both `i64` nanoseconds, and a sleep.
    #
    # **Darwin needs no struct.** `clock_gettime_nsec_np(id)` returns a
    # `uint64_t` of nanoseconds directly, which is the whole answer; the
    # portable `clock_gettime` fills a `struct timespec` instead. Where a
    # call exists that hands back the number, use it — the `struct stat`
    # lesson from M44 is that a hardcoded field offset is silently wrong
    # when it is wrong, so the right move is to avoid needing one.
    #
    # **Linux has no such call**, so there `struct timespec` is
    # unavoidable. It is a far safer bet than `struct stat` was: POSIX
    # fixes it at two `time_t`/`long` fields and it is `{i64, i64}` on
    # every 64-bit target. Measured on this machine rather than assumed
    # — `sizeof` 16, `tv_sec` at 0, `tv_nsec` at 8 — and
    # `test_the_timespec_layout_matches_this_platform` re-measures it
    # through `ctypes` wherever the suite runs, which is the form of
    # test the dirent bug taught: measure against the platform, never
    # grep the source.

    _TIMESPEC_SEC = 0
    _TIMESPEC_NSEC = 8

    @staticmethod
    def _clock_id(which: str) -> int:
        """The platform's number for a clock, in the one place it is written.

        **`CLOCK_MONOTONIC` is not the monotonic clock to use on Darwin.**
        It is `6` there and `1` on Linux, so a single constant would
        already be wrong — but worse, Darwin's `CLOCK_MONOTONIC` keeps
        counting while the machine is asleep, which `CLOCK_MONOTONIC` on
        Linux does not. The clock that matches is `CLOCK_UPTIME_RAW`
        (`8`), and that is also what CPython's `time.monotonic_ns()`
        reads on Darwin (`mach_absolute_time()`), so picking it is what
        makes the two runtimes mean the same thing by "monotonic".

        Measured, not read off a header: `clock_gettime_nsec_np(6)`
        returned 5321386393031000 while `(8)` returned 1796190440268315
        and CPython reported 1796190488958227. Three orders of magnitude
        apart, so the choice is not a judgement call.

        `CLOCK_REALTIME` is `0` on both.
        """
        import sys

        if which == "realtime":
            return 0
        assert which == "monotonic", which
        return 8 if sys.platform == "darwin" else 1

    @staticmethod
    def _has_nsec_np() -> bool:
        """Whether `clock_gettime_nsec_np` is there to be called."""
        import sys

        return sys.platform == "darwin"

    def _clock_gettime_nsec_np(self) -> ir.Function:
        return self._declare(
            "clock_gettime_nsec_np", ir.FunctionType(_I64, [_I32])
        )

    def _clock_gettime(self) -> ir.Function:
        if IS_WINDOWS:
            return self._windows_clock_gettime()
        return self._declare(
            "clock_gettime", ir.FunctionType(_I32, [_I32, _I8_PTR])
        )

    def _windows_clock_gettime(self) -> ir.Function:
        """`clock_gettime` out of the two clocks Windows actually has.

        mingw-w64 ships a `clock_gettime`, but **not in a library this
        toolchain links** — `ld.lld: undefined symbol: clock_gettime`,
        on the first Windows CI run. The two Win32 calls below are the
        ones CPython's `time.time_ns()` and `time.monotonic_ns()` use
        there, so the two runtimes read the same clocks:

        - **realtime**: `GetSystemTimePreciseAsFileTime`, which counts
          100-nanosecond ticks from 1601-01-01. 11644473600 seconds
          separate that epoch from Unix'.
        - **monotonic**: `QueryPerformanceCounter` over
          `QueryPerformanceFrequency`. Divided **before** scaling as
          well as after — `counter * 1_000_000_000` overflows a signed
          64-bit integer about 9 seconds after boot on a 10 MHz timer,
          so the obvious expression is wrong on every machine.

        The `struct timespec` written here is the `[2 x i64]` that
        `clock_read` allocates, and on Windows this is its only writer,
        so the platform's own `timespec` — whose `tv_nsec` is a 32-bit
        `long` — never comes into it.
        """

        def build(fn, builder):
            clock, slot = fn.args
            clock.name, slot.name = "clock", "ts"
            words = builder.bitcast(slot, _I64.as_pointer())
            billion = ir.Constant(_I64, 1_000_000_000)

            def write(nanos):
                builder.store(
                    builder.sdiv(nanos, billion),
                    builder.gep(words, [ir.Constant(_I64, 0)], inbounds=True),
                )
                builder.store(
                    builder.srem(nanos, billion),
                    builder.gep(words, [ir.Constant(_I64, 1)], inbounds=True),
                )
                builder.ret(ir.Constant(_I32, 0))

            scratch = builder.alloca(_I64, name="raw")
            wall = fn.append_basic_block("clock.wall")
            steady = fn.append_basic_block("clock.steady")
            builder.cbranch(
                builder.icmp_signed("==", clock, ir.Constant(_I32, 0)), wall, steady
            )

            builder.position_at_end(wall)
            as_file_time = self._declare(
                "GetSystemTimePreciseAsFileTime",
                ir.FunctionType(ir.VoidType(), [_I8_PTR]),
            )
            builder.call(as_file_time, [builder.bitcast(scratch, _I8_PTR)])
            # 100ns ticks since 1601 -> nanoseconds since 1970.
            write(
                builder.mul(
                    builder.sub(
                        builder.load(scratch), ir.Constant(_I64, 116_444_736_000_000_000)
                    ),
                    ir.Constant(_I64, 100),
                )
            )

            builder.position_at_end(steady)
            frequency = builder.alloca(_I64, name="hz")
            qpf = self._declare(
                "QueryPerformanceFrequency", ir.FunctionType(_I32, [_I8_PTR])
            )
            qpc = self._declare(
                "QueryPerformanceCounter", ir.FunctionType(_I32, [_I8_PTR])
            )
            builder.call(qpf, [builder.bitcast(frequency, _I8_PTR)])
            builder.call(qpc, [builder.bitcast(scratch, _I8_PTR)])
            counter, hertz = builder.load(scratch), builder.load(frequency)
            write(
                builder.add(
                    builder.mul(builder.sdiv(counter, hertz), billion),
                    builder.sdiv(
                        builder.mul(builder.srem(counter, hertz), billion), hertz
                    ),
                )
            )

        return self._get_or_define(
            "omni.clock.gettime", ir.FunctionType(_I32, [_I32, _I8_PTR]), build
        )

    def _nanosleep(self) -> ir.Function:
        if IS_WINDOWS:
            return self._windows_nanosleep()
        return self._declare("nanosleep", ir.FunctionType(_I32, [_I8_PTR, _I8_PTR]))

    def _windows_nanosleep(self) -> ir.Function:
        """`nanosleep` in terms of `Sleep`.

        Windows has no `nanosleep`: mingw-w64 only supplies one in
        winpthreads, which this toolchain does not link. `Sleep` counts
        in **milliseconds**, so a sleep shorter than one is rounded up
        rather than down — `sleep_ns(1)` must not be a busy no-op that
        a loop can spin on.

        The `struct timespec` read here is the `[2 x i64]` that
        `omni.clock.sleep` writes a few lines above. On Windows this
        shim is its only reader, so the two agree by construction and
        the platform's own `timespec` — whose `tv_nsec` is a 32-bit
        `long` there — never comes into it.
        """

        def build(fn, builder):
            request, _remainder = fn.args
            request.name = "req"
            words = builder.bitcast(request, _I64.as_pointer())
            seconds = builder.load(
                builder.gep(words, [ir.Constant(_I64, 0)], inbounds=True)
            )
            nanos = builder.load(
                builder.gep(words, [ir.Constant(_I64, 1)], inbounds=True)
            )
            millis = builder.add(
                builder.mul(seconds, ir.Constant(_I64, 1_000)),
                builder.sdiv(
                    builder.add(nanos, ir.Constant(_I64, 999_999)),
                    ir.Constant(_I64, 1_000_000),
                ),
            )
            # `Sleep` takes a 32-bit count; 24 days is not a sleep any
            # program means, but a truncated one would be a short sleep
            # rather than a long one, which is the worse failure.
            limit = ir.Constant(_I64, 0x7FFF_FFFF)
            millis = builder.select(
                builder.icmp_signed(">", millis, limit), limit, millis
            )
            sleep = self._declare("Sleep", ir.FunctionType(ir.VoidType(), [_I32]))
            builder.call(sleep, [builder.trunc(millis, _I32)])
            builder.ret(ir.Constant(_I32, 0))

        return self._get_or_define(
            "omni.clock.nanosleep", ir.FunctionType(_I32, [_I8_PTR, _I8_PTR]), build
        )

    def clock_read(self, which: str) -> ir.Function:
        """`now_ns()` / `monotonic_ns()` -> i64 nanoseconds."""

        def build(fn, builder):
            clock = ir.Constant(_I32, self._clock_id(which))
            if self._has_nsec_np():
                builder.ret(builder.call(self._clock_gettime_nsec_np(), [clock]))
                return
            # `struct timespec ts; clock_gettime(id, &ts);`
            # then `ts.tv_sec * 1_000_000_000 + ts.tv_nsec`.
            slot = builder.alloca(ir.ArrayType(_I64, 2), name="ts")
            raw = builder.bitcast(slot, _I8_PTR)
            builder.call(self._clock_gettime(), [clock, raw])
            words = builder.bitcast(raw, _I64.as_pointer())
            seconds = builder.load(
                builder.gep(
                    words, [ir.Constant(_I64, self._TIMESPEC_SEC // 8)], inbounds=True
                )
            )
            nanos = builder.load(
                builder.gep(
                    words, [ir.Constant(_I64, self._TIMESPEC_NSEC // 8)], inbounds=True
                )
            )
            builder.ret(
                builder.add(
                    builder.mul(seconds, ir.Constant(_I64, 1_000_000_000)), nanos
                )
            )

        return self._get_or_define(
            f"omni.clock.{which}", ir.FunctionType(_I64, []), build
        )

    def sleep_nanoseconds(self) -> ir.Function:
        """`sleep_ns(n)` — `nanosleep`, with a non-positive `n` a no-op.

        Matching `builtins._sleep_ns`: a duration is normally computed,
        so it goes negative exactly when the deadline has passed, and
        `nanosleep` would answer `EINVAL` where the caller meant "do not
        wait". The early return is the whole difference.

        An interrupted sleep is **not** retried. `nanosleep` returns
        `EINTR` with the remaining time, and resuming would make
        `sleep_ns` ignore the signal that interrupted it; a caller that
        needs a deadline met re-reads the clock, which is the only thing
        that is correct under a signal anyway.
        """

        def build(fn, builder):
            amount = fn.args[0]
            amount.name = "ns"
            done = fn.append_basic_block("sleep.skip")
            go = fn.append_basic_block("sleep.go")
            builder.cbranch(
                builder.icmp_signed(">", amount, ir.Constant(_I64, 0)), go, done
            )

            builder.position_at_end(done)
            builder.ret_void()

            builder.position_at_end(go)
            slot = builder.alloca(ir.ArrayType(_I64, 2), name="ts")
            raw = builder.bitcast(slot, _I8_PTR)
            words = builder.bitcast(raw, _I64.as_pointer())
            billion = ir.Constant(_I64, 1_000_000_000)
            builder.store(
                builder.sdiv(amount, billion),
                builder.gep(words, [ir.Constant(_I64, 0)], inbounds=True),
            )
            builder.store(
                builder.srem(amount, billion),
                builder.gep(words, [ir.Constant(_I64, 1)], inbounds=True),
            )
            builder.call(
                self._nanosleep(), [raw, ir.Constant(_I8_PTR, None)]
            )
            builder.ret_void()

        return self._get_or_define(
            "omni.clock.sleep", ir.FunctionType(ir.VoidType(), [_I64]), build
        )

    def _closedir(self) -> ir.Function:
        return self._declare("closedir", ir.FunctionType(_I32, [_I8_PTR]))

    def _mkdir_raw(self) -> ir.Function:
        if IS_WINDOWS:
            # `_mkdir` takes the path alone — Windows has no mode bits
            # to apply. A shim rather than dropping the argument at the
            # two call sites, so every platform calls the same thing.
            def build(fn, builder):
                path, _mode = fn.args
                path.name = "path"
                mkdir = self._declare("_mkdir", ir.FunctionType(_I32, [_I8_PTR]))
                builder.ret(builder.call(mkdir, [path]))

            return self._get_or_define(
                "omni.fs.mkdir", ir.FunctionType(_I32, [_I8_PTR, _I32]), build
            )
        return self._declare("mkdir", ir.FunctionType(_I32, [_I8_PTR, _I32]))

    def path_exists(self) -> ir.Function:
        """`exists(path)` -> i1. `access(path, F_OK)`, no struct needed."""

        def build(fn, builder):
            path = fn.args[0]
            path.name = "path"
            answer = builder.call(
                self._access(), [path, ir.Constant(_I32, self._F_OK)]
            )
            builder.ret(
                builder.icmp_signed("==", answer, ir.Constant(_I32, 0))
            )

        return self._get_or_define(
            "omni.io.exists", ir.FunctionType(_I1, [_I8_PTR]), build
        )

    def path_is_dir(self) -> ir.Function:
        """`is_dir(path)` -> i1.

        `opendir` succeeds for a directory and fails for everything
        else, and `DIR*` is opaque — so this needs no knowledge of any
        structure's layout. The handle is closed immediately; the
        question was only whether it opened.
        """

        def build(fn, builder):
            path = fn.args[0]
            path.name = "path"
            handle = builder.call(self._opendir(), [path])
            opened = fn.append_basic_block("isdir.opened")
            nope = fn.append_basic_block("isdir.no")
            builder.cbranch(self._is_null(builder, handle), nope, opened)

            builder.position_at_end(opened)
            builder.call(self._closedir(), [handle])
            builder.ret(ir.Constant(_I1, 1))

            builder.position_at_end(nope)
            builder.ret(ir.Constant(_I1, 0))

        return self._get_or_define(
            "omni.io.is_dir", ir.FunctionType(_I1, [_I8_PTR]), build
        )

    def file_size(self) -> ir.Function:
        """`file_size(path, err*)` -> the byte count, or -1 with a message.

        `lseek` to the end, which is what `read_file` already does to
        size its buffer — so this is that half of `read_file` without
        the read.
        """

        def build(fn, builder):
            path, err_out = fn.args
            path.name, err_out.name = "path", "err"
            o_rdonly, _ = self._open_flags()
            fd = builder.call(
                self._open(), [path, ir.Constant(_I32, o_rdonly), ir.Constant(_I32, 0)]
            )
            failed = fn.append_basic_block("size.failed")
            opened = fn.append_basic_block("size.opened")
            builder.cbranch(
                builder.icmp_signed("<", fd, ir.Constant(_I32, 0)), failed, opened
            )

            builder.position_at_end(failed)
            builder.store(self.strerror_now(builder), err_out)
            builder.ret(ir.Constant(_I64, -1))

            builder.position_at_end(opened)
            size = builder.call(
                self._lseek(), [fd, ir.Constant(_I64, 0), ir.Constant(_I32, 2)]
            )
            unseekable = fn.append_basic_block("size.unseekable")
            ok = fn.append_basic_block("size.ok")
            builder.cbranch(
                builder.icmp_signed("<", size, ir.Constant(_I64, 0)), unseekable, ok
            )

            builder.position_at_end(unseekable)
            builder.store(self.strerror_now(builder), err_out)
            builder.call(self._close(), [fd])
            builder.ret(ir.Constant(_I64, -1))

            builder.position_at_end(ok)
            builder.call(self._close(), [fd])
            builder.ret(size)

        return self._get_or_define(
            "omni.io.file_size",
            ir.FunctionType(_I64, [_I8_PTR, _I8_PTR.as_pointer()]),
            build,
        )

    def make_directory(self) -> ir.Function:
        """`mkdir(path)` -> null on success, or a +1 `strerror` message.

        **Parents too, and an existing directory is success** — `mkdir
        -p`, not `mkdir(2)`. Both are "what the caller wanted anyway":
        one level at a time is a loop every caller would write, and
        treating an existing directory as failure makes every caller
        write `if !exists(p) { mkdir(p) }`, which is a race as well as
        noise.

        Walks the path once, calling `mkdir` at each `/`. A failure that
        is `EEXIST` is ignored — checking first and creating second is
        the race this avoids — and any other failure is reported with
        the partial path still created, which is what `mkdir -p` does.
        """

        def build(fn, builder):
            path = fn.args[0]
            path.name = "path"
            length = self.string_length(builder, path)
            # A mutable copy, so each prefix can be NUL-terminated in
            # place and restored. One allocation for the whole walk.
            scratch = self.string_alloc(
                builder, builder.add(length, ir.Constant(_I64, 1)),
                known_length=length,
            )
            builder.call(
                self.cg._memcpy(),
                [scratch, path, builder.add(length, ir.Constant(_I64, 1))],
            )
            cursor = self._alloca(builder, _I64, "i")
            builder.store(ir.Constant(_I64, 0), cursor)

            top = fn.append_basic_block("mkdir.top")
            body = fn.append_basic_block("mkdir.body")
            separator = fn.append_basic_block("mkdir.sep")
            step = fn.append_basic_block("mkdir.step")
            final = fn.append_basic_block("mkdir.final")
            builder.branch(top)

            builder.position_at_end(top)
            builder.cbranch(
                builder.icmp_signed("<", builder.load(cursor), length), body, final
            )

            builder.position_at_end(body)
            here = builder.load(cursor)
            byte = builder.load(builder.gep(scratch, [here], inbounds=True))
            # A separator at position 0 is the leading `/` of an
            # absolute path, and `mkdir("")` is not a thing to attempt.
            builder.cbranch(
                builder.and_(
                    builder.icmp_unsigned("==", byte, ir.Constant(_I8, 47)),
                    builder.icmp_signed(">", here, ir.Constant(_I64, 0)),
                ),
                separator,
                step,
            )

            builder.position_at_end(separator)
            builder.store(ir.Constant(_I8, 0), builder.gep(scratch, [here], inbounds=True))
            builder.call(
                self._mkdir_raw(), [scratch, ir.Constant(_I32, 0o777)]
            )
            builder.store(ir.Constant(_I8, 47), builder.gep(scratch, [here], inbounds=True))
            builder.branch(step)

            builder.position_at_end(step)
            builder.store(builder.add(here, ir.Constant(_I64, 1)), cursor)
            builder.branch(top)

            builder.position_at_end(final)
            made = builder.call(self._mkdir_raw(), [scratch, ir.Constant(_I32, 0o777)])
            self.emit_release(builder, scratch)
            good = fn.append_basic_block("mkdir.ok")
            check = fn.append_basic_block("mkdir.check")
            builder.cbranch(
                builder.icmp_signed("==", made, ir.Constant(_I32, 0)), good, check
            )

            builder.position_at_end(good)
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(check)
            # `EEXIST` is success: the directory is there, which is what
            # was asked for. Checked *after* the attempt rather than
            # before it, so two processes racing both succeed.
            message = self.strerror_now(builder)
            already = fn.append_basic_block("mkdir.already")
            failed = fn.append_basic_block("mkdir.failed")
            builder.cbranch(
                builder.call(self.path_is_dir(), [path]), already, failed
            )

            builder.position_at_end(already)
            self.emit_release(builder, message)
            builder.ret(ir.Constant(_I8_PTR, None))

            builder.position_at_end(failed)
            builder.ret(message)

        return self._get_or_define(
            "omni.io.mkdir", ir.FunctionType(_I8_PTR, [_I8_PTR]), build
        )

    def append_file(self) -> ir.Function:
        """`append_file(path, contents)` -> null, or a +1 message.

        `write_file` with `O_APPEND` instead of `O_TRUNC`, including its
        short-write retry: `write(2)` may stop early, and treating one
        short write as success is the classic way a file ends up
        silently truncated.
        """

        def build(fn, builder):
            path, contents = fn.args
            path.name, contents.name = "path", "contents"
            fd = builder.call(
                self._open(),
                [
                    path,
                    ir.Constant(_I32, self._append_flags()),
                    ir.Constant(_I32, 0o666),
                ],
            )
            failed = fn.append_basic_block("append.failed")
            opened = fn.append_basic_block("append.opened")
            builder.cbranch(
                builder.icmp_signed("<", fd, ir.Constant(_I32, 0)), failed, opened
            )

            builder.position_at_end(failed)
            builder.ret(self.strerror_now(builder))

            builder.position_at_end(opened)
            remaining = self._alloca(builder, _I64, "left")
            cursor = self._alloca(builder, _I8_PTR, "at")
            builder.store(self.string_length(builder, contents), remaining)
            builder.store(contents, cursor)

            loop = fn.append_basic_block("append.loop")
            more = fn.append_basic_block("append.more")
            broke = fn.append_basic_block("append.broke")
            done = fn.append_basic_block("append.done")
            builder.branch(loop)

            builder.position_at_end(loop)
            builder.cbranch(
                builder.icmp_signed(">", builder.load(remaining), ir.Constant(_I64, 0)),
                more,
                done,
            )

            builder.position_at_end(more)
            wrote = builder.call(
                self.cg._write(), [fd, builder.load(cursor), builder.load(remaining)]
            )
            keep = fn.append_basic_block("append.keep")
            builder.cbranch(
                builder.icmp_signed("<=", wrote, ir.Constant(_I64, 0)), broke, keep
            )

            builder.position_at_end(keep)
            builder.store(builder.sub(builder.load(remaining), wrote), remaining)
            builder.store(
                builder.gep(builder.load(cursor), [wrote], inbounds=True), cursor
            )
            builder.branch(loop)

            builder.position_at_end(broke)
            message = self.strerror_now(builder)
            builder.call(self._close(), [fd])
            builder.ret(message)

            builder.position_at_end(done)
            builder.call(self._close(), [fd])
            builder.ret(ir.Constant(_I8_PTR, None))

        return self._get_or_define(
            "omni.io.append_file",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR]),
            build,
        )

    @staticmethod
    def _append_flags() -> int:
        """`O_WRONLY|O_CREAT|O_APPEND`, from the host's own `os`.

        Resolved rather than hardcoded for `_open_flags`' reason: these
        constants differ between Darwin and Linux, and the host is the
        target.
        """
        import os

        return os.O_WRONLY | os.O_CREAT | os.O_APPEND

    #: Where `d_name` sits inside `struct dirent`, per platform.
    #:
    #: **The one place in this file that knows a structure's layout**,
    #: and it is here because POSIX offers no way to list a directory
    #: without one: `readdir` returns a `struct dirent*` and the name is
    #: a field inside it. Every other filesystem call above was chosen
    #: specifically to avoid this (see the M44 comment).
    #:
    #:   Darwin   ino_t(8) d_seekoff(8) d_reclen(2) d_namlen(2)
    #:            d_type(1) -> 21
    #:   glibc    ino_t(8) d_off(8) d_reclen(2) d_type(1) -> 19
    #:   mingw-w64  d_ino(4) d_reclen(2) d_namlen(2) -> 8
    #:
    #: mingw-w64's `struct dirent` is its own, not either POSIX one: its
    #: `d_ino` is a `long`, which is **32 bits** on Windows, and there
    #: is no `d_type` field at all. 19 would have read from the middle
    #: of the name.
    #:
    #: Both are published, stable ABIs — Darwin's since the 64-bit inode
    #: default in 10.6, glibc's since LFS. Darwin's is only the layout
    #: we get because `_readdir` names the variant that produces it; see
    #: there for the one-byte bug that comes of letting the symbol
    #: choose.
    #:
    #: It is still the kind of constant that is silently wrong when
    #: wrong, so two things catch it: `_name_of_entry` refuses an empty
    #: name at runtime, and `tests/test_file_io.py` compares `list_dir`
    #: against `os.listdir` over names of several lengths.
    @staticmethod
    def _dirent_name_offset() -> int:
        import sys

        return {"darwin": 21, "win32": 8}.get(sys.platform, 19)

    def list_directory(self) -> ir.Function:
        """`list_dir(path, err*)` -> a +1 `Array<String>`, or null.

        `.` and `..` are skipped, matching `os.listdir` and every
        high-level API: a caller walking a tree does not want them, and
        forgetting to skip them is how a walk becomes infinite.

        The result is **sorted** before it is returned. `readdir` hands
        back entries in whatever order the filesystem keeps them, which
        is not the order `os.listdir` produces — so an unsorted answer
        would make the two runtimes print different things for the same
        directory. Sorting makes the result a function of the
        directory's contents, which is the only form the differential
        oracle can check.
        """
        elem = _I8_PTR

        def build(fn, builder):
            path, err_out = fn.args
            path.name, err_out.name = "path", "err"
            handle = builder.call(self._opendir(), [path])
            failed = fn.append_basic_block("ls.failed")
            opened = fn.append_basic_block("ls.opened")
            builder.cbranch(self._is_null(builder, handle), failed, opened)

            builder.position_at_end(failed)
            builder.store(self.strerror_now(builder), err_out)
            builder.ret(ir.Constant(self.array_ptr_type(elem), None))

            builder.position_at_end(opened)
            names = builder.call(
                self.array_new(elem), [ir.Constant(_I64, 0)]
            )
            loop = fn.append_basic_block("ls.loop")
            got = fn.append_basic_block("ls.got")
            keep = fn.append_basic_block("ls.keep")
            skip = fn.append_basic_block("ls.skip")
            finish = fn.append_basic_block("ls.finish")
            builder.branch(loop)

            builder.position_at_end(loop)
            entry = builder.call(self._readdir(), [handle])
            builder.cbranch(self._is_null(builder, entry), finish, got)

            builder.position_at_end(got)
            name = builder.gep(
                entry,
                [ir.Constant(_I64, self._dirent_name_offset())],
                inbounds=True,
            )
            # **No directory entry has an empty name.** So if one looks
            # empty, `_dirent_name_offset` is wrong for this platform
            # and every name is being read from the wrong place. That
            # was a silent corruption once (see `_readdir`); it is a
            # panic now, because a `list_dir` quietly returning
            # `bcdef.txt` is worse than one that stops.
            empty = builder.icmp_unsigned(
                "==",
                builder.load(builder.gep(name, [ir.Constant(_I64, 0)], inbounds=True)),
                ir.Constant(_I8, 0),
            )
            bad_layout = fn.append_basic_block("ls.bad_layout")
            named = fn.append_basic_block("ls.named")
            builder.cbranch(empty, bad_layout, named)

            builder.position_at_end(bad_layout)
            self.emit_panic(
                builder,
                self.cg.build_message(
                    "error: list_dir read an empty directory entry name — the "
                    "dirent layout this build assumes does not match this "
                    "platform's. This is a bug in Omni, not in your program."
                ),
            )

            builder.position_at_end(named)
            builder.cbranch(self._is_dot_entry(builder, name), skip, keep)

            builder.position_at_end(keep)
            # Copied out: the `dirent` is the library's buffer and the
            # next `readdir` may overwrite it, so a String pointing at
            # it would change under the array holding it.
            length = builder.call(self.cg._strlen(), [name])
            copy = self.string_alloc(
                builder, builder.add(length, ir.Constant(_I64, 1)),
                known_length=length,
            )
            builder.call(
                self.cg._memcpy(),
                [copy, name, builder.add(length, ir.Constant(_I64, 1))],
            )
            builder.call(self.array_push(elem), [names, copy])
            # `array_push` takes its own reference to the element, so
            # the +1 this function made is handed over and released.
            self.emit_release(builder, copy)
            builder.branch(loop)

            builder.position_at_end(skip)
            builder.branch(loop)

            builder.position_at_end(finish)
            builder.call(self._closedir(), [handle])
            builder.call(self.array_sort("string"), [names])
            builder.ret(names)

        return self._get_or_define(
            "omni.io.list_dir",
            ir.FunctionType(
                self.array_ptr_type(elem), [_I8_PTR, _I8_PTR.as_pointer()]
            ),
            build,
        )

    def _is_dot_entry(self, builder: ir.IRBuilder, name: ir.Value) -> ir.Value:
        """Is this `.` or `..`?

        Compared byte by byte rather than with two `strcmp`s: the test is
        "first byte is a dot, and the rest is empty or one more dot",
        which is three loads and no call.
        """
        first = builder.load(builder.gep(name, [ir.Constant(_I64, 0)], inbounds=True))
        second = builder.load(builder.gep(name, [ir.Constant(_I64, 1)], inbounds=True))
        third = builder.load(builder.gep(name, [ir.Constant(_I64, 2)], inbounds=True))
        dot = ir.Constant(_I8, 46)
        nul = ir.Constant(_I8, 0)
        is_dot = builder.icmp_unsigned("==", first, dot)
        only = builder.icmp_unsigned("==", second, nul)
        dotdot = builder.and_(
            builder.icmp_unsigned("==", second, dot),
            builder.icmp_unsigned("==", third, nul),
        )
        return builder.and_(is_dot, builder.or_(only, dotdot))

    def write_file(self) -> ir.Function:
        """`omni.io.write_file(path, contents)` -> null on success, or a
        +1 `strerror` message. A partial write is retried until the
        buffer is drained or the descriptor refuses — `write` is allowed
        to stop short, and treating one short write as success is the
        classic way a file ends up silently truncated."""

        def build(fn, builder):
            path, contents = fn.args
            path.name, contents.name = "path", "contents"
            _, create_flags = self._open_flags()
            fd = builder.call(
                self._open(),
                [path, ir.Constant(_I32, create_flags), ir.Constant(_I32, 0o644)],
            )
            failed = builder.append_basic_block("io.failed")
            opened = builder.append_basic_block("io.opened")
            builder.cbranch(
                builder.icmp_signed("<", fd, ir.Constant(_I32, 0)), failed, opened
            )

            builder.position_at_end(failed)
            builder.ret(self.strerror_now(builder))

            builder.position_at_end(opened)
            total = builder.call(self.cg._strlen(), [contents])
            written = builder.alloca(_I64, name="written")
            builder.store(ir.Constant(_I64, 0), written)
            cond = builder.function.append_basic_block("io.cond")
            body = builder.function.append_basic_block("io.body")
            short = builder.function.append_basic_block("io.short")
            done = builder.function.append_basic_block("io.done")
            builder.branch(cond)

            builder.position_at_end(cond)
            so_far = builder.load(written)
            builder.cbranch(builder.icmp_signed("<", so_far, total), body, done)

            builder.position_at_end(body)
            so_far = builder.load(written)
            n = builder.call(
                self.cg._write(),
                [
                    fd,
                    builder.gep(contents, [so_far], inbounds=True),
                    builder.sub(total, so_far),
                ],
            )
            builder.store(builder.add(so_far, n), written)
            builder.cbranch(builder.icmp_signed("<=", n, ir.Constant(_I64, 0)), short, cond)

            builder.position_at_end(short)
            message = self.strerror_now(builder)
            builder.call(self._close(), [fd])
            builder.ret(message)

            builder.position_at_end(done)
            builder.call(self._close(), [fd])
            builder.ret(ir.Constant(_I8_PTR, None))

        return self._get_or_define(
            "omni.io.write_file",
            ir.FunctionType(_I8_PTR, [_I8_PTR, _I8_PTR]),
            build,
        )

    def build_args(self) -> ir.Function:
        """`omni.args(argc, argv)` -> `Array<String>` holding `argv[1:]`.

        Built fresh on each reference rather than cached in a global:
        it is a +1 value like any other array, so caching one would need
        a second ownership rule (an immortal count, or a teardown that
        nothing else has). Programs read `args` once.
        """

        def build(fn, builder):
            argc, argv = fn.args
            argc.name, argv.name = "argc", "argv"
            count = builder.sext(argc, _I64)
            # `argc` is at least 1 in any hosted program, but a binary
            # invoked through a raw `execve` with an empty vector is
            # allowed to see 0 — and `0 - 1` elements would allocate
            # nonsense.
            count = builder.select(
                builder.icmp_signed("<", count, ir.Constant(_I64, 1)),
                ir.Constant(_I64, 1),
                count,
            )
            length = builder.sub(count, ir.Constant(_I64, 1))
            array = builder.call(self.array_new(_I8_PTR), [length])
            data = self.array_data(builder, array)

            index = builder.alloca(_I64, name="i")
            builder.store(ir.Constant(_I64, 0), index)
            cond = builder.function.append_basic_block("args.cond")
            body = builder.function.append_basic_block("args.body")
            done = builder.function.append_basic_block("args.done")
            builder.branch(cond)

            builder.position_at_end(cond)
            i = builder.load(index)
            builder.cbranch(builder.icmp_signed("<", i, length), body, done)

            builder.position_at_end(body)
            i = builder.load(index)
            source = builder.load(
                builder.gep(argv, [builder.add(i, ir.Constant(_I64, 1))], inbounds=True)
            )
            size = builder.call(self.cg._strlen(), [source])
            copy = self.string_alloc(builder, builder.add(size, ir.Constant(_I64, 1)))
            builder.call(self.cg._strcpy(), [copy, source])
            builder.store(copy, builder.gep(data, [i], inbounds=True))
            builder.store(builder.add(i, ir.Constant(_I64, 1)), index)
            builder.branch(cond)

            builder.position_at_end(done)
            builder.store(length, self._field(builder, array, 0))
            builder.ret(array)

        return self._get_or_define(
            "omni.args",
            ir.FunctionType(self.array_ptr_type(_I8_PTR), [_I32, _I8_PTR.as_pointer()]),
            build,
        )
