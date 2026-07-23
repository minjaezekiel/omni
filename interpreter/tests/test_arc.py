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
    assert len(interp.arc.refcounts) == 1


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
        class Box { value: Int }
        def make() -> Box {
            let b = Box { value: 1 }
            return b
        }
        let kept = make()
        """
    )
    # Exactly one Box alive — the one bound to `kept` at module scope — even
    # though it was born inside make()'s now-exited local scope.
    assert len(interp.arc.refcounts) == 1


def test_reassignment_releases_the_old_value():
    interp = run_with_arc(
        """
        class Box { value: Int }
        var b = Box { value: 1 }
        b = Box { value: 2 }
        """
    )
    assert len(interp.arc.refcounts) == 1
    (remaining,) = interp.arc.tracked_objects.values()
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
    assert len(interp.arc.refcounts) == 2
    inner_values = [v.fields["n"] for v in interp.arc.tracked_objects.values() if v.class_name == "Inner"]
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


def test_trace_mode_records_events():
    arc = ArcSimulator(trace=False)
    box = ClassInstance("Box", {"value": 1})
    arc.retain(box, "created")
    arc.release(box, "dropped")
    assert any("retain Box" in e for e in arc.events)
    assert any("release Box" in e and "deallocated" in e for e in arc.events)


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
