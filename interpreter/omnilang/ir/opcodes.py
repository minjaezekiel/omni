"""The OmniIR instruction set.

One table, not one class per opcode. The table is the single place that
knows an instruction's arity, whether it terminates a block, whether it
can be deleted when its result is unused, and — the part that matters
most for Phase D — what it does to the reference counts of its operands.

Keeping that in a table is a deliberate bet about where this code is
going. D3 (RC elision), D4 (escape analysis), D5 (cycle collection), D9
(layout and bounds-check elimination) each add instructions and each add
a pass. With a class per opcode, every new instruction means a new branch
in the printer, the verifier, and every pass that walks instructions.
With a table, a pass asks the table and keeps working.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .core import Ownership, VoidType, is_managed

if TYPE_CHECKING:  # pragma: no cover
    from .core import Inst


@dataclass(frozen=True)
class OpcodeInfo:
    """What the compiler knows about one instruction."""

    name: str

    #: How many value operands, or None for variadic.
    arity: int | None = 0

    #: Ends its block. Nothing may follow it.
    terminator: bool = False

    #: Observably does something beyond producing its result — writes
    #: memory, performs I/O, can panic. An instruction *without* effects
    #: and without uses is dead and may be deleted; one with effects may
    #: not be, however unused its result.
    effects: bool = False

    #: How the result is owned.
    #:   "natural"  — +1 if the result type is managed (a fresh object)
    #:   "borrowed" — +0, aliasing memory some other value owns
    #:   "void"     — no result
    ownership: str = "void"

    #: Operand indices whose +1 this instruction takes over. After a
    #: consuming instruction the operand must not be dropped again —
    #: that is a double-free, and the verifier says so.
    consumes: tuple[int, ...] = ()

    #: Consumes every operand. For the variadic instructions where that
    #: is the rule — `class_new` takes ownership of each field
    #: initializer — since a fixed index tuple cannot express it.
    consumes_all: bool = False

    #: Operand indices that must be an lvalue-ish reference (a GlobalRef
    #: or FuncRef) rather than an ordinary SSA value.
    symbolic: tuple[int, ...] = ()

    #: Attribute keys this opcode requires.
    attrs: tuple[str, ...] = ()


def _op(name: str, **kwargs) -> OpcodeInfo:
    return OpcodeInfo(name, **kwargs)


#: Every instruction OmniIR understands, keyed by opcode name.
OPCODES: dict[str, OpcodeInfo] = {
    info.name: info
    for info in (
        # -- integer and float arithmetic --------------------------------
        # `idiv`/`imod` carry effects because a zero divisor panics: the
        # result being unused does not make the division removable.
        _op("iadd", arity=2, ownership="natural"),
        _op("isub", arity=2, ownership="natural"),
        _op("imul", arity=2, ownership="natural"),
        _op("idiv", arity=2, ownership="natural", effects=True),
        _op("imod", arity=2, ownership="natural", effects=True),
        _op("ineg", arity=1, ownership="natural"),
        _op("fadd", arity=2, ownership="natural"),
        _op("fsub", arity=2, ownership="natural"),
        _op("fmul", arity=2, ownership="natural"),
        _op("fdiv", arity=2, ownership="natural"),
        _op("fneg", arity=1, ownership="natural"),
        _op("not", arity=1, ownership="natural"),
        # `pred` is one of ==, !=, <, <=, >, >=. Signedness comes from the
        # operand type, not from the predicate.
        _op("icmp", arity=2, ownership="natural", attrs=("pred",)),
        _op("fcmp", arity=2, ownership="natural", attrs=("pred",)),
        # -- numeric conversions -----------------------------------------
        _op("sitofp", arity=1, ownership="natural"),
        _op("trunc", arity=1, ownership="natural"),
        _op("sext", arity=1, ownership="natural"),
        _op("zext", arity=1, ownership="natural"),
        # -- reference counting ------------------------------------------
        # The two instructions this whole milestone exists to make
        # visible.
        #
        # `dup` *produces* a value rather than just bumping a count, the
        # way OSSA's `copy_value` does. That is what makes ownership a
        # property of an SSA value instead of a property of the counter
        # behind it: `%b = dup %a` says the function now holds two
        # references, one borrowed and one owned, and each has a name the
        # verifier can follow. A void `dup` could not express turning a
        # borrowed value into an owned one at all.
        #
        # It has no effects on purpose. An unused `dup` is dead and may
        # simply be deleted, which is the most basic form of the elision
        # D3 exists to do. `drop` does have effects — it can run a
        # destructor, which is arbitrary observable code — so removing
        # one is never plain dead-code elimination but a deliberate
        # ownership argument.
        _op("dup", arity=1, ownership="natural"),
        _op("drop", arity=1, effects=True, consumes=(0,)),
        # -- objects ------------------------------------------------------
        # Variadic: one operand per field, in layout order. Each is
        # consumed, because the new object's field becomes the owner.
        _op(
            "class_new",
            arity=None,
            ownership="natural",
            effects=True,
            consumes_all=True,
            attrs=("class",),
        ),
        _op("field_load", arity=1, ownership="borrowed", attrs=("field",)),
        _op("field_store", arity=2, effects=True, consumes=(1,), attrs=("field",)),
        # -- module-level slots -------------------------------------------
        _op("global_load", arity=1, ownership="borrowed", symbolic=(0,)),
        _op("global_store", arity=2, effects=True, consumes=(1,), symbolic=(0,)),
        # -- arrays --------------------------------------------------------
        # `array_get` borrows: reading an element does not transfer its
        # +1, matching the convention M26b settled on (loads are +0).
        _op("array_new", arity=None, ownership="natural", effects=True, attrs=("element",)),
        _op("array_push", arity=2, effects=True, consumes=(1,)),
        _op("array_get", arity=2, ownership="borrowed", effects=True),
        _op("array_set", arity=3, effects=True, consumes=(2,)),
        _op("array_len", arity=1, ownership="natural"),
        _op("array_pop", arity=1, ownership="natural", effects=True),
        _op("array_contains", arity=2, ownership="natural"),
        # -- maps -----------------------------------------------------------
        _op("map_new", arity=0, ownership="natural", effects=True, attrs=("key", "value")),
        _op("map_set", arity=3, effects=True, consumes=(1, 2)),
        _op("map_get", arity=2, ownership="borrowed", effects=True),
        _op("map_has", arity=2, ownership="natural"),
        _op("map_remove", arity=2, effects=True),
        _op("map_keys", arity=1, ownership="natural", effects=True),
        _op("map_values", arity=1, ownership="natural", effects=True),
        _op("map_len", arity=1, ownership="natural"),
        # -- strings ---------------------------------------------------------
        # Unmanaged for now, so none of these produce an owned value —
        # see `core.is_managed` and the M26b-2 note in the roadmap.
        _op("str_concat", arity=2, ownership="natural"),
        # `pred` is "==" or "!=" — content comparison, never a pointer
        # compare, which would silently answer a different question.
        _op("str_eq", arity=2, ownership="natural", attrs=("pred",)),
        _op("str_len", arity=1, ownership="natural"),
        # Substring search, for `needle in haystack` — the one case where
        # `in` does not mean element-wise membership.
        _op("str_contains", arity=2, ownership="natural"),
        # Bounds-checked, so it can panic.
        _op("str_index", arity=2, ownership="natural", effects=True),
        _op("to_str", arity=1, ownership="natural"),
        # -- calls -------------------------------------------------------------
        # Operand 0 is the callee; the rest are arguments, passed
        # borrowed. A callee that keeps an argument dups it itself.
        _op("call", arity=None, ownership="natural", effects=True, symbolic=(0,)),
        _op("print", arity=None, effects=True, attrs=("newline",)),
        # -- terminators ---------------------------------------------------------
        # `targets` holds the blocks control may reach; the verifier and
        # every CFG walk read it rather than pattern-matching on opcode.
        _op("br", arity=None, terminator=True, attrs=("targets",)),
        _op("cond_br", arity=None, terminator=True, attrs=("targets", "then_argc")),
        _op("ret", arity=None, terminator=True, consumes=(0,)),
        # `exit` and `panic` never return, so they terminate a block just
        # as `ret` does — which is what lets the verifier insist every
        # block ends in a terminator without special-casing them.
        _op("exit", arity=1, terminator=True, effects=True),
        _op("panic", arity=1, terminator=True, effects=True),
        _op("unreachable", arity=0, terminator=True),
    )
}


def result_ownership(inst: "Inst") -> Ownership:
    """What the holder of `inst`'s result owes.

    Read off the opcode table rather than guessed from the type: an
    `array_get` and a `class_new` can both produce a `Point`, but only
    one of them produced a *fresh* one.
    """
    info = OPCODES[inst.op]
    if info.ownership == "void" or isinstance(inst.type, VoidType):
        return Ownership.TRIVIAL
    if not is_managed(inst.type):
        return Ownership.TRIVIAL
    if info.ownership == "borrowed":
        return Ownership.BORROWED
    return Ownership.OWNED


def consumes_operand(inst: "Inst", index: int) -> bool:
    """Whether `inst` takes over the +1 of operand `index`.

    `ret` is the one opcode whose answer depends on more than the table:
    it is variadic (`ret` with no value, or with one), so index 0 is only
    consumed when there is an operand to consume.
    """
    info = OPCODES[inst.op]
    if index >= len(inst.operands):
        return False
    return info.consumes_all or index in info.consumes
