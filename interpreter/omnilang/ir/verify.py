"""The OmniIR verifier.

An IR is only worth having if it is trustworthy, and the way to make it
trustworthy is to check it rather than to be careful. Every pass in
Phase D rewrites this IR; a pass that produces something malformed should
fail here, loudly, next to the pass that did it — not three stages later
as a miscompiled binary or a use-after-free that only shows up under
`leaks` on someone else's machine.

What is checked:

- **Structure** — one terminator per block, at the end; every block
  reachable; arity and required attributes matching the opcode table.
- **SSA dominance** — every use is dominated by its definition. This is
  the invariant that makes "the value is available here" a property you
  can rely on rather than hope for.
- **Control-flow edges** — a branch passes exactly as many arguments as
  its target block declares, of the right types, and every block's
  predecessor list agrees with the branches that actually target it.
- **Ownership** — the part that would otherwise cost a use-after-free.
  Every owned value must be consumed, and no owned value may be consumed
  twice on the same path.
- **Cleanup coverage (D2e)** — every owned value is consumed on *every*
  path out of its definition, not merely on some path.

The ownership rules are checked with the dominator tree rather than by
counting: `if c { drop x } else { drop x }` consumes `x` twice
syntactically and is perfectly correct, while two sequential drops are a
double free. The difference is exactly whether one consuming use
dominates the other.

Coverage is a separate, path-sensitive question, and it is the one that
kept costing real leaks. "Has at least one consumer" was all the
ownership check asked, so a value dropped at the *end* of a loop passed
even though a `return` inside the loop left without dropping it. Five
leaks across three milestones were that shape, every one of them found
by `leaks --atExit` on a program big enough to notice rather than by the
compiler. `_check_cleanup_coverage` walks the CFG forward from each
definition and reports any path that reaches a `ret` still holding it,
which turns the whole class into a compile-time error on any program at
all.
"""

from __future__ import annotations

from .core import (
    Block,
    BlockArg,
    Const,
    FuncRef,
    Function,
    GlobalRef,
    Inst,
    IRError,
    Module,
    Ownership,
    Param,
    Undef,
    Value,
    VoidType,
)
from .opcodes import OPCODES, branch_destination, consumes_operand


class VerificationError(IRError):
    """Malformed IR. Always a compiler bug, never a user error."""


def _fail(function: Function, message: str) -> "VerificationError":
    return VerificationError(f"in @{function.name}: {message}")


# -- dominance ----------------------------------------------------------


def reachable_blocks(function: Function) -> list[Block]:
    """The blocks reachable from the entry, in reverse postorder.

    Reverse postorder matters: it is the order the dominator computation
    converges fastest in, and the order every forward dataflow analysis
    in Phase D will want.
    """
    visited: set[int] = set()
    postorder: list[Block] = []

    # Iterative rather than recursive — a deeply nested Omni function
    # would otherwise blow the Python stack while compiling, which is a
    # compiler crash on a valid program.
    stack: list[tuple[Block, int]] = [(function.entry, 0)]
    visited.add(id(function.entry))
    while stack:
        block, index = stack.pop()
        successors = block.successors()
        if index < len(successors):
            stack.append((block, index + 1))
            successor = successors[index]
            if id(successor) not in visited:
                visited.add(id(successor))
                stack.append((successor, 0))
        else:
            postorder.append(block)
    postorder.reverse()
    return postorder


def compute_dominators(function: Function) -> dict[int, Block]:
    """Immediate dominators, by the Cooper-Harvey-Kennedy iterative
    algorithm. Returns `id(block) -> immediate dominator`; the entry
    block maps to itself."""
    order = reachable_blocks(function)
    position = {id(block): index for index, block in enumerate(order)}
    idom: dict[int, Block] = {id(function.entry): function.entry}

    def intersect(a: Block, b: Block) -> Block:
        while a is not b:
            while position[id(a)] > position[id(b)]:
                a = idom[id(a)]
            while position[id(b)] > position[id(a)]:
                b = idom[id(b)]
        return a

    changed = True
    while changed:
        changed = False
        for block in order[1:]:
            candidate: Block | None = None
            for pred in block.preds:
                if id(pred) not in position or id(pred) not in idom:
                    continue
                candidate = pred if candidate is None else intersect(candidate, pred)
            if candidate is not None and idom.get(id(block)) is not candidate:
                idom[id(block)] = candidate
                changed = True
    return idom


def dominates(idom: dict[int, Block], a: Block, b: Block) -> bool:
    """Whether every path from the entry to `b` passes through `a`."""
    current: Block | None = b
    while current is not None:
        if current is a:
            return True
        parent = idom.get(id(current))
        current = None if parent is current else parent
    return False


def _defining_block(value: Value) -> Block | None:
    if isinstance(value, Inst):
        return value.block
    if isinstance(value, BlockArg):
        return value.block
    return None


def _available_at(idom: dict[int, Block], value: Value, user: Inst) -> bool:
    """Whether `value` is definitely defined wherever `user` runs."""
    definition = _defining_block(value)
    if definition is None:
        # A parameter, constant, global or function reference — available
        # everywhere in the function by construction.
        return True
    assert user.block is not None
    if definition is not user.block:
        return dominates(idom, definition, user.block)
    # Same block: the definition has to come first. A block argument
    # always precedes every instruction in its own block.
    if isinstance(value, BlockArg):
        return True
    instructions = user.block.instructions
    return instructions.index(value) < instructions.index(user)


# -- the checks ----------------------------------------------------------


def verify_function(function: Function) -> None:
    if function.is_declaration:
        # Another object defines it (ADR #84). There is no body to check
        # here, and the *absence* of one is the whole point -- so the one
        # thing worth verifying is that nothing has since given it one,
        # which would mean this module both declares and defines it.
        if function.blocks:
            raise _fail(function, "is declared as defined elsewhere but has blocks")
        return
    if not function.blocks:
        raise _fail(function, "has no blocks")
    if function.entry.args:
        raise _fail(
            function,
            f"entry block ^{function.entry.label} takes arguments — "
            f"a function's incoming values are its parameters",
        )
    if function.entry.preds:
        raise _fail(function, f"entry block ^{function.entry.label} has predecessors")

    _check_structure(function)
    _check_edges(function)

    idom = compute_dominators(function)
    reachable = {id(block) for block in reachable_blocks(function)}

    _check_dominance(function, idom, reachable)
    _check_ownership(function, idom, reachable)
    _check_cleanup_coverage(function, reachable)


def _check_structure(function: Function) -> None:
    for block in function.blocks:
        if not block.instructions:
            raise _fail(function, f"block ^{block.label} is empty")
        terminator = block.instructions[-1]
        if not terminator.is_terminator:
            raise _fail(
                function,
                f"block ^{block.label} ends in '{terminator.op}', which is not a terminator",
            )
        for inst in block.instructions[:-1]:
            if inst.is_terminator:
                raise _fail(
                    function,
                    f"block ^{block.label} has terminator '{inst.op}' before its end",
                )

        for inst in block.instructions:
            info = OPCODES.get(inst.op)
            if info is None:
                raise _fail(function, f"unknown opcode '{inst.op}'")
            if info.arity is not None and len(inst.operands) != info.arity:
                raise _fail(
                    function,
                    f"'{inst.op}' takes {info.arity} operand(s), got {len(inst.operands)}",
                )
            for key in info.attrs:
                if key not in inst.attrs:
                    raise _fail(function, f"'{inst.op}' is missing required attribute '{key}'")
            for index in info.symbolic:
                if index < len(inst.operands) and not isinstance(
                    inst.operands[index], (GlobalRef, FuncRef)
                ):
                    raise _fail(
                        function,
                        f"'{inst.op}' operand {index} must name a global or function",
                    )
            if inst.block is not block:
                raise _fail(function, f"'{inst.op}' claims to be in the wrong block")


def _check_edges(function: Function) -> None:
    actual_preds: dict[int, list[Block]] = {id(block): [] for block in function.blocks}
    for block in function.blocks:
        terminator = block.terminator
        if terminator is None:
            continue
        for successor in terminator.successors():
            if successor.function is not function:
                raise _fail(
                    function, f"^{block.label} branches to a block in another function"
                )
            actual_preds[id(successor)].append(block)

        if terminator.op == "br":
            _check_arg_types(function, block, terminator.successors()[0], terminator.operands)
        elif terminator.op == "cond_br":
            then_argc = terminator.attrs["then_argc"]
            then_block, else_block = terminator.successors()
            _check_arg_types(
                function, block, then_block, terminator.operands[1 : 1 + then_argc]
            )
            _check_arg_types(
                function, block, else_block, terminator.operands[1 + then_argc :]
            )

    for block in function.blocks:
        recorded = sorted(id(p) for p in block.preds)
        computed = sorted(id(p) for p in actual_preds[id(block)])
        if recorded != computed:
            raise _fail(
                function,
                f"^{block.label}'s predecessor list disagrees with the branches "
                f"that actually target it ({len(block.preds)} recorded, "
                f"{len(actual_preds[id(block)])} found)",
            )


def _check_arg_types(
    function: Function, source: Block, target: Block, args: tuple[Value, ...]
) -> None:
    if len(args) != len(target.args):
        raise _fail(
            function,
            f"^{source.label} passes {len(args)} argument(s) to ^{target.label}, "
            f"which declares {len(target.args)}",
        )
    for index, (arg, declared) in enumerate(zip(args, target.args)):
        if not _types_agree(arg.type, declared.type):
            raise _fail(
                function,
                f"^{source.label} passes {arg.type} as ^{target.label} "
                f"argument {index}, which is declared {declared.type}",
            )


def _types_agree(actual, declared) -> bool:
    """Whether an operand's type is acceptable where `declared` is
    expected.

    `Any` matches anything on purpose: it is Omni's gradual-typing escape
    hatch (see `types.AnyType`), and a verifier that rejected it would be
    rejecting programs the language deliberately allows.
    """
    from ..types import AnyType

    return isinstance(actual, AnyType) or isinstance(declared, AnyType) or actual == declared


def _check_dominance(function: Function, idom: dict[int, Block], reachable: set[int]) -> None:
    for block in function.blocks:
        if id(block) not in reachable:
            continue
        for inst in block.instructions:
            for operand in inst.operands:
                if not _available_at(idom, operand, inst):
                    definition = _defining_block(operand)
                    where = f"^{definition.label}" if definition else "?"
                    raise _fail(
                        function,
                        f"'{inst.op}' in ^{block.label} uses a value defined in "
                        f"{where}, which does not dominate it — not SSA",
                    )


def _check_ownership(function: Function, idom: dict[int, Block], reachable: set[int]) -> None:
    """Every owned value is consumed, and never twice on one path.

    This is the check that pays for the whole verifier. M26b's own worst
    bug — every allocation leaking, invisible in program output and found
    only because someone ran `leaks` — was an ownership-bookkeeping
    mistake of exactly this shape.
    """
    owned: list[tuple[Value, Block]] = []
    for block in function.blocks:
        if id(block) not in reachable:
            continue
        for arg in block.args:
            if arg.ownership is Ownership.OWNED:
                owned.append((arg, block))
        for inst in block.instructions:
            if inst.ownership is Ownership.OWNED:
                owned.append((inst, block))

    for value, definition in owned:
        consumers: list[_ConsumePoint] = []
        # Deduplicated by identity: an instruction that names the same
        # value in two operand positions appears twice in `uses`, and
        # counting it twice would report a double free that isn't one.
        # What *does* matter is whether it *consumes* it twice — and, for
        # a branch, whether it does so twice *on the same edge*. Once per
        # edge is not a double free: the program takes one of them.
        for use in dict.fromkeys(value.uses):
            if use.block is None or id(use.block) not in reachable:
                continue
            here = 0
            per_edge: dict[int, list] = {}
            for index, operand in enumerate(use.operands):
                if operand is not value or not consumes_operand(use, index):
                    continue
                destination = branch_destination(use, index)
                if destination is None or destination.block is None:
                    here += 1
                else:
                    entry = per_edge.setdefault(id(destination.block), [destination.block, 0])
                    entry[1] += 1
            if here > 1 or any(count > 1 for _, count in per_edge.values()):
                raise _fail(
                    function,
                    f"{_describe(value)} is consumed twice by the same "
                    f"'{use.op}' in ^{use.block.label} — a double free",
                )
            position = use.block.instructions.index(use)
            if here:
                consumers.append(_ConsumePoint(use, position, None))
            for head, _ in per_edge.values():
                consumers.append(_ConsumePoint(use, position, head))

        if not consumers and _can_reach_a_return(function, reachable, definition):
            raise _fail(
                function,
                f"{_describe(value)} is owned but never consumed — "
                f"it needs a 'drop', or an instruction that takes ownership of it",
            )
        for i, first in enumerate(consumers):
            for second in consumers[i + 1 :]:
                if _consumed_again(value, first, second) or _consumed_again(
                    value, second, first
                ):
                    raise _fail(
                        function,
                        f"{_describe(value)} is consumed by '{first.inst.op}' in "
                        f"^{first.inst.block.label} and again by '{second.inst.op}' in "
                        f"^{second.inst.block.label}, on the same path — a double free",
                    )


def _can_reach_a_return(function: Function, reachable: set[int], origin: Block) -> bool:
    """Whether control leaving `origin` can reach a `ret` at all.

    The "owned but never consumed" check above is about a value that
    leaks. A value whose every path ends at `exit`, `panic` or
    `unreachable` does not leak — it is *abandoned*, which spec/07 makes
    deliberate: a panic ends the process, and unwinding on the way out
    of one would be work with no observer. `_check_cleanup_coverage`
    has always known that; this check did not, so an owned local that
    happened to be live at a `panic` was reported as a leak.

    Found by M37: the regex engine's `Err(message) => { println(message)
    panic(...) }` is the shape, and nothing before it had held an owned
    value across a panic site.
    """
    pending = [origin]
    seen: set[int] = set()
    while pending:
        block = pending.pop()
        if id(block) in seen:
            continue
        seen.add(id(block))
        terminator = block.terminator
        if terminator is None:  # pragma: no cover - _check_structure catches this
            continue
        if terminator.op == "ret":
            return True
        if terminator.op in ("exit", "panic", "unreachable"):
            continue
        for successor in terminator.successors():
            if id(successor) in reachable:
                pending.append(successor)
    return False


def _check_cleanup_coverage(function: Function, reachable: set[int]) -> None:
    """Every owned value is consumed on **every** path out of its
    definition — not merely on one of them.

    The ownership check asks "does a consumer exist?". That is not the
    same question, and the gap between them is where every leak this
    project has shipped lived: a value dropped after a loop is consumed,
    but a `return` from inside the loop never reaches that drop.

    Walks forward from each definition. A path that reaches a `ret` while
    the value is still outstanding is a leak. So is a path that arrives
    back at the definition, because the definition executing again means
    the previous value has no owner left — that is the loop-carried
    temporary, the same bug wearing a different shape.

    `exit` and `panic` end the process rather than the function, so a
    value outstanding at one of those is not reported: unwinding on the
    way out of a process would be work with no observer.
    """
    for block in function.blocks:
        if id(block) not in reachable:
            continue
        definitions: list[tuple[Value, int]] = [
            (arg, 0) for arg in block.args if arg.ownership is Ownership.OWNED
        ]
        definitions += [
            (inst, index + 1)
            for index, inst in enumerate(block.instructions)
            if inst.ownership is Ownership.OWNED
        ]
        for value, start in definitions:
            _walk_until_consumed(function, reachable, value, block, start)


def _walk_until_consumed(
    function: Function,
    reachable: set[int],
    value: Value,
    origin: Block,
    start: int,
) -> None:
    #: (block, index to start scanning from, is this the initial visit).
    #: The origin is entered once from just after the definition; coming
    #: back to it any other way means the definition is about to run
    #: again while the last value it produced is still unowned.
    pending: list[tuple[Block, int, bool]] = [(origin, start, True)]
    seen: set[int] = set()
    while pending:
        block, index, initial = pending.pop()
        if block is origin and not initial:
            raise _fail(
                function,
                f"{_describe(value)} is still owned when control reaches "
                f"^{origin.label} again — a loop that produces it every "
                f"iteration but consumes it only on the way out leaks one "
                f"per iteration",
            )
        if id(block) in seen:
            continue
        seen.add(id(block))
        consumed = False
        for inst in block.instructions[index:]:
            if any(
                operand is value and consumes_operand(inst, position)
                for position, operand in enumerate(inst.operands)
            ):
                consumed = True
                break
        if consumed:
            continue
        terminator = block.terminator
        if terminator is None:  # pragma: no cover - _check_structure catches this
            continue
        if terminator.op == "ret":
            raise _fail(
                function,
                f"{_describe(value)} is still owned when ^{block.label} returns — "
                f"it is consumed on some paths but leaks on this one",
            )
        if terminator.op in ("exit", "panic", "unreachable"):
            continue
        for successor in terminator.successors():
            if id(successor) in reachable:
                pending.append((successor, 0, False))


class _ConsumePoint:
    """*Where* a value's +1 is taken over.

    Not always the block the consuming instruction sits in: an owned
    value passed across a control edge is consumed **on that edge**.
    `cond_br %c, ^body, ^after(%x)` gives `%x` away only when the false
    edge is taken, and `^body` runs with `%x` still live. `head` is that
    edge's destination, or None for an ordinary consume like `drop`.
    """

    __slots__ = ("inst", "block", "index", "head")

    def __init__(self, inst: Inst, index: int, head: "Block | None") -> None:
        self.inst = inst
        self.block = inst.block
        self.index = index
        self.head = head


def _definition_position(value: Value) -> "tuple[Block | None, int]":
    """`(block, index)` such that the value is created just *before*
    instruction `index` — so re-reaching that point creates a new one.

    A block argument is created by entering its block, which is index 0.
    """
    if isinstance(value, BlockArg):
        return value.block, 0
    if isinstance(value, Inst) and value.block is not None:
        return value.block, value.block.instructions.index(value)
    return None, 0


def _consumed_again(definition: Value, first: _ConsumePoint, second: _ConsumePoint) -> bool:
    """Whether `second` can consume the *same instance* the `first`
    consume already took — which is a double free.

    **Reachability, not dominance**, and the difference is the whole
    reason this function exists. Dominance answers "does A always run
    before B", which across a loop is true of things that never touch the
    same value: an accumulator with a `break` passes the concatenated
    string to `^while.cond` on the ordinary round and to `^while.after`
    on the breaking one, and `^while.cond` dominates the break — but each
    iteration produces a *fresh* string, so no instance is ever given
    away twice. Dominance called it a double free and made a completely
    ordinary program fail to compile, for `Array`, `Map` and class
    instances alike, not only `String`.

    The question that is actually being asked is: can control get from
    one consume to the other **without creating the value again**? In SSA
    a value has exactly one definition, so passing that definition means
    everything after it belongs to a new instance. Walking forward and
    cutting each path at the definition is the same shape as
    `_check_cleanup_coverage`'s walk, which is not a coincidence — they
    are two halves of one property.
    """
    def_block, def_index = _definition_position(definition)
    if first.head is not None:
        starts = [(first.head, 0)]
    else:
        starts = [(first.block, first.index + 1)]

    seen: set[tuple[int, int]] = set()
    work = list(starts)
    while work:
        block, start = work.pop()
        if block is None:
            continue
        key = (id(block), start)
        if key in seen:
            continue
        seen.add(key)

        # A path that runs the definition again is carrying a different
        # instance from here on, so it stops being evidence.
        cut = block is def_block and start <= def_index
        last = def_index if cut else len(block.instructions)
        for index in range(start, last):
            if block.instructions[index] is second.inst and index == second.index:
                return True
        if cut:
            continue
        terminator = block.terminator
        if terminator is None:
            continue
        for successor in terminator.successors():
            work.append((successor, 0))
    return False


def _describe(value: Value) -> str:
    if isinstance(value, Inst):
        label = f"'{value.op}'"
    elif isinstance(value, BlockArg):
        label = f"argument {value.index} of ^{value.block.label}"
    else:  # pragma: no cover - other kinds are never owned
        label = repr(value)
    return f"{label} : {value.type}"


def verify_module(module: Module) -> None:
    for function in module.functions.values():
        verify_function(function)
