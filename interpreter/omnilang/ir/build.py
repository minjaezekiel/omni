"""Building OmniIR, including SSA construction.

Local variables in Omni are mutable and assigned in loops and branches;
OmniIR is SSA. Something has to bridge that, and there are two ways to do
it. The usual one is to give every local a stack slot, emit loads and
stores, and run a `mem2reg` pass afterwards to promote them — which is
what LLVM does, because C can take the address of a local and some slots
genuinely cannot be promoted.

Omni has no address-of operator, no reference parameters, and no closures
capturing by reference. A local's storage can never be observed by
anything other than that local's name, so *every* local is promotable and
the memory round trip is pure waste — waste that also has to be undone
before any Phase D analysis can see anything useful. So SSA is
constructed directly, by Braun et al.'s algorithm ("Simple and Efficient
Construction of Static Single Assignment Form", CC 2013), which builds
minimal SSA in one pass with no dominance frontiers and no separate
promotion step.

The algorithm is stated in terms of phi nodes; here it produces block
arguments instead (see `core.py` for why OmniIR has those). The
translation is direct: "add an operand to this phi" becomes "append an
argument to every branch that targets this block".

One invariant this relies on and the verifier enforces: **a `cond_br`'s
two targets must be different blocks.** With phis, two edges from one
branch to one block are merely awkward; with block arguments they are
ambiguous, because there would be two argument lists for what a reader
sees as one edge. Lowering never needs it — an `if` with two empty arms
still gets two distinct blocks that each branch to the join — so the
invariant costs nothing and removes a whole class of subtle breakage.
"""

from __future__ import annotations

from typing import Any

from ..types import Type
from .core import (
    VOID,
    Block,
    BlockArg,
    Const,
    Function,
    Inst,
    IRError,
    Module,
    Param,
    Undef,
    Value,
)
from .opcodes import OPCODES


class IRBuilder:
    """Emits instructions into a function, and constructs SSA as it goes.

    Variables are identified by an opaque string key. Scoping and
    shadowing are the caller's problem on purpose: the builder should not
    have to know that Omni blocks shadow, and the lowering already knows
    which declaration each name refers to.
    """

    def __init__(self, function: Function) -> None:
        self.function = function
        self.block: Block | None = None
        # block id -> variable key -> the value that variable holds at
        # the end of that block.
        self._defs: dict[int, dict[str, Value]] = {}
        self._types: dict[str, Type] = {}
        # Variable keys are uniqued by the caller so that two scopes' `x`
        # are two variables. That suffix is bookkeeping, not something a
        # reader of the IR should have to see, so the source name is kept
        # alongside it for printing.
        self._display: dict[str, str] = {}
        # Block arguments that turned out to be trivial, mapped to what
        # replaced them.
        #
        # Removal can happen *during* a recursive variable read, deeper
        # in the cascade than the frame that is about to cache the
        # result — so a frame can hold a value that was valid when it
        # was computed and stale by the time it is stored. Rewriting the
        # `_defs` table at removal time cannot fix that, because the
        # stale write has not happened yet. Forwarding can, because it
        # is consulted on the way out. See `_resolve`.
        #
        # Keyed by the *object*, not by `id()`. A removed argument is
        # unreferenced the moment it leaves `block.args`, so its id can
        # be handed straight back to the next allocation — and an
        # id-keyed table would then forward an unrelated value. Holding
        # the key object keeps it alive and makes the lookup exact.
        # (`Value` hashes and compares by identity, so this is still an
        # identity map.)
        self._replaced: dict[Value, Value] = {}

    # -- blocks ----------------------------------------------------------

    def new_block(self, label: str = "bb") -> Block:
        block = self.function.new_block(label)
        self._defs[id(block)] = {}
        return block

    def position_at(self, block: Block) -> None:
        self.block = block

    def seal(self, block: Block) -> None:
        """Declare that `block` will gain no further predecessors.

        Sealing is what lets SSA construction resolve a variable read
        that had to be deferred. A loop header is the reason the concept
        exists: its back edge does not exist yet when its body is being
        lowered, so a read inside the loop cannot yet know where the value
        comes from.
        """
        if block._sealed:
            return
        for key, arg in list(block._incomplete.items()):
            self._add_arg_operands(key, arg)
        block._incomplete.clear()
        block._sealed = True

    # -- variables --------------------------------------------------------

    def write_variable(
        self,
        key: str,
        value: Value,
        block: Block | None = None,
        display: str | None = None,
    ) -> None:
        target = block if block is not None else self.block
        assert target is not None
        self._defs.setdefault(id(target), {})[key] = value
        self._types.setdefault(key, value.type)
        if display is not None:
            self._display.setdefault(key, display)

    def read_variable(self, key: str, block: Block | None = None) -> Value:
        target = block if block is not None else self.block
        assert target is not None
        local = self._defs.setdefault(id(target), {})
        if key in local:
            resolved = self._resolve(local[key])
            local[key] = resolved
            return resolved
        return self._read_recursive(key, target)

    def _resolve(self, value: Value) -> Value:
        """Follow a value through any trivial block arguments that have
        been removed since it was computed.

        Chains are possible — removing one argument can make another
        trivial — so this walks to a fixed point. The visited set is
        paranoia rather than necessity: a cycle would mean an argument
        was replaced by something that resolves back to it, which the
        triviality check rules out, and an infinite loop inside the
        compiler is a much worse failure than an assertion.
        """
        seen: set[Value] = set()
        while value in self._replaced and value not in seen:
            seen.add(value)
            value = self._replaced[value]
        return value

    def _read_recursive(self, key: str, block: Block) -> Value:
        if not block._sealed:
            # The predecessors aren't all known yet, so where the value
            # comes from can't be decided. Take an argument now and fill
            # in every caller's side of it at seal time.
            arg = block.add_arg(self._types.get(key, VOID), self._display.get(key, key))
            block._incomplete[key] = arg
            value: Value = arg
        elif len(block.preds) == 1:
            value = self.read_variable(key, block.preds[0])
        elif not block.preds:
            # Unreachable, or the entry block reading a variable that was
            # never written. The type checker rejects use-before-assign,
            # so this marks a path it already proved impossible.
            value = Undef(self._types.get(key, VOID), key)
        else:
            # Write the argument into the map *before* filling it in:
            # a loop whose body reads the variable would otherwise
            # recurse forever back through the back edge.
            arg = block.add_arg(self._types.get(key, VOID), self._display.get(key, key))
            self._defs[id(block)][key] = arg
            value = self._add_arg_operands(key, arg)
        value = self._resolve(value)
        self._defs[id(block)][key] = value
        return value

    def _add_arg_operands(self, key: str, arg: BlockArg) -> Value:
        block = arg.block
        for pred in block.preds:
            incoming = self.read_variable(key, pred)
            if arg.type is VOID and incoming.type is not VOID:
                # The first real value to arrive fixes the argument's
                # type. A variable's type is fixed by the front end, so
                # every later incoming value agrees with this one.
                arg.type = incoming.type
            _append_branch_arg(pred, block, arg.index, incoming)
        return self._try_remove_trivial_arg(arg)

    def _try_remove_trivial_arg(self, arg: BlockArg) -> Value:
        """Drop a block argument that carries no information.

        An argument is trivial when every predecessor passes the same
        value, or passes the argument itself (which is what a loop-
        carried variable that is never reassigned looks like). Braun et
        al.'s `tryRemoveTrivialPhi`, and the reason this produces
        *minimal* SSA rather than a block argument for every variable in
        every block.

        **`undef` counts as agreement too**, for the same reason the
        argument itself does: it is the absence of information, not a
        second value. It arrives from a predecessor the front end has
        already made unreachable — a `break` leaves a loop's step block
        with no way in, and that block still branches to the header with
        `undef` for every variable it never got a definition of. Treating
        that as a disagreement keeps an argument alive that carries one
        real value on every path anyone can take, and if the variable's
        type is managed the argument is *owned*, so the verifier then
        demands a release for a reference that was never taken. An
        ordinary `break` inside a nested loop did not compile before
        this. LLVM's own phi simplification folds `undef` the same way.
        """
        block = arg.block
        if not _is_complete(arg):
            # Still being filled in: some predecessor has not been given
            # this argument yet, so "do all predecessors pass the same
            # value" has no answer. Reached through the recursion at the
            # end of this function, which can walk into a block whose own
            # arguments are mid-construction.
            return arg

        same: Value | None = None
        for pred in block.preds:
            incoming = _branch_arg(pred, block, arg.index)
            if incoming is arg or incoming is same or isinstance(incoming, Undef):
                continue
            if same is not None:
                return arg
            same = incoming
        if same is None:
            same = Undef(arg.type, arg.name)

        # Braun et al.'s "users that are phis" — here, the block
        # arguments that received this one across an edge. Collected
        # *before* the replacement, and by looking up which argument slot
        # actually got it rather than trying every argument of every
        # successor.
        dependents = _receiving_args(arg)

        _replace_all_uses(arg, same)
        for pred in block.preds:
            _remove_branch_arg(pred, block, arg.index)
        block.args.pop(arg.index)
        for index, remaining in enumerate(block.args):
            remaining.index = index
        self._replaced[arg] = same
        for definitions in self._defs.values():
            for key, value in list(definitions.items()):
                if value is arg:
                    definitions[key] = same

        # Removing one argument can make another trivial — the classic
        # case being two mutually-referential loop arguments.
        for other in dependents:
            if other is not arg and other in other.block.args:
                self._try_remove_trivial_arg(other)
        return same

    # -- instructions -------------------------------------------------------

    def emit(
        self,
        op: str,
        operands: tuple[Value, ...] = (),
        type_: Type = VOID,
        attrs: dict[str, Any] | None = None,
        name: str = "",
        origin: object | None = None,
    ) -> Inst:
        if op not in OPCODES:
            raise IRError(f"unknown opcode '{op}'")
        assert self.block is not None, "no block is being built"
        inst = Inst(op, operands, type_, attrs, name, origin)
        return self.block.append(inst)

    # -- terminators ----------------------------------------------------------

    def br(self, target: Block, args: tuple[Value, ...] = ()) -> Inst:
        assert self.block is not None
        target.preds.append(self.block)
        return self.emit("br", args, VOID, {"targets": (target,)})

    def cond_br(
        self,
        condition: Value,
        then_block: Block,
        else_block: Block,
        then_args: tuple[Value, ...] = (),
        else_args: tuple[Value, ...] = (),
    ) -> Inst:
        if then_block is else_block:
            raise IRError(
                "cond_br's targets must be distinct blocks — with block "
                "arguments, two edges to one block have two argument lists "
                "for what reads as a single edge (see build.py)"
            )
        assert self.block is not None
        then_block.preds.append(self.block)
        else_block.preds.append(self.block)
        return self.emit(
            "cond_br",
            (condition,) + then_args + else_args,
            VOID,
            {"targets": (then_block, else_block), "then_argc": len(then_args)},
        )

    def switch(
        self, value: Value, default: Block, cases: tuple[tuple[int, Block], ...]
    ) -> Inst:
        """A multi-way branch on an integer, for `match` (M29).

        Carries no block arguments on any edge — a match arm reads its
        payload out of the subject it already has — so there is no
        per-target argument list to get wrong.
        """
        assert self.block is not None
        targets = [default]
        values = []
        for case_value, block in cases:
            if block is default or block in targets:
                raise IRError(
                    "switch's targets must be distinct blocks — two edges to "
                    "one block read as a single edge (see build.py's cond_br)"
                )
            targets.append(block)
            values.append(case_value)
        for block in targets:
            block.preds.append(self.block)
        return self.emit(
            "switch",
            (value,),
            VOID,
            {"targets": tuple(targets), "cases": tuple(values)},
        )

    def ret(self, value: Value | None = None) -> Inst:
        return self.emit("ret", () if value is None else (value,))


# -- branch-argument plumbing -----------------------------------------------
#
# With block arguments the values crossing an edge live in the *branch*,
# so SSA construction has to reach back into an already-emitted
# terminator to add, read, or remove one. These three functions are the
# only place that knows how a terminator's operands are laid out.


def _arg_slice(terminator: Inst, target: Block) -> tuple[int, int]:
    """Where `target`'s arguments sit in the terminator's operand list."""
    if terminator.op == "br":
        return 0, len(terminator.operands)
    if terminator.op == "cond_br":
        then_block, else_block = terminator.successors()
        then_argc = terminator.attrs["then_argc"]
        if target is then_block:
            return 1, then_argc
        assert target is else_block
        return 1 + then_argc, len(terminator.operands) - 1 - then_argc
    raise IRError(f"'{terminator.op}' does not branch to a block with arguments")


def _terminator_of(pred: Block, target: Block) -> Inst:
    terminator = pred.terminator
    if terminator is None:
        raise IRError(f"^{pred.label} is a predecessor of ^{target.label} but has no terminator")
    return terminator


def _append_branch_arg(pred: Block, target: Block, index: int, value: Value) -> None:
    terminator = _terminator_of(pred, target)
    start, count = _arg_slice(terminator, target)
    at = start + min(index, count)
    operands = list(terminator.operands)
    operands.insert(at, value)
    terminator.operands = tuple(operands)
    value.uses.append(terminator)
    if terminator.op == "cond_br" and target is terminator.successors()[0]:
        terminator.attrs["then_argc"] += 1


def _branch_arg(pred: Block, target: Block, index: int) -> Value:
    terminator = _terminator_of(pred, target)
    start, count = _arg_slice(terminator, target)
    if index >= count:
        raise IRError(
            f"^{pred.label} passes {count} argument(s) to ^{target.label}, "
            f"but argument {index} was asked for"
        )
    return terminator.operands[start + index]


def _remove_branch_arg(pred: Block, target: Block, index: int) -> None:
    terminator = _terminator_of(pred, target)
    start, _ = _arg_slice(terminator, target)
    operands = list(terminator.operands)
    removed = operands.pop(start + index)
    terminator.operands = tuple(operands)
    if terminator in removed.uses:
        removed.uses.remove(terminator)
    if terminator.op == "cond_br" and target is terminator.successors()[0]:
        terminator.attrs["then_argc"] -= 1


def _is_complete(arg: BlockArg) -> bool:
    """Whether every predecessor already passes this argument.

    An argument created for an unsealed block exists before any
    predecessor carries it, and one created during `_add_arg_operands` is
    only partway filled in while that loop runs. Asking whether such an
    argument is trivial is meaningless, and asking a branch for an
    operand it does not have yet is an error.
    """
    for pred in arg.block.preds:
        terminator = pred.terminator
        if terminator is None:
            return False
        _, count = _arg_slice(terminator, arg.block)
        if arg.index >= count:
            return False
    return True


def _receiving_args(arg: BlockArg) -> list[BlockArg]:
    """The block arguments that `arg` is passed to across an edge.

    These are the "phi users" Braun et al.'s algorithm revisits after
    removing a trivial phi: if this value flowed into another block's
    argument, that argument may have just become trivial too.
    """
    receiving: list[BlockArg] = []
    for use in arg.uses:
        if not isinstance(use, Inst) or use.op not in ("br", "cond_br"):
            continue
        for target in use.successors():
            start, count = _arg_slice(use, target)
            for offset in range(min(count, len(target.args))):
                if use.operands[start + offset] is arg:
                    receiving.append(target.args[offset])
    return receiving


def _replace_all_uses(old: Value, new: Value) -> None:
    for use in list(old.uses):
        use.replace_operand(old, new)
    old.uses.clear()
