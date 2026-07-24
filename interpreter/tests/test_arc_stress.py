"""ARC/cycle stress tests -- a robustness pass done before Phase C
(not a performance pass; see test_fuzz.py's module docstring for why
performance stress testing isn't the point right now).

test_arc.py is entirely small-scale correctness testing (single
objects, 2-node cycles, short chains). Nothing there exercises scale.
These tests do: high allocation/release churn, a long owning-reference
chain fed into `find_cycles`, many independent cycles at once, and
weak-ref churn under load.

The deep-chain case below is what found a real bug: `ArcSimulator.
find_cycles`'s inner DFS was recursive (one Python stack frame per
graph edge), so a long owning-reference chain -- exactly the kind a
real program can build with a loop -- raised a raw `RecursionError`
past ~1000 nodes. Fixed in omnilang/arc.py by making the DFS iterative
(explicit stack), the same class of bug as the parser's deep-nesting
issue found by test_fuzz.py. See spec/10-self-hosting.md.
"""

from __future__ import annotations

from omnilang.arc import ArcSimulator
from omnilang.interpreter import Interpreter
from omnilang.parser import parse
from omnilang.values import ClassInstance, NoneValue, SomeValue


def run_with_arc(source: str) -> Interpreter:
    interp = Interpreter(track_arc=True)
    interp.run_sync(parse(source))
    return interp


# -- high churn: thousands of allocate/release cycles ----------------------


def test_high_allocation_churn_leaves_no_leaked_objects():
    interp = run_with_arc(
        """
        class Box { value: Int }
        def churn() {
            var i = 0
            while i < 20000 {
                let b = Box { value: i }
                i = i + 1
            }
        }
        churn()
        """
    )
    assert interp.arc.refcounts == {}
    assert interp.arc.tracked_objects == {}


def test_high_churn_across_many_function_calls():
    interp = run_with_arc(
        """
        class Box { value: Int }
        def make_one(n: Int) {
            let b = Box { value: n }
        }
        var i = 0
        while i < 5000 {
            make_one(i)
            i = i + 1
        }
        """
    )
    assert interp.arc.refcounts == {}


# -- deep chain into find_cycles: the recursion-limit stress case ----------


def test_find_cycles_handles_a_long_linear_chain_without_crashing():
    arc = ArcSimulator()
    n = 5000
    nodes = [ClassInstance("Node", {}) for _ in range(n)]
    for i in range(n - 1):
        nodes[i].fields["next"] = nodes[i + 1]
    for node in nodes:
        arc.retain(node, "test")

    # A linear chain has no cycle -- this is really testing that walking
    # 5,000 owning-reference edges deep doesn't raise RecursionError.
    assert arc.find_cycles() == []


def test_find_cycles_handles_a_long_chain_that_closes_into_one_cycle():
    arc = ArcSimulator()
    n = 4000
    nodes = [ClassInstance("Node", {}) for _ in range(n)]
    for i in range(n - 1):
        nodes[i].fields["next"] = nodes[i + 1]
    nodes[-1].fields["next"] = nodes[0]  # close the chain into one big cycle
    for node in nodes:
        arc.retain(node, "test")

    cycles = arc.find_cycles()
    assert len(cycles) == 1
    assert len(cycles[0]) == n


def test_deep_chain_built_through_real_source_does_not_crash():
    # The same shape as test_arc.py's test_option_wrapped_field_cycle_is_
    # detected_through_real_source, but long enough (via a loop, not
    # hand-written statements) to actually exercise the DFS depth issue
    # through the real interpreter + parser, not just ArcSimulator
    # constructed directly.
    interp = run_with_arc(
        """
        class Node { next: Option<Node> }
        var head = Node { next: none }
        var i = 0
        while i < 3000 {
            let n = Node { next: Some(head) }
            head = n
            i = i + 1
        }
        """
    )
    # A chain built this way (each new head points at the old one) has
    # no back-reference, so no cycle -- the point is that walking it
    # doesn't crash.
    assert interp.arc.find_cycles() == []


# -- many independent cycles ------------------------------------------------


def test_find_cycles_reports_every_one_of_many_independent_cycles():
    arc = ArcSimulator()
    pair_count = 300
    expected_labels = set()
    for i in range(pair_count):
        a = ClassInstance("A", {})
        b = ClassInstance("B", {})
        a.fields["b"] = b
        b.fields["a"] = a
        arc.retain(a, "test")
        arc.retain(b, "test")
        expected_labels.add(frozenset({"A", "B"}))

    cycles = arc.find_cycles()
    assert len(cycles) == pair_count
    assert all(frozenset(c) == frozenset({"A", "B"}) for c in cycles)


def test_find_cycles_reports_nothing_extra_when_cycles_and_chains_are_mixed():
    arc = ArcSimulator()
    cycle_count = 150
    chain_count = 150

    for _ in range(cycle_count):
        a = ClassInstance("A", {})
        b = ClassInstance("B", {})
        a.fields["b"] = b
        b.fields["a"] = a
        arc.retain(a, "test")
        arc.retain(b, "test")

    for _ in range(chain_count):
        x = ClassInstance("X", {})
        y = ClassInstance("Y", {})
        x.fields["y"] = y  # no back-reference -- not a cycle
        arc.retain(x, "test")
        arc.retain(y, "test")

    cycles = arc.find_cycles()
    assert len(cycles) == cycle_count
    assert all(frozenset(c) == frozenset({"A", "B"}) for c in cycles)


# -- weak-ref churn under load -----------------------------------------------


def test_weak_refs_auto_nil_correctly_across_many_parents():
    arc = ArcSimulator()
    count = 2000
    parents = [ClassInstance("Node", {}) for _ in range(count)]
    children = [ClassInstance("Node", {}) for _ in range(count)]

    for parent, child in zip(parents, children):
        arc.retain(parent, "let root")
        child.fields["parent"] = SomeValue(parent)
        arc.retain_weak(child, "parent", SomeValue(parent), "store into Node.parent")

    for parent in parents:
        arc.release(parent, "scope exit")

    assert all(child.fields["parent"] == NoneValue() for child in children)
    assert arc.weak_holders == {}


def test_weak_ref_churn_through_real_source():
    interp = run_with_arc(
        """
        class Node { weak parent: Node? }
        var i = 0
        while i < 2000 {
            let p = Node { parent: none }
            let c = Node { parent: Some(p) }
            i = i + 1
        }
        """
    )
    # Every p/c pair goes out of scope each iteration -- nothing should
    # remain tracked, and no weak-holder registrations should leak either.
    assert interp.arc.refcounts == {}
    assert interp.arc.weak_holders == {}
