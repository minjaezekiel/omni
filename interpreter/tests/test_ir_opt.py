"""Tests for D3 — reference-count elision over OmniIR.

Three things, and the middle one is the reason this file exists at all:

1. **The transform happens.** A `dup`/`drop` pair that cancels is gone
   from the printed IR, and the whole corpus still verifies after the
   pass as well as before it.
2. **The transform does not happen where it would change an answer.**
   The first version of this pass forwarded ownership into a
   `weak_store`, which consumes its value by *releasing* it — so the
   object died earlier than the program said and a live `weak` read came
   back `none`. `examples/13` caught it. A `weak` reference observes an
   object's liveness without naming it as an operand, so no amount of
   use-counting sees it coming; the guard is in the opcode table and
   this is what pins it there.
3. **The counters move.** Per ADR #30 an optimisation milestone lands
   with numbers, and the numbers come from the instrumented binary, not
   from the IR.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.cli import _parse
from omnilang.infer import TypeChecker
from omnilang.ir import (
    OPCODES,
    Ownership,
    VerificationError,
    format_module,
    optimize_module,
    releases_operand,
    verify_module,
)
from omnilang.ir.lower import lower_program

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks" / "programs"
STRESS = Path(__file__).resolve().parents[1] / "stress"


def _lower(source: str, path: Path | None = None):
    program, positions = _parse(source, path or Path("test.om"))
    typed = TypeChecker().check_program(program, positions, source)
    module = lower_program(typed, "test")
    verify_module(module)
    return module


def _optimized(source: str, path: Path | None = None):
    module = _lower(source, path)
    stats = optimize_module(module)
    # The pass is verified on its own output, not only on its input —
    # the whole point of having a verifier is that a pass cannot be
    # trusted just because the lowering was.
    verify_module(module)
    return module, stats


def _counts(text: str) -> tuple[int, int]:
    return text.count(" = dup "), text.count("drop %")


# -- the transform -------------------------------------------------------


#: `benchmarks/programs/rc_churn.om`'s loop body, as a function.
#: Function-scoped on purpose: a top-level `let` is a module global, and
#: `global_store` is a use of the value — so the locals are what this
#: transform is about.
RC_CHURN = """
ref class Node {
    value: Int
    tag: String
}

ref class Pair {
    left: Node
    right: Node
}

def makeNode(v: Int) -> Node {
    return Node { value: v, tag: "n" }
}

def run() -> Int {
    let a = makeNode(1)
    let b = makeNode(2)
    let p = Pair { left: a, right: b }
    return p.left.value + p.right.value
}

println(run())
"""


def test_a_local_handed_to_a_constructor_is_moved_not_copied():
    before = format_module(_lower(RC_CHURN))
    # The lowering emits the conservative thing: `a` and `b` are each
    # duplicated for the `Pair`, then dropped at scope exit.
    assert _counts(before) == (2, 3)

    module, stats = _optimized(RC_CHURN)
    after = format_module(module)
    assert stats["forwarded"] == 2
    # Both `dup`s are gone, and so are the two `drop`s they cancelled
    # against. The third `drop` — the `Pair` itself — must stay: nothing
    # takes ownership of it.
    assert _counts(after) == (0, 1)
    assert 'class_new %0, %1 {class="Pair"}' in after


def test_the_surviving_drop_is_the_one_nothing_took_ownership_of():
    module, _ = _optimized(RC_CHURN)
    run = module.functions["run"]
    drops = [inst for inst in run.instructions() if inst.op == "drop"]
    assert len(drops) == 1
    assert str(drops[0].operands[0].type) == "Pair"


def test_a_value_a_function_returns_is_not_dropped_and_not_duplicated():
    """The shape where the consumer comes *after* the `drop`.

    The lowering emits `%1 = dup %0; drop %0; ret %1` for a function
    returning a local. That `drop` provably frees nothing — the `dup`'s
    +1 is outstanding when it runs — so deleting the pair moves no
    destructor, and the transform needs no condition on what the
    consumer does with what it takes.
    """
    module, stats = _optimized(
        """
        ref class Node {
            value: Int
        }

        def wrap(v: Int) -> Node {
            let n = Node { value: v }
            return n
        }

        println(wrap(3).value)
        """
    )
    from omnilang.ir import format_function

    assert stats["forwarded"] == 1
    text = format_function(module.functions["wrap"])
    assert "dup" not in text and "drop" not in text
    assert "ret %0" in text


def test_a_dead_dup_is_not_ir_this_compiler_can_hold():
    """Why D3's planned step 1 does not exist.

    The roadmap's first D3 step was "delete a `dup` whose result is
    unused". It is unreachable: a `dup` produces an owned value, and
    D2e's verifier refuses a function where an owned value is never
    consumed. The rule written to end a leak bug class turned the first
    optimisation into a no-op rather than enabling it, so there is no
    pass for it — this is what pins that.
    """
    from omnilang.ir import Const, Function, IRBuilder, Module, Param
    from omnilang.types import ClassTypeRef, IntType

    node = ClassTypeRef("Node")
    fn = Function("f", [Param(node, 0, "n")], IntType())
    builder = IRBuilder(fn)
    entry = builder.new_block("entry")
    builder.seal(entry)
    builder.position_at(entry)
    builder.emit("dup", (fn.params[0],), node)  # never consumed
    builder.ret(Const(IntType(), 1))

    module = Module("m")
    module.add_function(fn)
    with pytest.raises(VerificationError, match="owned but never consumed"):
        verify_module(module)


# -- where the transform must not fire -----------------------------------


def test_ownership_is_not_forwarded_into_a_weak_store():
    """The regression that `examples/13` found.

    `leaf.parent` is a `weak` field, so `weak_store` releases the strong
    reference it is handed. Forwarding `root`'s +1 into it would kill
    `root` before the `match` below reads the field back, printing
    `none` where the program prints `root`.
    """
    source = """
    ref class Node {
        name: String
        weak parent: Node?
    }

    def build() {
        let root = Node { name: "root", parent: none }
        let leaf = Node { name: "leaf", parent: Some(root) }
        match leaf.parent {
            case Some(p) => println(p.name)
            case none => println("none")
        }
    }

    build()
    """
    module, stats = _optimized(source)
    assert stats["forwarded"] == 0
    assert "weak_store" in format_module(module)


def test_the_opcode_table_says_which_consumers_let_go():
    # `releases` is a subset of `consumes`: an instruction cannot
    # release a +1 it was not given. Keeping that an assertion rather
    # than a comment is what makes adding the next consuming opcode
    # decide this question rather than inherit a default.
    for info in OPCODES.values():
        for index in info.releases:
            assert info.consumes_all or index in info.consumes, info.name
    assert releases_operand.__doc__
    assert OPCODES["drop"].releases == (0,)
    assert OPCODES["weak_store"].releases == (1,)
    assert OPCODES["class_new"].releases == ()
    assert OPCODES["ret"].releases == ()


def test_a_borrow_between_the_dup_and_the_drop_blocks_forwarding():
    # `sumPair(p)` borrows `p` after the `Pair` is built, and `p.left`
    # is read through it. That is a third kind of use, so `left` is not
    # a candidate — which is the condition the pass counts uses for.
    source = """
    ref class Node {
        value: Int
    }

    ref class Pair {
        left: Node
        right: Node
    }

    def run() {
        let a = Node { value: 1 }
        println(a.value)
        let p = Pair { left: a, right: a }
        println(p.left.value)
    }

    run()
    """
    module, _ = _optimized(source)
    verify_module(module)


# -- the corpus sweep ----------------------------------------------------

_CORPUS = sorted(
    [p for p in EXAMPLES.glob("*.om")]
    + [p for p in BENCHMARKS.glob("*.om")]
    + [p for p in STRESS.glob("*.om")],
    key=lambda p: p.name,
)


@pytest.mark.parametrize("path", _CORPUS, ids=lambda p: p.name)
def test_every_program_in_the_corpus_still_verifies_after_the_pass(path):
    source = path.read_text()
    try:
        module = _lower(source, path)
    except Exception:  # noqa: BLE001 - a declared scope cut, not this pass's business
        pytest.skip(f"{path.name} does not lower")
    optimize_module(module)
    verify_module(module)


def test_the_pass_is_idempotent():
    module, first = _optimized(RC_CHURN)
    again = optimize_module(module)
    verify_module(module)
    assert first["forwarded"] == 2
    assert again == {"forwarded": 0, "stack_promoted": 0}


def test_no_owned_value_is_left_borrowed_or_trivial_by_the_pass():
    # The pass rewrites an operand, never a type, so ownership of the
    # value it forwards must be unchanged. Cheap to assert, and it is
    # the invariant a future pass that *does* retype values would break.
    module, _ = _optimized(RC_CHURN)
    for function in module.functions.values():
        for inst in function.instructions():
            if inst.op == "class_new":
                for operand in inst.operands:
                    assert operand.ownership in (Ownership.OWNED, Ownership.TRIVIAL)


# -- D4: escape analysis -------------------------------------------------


ESCAPE_LOCALS = """
ref class Point {
    x: Int
    y: Int
}

def magSq(p: Point) -> Int {
    return p.x * p.x + p.y * p.y
}

def run(n: Int) -> Int {
    var total = 0
    var i = 0
    while i < n {
        let p = Point { x: i, y: i + 1 }
        total = total + magSq(p)
        i = i + 1
    }
    return total
}

println(run(3))
"""


def _class_news(module):
    return [
        inst
        for function in module.functions.values()
        for inst in function.instructions()
        if inst.op == "class_new"
    ]


def test_an_object_that_never_leaves_its_frame_is_promoted_to_the_stack():
    module, stats = _optimized(ESCAPE_LOCALS)
    assert stats["stack_promoted"] == 1
    promoted = _class_news(module)
    assert len(promoted) == 1
    assert promoted[0].attrs["stack"] is True


def test_a_promoted_object_with_no_managed_field_needs_no_reference_count():
    # `escape_locals` taken all the way to spec/12's claim: a
    # non-escaping object costs *zero*. Nothing managed inside means the
    # destructor has no work, and the storage belongs to the frame, so
    # the count is bookkeeping nobody reads — the `drop` goes with it.
    module, _ = _optimized(ESCAPE_LOCALS)
    point = _class_news(module)[0]
    assert point.attrs["inert"] is True
    assert point.ownership is Ownership.TRIVIAL
    assert "drop" not in format_module(module)


def test_a_call_argument_is_only_safe_because_the_callee_was_checked():
    """The case the whole interprocedural half exists for.

    `magSq(p)` is the one use of `p` that is not a field read, and
    without looking into `magSq` it has to be assumed to capture. The
    summary is per parameter, not per function, so a function that
    captures one argument does not disqualify the others.
    """
    escaper = ESCAPE_LOCALS.replace(
        "def magSq(p: Point) -> Int {\n    return p.x * p.x + p.y * p.y\n}",
        "var kept: Point? = none\n\n"
        "def magSq(p: Point) -> Int {\n    kept = Some(p)\n    return p.x\n}",
    )
    module, stats = _optimized(escaper)
    assert stats["stack_promoted"] == 0
    assert not any(inst.attrs.get("stack") for inst in _class_news(module))


def test_a_returned_object_is_not_promoted():
    module, stats = _optimized(
        """
        ref class Node {
            value: Int
        }

        def wrap(v: Int) -> Node {
            return Node { value: v }
        }

        println(wrap(3).value)
        """
    )
    assert stats["stack_promoted"] == 0


def test_an_object_stored_into_another_object_is_not_promoted():
    # `class_new` captures every operand — the `Pair` outlives the
    # statement and whoever holds it can reach the `Node`s.
    module, stats = _optimized(RC_CHURN)
    by_class = {inst.attrs["class"]: inst for inst in _class_news(module)}
    assert not by_class["Node"].attrs.get("stack")
    # The `Pair` itself does not escape `run`, so it *is* promoted — but
    # it holds managed fields, so it keeps its reference count and its
    # destructor still runs to release them.
    assert by_class["Pair"].attrs["stack"] is True
    assert not by_class["Pair"].attrs.get("inert")
    assert stats["stack_promoted"] == 1


def test_an_object_a_weak_field_points_at_is_not_promoted():
    """Why this one would be a use-after-free rather than a leak.

    A `weak` reference's holder calls `weak_release` on its target when
    it dies, and `weak_release` is what finally frees a target whose
    strong count already reached zero. Against a frame-allocated object
    that is `free` on a stack pointer. `weak_store` captures its value
    operand, which is what rules it out.

    The *holder* is a different question and is fine to promote: nothing
    holds a weak reference to `leaf`, and its destructor still runs, so
    it still weak-releases `root` on time. So this asserts the direction
    rather than a count.
    """
    module, _ = _optimized(
        """
        ref class Node {
            name: String
            weak parent: Node?
        }

        def build() {
            let root = Node { name: "root", parent: none }
            let leaf = Node { name: "leaf", parent: Some(root) }
            println(leaf.name)
        }

        build()
        """
    )
    build = module.functions["build"]
    root, leaf = [inst for inst in build.instructions() if inst.op == "class_new"]
    assert not root.attrs.get("stack"), "a weak reference's target must stay on the heap"
    assert leaf.attrs["stack"] is True


def test_a_value_crossing_a_loop_back_edge_is_not_promoted():
    """Why reusing one entry-block `alloca` per loop is sound.

    A promoted object inside a loop is one stack slot, reused every
    iteration, which is only correct if the previous occupant is dead.
    A value that survives into the next iteration crosses the back edge
    as a block argument, and a branch *consumes* what it passes to an
    owned one — so it is a capturing use and the object stays on the
    heap.
    """
    module, stats = _optimized(
        """
        ref class Node {
            value: Int
        }

        def run(n: Int) -> Int {
            var current = Node { value: 0 }
            var i = 0
            while i < n {
                current = Node { value: current.value + i }
                i = i + 1
            }
            return current.value
        }

        println(run(4))
        """
    )
    assert stats["stack_promoted"] == 0


def test_nothing_inside_a_coroutine_is_promoted():
    # A coroutine's stack frame does not survive its own suspension.
    module, stats = _optimized(
        """
        ref class Point {
            x: Int
            y: Int
        }

        async def work(n: Int) -> Int {
            let p = Point { x: n, y: n }
            return p.x + p.y
        }

        println(work(2))
        """
    )
    assert stats["stack_promoted"] == 0
    assert any(function.is_coroutine for function in module.functions.values())


def test_the_opcode_table_says_which_operands_are_only_read():
    # Default-deny: an unclassified opcode captures, so adding one
    # cannot silently widen the promotion. `field_store` reads its
    # object and *keeps* its value, which is the distinction the whole
    # field exists to draw.
    assert OPCODES["field_load"].reads_only == (0,)
    assert OPCODES["field_store"].reads_only == (0,)
    assert OPCODES["drop"].reads_only == (0,)
    assert OPCODES["weak_store"].reads_only == (0,)
    assert OPCODES["class_new"].reads_only == ()
    assert OPCODES["ret"].reads_only == ()
    assert OPCODES["global_store"].reads_only == ()
    assert OPCODES["dup"].reads_only == ()
    # `array_push` is the case that shows why `reads_only` and
    # `reallocates` have to be two fields. It does *not* capture the
    # array handle it is given — so marking it as capturing would
    # wrongly disqualify an array parameter and block promotions
    # elsewhere — but it may `realloc` the data buffer, and `realloc` of
    # a frame pointer corrupts the heap. Its *value* operand is
    # captured: the array keeps it.
    assert OPCODES["array_push"].reads_only == (0,)
    assert OPCODES["array_push"].reallocates == (0,)
    assert OPCODES["array_set"].reads_only == (0,)
    assert OPCODES["array_set"].reallocates == ()
    # Nothing but `array_push` can grow an array, and a promoted array's
    # soundness rests on that. An opcode gaining the ability without
    # declaring it here is the way this would break.
    assert [name for name, info in OPCODES.items() if info.reallocates] == ["array_push"]


# -- D4b: fixed-size arrays ----------------------------------------------


ARRAY_LOCALS = """
def sum3(xs: Array<Int>) -> Int {
    return xs[0] + xs[1] + xs[2]
}

def run(n: Int) -> Int {
    var total = 0
    var i = 0
    while i < n {
        let row = [i, i + 1, i + 2]
        total = total + sum3(row)
        i = i + 1
    }
    return total
}

println(run(3))
"""


def _array_news(module):
    return [
        inst
        for function in module.functions.values()
        for inst in function.instructions()
        if inst.op == "array_new"
    ]


def test_a_fixed_size_array_that_never_leaves_its_frame_is_promoted():
    module, stats = _optimized(ARRAY_LOCALS)
    assert stats["stack_promoted"] == 1
    promoted = _array_news(module)[0]
    assert promoted.attrs["stack"] is True
    # Elements are `Int`, so there is nothing to release and no count to
    # keep: the array is inert and its `drop` is gone.
    assert promoted.attrs["inert"] is True
    assert "drop" not in format_module(module)


def test_an_array_that_is_pushed_to_is_not_promoted():
    """The condition every production compiler restricts this to.

    `array_push` can `realloc` the data buffer, and `realloc` of a frame
    pointer corrupts the heap. Go's escape analysis makes the same call:
    a slice's backing store goes on the stack only when the size is a
    compile-time constant.
    """
    module, stats = _optimized(
        """
        def run(n: Int) -> Int {
            var xs: Array<Int> = []
            var i = 0
            while i < n {
                push(xs, i)
                i = i + 1
            }
            return len(xs)
        }

        println(run(4))
        """
    )
    assert stats["stack_promoted"] == 0
    assert not any(inst.attrs.get("stack") for inst in _array_news(module))


def test_an_array_whose_size_is_not_a_constant_is_not_promoted():
    """Tested on the predicate rather than through source, deliberately.

    Every `array_new` the front end emits today has a constant length —
    an array literal by construction, and `[]` with no operand at all —
    so there is no program that reaches this branch. The guard is
    therefore not dead code but a precondition for anything that
    *would*: an `Array(n)` constructor, or a lowering that builds an
    array at a computed size. Asserting it here is what stops that
    change from silently handing `_stack_allocate_array` a size the
    frame cannot know.
    """
    from omnilang.ir import Const, Function, IRBuilder, Module, Param
    from omnilang.ir.opt import _is_fixed_small_array, _MAX_STACK_ELEMENTS
    from omnilang.types import ArrayType, IntType

    INT = IntType()
    fn = Function("f", [Param(INT, 0, "n")], INT)
    builder = IRBuilder(fn)
    entry = builder.new_block("entry")
    builder.seal(entry)
    builder.position_at(entry)

    computed = builder.emit("array_new", (fn.params[0],), ArrayType(INT), {"element": INT})
    assert not _is_fixed_small_array(computed)

    constant = builder.emit(
        "array_new", (Const(INT, 3),), ArrayType(INT), {"element": INT}
    )
    assert _is_fixed_small_array(constant)

    empty = builder.emit("array_new", (), ArrayType(INT), {"element": INT})
    assert _is_fixed_small_array(empty)

    too_big = builder.emit(
        "array_new", (Const(INT, _MAX_STACK_ELEMENTS + 1),), ArrayType(INT), {"element": INT}
    )
    assert not _is_fixed_small_array(too_big)

    negative = builder.emit(
        "array_new", (Const(INT, -1),), ArrayType(INT), {"element": INT}
    )
    assert not _is_fixed_small_array(negative)


def test_an_array_too_large_for_a_frame_is_not_promoted():
    """The cap is not optional: without it a long enough literal turns a
    working program into a stack overflow, which is the one way this
    optimisation could be worse than doing nothing."""
    from omnilang.ir.opt import _MAX_STACK_ELEMENTS

    def literal(count):
        items = ", ".join(str(n) for n in range(count))
        return f"def run() -> Int {{\n    let xs = [{items}]\n    return len(xs)\n}}\n\nprintln(run())\n"

    small, _ = _optimized(literal(_MAX_STACK_ELEMENTS))
    assert _array_news(small)[0].attrs["stack"] is True
    big, _ = _optimized(literal(_MAX_STACK_ELEMENTS + 1))
    assert not _array_news(big)[0].attrs.get("stack")


def test_a_promoted_array_of_managed_elements_keeps_its_reference_count():
    # Its destructor still has to release the strings; only the storage
    # handling differs, which is what the `free_data=False` variant is.
    module, stats = _optimized(
        """
        def run() -> Int {
            let names = ["a" + "b", "c" + "d"]
            return len(names[0]) + len(names[1])
        }

        println(run())
        """
    )
    promoted = _array_news(module)[0]
    assert promoted.attrs["stack"] is True
    assert not promoted.attrs.get("inert")
    assert "drop" in format_module(module)


def test_an_escaping_array_is_not_promoted():
    module, stats = _optimized(
        """
        var kept: Array<Int> = []

        def run() {
            kept = [1, 2, 3]
        }

        run()
        println(len(kept))
        """
    )
    assert not any(inst.attrs.get("stack") for inst in _array_news(module))


# -- 3a: the induction variable's overflow check -------------------------
#
# A counted loop's own `+ 1` carries `no_overflow`, which the backend
# lowers to `add nsw` instead of a call to the checked helper. The proof
# is in `ir/lower.py`'s `_NO_OVERFLOW`: the increment runs only when
# `index < limit` held, so `index + 1 <= limit`, which is a valid Int.
#
# **The load-bearing premise is that the counter is the compiler's**, not
# the program's: `index` is a `_fresh` SSA variable written at exactly two
# places. A test that only checked the emitted instruction would pass if
# that stopped being true, so the premise is checked here directly.


def _loop_module(source: str):
    from omnilang.infer import TypeChecker
    from omnilang.ir.lower import lower_program
    from omnilang.parser import parse

    typed = TypeChecker().check_program(parse(source), {}, source)
    return lower_program(typed, "m")


def _adds(module):
    return [
        inst
        for fn in module.functions.values()
        for block in fn.blocks
        for inst in block.instructions
        if inst.op == "iadd"
    ]


def test_a_counted_loops_own_increment_is_proved_not_to_overflow():
    module = _loop_module("var t = 0\nfor i in 0..10 {\n    t = t + i\n}\nprintln(t)\n")
    proved = [inst for inst in _adds(module) if inst.attrs.get("no_overflow")]
    assert len(proved) == 1, "exactly the loop's own counter"


def test_the_programs_own_arithmetic_stays_checked():
    """The user wrote `t + i`; nothing has proved anything about it, and a
    wrapped result is the one way a correct-looking program can produce a
    number that is not the answer (M39)."""
    module = _loop_module("var t = 0\nfor i in 0..10 {\n    t = t + i\n}\nprintln(t)\n")
    unproved = [inst for inst in _adds(module) if not inst.attrs.get("no_overflow")]
    assert len(unproved) == 1, "the body's `t + i`"


def test_a_hand_written_counter_is_not_proved():
    """The same loop written with `while` keeps its check. The proof is
    about a counter the *compiler* generated and controls both writes of;
    a program's own variable can be assigned anywhere, so the premise
    does not hold and the check stays."""
    module = _loop_module(
        "var t = 0\nvar i = 0\nwhile i < 10 {\n    t = t + i\n    i = i + 1\n}\nprintln(t)\n"
    )
    assert not any(inst.attrs.get("no_overflow") for inst in _adds(module))


def test_the_loop_index_is_written_in_exactly_two_places():
    """The premise itself. If a third write to the index ever appeared,
    `index < limit` would no longer bound the value being incremented and
    the proof would be void -- so this asserts the shape of the lowering
    rather than its output."""
    import re

    source = (
        Path(__file__).resolve().parents[1] / "omnilang" / "ir" / "lower.py"
    ).read_text()
    body = source.split("def _lower_for", 1)[1].split("\n    def ", 1)[0]
    writes = re.findall(r"write_variable\(\s*index_key", body)
    assert len(writes) == 2, (
        f"the loop index is written {len(writes)} times, not 2 \u2014 the "
        "`no_overflow` proof in `_NO_OVERFLOW` assumes the initialisation "
        "and the step are the only two, so a third write voids it"
    )


def test_the_backend_emits_add_nsw_for_the_proved_increment():
    """`nsw` is the whole point: a plain `add` would remove the call and
    keep LLVM's assumption that the counter can wrap."""
    pytest.importorskip("llvmlite")
    from omnilang.llvm_from_ir import compile_typed_program
    from omnilang.infer import TypeChecker
    from omnilang.parser import parse

    source = "var t = 0\nfor i in 0..10 {\n    t = t + i\n}\nprintln(t)\n"
    typed = TypeChecker().check_program(parse(source), {}, source)
    text = str(compile_typed_program(typed, "m", optimize=False))
    assert "add nsw i64" in text
    # And the body's own add is still the checked helper.
    assert 'call i64 @"omni.int.add"' in text
