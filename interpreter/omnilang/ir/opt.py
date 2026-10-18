"""D3 and D4 — reference-count elision and escape analysis over OmniIR.

D1 measured what naive ARC costs: `rc_churn` executed three reference-
count operations per allocation, and every one of them was written down
by the lowering rather than asked for by the program. This module
deletes the ones that provably cancel.

**One transform, not the two the roadmap planned.** D3's step 1 was
"delete a `dup` whose result is unused", and it is unreachable: a `dup`
produces an owned value, and D2e's verifier refuses a function where an
owned value is never consumed, so a dead `dup` is not IR this compiler
can hold. The rule that was written to catch a leak turned out to make
the first optimisation unnecessary rather than possible.

What is left is step 2, and it is Perceus's central claim: **a last use
that is a `drop` is a move, not a copy.** Where a value's only uses are
`dup`s and one `drop`, the `drop` is handing a +1 back to the allocator
while a `dup` next door is asking for one. Pairing them off deletes
both:

    %4 = call @makeNode, %3 : Node [owned]        %4 = call @makeNode, %3
    %8 = dup %4 : Node [owned]                =>
    %10 = class_new %8, ... : Pair                %10 = class_new %4, ...
    drop %4

**Why counting uses is the whole analysis.** Between the deleted `dup`
and the deleted `drop` the object's count is one lower than it was, so
the transform is sound only if the count cannot reach zero there. The
value's own +1 is what keeps it off zero, and it survives to the
forwarding instruction — but only if nothing in between *borrows* the
value, because a borrow outliving the count going to zero is a
use-after-free rather than a leak. A borrow is a use, so there being no
third kind of use is what rules that out: no aliasing to reason about,
and no need for the dominance machinery the verifier has.

**The release point must not move earlier**, and that is a separate
question from the count. It splits on where the forwarding instruction
sits:

- *After the `drop`* — the shape a function returning a local has
  (`%1 = dup %0; drop %0; ret %1`). The `drop` provably frees nothing,
  because the `dup`'s +1 is still outstanding when it runs, so deleting
  it moves no destructor. Sound unconditionally.
- *Before the `drop`* — the shape a constructor call has. Here the +1
  the `drop` was going to release is handed to the consumer instead, so
  it matters what the consumer does with it. A consumer that **keeps**
  it (a field, a payload, the caller's frame) changes nothing about when
  the object dies. A consumer that **releases** it kills the object
  early, and that is observable: `examples/13` printed `none` for a live
  `weak` reference the first time this pass ran, because `weak_store`
  consumes its value by releasing the strong reference it carried. A
  `weak` read observes an object's liveness without naming it as an
  operand, so no amount of use-counting sees it coming. The guard is
  `OpcodeInfo.releases`, in the opcode table, where the next instruction
  that consumes-and-lets-go has to declare itself too.

**Same block, by construction.** A basic block has no internal control
flow, so a `dup` and a `drop` inside one execute exactly as often as
each other, and "before" and "after" mean what they look like. Across
blocks neither holds, which is where Lobster-style ownership matching at
joins and Nim-style cursor inference come in; both are later steps in
D3, and neither is needed to remove the traffic D1 measured.

The verifier is the check on all of it. It already refuses a function
where a +1 is not consumed on every path out of its definition, or is
consumed twice on one path, so a pass that gets ownership wrong is a
compile-time error on the next program compiled — which is why
`compile_typed_program` verifies after optimising as well as before.
"""

from __future__ import annotations

from .core import (
    Block,
    Const,
    FuncRef,
    Function,
    Inst,
    Module,
    Ownership,
    Value,
    is_managed,
)
from ..types import ClassTypeRef
from .opcodes import (
    consumes_operand,
    reads_only_operand,
    reallocates_operand,
    releases_operand,
)


def optimize_module(module: Module) -> dict[str, int]:
    """Run D3 and D4 over the module. Returns the counts, for tests and
    for the before-and-after numbers ADR #30 requires of this phase.

    D3 first: forwarding deletes `dup`s, and a `dup` of a value is an
    escaping use of it, so running the elision first is what lets the
    escape analysis see a local as local.
    """
    totals = {"forwarded": 0}
    for function in module.functions.values():
        for key, value in optimize_function(function, module).items():
            totals[key] += value
    totals["stack_promoted"] = promote_non_escaping(module)
    return totals


def optimize_function(function: Function, module: "Module | None" = None) -> dict[str, int]:
    """`module` is needed only to recognise a value class — see
    `_is_value_class`. Optional so the IR tests can still optimise a
    hand-built function on its own; without it every class is treated as
    a reference type, which is the behaviour that predates value types
    and the conservative answer for this pass."""
    forwarded = 0
    while _forward_one_owner(function, module):
        forwarded += 1
    return {"forwarded": forwarded}


def _is_value_class(value: Value, module: "Module | None") -> bool:
    """Whether this value is a value-class instance.

    **`dup` and `drop` are not inverse operations on one.** For a
    reference type they are a retain and a release of the *same pointer*,
    so a `dup`/`drop` pair around one consumer nets zero and deleting
    both is free. For a value class, `dup` *is the copy* — it produces a
    different address — and `drop` *is the destroy*. Fusing them makes
    the consumer share the original's storage instead of owning a copy,
    which turns `push(arr, p)` followed by `p.x = 1` into a mutation of
    the pushed element.

    That is not a refcount optimisation becoming unnecessary; it is a
    semantic change, and it is why this pass declines rather than being
    taught. A real value-type version of this would prove the source dead
    after the copy and turn it into a *move*, which is a different
    optimisation with a different proof obligation.

    Found by `std/regex.om` segfaulting with Omni's own IR passes on and
    passing with them off — every one of its five classes triggered it
    independently, which is what ruled out any single class's semantics
    being at fault.
    """
    if module is None:
        return False
    type_ = value.type
    if not isinstance(type_, ClassTypeRef):
        return False
    layout = module.classes.get(type_.name)
    return layout is not None and not layout.is_ref


def _erase(inst: Inst) -> None:
    """Unlink an instruction from its block and from its operands' use
    lists. Keeping `uses` exact is what lets the next iteration ask
    "who consumes this?" without rescanning the function."""
    for operand in inst.operands:
        while inst in operand.uses:
            operand.uses.remove(inst)
    block = inst.block
    if block is not None:
        block.instructions.remove(inst)
        inst.block = None


def _owned_values(function: Function):
    for block in function.blocks:
        for arg in block.args:
            if arg.ownership is Ownership.OWNED:
                yield arg
        for inst in block.instructions:
            if inst.ownership is Ownership.OWNED:
                yield inst


def _forward_one_owner(function: Function, module: "Module | None" = None) -> bool:
    """Fuse one `dup`/`drop` pair, or report that there are none left.

    One at a time because fusing invalidates the instruction positions
    the decision was made from, and recomputing them is cheaper than
    keeping them in step.
    """
    for value in _owned_values(function):
        if _forward(value, module):
            return True
    return False


def _forward(value: Value, module: "Module | None" = None) -> bool:
    if _is_value_class(value, module):
        return False
    uses = list(dict.fromkeys(value.uses))
    if not uses or any(use.block is None for use in uses):
        return False
    home: Block = uses[0].block  # type: ignore[assignment]
    if any(use.block is not home for use in uses):
        return False

    drops = [use for use in uses if use.op == "drop"]
    dups = [use for use in uses if use.op == "dup"]
    if len(drops) != 1 or len(dups) + 1 != len(uses):
        return False
    drop = drops[0]

    at = {id(inst): index for index, inst in enumerate(home.instructions)}
    # A `dup` after the `drop` would be reading a value already released
    # — not IR this lowering emits, and not something to rewrite into
    # something that looks correct.
    before_drop = [dup for dup in dups if at[id(dup)] < at[id(drop)]]
    if not before_drop:
        return False
    # The latest one, so the window in which the count is one lower is
    # the shortest available.
    dup = max(before_drop, key=lambda inst: at[id(inst)])

    consumer, index = _sole_consumer(dup)
    if consumer is None or consumer.block is not home:
        return False
    if at[id(consumer)] < at[id(drop)] and releases_operand(consumer, index):
        return False

    consumer.replace_operand(dup, value)
    _erase(dup)
    _erase(drop)
    return True


def _sole_consumer(dup: Inst) -> tuple[Inst | None, int]:
    """The one instruction that takes over `dup`'s +1, and which operand
    of it that is.

    None for a `dup` named twice by one instruction: forwarding replaces
    both occurrences, and handing the same +1 to two operand positions
    is a double free. Valid IR cannot *consume* it twice — the verifier
    says so — but it may consume once and borrow once, and that is the
    case this rules out.
    """
    users = list(dict.fromkeys(dup.uses))
    if len(users) != 1:
        return None, -1
    user = users[0]
    positions = [index for index, operand in enumerate(user.operands) if operand is dup]
    if len(positions) != 1 or not consumes_operand(user, positions[0]):
        return None, -1
    return user, positions[0]


# -- D4: escape analysis ------------------------------------------------
#
# **The cheapest object is the one never allocated.** D1's baseline said
# `escape_locals` heap-allocates half a million `Point`s that provably
# never leave the iteration that built them, and `rc_churn` another
# 400,000 `Pair`s whose only uses are a borrowing call and a `drop`.
# Every one of those is a `malloc`, a `free`, and reference-count traffic
# for an object whose whole life fits in a stack frame.
#
# **The transform costs no new runtime machinery, which is why it is this
# shape.** A promoted object is an `alloca` of `{ %omni.Header, payload }`
# in the entry block, with the header born `{ strong = 1, weak = 1 }`.
# That `weak = 1` is the entire trick: M30 already made `release` run the
# destructor at `strong == 0` and hand the storage back only at
# `strong == 0 && weak == 0`, so that a live `weak` reference can outlive
# its target. A stack object is exactly that situation — storage owned by
# something else — so its fields are released on time and `free` is never
# reached, with **no new branch in `retain` or `release`** (which ADR #32
# measured as too expensive to add) and no second destructor per class.
# `retain`, `release`, `weak_retain`, `weak_release` and every class
# destructor are untouched.
#
# **Escape is decided by the opcode table, conservatively.** A use is
# non-escaping only where `OpcodeInfo.reads_only` says the instruction
# reads through that operand — `field_load`, `field_store`'s object,
# `weak_load`, `drop`. Everything else captures: `ret`, `global_store`,
# `array_push`, `class_new`, a `br` into an owned block argument, and a
# `dup`, which hands out a reference whose lifetime this analysis cannot
# see. Unclassified opcodes capture too, so adding one cannot silently
# widen the transform.
#
# **A call is the case worth having**, because the object in
# `escape_locals` is passed to a method and would otherwise be
# disqualified by the one use that matters. A call argument is
# non-escaping when the callee's matching parameter is, which is a
# fixpoint over the call graph: start by assuming every parameter is
# non-escaping and shrink on evidence. Optimistic is the right direction
# here because escape is evidence-driven — two mutually recursive
# functions that each only pass the value to the other genuinely never
# store it anywhere, and a pessimistic start would never recover that.
#
# **Arrays too, where the size is a compile-time constant.** 259 of the
# corpus's 465 constructor sites are array literals, so leaving them out
# would leave most of the opportunity on the table. An array is two
# allocations — the `%Array.<T>` handle and a separately-malloc'd data
# buffer — and the buffer is what makes this harder than a class: it is
# `realloc`ed as the array grows, and `realloc` of a frame pointer
# corrupts the heap.
#
# **So the rule is the one every production compiler uses: a fixed size,
# or nothing.** Go's escape analysis stack-allocates a slice's backing
# store only when the size is a compile-time constant, and its own
# documentation says that a non-constant size "means the compiler can no
# longer allocate the backing store on the stack". Omni's `array_new`
# carries its length as an operand, so a `Const` there is exactly that
# condition, and `OpcodeInfo.reallocates` is what rules out an array that
# is later pushed to. Go also caps the size, because a frame is not
# unbounded; so does this, at `_MAX_STACK_ELEMENTS`.
#
# A map is left out, and that is the same decision rather than an
# omission: a hash table rehashes, so its size is never fixed by its
# construction.

#: The largest fixed-size array promoted to the frame, in elements.
#:
#: A cap is not optional — an unbounded one turns a working program into
#: a stack overflow, which is the one way this optimisation could be
#: worse than doing nothing. Go caps implicit stack allocation at 64KB
#: and has *growable* stacks; Omni runs on the C stack, which does not
#: grow, so the bound here is far tighter. Every Omni array element is at
#: most 8 bytes — scalars are 8 or fewer, and a managed element is a
#: pointer — so 128 elements is at most 1KB of frame, and the figure is
#: in elements rather than bytes so the analysis needs no target data
#: layout.
_MAX_STACK_ELEMENTS = 128


def promote_non_escaping(module: Module) -> int:
    """Mark every `class_new` whose result never escapes its frame, so
    code generation puts it on the stack. Returns how many."""
    escaping = _escaping_parameters(module)
    promoted = 0
    for function in module.functions.values():
        # **Never inside a coroutine.** A coroutine's stack frame does
        # not survive its own suspension — LLVM's `CoroSplit` moves an
        # `alloca` live across a suspend point into the heap frame, and
        # relying on it to do so for an object whose header another
        # function may be reading is a bet with a use-after-free on the
        # losing side. An async function's objects stay on the heap until
        # there is a test that says otherwise.
        if function.is_coroutine:
            continue
        for inst in function.instructions():
            if inst.attrs.get("stack"):
                continue
            if inst.op == "class_new":
                if _escapes(inst, module, escaping):
                    continue
                inst.attrs["stack"] = True
                promoted += 1
                _make_inert_class(inst, module)
            elif inst.op == "array_new":
                if not _is_fixed_small_array(inst) or _escapes(inst, module, escaping):
                    continue
                inst.attrs["stack"] = True
                promoted += 1
                _make_inert_array(inst)
    return promoted


def _is_fixed_small_array(inst: Inst) -> bool:
    """Whether this `array_new`'s backing store has a size the frame can
    hold, known here rather than at run time.

    Two conditions, both from the rule production compilers settled on.
    The length operand must be a compile-time constant — `array_new`
    with no operand is the empty literal, whose length is the constant
    zero — and it must be within `_MAX_STACK_ELEMENTS`.
    """
    if not inst.operands:
        return True  # `[]` — a constant zero length
    length = inst.operands[0]
    if not isinstance(length, Const) or not isinstance(length.value, int):
        return False
    return 0 <= length.value <= _MAX_STACK_ELEMENTS


def _make_inert_array(inst: Inst) -> None:
    """An array of trivial elements, in the frame, needs no reference
    count: its destructor would free a data buffer that is also in the
    frame, and release elements that own nothing."""
    from ..types import ArrayType

    element = inst.attrs.get("element")
    if element is None and isinstance(inst.type, ArrayType):
        element = inst.type.element
    if element is None or is_managed(element):
        return
    inst.attrs["inert"] = True
    for use in list(dict.fromkeys(inst.uses)):
        if use.op == "drop":
            _erase(use)


def _make_inert_class(inst: Inst, module: Module) -> None:
    """A promoted object with no managed field needs no reference count
    at all, so delete the `drop`s of it.

    Its storage belongs to the frame and its destructor has no work, so
    every retain and release on it is bookkeeping nobody reads. This is
    what takes `escape_locals` from "no allocations" to **no reference
    counting either** — spec/12's "a non-escaping object should cost
    zero", literally.

    Restricted to classes whose fields are all trivial, because a
    managed field's +1 is consumed by `class_new` and released by the
    destructor that the `drop` is what runs. Removing the `drop` there
    would leak the fields — which the `alloc - free` counter would
    catch, but the condition is one line and the counter is not a
    substitute for it.
    """
    layout = module.classes.get(inst.attrs["class"])
    if layout is None or any(is_managed(type_) for _, type_ in layout.fields):
        return
    if not layout.is_ref:
        # **Never a value class**, for three separate reasons, any one of
        # which would be enough:
        #
        # There is nothing to remove. A value class has no header and no
        # reference count, so the retains and releases this exists to
        # delete were never emitted -- the optimisation's whole benefit
        # is already unconditional.
        #
        # Erasing its `drop`s would skip its *destroy*. For a reference
        # type a `drop` is a release that happens to run a destructor;
        # for a value class it is the field-wise destroy itself, and
        # "all fields trivial" above is checked against `is_managed`,
        # which does not see through a nested value-class field.
        #
        # And `inert` makes `result_ownership` report TRIVIAL, which
        # makes `_as_owned` skip the `dup` -- turning `var b = a` into an
        # alias in the compiled program while the interpreter copies.
        # That divergence is silent unless the program reads `a` back,
        # which is the ADR #53 bug class. See docs/value-types.md's
        # divergence register, which predicted this one.
        return
    inst.attrs["inert"] = True
    for use in list(dict.fromkeys(inst.uses)):
        if use.op == "drop":
            _erase(use)


def _escaping_parameters(module: Module) -> set[tuple[str, int]]:
    """`(function name, parameter index)` for every parameter whose value
    may outlive the call. Optimistic fixpoint — see the note above."""
    escaping: set[tuple[str, int]] = set()
    changed = True
    while changed:
        changed = False
        for function in module.functions.values():
            for index, param in enumerate(function.params):
                key = (function.name, index)
                if key in escaping:
                    continue
                if _escapes(param, module, escaping):
                    escaping.add(key)
                    changed = True
    return escaping


def _escapes(value: Value, module: Module, escaping: set[tuple[str, int]]) -> bool:
    """Whether `value` may be reachable after the frame that built it —
    or, for an array, have its backing store moved.

    Both disqualify a promotion and both are per *use*, so they are
    answered together: a frame-allocated object that outlives its frame
    is a use-after-return, and a frame-allocated buffer handed to
    `realloc` corrupts the heap. Neither is a leak, which is why this
    predicate is default-deny rather than default-allow.
    """
    for use in dict.fromkeys(value.uses):
        for index, operand in enumerate(use.operands):
            if operand is not value:
                continue
            if reallocates_operand(use, index):
                return True
            if reads_only_operand(use, index):
                continue
            if use.op == "call" and _argument_is_frame_safe(use, index, module, escaping):
                continue
            return True
    return False


def _argument_is_frame_safe(
    call: Inst, index: int, module: Module, escaping: set[tuple[str, int]]
) -> bool:
    """Whether a `call`'s argument at operand `index` is one the callee
    neither captures nor reallocates. Operand 0 is the callee itself, so
    the parameter index is one less — and a callee this module cannot see
    the body of (an `extern`, or a call through a value) is assumed to do
    both.
    """
    callee = call.operands[0]
    if index == 0 or not isinstance(callee, FuncRef):
        return False
    target = module.functions.get(callee.func_name)
    if target is None:
        return False
    parameter = index - 1
    if parameter >= len(target.params):
        return False
    return (target.name, parameter) not in escaping
