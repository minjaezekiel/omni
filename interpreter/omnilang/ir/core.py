"""OmniIR — the typed, ownership-annotated SSA intermediate representation.

Phase D, D2. Until now Omni went straight from AST to LLVM: `infer.py`
computed a type for every expression and discarded it, and
`llvm_codegen.py` walked the raw AST, re-deriving what it needed as it
went. That worked, and it was verified — but it made every optimisation
in Phase D unreachable, because RC elision (Perceus/Lobster), escape
analysis, region inference and bounds-check elimination (ABCD) are all
dataflow algorithms over SSA. You cannot run a dataflow algorithm on a
tree walk. This module is what makes them possible; D2d's cleanup
deleted the tree walk once they were.

Three design decisions, each deliberate:

**1. Block arguments, not phi nodes.** A `phi` says "my value depends on
which predecessor jumped here", which puts the dataflow edge in the
*successor* while the control edge lives in the *predecessor* — the two
have to be kept in step by hand, and inserting a block splits every phi
in its successors. Block arguments put both on the same edge: a branch
carries its values with it, exactly like a call. Swift's SIL, MLIR and
Cranelift all made this choice, and for OmniIR there is a second reason
that matters more: **ownership**. A phi has no obvious place to say
whether the incoming value was owned or borrowed, whereas a block
argument is just a value with an ownership kind like any other.

**2. Ownership is explicit and in the IR.** `dup` and `drop` are real
instructions, not something the backend sprinkles in during lowering.
This is the whole point of the milestone: you cannot *elide* a retain
that was never written down. Swift built OSSA for precisely this reason.
Today's backend emits a retain at every site that might need one and a
release at every scope exit, which the D1 baseline measured at 6-7 RC
operations per allocation; making them first-class instructions is the
precondition for driving that number down in D3.

**3. Language types, not machine types.** OmniIR is typed with
`omnilang.types.Type` — `Array<Int>`, `Point`, `Option<String>` — not
with LLVM's `i64`/`%struct*`. Lowering to machine types happens once, at
the very end. An escape analysis needs to know that a value is a `Point`
that flows into a field of an escaping object; that it will eventually be
an `i8*` tells it nothing.

A fourth property falls out of Omni's design rather than being chosen:
**every local variable can live in SSA.** Omni has no address-of
operator, no reference parameters, and no closures capturing by
reference, so a local's storage can never be observed by anything but
that local's own name. There is no "address-taken" escape hatch to fall
back on, and `build.py` therefore constructs SSA directly rather than
emitting stack slots and promoting them afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterator

from ..types import Type


# -- types --------------------------------------------------------------


@dataclass(frozen=True)
class VoidType(Type):
    """The type of an instruction that produces no value — `store`,
    `drop`, `br`, `ret`. Distinct from the language's `nil`: `nil` is a
    value a program can hold, void is the absence of one, and conflating
    them would let a program bind the result of a `drop`."""

    def __str__(self) -> str:
        return "void"


VOID = VoidType()


# -- ownership ----------------------------------------------------------


class Ownership(Enum):
    """What a value obliges its holder to do.

    The vocabulary is Perceus's and OSSA's: a value is either owned (+1,
    and someone must eventually consume or drop it), borrowed (+0, valid
    only for as long as some *other* owner keeps it alive), or trivial
    (not reference-counted at all, so neither obligation applies).

    The verifier enforces this rather than trusting it, because the
    failure mode of getting it wrong is a use-after-free rather than a
    leak — the same reason ARC was built as its own milestone (M26b)
    instead of being bolted onto classes.
    """

    TRIVIAL = "trivial"
    OWNED = "owned"
    BORROWED = "borrowed"

    def __str__(self) -> str:
        return self.value


def is_managed(type_: Type) -> bool:
    """Whether values of this type participate in reference counting.

    Deliberately narrow, and deliberately matching what the backend
    actually heap-allocates: classes, arrays, maps and — since M26b-2 —
    strings all carry an ARC header; scalars do not.

    `String` joining this list is what makes a concatenated buffer
    reclaimable, and it needed no new machinery anywhere in this
    package: `_own_temporary`, `_as_owned` and the scope-exit drops all
    ask this one question, so strings picked up the same ownership
    discipline classes already had. A string *literal* is the one thing
    that stays free of it, and does so through `Const` being trivial
    rather than through a special case here — see `Const.ownership`.
    """
    from ..types import (
        AnyType,
        ArrayType,
        ClassTypeRef,
        EnumTypeRef,
        FunctionType,
        MapType,
        OptionType,
        ResultType,
        StringType,
        TaskType,
    )

    # `Task<T>` joined in M28c. A task is a heap object with a lifetime
    # like any other: its destructor destroys the coroutine, so a spawned
    # task that goes out of scope reclaims its frame through the same
    # path a dropped Array reclaims its buffer.
    #
    # The sum types joined in M29, and `Option`/`Result` are on this list
    # for the same reason a user `enum` is: they *are* enums, lowered by
    # the same machinery, so leaving them off would mean a value that
    # allocates and never releases. The leak counter said `alloc=3
    # free=0` the first time an enum ran natively, which is how the
    # omission was found rather than reasoned about.
    # `Any` joined in M38. A dynamic value is a heap box carrying a tag
    # and a payload, allocated through the same allocator with the same
    # header — so a `Map<String, Any>` releases its values exactly the
    # way a `Map<String, String>` does, with no new drop path. See ADR #52.
    return isinstance(
        type_,
        (
            AnyType,
            ClassTypeRef,
            ArrayType,
            MapType,
            StringType,
            TaskType,
            EnumTypeRef,
            OptionType,
            ResultType,
            # M35 — a function value is a managed closure box, reclaimed
            # by the same ARC path as every other Omni aggregate.
            FunctionType,
        ),
    )


def natural_ownership(type_: Type) -> Ownership:
    """The ownership a freshly produced value of this type carries."""
    return Ownership.OWNED if is_managed(type_) else Ownership.TRIVIAL


# -- values -------------------------------------------------------------


class Value:
    """Anything an instruction can take as an operand.

    Every value is defined exactly once (that is what makes this SSA),
    and knows its own type and ownership. `uses` is maintained by the
    builder so that a later pass can ask "who consumes this?" without
    re-scanning the function — the question every RC-elision decision
    turns on.
    """

    __slots__ = ("type", "name", "uses")

    def __init__(self, type_: Type, name: str = "") -> None:
        self.type = type_
        self.name = name
        self.uses: list[Inst] = []

    @property
    def ownership(self) -> Ownership:
        return natural_ownership(self.type)

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        # Identity, not structure: two distinct instructions computing
        # `x + 1` are two distinct SSA values, and a pass that treats
        # them as one would be doing CSE by accident.
        return self is other


class Const(Value):
    """A compile-time constant. Always trivial, including a string
    literal, whose type *is* managed.

    That is not an oversight but the point of the immortal refcount
    M26b-2 gives literal globals: a literal is never freed, so it owes
    nothing and is owed nothing, and calling it trivial removes every
    retain and release around it. `let s = "hi"` costs exactly what it
    cost before strings were counted at all — zero. An array literal is
    a different thing entirely, being built by instructions rather than
    named by a constant.
    """

    __slots__ = ("value",)

    def __init__(self, type_: Type, value: object) -> None:
        super().__init__(type_)
        self.value = value

    @property
    def ownership(self) -> Ownership:
        return Ownership.TRIVIAL


class Undef(Value):
    """A value that is never read on any path that reaches it.

    Produced by SSA construction when a variable is genuinely unset on
    some path into a block. Reaching one at runtime would be a bug in the
    front end, not in the program: the type checker rejects use of an
    unassigned local before lowering ever runs, so `undef` marks a path
    the checker already proved unreachable.
    """

    __slots__ = ()

    @property
    def ownership(self) -> Ownership:
        return Ownership.TRIVIAL


class Param(Value):
    """A function parameter.

    Borrowed, following the calling convention M26b settled on: a callee
    does not own its arguments, so passing a value to a function costs no
    retain. A callee that needs to *keep* an argument (storing it into a
    field, returning it) emits an explicit `dup`, which is exactly the
    kind of decision D3 will later prove unnecessary and remove.
    """

    __slots__ = ("index",)

    def __init__(self, type_: Type, index: int, name: str = "") -> None:
        super().__init__(type_, name)
        self.index = index

    @property
    def ownership(self) -> Ownership:
        return Ownership.TRIVIAL if not is_managed(self.type) else Ownership.BORROWED


class BlockArg(Value):
    """A block parameter — OmniIR's replacement for a phi node.

    Owned when its type is managed: a value that flows across a control
    edge into a loop header has to be owned there, or nothing keeps it
    alive across the back edge. Every predecessor is therefore obliged to
    pass a +1 value, which the verifier checks.
    """

    __slots__ = ("block", "index")

    def __init__(self, type_: Type, block: "Block", index: int, name: str = "") -> None:
        super().__init__(type_, name)
        self.block = block
        self.index = index


class GlobalRef(Value):
    """A reference to a module-level `let`/`var` slot. Not an SSA value
    itself — it names memory, and is only ever the operand of a
    `global_load`/`global_store`."""

    __slots__ = ("global_name",)

    def __init__(self, type_: Type, global_name: str) -> None:
        super().__init__(type_, global_name)
        self.global_name = global_name

    @property
    def ownership(self) -> Ownership:
        return Ownership.BORROWED if is_managed(self.type) else Ownership.TRIVIAL


class FuncRef(Value):
    """A reference to a function, as the callee of a `call`. Omni has no
    first-class functions in the native backend yet, so this only ever
    appears in callee position — but naming it as a value keeps `call`
    uniform with every other instruction instead of needing a string
    field the verifier can't check."""

    __slots__ = ("func_name",)

    def __init__(self, type_: Type, func_name: str) -> None:
        super().__init__(type_, func_name)
        self.func_name = func_name

    @property
    def ownership(self) -> Ownership:
        return Ownership.TRIVIAL


# -- instructions -------------------------------------------------------


class Inst(Value):
    """An instruction, which *is* its own result value (as in LLVM).

    `op` names the opcode; `opcodes.py` holds what each one means —
    arity, result type rule, whether it consumes or borrows its operands,
    and whether it terminates a block. Keeping that in a table rather
    than in a class per opcode is what lets D3-D10 add instructions
    without touching the printer, the verifier and every pass in turn.

    `attrs` carries the non-value operands: a field name, a class name, a
    comparison predicate. They are attributes rather than operands
    precisely because no dataflow pass should ever try to trace them.
    """

    __slots__ = ("op", "operands", "attrs", "block", "origin")

    def __init__(
        self,
        op: str,
        operands: tuple[Value, ...],
        type_: Type,
        attrs: dict | None = None,
        name: str = "",
        origin: object | None = None,
    ) -> None:
        super().__init__(type_, name)
        self.op = op
        self.operands = operands
        self.attrs = attrs or {}
        self.block: Block | None = None
        # The AST node this came from, for diagnostics. Kept as a plain
        # reference rather than a position tuple so an error can be
        # reported through the same machinery the front end uses.
        self.origin = origin

    @property
    def ownership(self) -> Ownership:
        from .opcodes import result_ownership

        return result_ownership(self)

    @property
    def is_terminator(self) -> bool:
        from .opcodes import OPCODES

        return OPCODES[self.op].terminator

    def successors(self) -> tuple["Block", ...]:
        """The blocks this instruction may transfer control to. Empty for
        everything that isn't a terminator."""
        return tuple(self.attrs.get("targets", ()))

    def replace_operand(self, old: Value, new: Value) -> None:
        if old is new:
            return
        replaced = tuple(new if o is old else o for o in self.operands)
        if replaced != self.operands:
            self.operands = replaced
            if self in old.uses:
                old.uses.remove(self)
            new.uses.append(self)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Inst {self.op} : {self.type}>"


# -- blocks and functions -----------------------------------------------


class Block:
    """A basic block: a straight-line run of instructions ending in
    exactly one terminator."""

    __slots__ = ("label", "args", "instructions", "function", "preds", "_sealed", "_incomplete")

    def __init__(self, label: str, function: "Function | None" = None) -> None:
        self.label = label
        self.args: list[BlockArg] = []
        self.instructions: list[Inst] = []
        self.function = function
        self.preds: list[Block] = []
        # SSA-construction bookkeeping (see build.py). A block is sealed
        # once every predecessor it will ever have is known; until then a
        # variable read inside it may need a block argument that cannot
        # be resolved yet.
        self._sealed = False
        self._incomplete: dict[str, BlockArg] = {}

    @property
    def terminator(self) -> Inst | None:
        if self.instructions and self.instructions[-1].is_terminator:
            return self.instructions[-1]
        return None

    @property
    def is_terminated(self) -> bool:
        return self.terminator is not None

    def successors(self) -> tuple["Block", ...]:
        term = self.terminator
        return term.successors() if term is not None else ()

    def add_arg(self, type_: Type, name: str = "") -> BlockArg:
        arg = BlockArg(type_, self, len(self.args), name)
        self.args.append(arg)
        return arg

    def append(self, inst: Inst) -> Inst:
        if self.is_terminated:
            raise IRError(
                f"block '{self.label}' already ends in "
                f"'{self.instructions[-1].op}' — nothing can follow a terminator"
            )
        inst.block = self
        self.instructions.append(inst)
        for operand in inst.operands:
            operand.uses.append(inst)
        return inst

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Block {self.label} ({len(self.instructions)} insts)>"


@dataclass
class Global:
    """A module-level `let`/`var`.

    `initializer` is set when the value is a compile-time constant;
    otherwise the slot starts zeroed and `main` stores into it in program
    order, which is what today's backend already does.
    """

    name: str
    type: Type
    initializer: object | None = None
    mutable: bool = False
    #: ADR #84 -- a global another object defines. This module reads
    #: and writes it, but must not lay it out or initialize it: state
    #: has one home, and a second definition is a program that links,
    #: runs, and counts twice.
    is_declaration: bool = False


class Function:
    """A function, method, or `main`."""

    __slots__ = (
        "name",
        "params",
        "return_type",
        "blocks",
        "_names",
        "is_method",
        "is_coroutine",
        "origin",
        "is_declaration",
    )

    def __init__(
        self,
        name: str,
        params: list[Param],
        return_type: Type,
        is_method: bool = False,
        is_coroutine: bool = False,
        origin: object | None = None,
        is_declaration: bool = False,
    ) -> None:
        self.name = name
        self.params = params
        self.return_type = return_type
        self.blocks: list[Block] = []
        # ADR #84 — a function this module *calls* but does not define,
        # because another object defines it. Until separate compilation
        # there was no such thing: a program was one unit, so every
        # function it could name it also contained, and "no blocks" could
        # only mean a lowering bug. It still means that for anything not
        # marked here, which is why this is a flag rather than an absence.
        self.is_declaration = is_declaration
        self.is_method = is_method
        # M28b — an `async def`. `return_type` stays the *plain* type the
        # source declared: the `Task<T>` wrapping describes what a caller
        # sees, and OmniIR describes what the function computes. The
        # coroutine shape (an LLVM function returning a handle, with the
        # value held in a promise across a final suspend) belongs to code
        # generation, not to the IR.
        self.is_coroutine = is_coroutine
        self.origin = origin
        self._names: dict[str, int] = {}

    @property
    def entry(self) -> Block:
        if not self.blocks:
            raise IRError(f"function '{self.name}' has no entry block")
        return self.blocks[0]

    def new_block(self, label: str = "bb") -> Block:
        # Labels are made unique here rather than by the caller, so a
        # lowering pass can name blocks after what they mean ("then",
        # "loop.body") without tracking collisions itself.
        count = self._names.get(label, 0)
        self._names[label] = count + 1
        block = Block(label if count == 0 else f"{label}{count}", self)
        self.blocks.append(block)
        return block

    def instructions(self) -> Iterator[Inst]:
        for block in self.blocks:
            yield from block.instructions

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Function {self.name}/{len(self.params)}>"


@dataclass(frozen=True)
class EnumLayout:
    """An enum as the IR sees it: an ordered variant list, each with its
    own payload types.

    **Variant order is the discriminant.** The tag is the index into
    `variants`, so it is recorded here rather than derived anywhere else
    — the constructor, the `match` lowering and the destructor all have
    to agree on the same number, and one table is how they do.

    `Option<T>` and `Result<T, E>` are described by this too, built on
    demand per concrete instantiation (`Option.i64`, `Result.i64.p_i8`).
    They are enums that happen to be spelled by the language rather than
    by the programmer, and giving them a second representation would mean
    a second `match`.
    """

    name: str
    variants: tuple[tuple[str, tuple[Type, ...]], ...] = ()

    def tag_of(self, variant: str) -> int:
        for index, (name, _) in enumerate(self.variants):
            if name == variant:
                return index
        raise IRError(f"enum '{self.name}' has no variant '{variant}'")

    def payload_of(self, variant: str) -> tuple[Type, ...]:
        for name, types in self.variants:
            if name == variant:
                return types
        raise IRError(f"enum '{self.name}' has no variant '{variant}'")


@dataclass(frozen=True)
class ClassLayout:
    """A class as the IR sees it: an ordered field list and the methods
    defined on it.

    Field *order* is recorded because it is currently declaration order
    and D9 will reorder by alignment; making the layout an explicit
    object now means that change has somewhere to live other than
    scattered index arithmetic in the backend.
    """

    name: str
    fields: tuple[tuple[str, Type], ...] = ()
    methods: tuple[str, ...] = ()
    # M30 — the `weak`/`unowned` fields, by name. Their `fields` entry
    # carries the *target* type (`Node`, not `Node?`): a weak field stores
    # a raw pointer to its target and bumps the target's weak count rather
    # than its strong one, so the storage is a `Node*`, and the `Option`
    # a weak read produces is built on demand. A field is in at most one of
    # these sets; a plain strong field is in neither.
    weak_fields: frozenset[str] = frozenset()
    unowned_fields: frozenset[str] = frozenset()
    #: Whether instances are reference counted and reached through a
    #: pointer (`ref class`), or stored inline and copied (`class`).
    #:
    #: Defaults `True` — today's behaviour — so every `ClassLayout` built
    #: by hand in the IR tests stays correct without an edit, and so a
    #: layout that reaches the backend without going through
    #: `_declare_classes` cannot accidentally claim to be a value type.
    #: Getting that default the wrong way round would be a
    #: use-after-free rather than a type error. See docs/value-types.md.
    is_ref: bool = True

    def field_index(self, field_name: str) -> int:
        for index, (name, _) in enumerate(self.fields):
            if name == field_name:
                return index
        raise IRError(f"class '{self.name}' has no field '{field_name}'")

    def field_type(self, field_name: str) -> Type:
        return self.fields[self.field_index(field_name)][1]


@dataclass(frozen=True)
class ClosureLayout:
    """A closure as the IR sees it (M35): the impl function's symbol and
    the ordered types of the values it captures.

    The box is laid out `{ i8* code, capture0, capture1, ... }` — capture
    order is the order `freevars.free_names` returned, which both runtimes
    share, so `make_closure`, `closure_capture` and the destructor all
    agree on which slot is which the same way an enum's variant order is
    its discriminant."""

    name: str
    impl: str
    captures: tuple[Type, ...] = ()


#: M38 — the tags an `any_box`/`any_unbox` instruction carries, in the
#: order that *is* the runtime discriminant. One entry per concrete type
#: the dynamic box holds; the names are the Omni spellings, so a failed
#: unbox reports "expected Int, found String" straight from this table.
#: See ADR #52.
ANY_TAGS: tuple[str, ...] = ("None", "Int", "Float", "Bool", "String")

#: The tags whose payload is a managed pointer, so the box's destructor
#: knows which ones to release. Derived here rather than re-listed at the
#: two call sites that need it.
ANY_MANAGED_TAGS: frozenset[str] = frozenset({"String"})


@dataclass(frozen=True)
class ExternFunction:
    """M38 — a foreign function: a signature, a library, and no body.

    Deliberately *not* a `Function` with zero blocks. A `Function` is
    something this compiler emits and owns; an extern is something the
    linker supplies, and every pass that walks `module.functions`
    (verification, definition, the leak oracle) would have to special-
    case an empty one. Keeping them in a separate table means those
    passes need no change at all.

    Every type here is a register-passed scalar — the checker refuses
    the rest at the declaration (ADR #51), so there is no ownership
    transfer at this boundary for the IR to describe.
    """

    name: str
    params: tuple[Type, ...]
    return_type: Type
    lib: str


class Module:
    """A whole compilation unit."""

    __slots__ = ("name", "functions", "globals", "classes", "enums", "closures", "externs")

    def __init__(self, name: str = "omni_module") -> None:
        self.name = name
        self.functions: dict[str, Function] = {}
        self.globals: dict[str, Global] = {}
        self.classes: dict[str, ClassLayout] = {}
        self.enums: dict[str, EnumLayout] = {}
        self.closures: dict[str, ClosureLayout] = {}
        self.externs: dict[str, ExternFunction] = {}

    def add_function(self, function: Function) -> Function:
        if function.name in self.functions:
            raise IRError(f"function '{function.name}' is already defined")
        self.functions[function.name] = function
        return function

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Module {self.name} ({len(self.functions)} functions)>"


class IRError(Exception):
    """A malformed-IR error.

    Distinct from `OmniTypeError` and `LLVMCodegenError`: those report a
    problem with the *user's* program, this one reports a bug in the
    compiler itself. A user should never see it, which is exactly why it
    is raised eagerly rather than tolerated.
    """
