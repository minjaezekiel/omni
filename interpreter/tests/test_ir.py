"""Tests for OmniIR — the typed, ownership-annotated SSA IR (Phase D, D2).

Three things are worth testing here, and they are the three the rest of
Phase D will lean on:

1. **SSA construction is correct and minimal.** A loop-carried variable
   must become a block argument; a variable that never changes must not.
   Getting the first wrong miscompiles, getting the second wrong buries
   every later analysis in noise.
2. **The verifier actually catches malformed IR.** A verifier that
   accepts everything is worse than none, because it is trusted.
3. **Ownership is tracked, and double frees and leaks are rejected.**
   This is the check that exists because M26b's worst bug was an
   ownership-bookkeeping mistake invisible in program output.
"""

from __future__ import annotations

import pytest

from omnilang.ir import (
    OPCODES,
    VOID,
    ClassLayout,
    Const,
    Function,
    Global,
    IRBuilder,
    IRError,
    Module,
    Ownership,
    Param,
    VerificationError,
    compute_dominators,
    dominates,
    format_function,
    format_module,
    is_managed,
    reachable_blocks,
    verify_function,
)
from omnilang.types import ArrayType, BoolType, ClassTypeRef, IntType, StringType

INT = IntType()
BOOL = BoolType()
POINT = ClassTypeRef("Point")


def _function(name: str = "f", params=(), return_type=INT) -> tuple[Function, IRBuilder]:
    fn = Function(name, list(params), return_type)
    builder = IRBuilder(fn)
    entry = builder.new_block("entry")
    builder.seal(entry)
    builder.position_at(entry)
    return fn, builder


def _int(value: int) -> Const:
    return Const(INT, value)


# -- basic structure -------------------------------------------------------


def test_a_minimal_function_verifies_and_prints():
    fn, b = _function()
    total = b.emit("iadd", (_int(1), _int(2)), INT, name="total")
    b.ret(total)

    verify_function(fn)
    assert format_function(fn) == (
        "func @f() -> Int {\n"
        "  ^entry:\n"
        "    %total = iadd 1, 2 : Int\n"
        "    ret %total\n"
        "}"
    )


def test_a_block_without_a_terminator_is_rejected():
    fn, b = _function()
    b.emit("iadd", (_int(1), _int(2)), INT)
    with pytest.raises(VerificationError, match="ends in 'iadd', which is not a terminator"):
        verify_function(fn)


def test_nothing_may_follow_a_terminator():
    fn, b = _function()
    b.ret(_int(0))
    with pytest.raises(IRError, match="nothing can follow a terminator"):
        b.emit("iadd", (_int(1), _int(2)), INT)


def test_wrong_arity_is_rejected():
    fn, b = _function()
    b.emit("iadd", (_int(1),), INT)
    b.ret(_int(0))
    with pytest.raises(VerificationError, match="'iadd' takes 2 operand"):
        verify_function(fn)


def test_an_unknown_opcode_is_rejected_at_emit_time():
    _, b = _function()
    with pytest.raises(IRError, match="unknown opcode 'frobnicate'"):
        b.emit("frobnicate", (), INT)


def test_the_entry_block_may_not_take_arguments():
    fn, b = _function()
    fn.entry.add_arg(INT, "x")
    b.ret(_int(0))
    with pytest.raises(VerificationError, match="entry block .* takes arguments"):
        verify_function(fn)


def test_a_symbolic_operand_must_name_a_global():
    fn, b = _function()
    b.emit("global_load", (_int(3),), INT)
    b.ret(_int(0))
    with pytest.raises(VerificationError, match="must name a global or function"):
        verify_function(fn)


# -- SSA construction ------------------------------------------------------


def test_a_straight_line_variable_needs_no_block_argument():
    fn, b = _function()
    b.write_variable("x", _int(1))
    b.write_variable("x", _int(2))
    b.ret(b.read_variable("x"))

    verify_function(fn)
    assert len(fn.entry.args) == 0
    assert fn.entry.terminator.operands[0].value == 2


def test_a_variable_assigned_in_both_arms_becomes_a_block_argument():
    """The `if c { x = 1 } else { x = 2 }; return x` shape — the case
    block arguments exist for."""
    fn, b = _function(params=[Param(BOOL, 0, "c")])
    condition = fn.params[0]
    then_block, else_block, join = b.new_block("then"), b.new_block("else"), b.new_block("join")
    b.cond_br(condition, then_block, else_block)
    for block, value in ((then_block, 1), (else_block, 2)):
        b.seal(block)
        b.position_at(block)
        b.write_variable("x", _int(value))
        b.br(join)
    b.seal(join)
    b.position_at(join)
    b.ret(b.read_variable("x"))

    verify_function(fn)
    assert [arg.name for arg in join.args] == ["x"]
    assert then_block.terminator.operands[0].value == 1
    assert else_block.terminator.operands[0].value == 2


def test_a_variable_unchanged_across_a_join_gets_no_argument():
    """Minimality. Braun et al.'s trivial-phi removal is what keeps every
    later analysis from drowning in arguments that carry no information."""
    fn, b = _function(params=[Param(BOOL, 0, "c")])
    b.write_variable("x", _int(7))
    then_block, else_block, join = b.new_block("then"), b.new_block("else"), b.new_block("join")
    b.cond_br(fn.params[0], then_block, else_block)
    for block in (then_block, else_block):
        b.seal(block)
        b.position_at(block)
        b.br(join)
    b.seal(join)
    b.position_at(join)
    result = b.read_variable("x")
    b.ret(result)

    verify_function(fn)
    assert join.args == []
    assert isinstance(result, Const) and result.value == 7


def test_a_loop_carried_variable_becomes_an_argument_on_the_header():
    """`var i = 0; while i < n { i = i + 1 }` — the case that needs
    sealing to be deferred, because the back edge does not exist when the
    body is built."""
    fn, b = _function(params=[Param(INT, 0, "n")])
    n = fn.params[0]
    header, body, exit_block = b.new_block("header"), b.new_block("body"), b.new_block("exit")

    b.write_variable("i", _int(0))
    b.br(header)
    # Deliberately *not* sealed: the back edge from ^body is still to come.
    b.position_at(header)
    i = b.read_variable("i")
    condition = b.emit("icmp", (i, n), BOOL, {"pred": "<"})
    b.cond_br(condition, body, exit_block)

    b.seal(body)
    b.position_at(body)
    stepped = b.emit("iadd", (b.read_variable("i"), _int(1)), INT)
    b.write_variable("i", stepped)
    b.br(header)
    b.seal(header)

    b.seal(exit_block)
    b.position_at(exit_block)
    b.ret(b.read_variable("i"))

    verify_function(fn)
    assert [arg.name for arg in header.args] == ["i"]
    # The two edges into the header carry the initial and stepped values.
    assert fn.entry.terminator.operands[0].value == 0
    assert body.terminator.operands[0] is stepped
    # And the exit reads the header's argument, not a stale value.
    assert exit_block.terminator.operands[0] is header.args[0]


def test_a_nested_loop_resolves_through_two_unsealed_headers():
    fn, b = _function()
    outer, outer_body = b.new_block("outer"), b.new_block("outer.body")
    inner, inner_body = b.new_block("inner"), b.new_block("inner.body")
    done = b.new_block("done")

    b.write_variable("acc", _int(0))
    b.br(outer)
    b.position_at(outer)
    b.cond_br(Const(BOOL, True), outer_body, done)
    b.seal(outer_body)
    b.position_at(outer_body)
    b.br(inner)
    b.position_at(inner)
    b.cond_br(Const(BOOL, True), inner_body, outer)
    b.seal(inner_body)
    b.position_at(inner_body)
    b.write_variable("acc", b.emit("iadd", (b.read_variable("acc"), _int(1)), INT))
    b.br(inner)
    b.seal(inner)
    b.seal(outer)
    b.seal(done)
    b.position_at(done)
    b.ret(b.read_variable("acc"))

    verify_function(fn)
    assert [arg.name for arg in inner.args] == ["acc"]
    assert [arg.name for arg in outer.args] == ["acc"]


# -- dominance --------------------------------------------------------------


def test_using_a_value_that_does_not_dominate_the_use_is_rejected():
    fn, b = _function(params=[Param(BOOL, 0, "c")])
    then_block, else_block, join = b.new_block("then"), b.new_block("else"), b.new_block("join")
    b.cond_br(fn.params[0], then_block, else_block)
    b.seal(then_block)
    b.position_at(then_block)
    only_in_then = b.emit("iadd", (_int(1), _int(1)), INT)
    b.br(join)
    b.seal(else_block)
    b.position_at(else_block)
    b.br(join)
    b.seal(join)
    b.position_at(join)
    b.ret(only_in_then)

    with pytest.raises(VerificationError, match="does not dominate it — not SSA"):
        verify_function(fn)


def test_dominator_computation_matches_the_cfg():
    fn, b = _function(params=[Param(BOOL, 0, "c")])
    then_block, else_block, join = b.new_block("then"), b.new_block("else"), b.new_block("join")
    b.cond_br(fn.params[0], then_block, else_block)
    for block in (then_block, else_block):
        b.seal(block)
        b.position_at(block)
        b.br(join)
    b.seal(join)
    b.position_at(join)
    b.ret(_int(0))

    idom = compute_dominators(fn)
    assert dominates(idom, fn.entry, join)
    assert not dominates(idom, then_block, join)
    assert [block.label for block in reachable_blocks(fn)][0] == "entry"


def test_predecessor_lists_must_agree_with_the_branches():
    fn, b = _function()
    other = b.new_block("other")
    b.ret(_int(0))
    b.seal(other)
    b.position_at(other)
    b.ret(_int(1))
    other.preds.append(fn.entry)  # a lie no branch backs up

    with pytest.raises(VerificationError, match="predecessor list disagrees"):
        verify_function(fn)


def test_branch_argument_counts_must_match_the_target():
    fn, b = _function()
    target = b.new_block("target")
    target.add_arg(INT, "x")
    b.br(target)  # no argument passed
    b.seal(target)
    b.position_at(target)
    b.ret(_int(0))

    with pytest.raises(VerificationError, match="passes 0 argument"):
        verify_function(fn)


def test_cond_br_targets_must_be_distinct():
    fn, b = _function()
    target = b.new_block("target")
    with pytest.raises(IRError, match="targets must be distinct"):
        b.cond_br(Const(BOOL, True), target, target)


# -- ownership ---------------------------------------------------------------


def test_a_fresh_object_is_owned_and_a_loaded_field_is_borrowed():
    fn, b = _function(return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    inner = b.emit("field_load", (point,), POINT, {"field": "origin"}, name="q")

    assert point.ownership is Ownership.OWNED
    assert inner.ownership is Ownership.BORROWED
    # A scalar is trivial no matter which instruction produced it.
    assert b.emit("array_len", (point,), INT).ownership is Ownership.TRIVIAL


def test_an_owned_value_that_is_never_consumed_is_a_leak():
    fn, b = _function(return_type=VOID)
    b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.ret()

    with pytest.raises(VerificationError, match="owned but never consumed"):
        verify_function(fn)


def test_dropping_an_owned_value_satisfies_the_verifier():
    fn, b = _function(return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.emit("drop", (point,))
    b.ret()

    verify_function(fn)


def test_consuming_an_owned_value_twice_in_sequence_is_a_double_free():
    fn, b = _function(return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.emit("drop", (point,))
    b.emit("drop", (point,))
    b.ret()

    with pytest.raises(VerificationError, match="a double free"):
        verify_function(fn)


def test_dropping_in_both_arms_of_a_branch_is_not_a_double_free():
    """The check that makes the previous one worth having: two consuming
    uses are only a bug when one of them dominates the other."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    then_block, else_block = b.new_block("then"), b.new_block("else")
    b.cond_br(fn.params[0], then_block, else_block)
    for block in (then_block, else_block):
        b.seal(block)
        b.position_at(block)
        b.emit("drop", (point,))
        b.ret()

    verify_function(fn)


# -- The edge-consume model (found by async stress testing) ---------------
#
# An owned value passed across a control edge is consumed *on that edge*,
# and a value defined inside a loop is a fresh instance every iteration.
# Reasoning about either with dominance alone rejects correct programs;
# reasoning about neither accepts double frees. These pin both sides.


def test_passing_on_one_edge_and_dropping_on_the_other_is_not_a_double_free():
    """`cond_br %c, ^body, ^after(%p)` gives `%p` away only on the false
    edge. `^body` runs with it still live and must be free to drop it.

    Dominance said otherwise — `^cond` dominates `^body`, so the branch's
    consume looked like it always came first — and that made an ordinary
    string accumulator with a `break` fail to compile."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    body, after = b.new_block("body"), b.new_block("after")
    arg = after.add_arg(POINT, "carried")
    b.cond_br(fn.params[0], body, after, else_args=(point,))
    b.seal(body)
    b.seal(after)

    b.position_at(body)
    b.emit("drop", (point,))
    b.ret()

    b.position_at(after)
    b.emit("drop", (arg,))
    b.ret()

    verify_function(fn)


def test_dropping_and_then_passing_the_same_value_on_is_still_a_double_free():
    """The guard on the test above. Here the drop and the edge are on the
    *same* path — the branch is unconditional — so the value really is
    given away twice."""
    fn, b = _function(return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    after = b.new_block("after")
    arg = after.add_arg(POINT, "carried")
    b.emit("drop", (point,))
    b.br(after, (point,))
    b.seal(after)

    b.position_at(after)
    b.emit("drop", (arg,))
    b.ret()

    with pytest.raises(VerificationError, match="a double free"):
        verify_function(fn)


def test_two_consumes_reachable_from_each_other_in_a_loop_are_a_double_free():
    """A loop does *not* make every pair of consumes innocent. The value
    here is defined before the loop, so the drop inside it runs on every
    iteration — the second one is a double free, and no redefinition sits
    between them to make it a fresh instance."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    header, body, after = b.new_block("header"), b.new_block("body"), b.new_block("after")
    b.br(header)

    b.position_at(header)
    b.cond_br(fn.params[0], body, after)
    b.seal(body)
    b.seal(after)

    b.position_at(body)
    b.emit("drop", (point,))
    b.br(header)
    b.seal(header)

    b.position_at(after)
    # Consumed here too, so the value never *leaks* — every path
    # consumes it. What it does on the path through the body is consume
    # it twice, and that is the only fault in this function.
    b.emit("drop", (point,))
    b.ret()

    with pytest.raises(VerificationError, match="a double free"):
        verify_function(fn)


# -- D2e: cleanup coverage on every path ---------------------------------
#
# "Has a consumer somewhere" and "is consumed on every path" are
# different questions, and the gap between them held five shipped leaks.
# These pin the second one.


def test_dropping_on_only_one_arm_of_a_branch_is_a_leak():
    """The check the ownership rules could not make. A `drop` exists, so
    the older "owned but never consumed" test passes — but the other arm
    returns without one."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    then_block, else_block = b.new_block("then"), b.new_block("else")
    b.cond_br(fn.params[0], then_block, else_block)

    b.seal(then_block)
    b.position_at(then_block)
    b.emit("drop", (point,))
    b.ret()

    b.seal(else_block)
    b.position_at(else_block)
    b.ret()

    with pytest.raises(VerificationError, match="still owned when \\^else returns"):
        verify_function(fn)


def test_a_value_allocated_each_iteration_but_dropped_after_the_loop_is_a_leak():
    """The loop-carried temporary: `while len(evens(4)) > i { ... }`
    allocated an array per iteration and released exactly one of them.
    Control reaching the defining block again with the value still owned
    is the signature."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    header, body, after = b.new_block("cond"), b.new_block("body"), b.new_block("after")
    b.br(header)

    b.position_at(header)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.cond_br(fn.params[0], body, after)

    b.seal(body)
    b.position_at(body)
    b.br(header)
    b.seal(header)

    b.seal(after)
    b.position_at(after)
    b.emit("drop", (point,))
    b.ret()

    with pytest.raises(VerificationError, match="reaches \\^cond again"):
        verify_function(fn)


def test_a_value_dropped_before_the_back_edge_is_fine():
    """The same loop, lowered correctly — which is what `_end_temporaries`
    now does for a `while` condition."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    header, body, after = b.new_block("cond"), b.new_block("body"), b.new_block("after")
    b.br(header)

    b.position_at(header)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.emit("drop", (point,))
    b.cond_br(fn.params[0], body, after)

    b.seal(body)
    b.position_at(body)
    b.br(header)
    b.seal(header)

    b.seal(after)
    b.position_at(after)
    b.ret()

    verify_function(fn)


def test_a_value_outstanding_at_a_panic_is_not_reported():
    """`panic` and `exit` end the process, not the function. Unwinding on
    the way out would be work with no observer, so the lowering does not
    emit it and the verifier does not ask for it — even though the very
    same shape with a `ret` instead of a `panic` is a reported leak."""
    fn, b = _function(params=[Param(BOOL, 0, "c")], return_type=VOID)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    ok_block, bad_block = b.new_block("ok"), b.new_block("bad")
    b.cond_br(fn.params[0], ok_block, bad_block)

    b.seal(ok_block)
    b.position_at(ok_block)
    b.emit("drop", (point,))
    b.ret()

    b.seal(bad_block)
    b.position_at(bad_block)
    b.emit("panic", (Const(StringType(), "boom"),))

    verify_function(fn)


def test_a_returned_value_counts_as_consumed():
    fn, b = _function(return_type=POINT)
    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.ret(point)

    verify_function(fn)


def test_a_field_store_borrows_because_the_slot_takes_its_own_reference():
    """The store convention, which is the runtime's and not a choice made
    here: a slot retains the new value and releases whatever it
    displaced. So the caller keeps its +1 and still has to drop it —
    unlike `class_new`, which *initializes* and therefore consumes."""
    fn, b = _function(params=[Param(POINT, 0, "self")], return_type=VOID)
    inner = b.emit("class_new", (), POINT, {"class": "Point"}, name="inner")
    b.emit("field_store", (fn.params[0], inner), VOID, {"field": "origin"})
    b.emit("drop", (inner,))
    b.ret()

    verify_function(fn)


def test_forgetting_to_drop_after_a_field_store_is_caught():
    fn, b = _function(params=[Param(POINT, 0, "self")], return_type=VOID)
    inner = b.emit("class_new", (), POINT, {"class": "Point"}, name="inner")
    b.emit("field_store", (fn.params[0], inner), VOID, {"field": "origin"})
    b.ret()

    with pytest.raises(VerificationError, match="owned but never consumed"):
        verify_function(fn)


def test_a_managed_parameter_is_borrowed_and_dup_makes_it_owned():
    """The calling convention M26b settled on: passing an argument costs
    no retain, so a callee that keeps one must `dup` it explicitly. That
    explicit `dup` is what D3 will later prove unnecessary."""
    fn, b = _function(params=[Param(POINT, 0, "p")], return_type=POINT)
    assert fn.params[0].ownership is Ownership.BORROWED

    kept = b.emit("dup", (fn.params[0],), POINT, name="kept")
    assert kept.ownership is Ownership.OWNED
    b.ret(kept)

    verify_function(fn)


def test_a_dup_whose_result_is_never_consumed_is_itself_a_leak():
    """`dup` producing a value is what makes this checkable at all: the
    +1 it creates has a name, so failing to consume it is visible."""
    fn, b = _function(params=[Param(POINT, 0, "p")], return_type=VOID)
    b.emit("dup", (fn.params[0],), POINT)
    b.ret()

    with pytest.raises(VerificationError, match="owned but never consumed"):
        verify_function(fn)


def test_class_new_takes_ownership_of_every_field_initializer():
    """`consumes_all` — a fixed index tuple cannot express a variadic
    instruction that consumes all of its operands."""
    fn, b = _function(return_type=VOID)
    inner = b.emit("class_new", (), POINT, {"class": "Point"}, name="inner")
    outer = b.emit("class_new", (inner,), POINT, {"class": "Line"}, name="outer")
    b.emit("drop", (outer,))
    b.ret()

    verify_function(fn)

    # And dropping the initializer as well is the double free it looks like.
    fn2, b2 = _function(name="g", return_type=VOID)
    inner2 = b2.emit("class_new", (), POINT, {"class": "Point"})
    outer2 = b2.emit("class_new", (inner2,), POINT, {"class": "Line"})
    b2.emit("drop", (inner2,))
    b2.emit("drop", (outer2,))
    b2.ret()
    with pytest.raises(VerificationError, match="a double free"):
        verify_function(fn2)


def test_an_object_carried_around_a_loop_stays_owned_and_is_dropped_once():
    """`let p = Point{}; while c { }; drop p` — the object crosses a back
    edge, so it becomes an owned block argument on the header, and the
    single drop after the loop consumes it."""
    fn, b = _function(return_type=VOID)
    header, body, done = b.new_block("header"), b.new_block("body"), b.new_block("done")

    point = b.emit("class_new", (), POINT, {"class": "Point"}, name="p")
    b.write_variable("p", point)
    b.br(header)

    b.position_at(header)
    b.cond_br(Const(BOOL, True), body, done)

    b.seal(body)
    b.position_at(body)
    b.br(header)
    b.seal(header)

    b.seal(done)
    b.position_at(done)
    b.emit("drop", (b.read_variable("p"),))
    b.ret()

    verify_function(fn)
    # `p` is never reassigned in the loop, so it is *not* loop-carried:
    # minimality removes the header argument and the drop consumes the
    # original allocation directly.
    assert header.args == []
    assert done.instructions[0].operands[0] is point


# -- printing -----------------------------------------------------------------


def test_the_printed_form_shows_types_and_ownership():
    fn, b = _function(return_type=VOID)
    point = b.emit("class_new", (_int(3),), POINT, {"class": "Point"}, name="p")
    copy = b.emit("dup", (point,), POINT, name="copy")
    b.emit("drop", (copy,))
    b.emit("drop", (point,))
    b.ret()

    verify_function(fn)
    text = format_function(fn)
    assert '%p = class_new 3 {class="Point"} : Point [owned]' in text
    assert "%copy = dup %p : Point [owned]" in text
    assert "-> void" in text


def test_a_module_prints_its_classes_and_globals():
    module = Module("demo")
    module.classes["Point"] = ClassLayout("Point", (("x", INT), ("y", INT)))
    module.globals["total"] = Global("total", INT, initializer=0)
    fn, b = _function()
    b.ret(_int(0))
    module.add_function(fn)

    text = format_module(module)
    assert "class @Point {x: Int, y: Int}" in text
    assert "let @total: Int = 0" in text
    assert "func @f() -> Int {" in text


def test_branches_print_their_arguments():
    fn, b = _function(params=[Param(BOOL, 0, "c")])
    then_block, else_block, join = b.new_block("then"), b.new_block("else"), b.new_block("join")
    b.cond_br(fn.params[0], then_block, else_block)
    for block, value in ((then_block, 1), (else_block, 2)):
        b.seal(block)
        b.position_at(block)
        b.write_variable("x", _int(value))
        b.br(join)
    b.seal(join)
    b.position_at(join)
    b.ret(b.read_variable("x"))

    text = format_function(fn)
    assert "cond_br %c, ^then, ^else" in text
    assert "br ^join(1)" in text
    assert "^join(%x: Int):" in text


# -- the opcode table ----------------------------------------------------------


def test_every_opcode_declares_a_coherent_ownership_rule():


    for info in OPCODES.values():
        if info.terminator:
            assert info.ownership == "void", f"{info.name} terminates but claims a result"
        assert info.ownership in ("void", "natural", "borrowed"), info.name
        if info.arity is not None:
            for index in info.consumes:
                assert index < info.arity, f"{info.name} consumes a nonexistent operand"


def test_managed_types_are_exactly_the_heap_allocated_ones():


    assert is_managed(POINT)
    assert is_managed(ArrayType(INT))
    # Strings joined the ARC header model in M26b-2, which is the entire
    # change: every `dup`, `drop` and scope-exit release around them
    # follows from this one predicate.
    assert is_managed(StringType())
    assert not is_managed(INT)
    assert not is_managed(BOOL)


def test_a_string_literal_is_trivial_despite_being_managed():
    # An immortal literal owes nothing and is owed nothing, so it costs
    # no reference counting at all — the reason `let s = "hi"` is exactly
    # as cheap as it was before strings were counted.
    assert Const(StringType(), "hi").ownership is Ownership.TRIVIAL
    assert is_managed(StringType())
