import contextlib
import io
import pathlib

import pytest

from omnilang.arc import ArcSimulator
from omnilang.interpreter import Interpreter
from omnilang.parser import parse
from omnilang.values import ClassInstance, NoneValue, SomeValue


def run_with_arc(source: str) -> Interpreter:
    interp = Interpreter(track_arc=True)
    interp.run_sync(parse(source))
    return interp


# -- integration: real Omni source, linear (acyclic) class references ----


def test_class_bound_at_top_level_stays_alive():
    interp = run_with_arc(
        """
        class Box { value: Int }
        let b = Box { value: 1 }
        """
    )
    assert len(interp.arc.counts_at_exit) == 1
    # ...and is released when the program ends, so nothing leaks.
    assert interp.arc.leak_report() == ([], [])


def test_class_refcount_hits_zero_at_function_scope_exit():
    interp = run_with_arc(
        """
        class Box { value: Int }
        def make() {
            let b = Box { value: 1 }
        }
        make()
        """
    )
    assert interp.arc.refcounts == {}


def test_class_refcount_hits_zero_at_block_scope_exit():
    interp = run_with_arc(
        """
        class Box { value: Int }
        {
            let b = Box { value: 1 }
        }
        """
    )
    assert interp.arc.refcounts == {}


def test_returned_class_survives_its_function_scope_exit():
    interp = run_with_arc(
        """
        ref class Box { value: Int }
        def make() -> Box {
            let b = Box { value: 1 }
            return b
        }
        let kept = make()
        """
    )
    # `ref class`, because the +1-returned convention this test is about
    # is a *reference*-counting convention: a value type is copied out
    # through the caller's storage and has no count to carry across the
    # scope exit. See docs/value-types.md on the ARC simulator, which
    # still models a value class as a heap object -- which is why only
    # this one test in the file noticed the flip, and is recorded there
    # as known and not yet done.
    # Exactly one Box alive — the one bound to `kept` at module scope — even
    # though it was born inside make()'s now-exited local scope. Under the
    # +1-returned convention its count never dips through zero on the way
    # out, so no spurious "deallocated" appears in a --trace-arc log.
    assert len(interp.arc.counts_at_exit) == 1
    # Nothing is deallocated *while the program runs*. Under the old
    # release-then-re-retain simulation the Box's count dipped through
    # zero on its way out of `make()`, logging a "deallocated" line for a
    # value that was alive one statement later. The deallocations that do
    # appear now are the program's own teardown, at the very end.
    while_running = interp.arc.events[
        : next(i for i, e in enumerate(interp.arc.events) if "program exit" in e)
    ]
    assert not any("deallocated" in event for event in while_running)
    assert interp.arc.leak_report() == ([], [])


def test_reassignment_releases_the_old_value():
    interp = run_with_arc(
        """
        class Box { value: Int }
        var b = Box { value: 1 }
        b = Box { value: 2 }
        """
    )
    assert len(interp.arc.counts_at_exit) == 1
    (remaining,) = interp.arc.objects_at_exit.values()
    assert remaining.fields["value"] == 2


def test_field_overwrite_releases_the_old_field_value():
    interp = run_with_arc(
        """
        class Inner { n: Int }
        class Outer { inner: Inner }
        var o = Outer { inner: Inner { n: 1 } }
        o.inner = Inner { n: 2 }
        """
    )
    # Outer + the new Inner survive; the original Inner{n:1} was released.
    assert len(interp.arc.counts_at_exit) == 2
    inner_values = [
        v.fields["n"]
        for v in interp.arc.objects_at_exit.values()
        if getattr(v, "class_name", None) == "Inner"
    ]
    assert inner_values == [2]


def test_loop_variable_is_released_each_iteration():
    interp = run_with_arc(
        """
        class Box { value: Int }
        def make_all() {
            for i in 0..3 {
                let b = Box { value: i }
            }
        }
        make_all()
        """
    )
    assert interp.arc.refcounts == {}


# -- unit: ArcSimulator's cycle detector, exercised directly -----------
#
# A genuine two-class reference cycle (A.b -> B, B.a -> the same A) can't
# be *constructed* in pure Omni source yet: every class field must be
# initialized at literal-construction time (no null/Option<T> until M6b),
# so there's no way to hand either class a reference to the other before
# both exist. That's exactly the constraint that makes ARC's weak-reference
# escape hatch (Phase C) necessary in real ARC languages: cycles only
# become buildable once you can leave a reference empty and fill it in
# later. Until then, the detector itself is tested directly against a
# hand-built object graph, which is also a cleaner way to test a graph
# algorithm than parsing source for it.


def test_find_cycles_reports_a_mutual_reference():
    arc = ArcSimulator()
    a = ClassInstance("A", {})
    b = ClassInstance("B", {})
    a.fields["b"] = b
    b.fields["a"] = a
    arc.retain(a, "test")
    arc.retain(b, "test")

    cycles = arc.find_cycles()

    assert len(cycles) == 1
    assert set(cycles[0]) == {"A", "B"}


def test_option_wrapped_field_cycle_is_detected_through_real_source():
    # Option<T> (M11) is exactly what spec/04 predicted would eventually
    # make genuine two-class cycles constructible in real Omni source: a
    # field can be left `none` and filled in after both instances exist.
    interp = run_with_arc(
        """
        class Node { next: Option<Node> }
        let a = Node { next: none }
        let b = Node { next: Some(a) }
        a.next = Some(b)
        """
    )
    cycles = interp.arc.find_cycles()
    assert len(cycles) == 1
    assert set(cycles[0]) == {"Node"}


def test_find_cycles_reports_nothing_for_a_linear_chain():
    arc = ArcSimulator()
    a = ClassInstance("A", {})
    b = ClassInstance("B", {})
    a.fields["b"] = b  # b does NOT point back to a
    arc.retain(a, "test")
    arc.retain(b, "test")

    assert arc.find_cycles() == []


def test_find_cycles_ignores_untracked_neighbors():
    arc = ArcSimulator()
    a = ClassInstance("A", {})
    b = ClassInstance("B", {})
    a.fields["b"] = b
    b.fields["a"] = a
    arc.retain(a, "test")
    # b was never retained (e.g. already released to zero elsewhere) — it
    # shouldn't appear in the graph the detector walks.

    assert arc.find_cycles() == []


def test_self_referential_class_is_its_own_cycle():
    arc = ArcSimulator()
    node = ClassInstance("Node", {})
    node.fields["next"] = node
    arc.retain(node, "test")

    cycles = arc.find_cycles()

    assert cycles == [["Node"]]


def test_release_to_zero_untracks_the_object():
    arc = ArcSimulator()
    box = ClassInstance("Box", {"value": 1})
    arc.retain(box, "test")
    assert arc.is_alive(box)
    arc.release(box, "test")
    assert not arc.is_alive(box)


def test_recording_mode_keeps_a_readable_event_log():
    arc = ArcSimulator(record=True)
    box = ClassInstance("Box", {"value": 1})
    arc.retain(box, "created")
    arc.release(box, "dropped")
    assert any("retain Box" in e for e in arc.events)
    assert any("release Box" in e and "deallocated" in e for e in arc.events)


def test_the_event_log_costs_nothing_when_nobody_is_listening():
    """Recording is opt-in, and that is a performance decision rather
    than a stylistic one: every retain and release formatted an f-string
    — including a label and a hex id — whether or not anything would read
    it. Harmless while only named class instances were counted; once
    temporaries joined the model it ran on every expression in the
    program, and it measured as roughly a third of the cost."""
    arc = ArcSimulator()
    arc.retain(ClassInstance("Box", {"value": 1}), "created")
    assert arc.events == []


# -- M15: weak / unowned (ArcSimulator-level) ------------------------------


def test_retain_weak_does_not_increment_refcount():
    arc = ArcSimulator()
    parent = ClassInstance("Node", {})
    child = ClassInstance("Node", {})
    arc.retain(parent, "let root")
    arc.retain_weak(child, "parent", SomeValue(parent), "store into Node.parent")
    assert arc.refcounts[id(parent)] == 1


def test_weak_field_auto_nils_on_target_dealloc():
    arc = ArcSimulator()
    parent = ClassInstance("Node", {})
    child = ClassInstance("Node", {"parent": SomeValue(parent)})
    arc.retain(parent, "let root")
    arc.retain_weak(child, "parent", SomeValue(parent), "store into Node.parent")
    arc.release(parent, "scope exit")
    assert child.fields["parent"] == NoneValue()


def test_release_weak_unregisters_the_linkage():
    arc = ArcSimulator()
    parent = ClassInstance("Node", {})
    child = ClassInstance("Node", {"parent": SomeValue(parent)})
    arc.retain(parent, "let root")
    arc.retain_weak(child, "parent", SomeValue(parent), "store")
    arc.release_weak(child, "parent", SomeValue(parent), "overwrite")
    child.fields["parent"] = NoneValue()  # simulate the overwrite completing
    arc.release(parent, "scope exit")
    # unregistered — releasing parent must not touch child's field again
    assert child.fields["parent"] == NoneValue()
    assert arc.weak_holders == {}


def test_find_cycles_ignores_non_owning_fields():
    arc = ArcSimulator()
    a = ClassInstance("A", {})
    b = ClassInstance("B", {})
    a.fields["b"] = b
    b.fields["a"] = a
    arc.retain(a, "test")
    arc.retain(b, "test")
    arc.mark_non_owning("B", "a")  # B.a is the (weak/unowned) back-edge

    assert arc.find_cycles() == []


def test_is_non_owning_defaults_false():
    arc = ArcSimulator()
    assert arc.is_non_owning("Node", "parent") is False
    arc.mark_non_owning("Node", "parent")
    assert arc.is_non_owning("Node", "parent") is True


# -- M27: the coverage invariant, executed ------------------------------
#
# spec/04's rules table was binding-centric for nineteen milestones: it
# said what `let`, a parameter and a scope exit do, and said nothing about
# a value produced and bound to *nothing*. Every leak this project has
# shipped — eight of them — lived in that silence. The simulator now
# models temporaries too, which is what lets `omni run` answer "did
# anything survive?" on any platform, with no `leaks` and no sanitizer.
#
# One test per corollary of the invariant, each traceable to a real bug.


def _leaks(source: str) -> list[tuple[str, int]]:
    interp = Interpreter()
    interp.run_sync(parse(source))
    leaked, _cycles = interp.arc.leak_report()
    return leaked


def test_a_temporary_bound_to_nothing_is_released_by_its_statement():
    """`println(Box { ... })` binds the instance to nothing at all. The
    statement that made it owns it, and releases it when it ends."""
    assert _leaks(
        """
        class Box { value: Int }
        println(Box { value: 1 }.value)
        """
    ) == []


def test_an_early_return_releases_a_pending_temporary():
    """The shape that leaked 4,000 arrays natively: the temporary belongs
    to the enclosing `if` statement, and the `return` inside its body
    never reaches that statement's end. Here `finally` covers it."""
    assert _leaks(
        """
        def evens(n: Int) -> Array<Int> {
            var out: Array<Int> = []
            var i = 0
            while i < n { push(out, i * 2)  i = i + 1 }
            return out
        }
        def check(n: Int, target: Int) -> Bool {
            if target in evens(n) { return true }
            return false
        }
        println(check(10, 4))
        """
    ) == []


def test_a_loop_condition_releases_what_it_allocates_each_iteration():
    """A `while` condition re-runs every iteration while the statement
    containing it ends once."""
    assert _leaks(
        """
        def sized(n: Int) -> Array<Int> {
            var out: Array<Int> = []
            var i = 0
            while i < n { push(out, i)  i = i + 1 }
            return out
        }
        var i = 0
        while len(sized(4)) > i { i = i + 1 }
        println(i)
        """
    ) == []


def test_a_short_circuit_right_operand_releases_what_it_allocates():
    """Evaluated conditionally, so its temporary exists on one path and
    not the other."""
    assert _leaks(
        """
        def sized(n: Int) -> Array<Int> {
            var out: Array<Int> = []
            var i = 0
            while i < n { push(out, i)  i = i + 1 }
            return out
        }
        def sc(a: Bool, n: Int) -> Bool { return a && (2 in sized(n)) }
        println(sc(true, 4))
        println(sc(false, 4))
        """
    ) == []


def test_break_releases_the_temporaries_of_the_statement_it_sits_in():
    assert _leaks(
        """
        def sized(n: Int) -> Array<Int> {
            var out: Array<Int> = []
            var i = 0
            while i < n { push(out, i)  i = i + 1 }
            return out
        }
        var seen = 0
        var i = 0
        while i < 5 {
            if 2 in sized(4) { seen = seen + 1  break }
            i = i + 1
        }
        println(seen)
        """
    ) == []


def test_a_returned_value_is_not_released_by_the_scopes_it_leaves():
    """+1-returned/no-release: a fresh value created *in* the `return`
    expression is that statement's temporary, and its frame is about to
    unwind. The reference the caller gets is the one taken before it."""
    assert _leaks(
        """
        class Box { value: Int }
        def make(n: Int) -> Box { return Box { value: n } }
        let kept = make(7)
        println(kept.value)
        """
    ) == []


# -- the portable leak gate ----------------------------------------------
#
# Every example checked for leaks with no `leaks`, no sanitizer and no
# native toolchain — which is the whole point, since every other memory
# check in this project is macOS-only.
#
# Its unique reach is the **nine examples the native backend cannot
# compile at all** (`Result`, `async`, generics, enums, `weak`, sized
# ints, FFI…). Nothing else in the suite checks their memory behaviour,
# because nothing else can run them and observe it.
#
# The stress programs are deliberately absent: they take about a minute
# each under a tree-walking interpreter, and they are already checked
# twice over by `alloc - free` and by macOS `leaks` in
# test_llvm_codegen.py. Adding a third, slowest pass would buy nothing.

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_EXAMPLES = sorted(p.name for p in (_REPO_ROOT / "examples").glob("*.om"))


def _run_file_for_leaks(path: pathlib.Path) -> list[tuple[str, int]]:
    from omnilang.cli import _parse
    from omnilang.infer import TypeChecker
    from omnilang.interpreter import ExitSignal

    source = path.read_text()
    program, positions = _parse(source, path)
    TypeChecker().check_program(program, positions, source)
    interp = Interpreter()
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            interp.run_sync(program)
    except ExitSignal:
        # `exit()` stops the program where it stands; unwinding on the way
        # out of a process is work with no observer, so nothing is
        # expected to have been released. Deliberately not checked.
        pytest.skip("program calls exit()")
    leaked, _cycles = interp.arc.leak_report()
    return leaked


@pytest.mark.parametrize("name", _EXAMPLES)
def test_no_example_leaks_under_the_interpreter(name):
    assert _run_file_for_leaks(_REPO_ROOT / "examples" / name) == []
