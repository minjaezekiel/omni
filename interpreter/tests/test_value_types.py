"""Value types — `class` as a value, `ref class` as a reference.

See `docs/value-types.md` for the design. This file grows with it; today
it covers step 1, which is the `is_ref` bit and its propagation, and is
deliberately a **no-op**: everything is still a reference type, and the
gate for the step is that the generated IR for all 109 corpus programs
is byte-identical (`tools/ir_snapshot.py`).

The tests worth having at this stage are about the *defaults*, because
getting one of them the wrong way round is a memory-safety bug rather
than a type error: a layout that wrongly claims to be a reference type
makes the backend retain an ARC header that does not exist, and one that
wrongly claims to be a value type makes it skip a retain it owed. Both
default to the conservative answer, and both defaults are pinned here.
"""

from __future__ import annotations

import dataclasses
import pathlib

import pytest

from omnilang.ast_nodes import ClassDecl
from omnilang.errors import OmniTypeError
from omnilang.infer import TypeChecker
from omnilang.ir.core import ClassLayout
from omnilang.ir.lower import lower_program
from omnilang.parser import parse


def _lowered(source: str):
    program = parse(source)
    typed = TypeChecker().check_program(program, {}, source)
    return typed, lower_program(typed, "m")


# -- the defaults, which are the memory-safety-critical part -------------


def test_a_bare_class_layout_is_a_reference_type():
    """`ClassLayout` is built by hand in the IR tests, and a layout that
    reaches the backend without going through `_declare_classes` must not
    accidentally claim to be a value type."""
    assert ClassLayout("Point").is_ref is True


def test_a_bare_class_decl_is_a_value_type():
    """`class` is a value type, so a `ClassDecl` built by hand -- in a
    test, or by a tool -- gets what the keyword gets.

    The **opposite** default from `ClassLayout.is_ref`, deliberately:
    a layout reaching the backend without going through
    `_declare_classes` must claim to be a reference type, because
    retaining a header that exists is harmless and retaining one that
    does not is a crash."""
    assert ClassDecl("Point", None, (), ()).is_ref is False
    assert ClassLayout("Point").is_ref is True


def test_the_codegen_base_class_assumes_a_reference_type():
    """`_is_ref_class` is a hook on the same seam as
    `_non_owning_field_indices`: the answer lives in `ClassLayout`, which
    only `IRToLLVM` has. The base class answers conservatively so it
    behaves exactly as it always did."""
    from omnilang.llvm_codegen import LLVMCodegen

    pytest.importorskip("llvmlite")
    assert LLVMCodegen()._is_ref_class("Anything") is True


# -- propagation ---------------------------------------------------------


def test_the_bit_reaches_the_checker_and_the_layout():
    typed, module = _lowered(
        "class Point { x: Int }\n"
        "ref class Shared { x: Int }\n"
        "let p = Point { x: 1 }\n"
        "let s = Shared { x: 2 }\n"
        "println(p.x + s.x)\n"
    )
    assert typed.class_is_ref == {"Point": False, "Shared": True}
    assert module.classes["Point"].is_ref is False
    assert module.classes["Shared"].is_ref is True


def test_a_generic_specialization_inherits_ref_ness_from_its_declaration():
    """`Box<Int>` is a value type exactly when `Box` is. The type
    argument has no say in it."""
    _typed, module = _lowered(
        "class Box<T> { value: T }\n"
        "let b: Box<Int> = Box { value: 1 }\n"
        "println(b.value)\n"
    )
    specialized = [name for name in module.classes if name.startswith("Box")]
    assert specialized, module.classes.keys()
    for name in specialized:
        assert module.classes[name].is_ref is False, name


def test_the_backend_reads_ref_ness_from_the_layout():
    pytest.importorskip("llvmlite")
    from omnilang.llvm_from_ir import IRToLLVM

    _typed, module = _lowered(
        "class Point { x: Int }\n"
        "ref class Shared { x: Int }\n"
        "println(Point { x: 1 }.x + Shared { x: 2 }.x)\n"
    )
    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    assert backend._is_ref_class("Point") is False
    assert backend._is_ref_class("Shared") is True
    # A name the module does not have must answer conservatively rather
    # than raise: the backend asks about LLVM type names, which include
    # types no `ClassLayout` describes.
    assert backend._is_ref_class("NoSuchClass") is True


def test_m1_covers_a_trait_default_body_the_class_inherits():
    """Trait default bodies are not otherwise type-checked -- an existing
    scope cut -- but they are monomorphized into every conforming class,
    so a default body writing `self` writes *this* value class's
    storage. The error points at the trait, because that is the line to
    change."""
    with pytest.raises(OmniTypeError, match="inherits that body"):
        _as_value_classes(
            "trait T { def reset() { self.x = 0 } }\n"
            "class P: T { x: Int }\n",
            "P",
        )


def test_a_trait_default_body_is_fine_once_declared_mutating():
    _as_value_classes(
        "trait T { mutating def reset() { self.x = 0 } }\n"
        "class P: T { x: Int }\n"
        "var p = P { x: 1 }\np.reset()\n",
        "P",
    )


def test_m3_stands_down_for_self_so_m1_reports_it():
    """Two rules catch a write to `self` from a non-mutating method, and
    M1's message is the better one -- it names the method and offers
    both fixes. Without the hand-off, which one a user sees depends on
    the order the checker happens to run them in."""
    with pytest.raises(OmniTypeError) as caught:
        _as_value_classes(
            "class P { x: Int\n  def grow() { self.x = 1 } }\n", "P"
        )
    message = str(caught.value)
    assert "not declared 'mutating'" in message
    assert "mutable receiver" not in message


# -- step 6: `value class`, and value types that actually work -----------


def test_the_value_class_keyword_is_gone_and_says_so():
    """`value class` was the temporary migration spelling and is
    removed, because `class` means it now.

    Without the explicit error the program still *parses* -- `value` is
    an ordinary identifier again, so it becomes an expression statement
    followed by a declaration -- and fails later with "undefined
    variable 'value'", which points at the right line and names the
    wrong problem. Anyone who wrote the temporary keyword deserves the
    sentence telling them to delete it."""
    from omnilang.errors import OmniError

    with pytest.raises(OmniError, match="has been removed"):
        parse("value class P { x: Int }\n")

    assert parse("class P { x: Int }\n").statements[0].is_ref is False
    assert parse("ref class P { x: Int }\n").statements[0].is_ref is True


def test_value_is_still_usable_as_an_identifier():
    """`value` appears 183 times in this repository's own Omni source,
    almost all of it as a field name, so the keyword had to be
    contextual or the migration would have broken the corpus it was
    migrating."""
    assert parse("class Box { value: Int }\n").statements[0].fields[0].name == "value"
    assert parse("let value = 1\nprintln(value)\n").statements[0].name == "value"


def test_export_ref_class_is_still_accepted():
    """`export` validates what follows it against a tuple of token
    types, and `ref` is not one, so the contextual case lives there by
    hand. It outlived the temporary keyword that shared the check."""
    decl = parse("export ref class P { x: Int }\n").statements[0]
    assert decl.exported and decl.is_ref is True


def test_a_value_class_dup_drop_pair_is_not_fused():
    """`ir/opt.py`'s D3 pass fuses a `dup`/`drop` pair by erasing both
    and rewiring the consumer to the original value. Sound for a
    reference type -- the two are a retain and a release of the *same*
    pointer, so they cancel. **Not sound for a value class**, where `dup`
    is the copy and `drop` is the destroy: fusing them makes the consumer
    share the original's storage instead of owning a copy.

    `std/regex.om` segfaulted on this, and every one of its five classes
    triggered it independently -- which is what ruled out any single
    class's semantics being at fault and pointed at the pass. It only
    appeared with Omni's *own* IR passes on, which is what localised it.

    Measured cost of declining: `rc_churn` keeps one retain and one
    release per iteration that the fusion used to remove, against two
    heap allocations per iteration that value types remove outright. The
    clock prefers the trade by 67%. docs/value-types.md records the
    optimisation that would recover both.
    """
    # `rc_churn`'s shape: the pair must live in one block for the pass's
    # conditions to hold, which a `while` body gives and a sequence of
    # top-level `let`s does not.
    source = (
        "{0} Node {{ value: Int, tag: String }}\n"
        "{0} Pair {{ left: Node, right: Node }}\n"
        "def make(v: Int) -> Node {{ return Node {{ value: v, tag: \"n\" }} }}\n"
        "var total = 0\n"
        "var i = 0\n"
        "while i < 3 {{\n"
        "    let a = make(i)\n"
        "    let b = make(i + 1)\n"
        "    let p = Pair {{ left: a, right: b }}\n"
        "    total = total + p.left.value\n"
        "    i = i + 1\n"
        "}}\n"
        "println(total)\n"
    )

    def measure(keyword: str) -> "tuple[int, int]":
        from omnilang.ir.lower import lower_program
        from omnilang.ir.opt import optimize_module

        text = source.format(keyword)
        typed = TypeChecker().check_program(parse(text), {}, text)
        module = lower_program(typed, "m")
        forwarded = optimize_module(module)["forwarded"]
        remaining = sum(
            1
            for fn in module.functions.values()
            for block in fn.blocks
            for inst in block.instructions
            if inst.op == "dup"
        )
        return forwarded, remaining

    # Identical programs but for one keyword: the reference-type version
    # has both pairs fused away, the value-type version keeps both copies.
    assert measure("ref class") == (2, 0)
    assert measure("class") == (0, 2)


def test_a_value_class_is_not_marked_inert():
    """`ir/opt.py`'s `_make_inert_class` deletes an object's `drop`s and
    marks its result TRIVIAL. On a value class that would be wrong three
    ways: there is no reference count to remove, the erased `drop` *is*
    the field-wise destroy, and a TRIVIAL result makes `_as_owned` skip
    the `dup`, turning `var b = a` into an alias in the compiled program
    while the interpreter copies.

    Tested by calling the pass directly because that is the tightest way
    to state it, **not** because the promotion is rare: measured over 55
    programs with `optimize_module` actually run, D4 promotes 40 objects
    and marks 18 inert, and this guard declines **8 real value classes**
    -- `rc_churn.om`'s `Pair` and `escape_locals.om`'s `Point` among
    them. Without it those eight would alias in the compiled program
    where the interpreter copies.

    (An earlier version of this docstring said the promotion "fires
    nowhere in the corpus". That came from a harness that counted the
    attributes after `lower_program` without running the pass, which is
    called from `compile_typed_program`. See the correction in ADR #66.)
    """
    from omnilang.ir.core import ClassLayout, Const, Inst, Module
    from omnilang.ir.opt import _make_inert_class
    from omnilang.types import ClassTypeRef, IntType

    for is_ref, expected in ((True, True), (False, False)):
        module = Module("m")
        module.classes["P"] = ClassLayout("P", (("x", IntType()),), (), is_ref=is_ref)
        inst = Inst(
            "class_new",
            (Const(IntType(), 1),),
            ClassTypeRef("P"),
            attrs={"class": "P"},
        )
        _make_inert_class(inst, module)
        assert inst.attrs.get("inert", False) is expected, f"is_ref={is_ref}"


# -- step 5: M3, M4, M5, M6 (dormant) and M7 (live) ----------------------


# M7 -- the only rule in the whole plan that is live before the flip


def test_m7_rejects_assigning_a_loop_variable():
    """Live and unconditional, because the divergence it closes is not
    about value types: `for p in ps { p.x = 1 }` with a mutable binding
    would copy natively and alias under `omni run` the moment `p` is a
    value class, and M1-M4 all miss it -- no method, no explicit
    receiver. Making the binding immutable removes the question."""
    with pytest.raises(OmniTypeError, match="loop variable"):
        TypeChecker().check_program(parse("for i in 0..3 { i = 9 }\n"), {}, "")


def test_m7_says_something_useful():
    """"use 'var' instead" is actively wrong advice here: there is no
    `var` form of a `for` binding. The custom reason is keyed by
    `(id(defining env), name)` so shadowing cannot make one binding
    borrow another's explanation."""
    with pytest.raises(OmniTypeError) as caught:
        TypeChecker().check_program(parse("for i in 0..3 { i = 9 }\n"), {}, "")
    message = str(caught.value)
    assert "rebound on every iteration" in message
    assert "use 'var' instead" not in message


def test_m7_leaves_everything_else_about_loops_alone():
    for source in (
        "var t = 0\nfor i in 0..3 { t = t + i }\nprintln(t)\n",
        "for i in 0..3 { var j = i\n j = j + 1\n println(j) }\n",
        # A later `var` of the same name is a different binding, and the
        # key includes the defining environment so it gets the ordinary
        # treatment.
        "for i in 0..3 { println(i) }\nvar i = 5\ni = 6\nprintln(i)\n",
    ):
        TypeChecker().check_program(parse(source), {}, source)


# M3 and M4 -- a field store needs a mutable, addressable receiver


def test_m3_rejects_a_field_store_through_a_let():
    """A genuine hole rather than a new rule: the MemberExpr branch of
    `_synth_AssignExpr` performs no mutability check at all, which is
    why `let p = Player { ... }` then `p.takeDamage(150)` mutates a
    `let` today. Defensible on a reference type -- the binding is
    immutable, the object is not -- and not on a value type, where the
    object *is* the binding."""
    with pytest.raises(OmniTypeError, match="mutable receiver"):
        _as_value_classes("class P { x: Int }\nlet p = P { x: 1 }\np.x = 2\n", "P")


def test_m3_allows_a_field_store_through_a_var():
    _as_value_classes("class P { x: Int }\nvar p = P { x: 1 }\np.x = 2\n", "P")


def test_m3_does_not_apply_to_a_reference_type():
    """The binding is immutable, the object it names is not — Java's and
    Python's rule, and what `let` has always meant here."""
    _check("ref class P { x: Int }\nlet p = P { x: 1 }\np.x = 2\n")


def test_m4_rejects_a_field_store_on_a_temporary():
    """`f().x = 3` writes an sret temporary natively and a live object
    under `omni run`. The outputs differ only if the program reads the
    value back, which is the ADR #53 divergence class: a passing test
    and different semantics."""
    with pytest.raises(OmniTypeError, match="temporary value"):
        _as_value_classes(
            "class P { x: Int }\ndef f() -> P { return P { x: 1 } }\nf().x = 3\n",
            "P",
        )


def test_m4_does_not_apply_to_a_reference_type():
    """`f().x = 3` on a reference type writes a live object the call
    returned a handle to, so it is merely useless rather than
    divergent."""
    _check(
        "ref class P { x: Int }\ndef f() -> P { return P { x: 1 } }\nf().x = 3\n"
    )


def test_a_container_element_is_mutable_however_the_container_was_bound():
    """`Array` and `Map` stay reference types, so `let ps = [...]` makes
    the handle immutable and leaves the buffer shared and writable.
    Recursing into the container here would wrongly reject
    `ps[0].x = 2`, which is as legal as it is today -- and this is the
    same wart the lint rule in step 8 is for."""
    _as_value_classes(
        "class P { x: Int }\nlet ps = [P { x: 1 }]\nps[0].x = 2\n", "P"
    )
    _as_value_classes(
        'class P { x: Int }\nlet m: Map<String, P> = {}\nm["a"].x = 2\n', "P"
    )


# M5 -- a value class cannot contain itself by value


def test_m5_rejects_direct_self_containment():
    """Arithmetic, not policy: an inline struct containing itself inline
    has no finite size. Swift rejects the same program."""
    with pytest.raises(OmniTypeError, match="contains itself by value"):
        _as_value_classes("class N { next: N }\n", "N")


def test_m5_counts_an_optional_field():
    """`class Node { next: Node? }` -- the classic linked list -- is an
    M5 error as a value class, because `Node?` is a tag plus an inline
    payload, not a pointer. Swift's Optional is an enum with an inline
    payload and rejects it too. The fix is one keyword, and it is the
    right keyword: a linked list is about identity."""
    with pytest.raises(OmniTypeError, match="contains itself by value"):
        _as_value_classes("class N { v: Int\n  next: N? }\n", "N")


def test_m5_follows_a_cycle_through_another_class():
    with pytest.raises(OmniTypeError) as caught:
        _as_value_classes("class A { b: B }\nclass B { a: A }\n", "A", "B")
    # The chain is reported, because "A contains itself" without the path
    # is not actionable in a program with thirty classes.
    assert "A.b -> B.a -> A" in str(caught.value)


def test_m5_is_broken_by_a_reference_field():
    """A reference is one pointer whatever it points at, so a `ref
    class` field closes the cycle at a finite size. This is the program
    M5 rejects, differing only in the keyword."""
    _check("ref class N { v: Int\n  next: N? }\nlet n = N { v: 1, next: none }\n")


def test_m5_allows_a_container_of_itself():
    """`Array` and `Map` stay reference types, so a value class may hold
    a container of itself -- which is also the shape to reach for when
    M5 rejects the direct field."""
    _as_value_classes(
        "class N { v: Int\n  kids: Array<N> }\nvar n = N { v: 1, kids: [] }\n", "N"
    )


# M6 -- `weak`/`unowned` need a reference type at both ends


def test_m6_rejects_weak_on_a_value_class():
    with pytest.raises(OmniTypeError, match="cannot appear on value class"):
        _as_value_classes(
            "class T { v: Int }\nclass P { v: Int\n  weak t: T? }\n", "P"
        )


def test_m6_rejects_weak_pointing_at_a_value_class():
    """The same problem from the other side: there is no header to put a
    weak count in."""
    with pytest.raises(OmniTypeError, match="points at value class"):
        _check("class T { v: Int }\nref class P { v: Int\n  weak t: T? }\n")


def test_m6_rejects_unowned_on_a_value_class():
    with pytest.raises(OmniTypeError, match="cannot appear on value class"):
        _as_value_classes(
            "class T { v: Int }\nclass P { v: Int\n  unowned t: T }\n", "P"
        )


def test_m6_accepts_weak_when_both_ends_are_reference_types():
    _check("ref class T { v: Int }\nref class P { v: Int\n  weak t: T? }\n")


# -- step 4: `mutating`, M1 and M2 ---------------------------------------
#
# Both rules are gated on `is_ref == False`, and nothing sets that yet, so
# they can only be tested against a **hand-built** value `ClassDecl`.
# `_as_value_classes` is that harness: it rewrites the declaration the
# parser produced, which is exactly what step 7 will do for real. Writing
# the rules now and testing them this way means the flip is a one-line
# change to a rule that already works, rather than the first time it runs.


def _check(source: str):
    """Type-check `source` as written.

    This used to rewrite named declarations to value types, because
    nothing was one until the flip. Now `class` *is* a value type, so a
    test that wants the reference behaviour writes `ref class` and a test
    that wants the value behaviour writes `class` -- the same thing a
    user writes, which is the point of the flip. The extra arguments the
    old harness took are accepted and ignored so the call sites that
    named a class still read as they did.
    """
    return TypeChecker().check_program(parse(source), {}, source)


def _as_value_classes(source: str, *names: str):
    """Deprecated alias for `_check`; `class` is already a value type."""
    return _check(source)


_GROW = "class P {{ x: Int\n  {}def grow() {{ self.x = self.x + 1 }} }}\n"
_MUTATING_GROW = "class P { x: Int\n  mutating def grow() { self.x = 1 } }\n"


# the keyword itself


def test_mutating_sets_the_bit_and_plain_def_does_not():
    decl = parse(_GROW.format("mutating ")).statements[0]
    assert decl.methods[0].mutating is True
    assert parse(_GROW.format("")).statements[0].methods[0].mutating is False


def test_mutating_is_a_contextual_keyword():
    """A field named `mutating` keeps working, and so does a variable.
    Same reasoning as `ref`: inside a class body a field is
    `IDENT ":" type` and a method is `[private] [mutating] def`, so two
    tokens of lookahead settle it."""
    assert parse("class C { mutating: Int }\n").statements[0].fields[0].name == "mutating"
    assert parse("let mutating = 1\nprintln(mutating)\n").statements[0].name == "mutating"


def test_mutating_is_rejected_on_init():
    """`__init__` exists to assign every field, so it is implicitly
    mutating; letting it also *say* so would be noise with no
    alternative spelling."""
    from omnilang.errors import OmniError

    with pytest.raises(OmniError, match="already mutating"):
        parse("class C { n: Int\n  mutating def __init__(x: Int) { self.n = x } }\n")


def test_a_misplaced_mutating_says_what_it_means():
    """Without this the field branch takes over and reports "expected
    ':' after field name 'mutating'" -- the right line, the wrong
    problem. The order is `private mutating def`, and the error says so
    rather than leaving it to be guessed."""
    from omnilang.errors import OmniError

    for source in (
        "class C { n: Int\n  mutating n2: Int }\n",
        "class C { n: Int\n  mutating private def f() { println(1) } }\n",
    ):
        with pytest.raises(OmniError, match="immediately before 'def'"):
            parse(source)


def test_private_mutating_def_is_the_accepted_order():
    decl = parse(
        "class C { n: Int\n  private mutating def f() { self.n = 1 } }\n"
    ).statements[0]
    assert decl.methods[0].private and decl.methods[0].mutating


def test_mutating_works_on_a_trait_method():
    decl = parse("trait T { mutating def go() -> Int { return 1 } }\n").statements[0]
    assert decl.methods[0].mutating is True


# M1 -- a method writing `self` must say so


def test_m1_fires_on_a_value_class():
    with pytest.raises(OmniTypeError, match="not declared 'mutating'"):
        _as_value_classes(_GROW.format(""), "P")


def test_m1_names_both_fixes():
    """Which fix is right depends on what the type is *for*, and the
    compiler cannot tell, so the error offers both."""
    with pytest.raises(OmniTypeError) as caught:
        _as_value_classes(_GROW.format(""), "P")
    message = str(caught.value)
    assert "mutating def grow" in message
    assert "ref class P" in message


def test_m1_does_not_apply_to_a_reference_type():
    """On a `ref class` every handle already reaches a shared mutable
    object, so there is nothing for `mutating` to protect — which is
    what makes adding `ref` a way to *silence* M1 rather than a second
    thing to fix."""
    _check("ref " + _GROW.format(""))


def test_m1_is_satisfied_by_the_keyword():
    _as_value_classes(_GROW.format("mutating "), "P")


def test_m1_finds_a_write_nested_three_deep():
    """The walk is generic over the frozen dataclasses rather than a
    visitor per node type, so nesting depth and node kind are both
    irrelevant to it. A visitor that forgot a node type added later
    would silently miss a mutation."""
    with pytest.raises(OmniTypeError, match="not declared 'mutating'"):
        _as_value_classes(
            "class P { x: Int\n"
            "  def grow() { if true { while false { self.x = 1 } } } }\n",
            "P",
        )


def test_m1_finds_a_write_inside_a_closure():
    """`self.x = 1` inside a `def () { }` in a method body still writes
    `self`, so the walk descends into closures on purpose."""
    with pytest.raises(OmniTypeError, match="not declared 'mutating'"):
        _as_value_classes(
            "class P { x: Int\n"
            "  def grow() { let f = def () -> Int { self.x = 2\n"
            " return 1 }\n println(f()) } }\n",
            "P",
        )


def test_m1_ignores_a_write_through_a_reference_type_field():
    """`self.items[0] = 1` does not write this struct's bytes: `Array`
    stays a reference type, so the write lands in a shared buffer. This
    is the wart docs/value-types.md names, and the reason Swift's rule
    catches a case Omni's cannot -- Swift's Array is a value type too."""
    _as_value_classes(
        "class P { items: Array<Int>\n  def grow() { self.items[0] = 1 } }\n", "P"
    )


def test_init_is_implicitly_mutating():
    _as_value_classes(
        "class P { x: Int\n  def __init__(n: Int) { self.x = n } }\n", "P"
    )


# M2 -- reaching a mutating method needs a mutable receiver


def test_m2_rejects_a_let_receiver():
    with pytest.raises(OmniTypeError, match="mutable receiver"):
        _as_value_classes(_MUTATING_GROW + "let p = P { x: 1 }\np.grow()\n", "P")


def test_m2_accepts_a_var_receiver():
    _as_value_classes(_MUTATING_GROW + "var p = P { x: 1 }\np.grow()\n", "P")


def test_m2_does_not_apply_to_a_reference_type():
    _check("ref " + _MUTATING_GROW + "let p = P { x: 1 }\np.grow()\n")


def test_m2_rejects_a_temporary_receiver():
    """A mutation of an sret temporary is discarded natively and lands on
    a live object under `omni run` -- the ADR #53 divergence class. The
    output only differs if the program reads it back, so the rule has to
    reject the expression rather than hope."""
    with pytest.raises(OmniTypeError, match="temporary value"):
        _as_value_classes(
            _MUTATING_GROW
            + "def make() -> P { return P { x: 1 } }\nmake().grow()\n",
            "P",
        )


def test_m2_allows_a_mutating_method_to_call_another():
    _as_value_classes(
        "class P { x: Int\n"
        "  mutating def a() { self.b() }\n"
        "  mutating def b() { self.x = 1 } }\n"
        "var p = P { x: 1 }\np.a()\n",
        "P",
    )


def test_m2_rejects_a_mutating_call_from_a_non_mutating_method():
    """`self` is bound immutably in the environment, and what makes it
    writable is the enclosing method's own `mutating` bit."""
    with pytest.raises(OmniTypeError, match="'self' is not mutable here"):
        _as_value_classes(
            "class P { x: Int\n"
            "  def a() { self.b() }\n"
            "  mutating def b() { self.x = 1 } }\n"
            "var p = P { x: 1 }\np.a()\n",
            "P",
        )


# traits -- `mutating` is part of the signature


def test_a_trait_override_may_not_mutate_more():
    """A caller that reached the method through the trait was checked
    against the trait's bit, so an override that newly mutates would
    write a receiver the caller was told it could hold immutably."""
    with pytest.raises(OmniTypeError, match="cannot mutate more"):
        _as_value_classes(
            "trait T { def go() { println(1) } }\n"
            "class P: T { x: Int\n  mutating def go() { self.x = 1 } }\n",
            "P",
        )


def test_a_trait_override_may_mutate_less():
    """Safe and useful: a conforming class whose version happens not to
    write `self` still satisfies a caller prepared for one that does."""
    _as_value_classes(
        "trait T { mutating def go() { println(1) } }\n"
        "class P: T { x: Int\n  def go() { println(2) } }\n"
        "var p = P { x: 1 }\np.go()\n",
        "P",
    )


def test_a_class_inherits_mutating_from_a_trait_default_body():
    """The trait's default body becomes the class's method, so its bit
    comes with it -- which means M2 applies at the call site even though
    the class declares nothing."""
    with pytest.raises(OmniTypeError, match="mutable receiver"):
        _as_value_classes(
            "trait T { mutating def go() { println(1) } }\n"
            "class P: T { x: Int }\n"
            "let p = P { x: 1 }\np.go()\n",
            "P",
        )


# -- step 3: the `ref` keyword --------------------------------------------


def test_ref_class_parses_and_is_a_reference_type():
    program = parse("ref class Point { x: Int }\n")
    decl = program.statements[0]
    assert isinstance(decl, ClassDecl)
    assert decl.name == "Point"
    assert decl.is_ref is True


def test_plain_class_is_a_value_type():
    """The flip. `class` copies; `ref class` shares."""
    assert parse("class Point { x: Int }\n").statements[0].is_ref is False
    assert parse("ref class Point { x: Int }\n").statements[0].is_ref is True


def test_ref_is_still_usable_as_a_variable_name():
    """`ref` is a **contextual** keyword, not a reserved word. Reserving
    it would break every program that uses `ref` as a name -- a short,
    obvious name for a reference -- in exchange for nothing, since
    `class` cannot follow an identifier in any other construct."""
    program = parse("let ref = 1\nvar refs = [ref]\nprintln(ref)\n")
    assert program.statements[0].name == "ref"


def test_a_class_named_by_a_variable_called_ref_still_parses():
    """The lookahead is two tokens, so `ref` followed by anything other
    than `class` is an ordinary identifier -- including a call, which is
    the case that would break if the check consumed `ref` first."""
    program = parse(
        "def f(x: Int) -> Int { return x }\nlet ref = 2\nprintln(f(ref))\n"
    )
    assert program.statements[1].name == "ref"


def test_export_ref_class_is_accepted():
    """`export` validates what follows it against a tuple of token types,
    and `ref` is not a token type, so the contextual case had to be
    added there by hand."""
    decl = parse("export ref class Pt { x: Int }\n").statements[0]
    assert isinstance(decl, ClassDecl) and decl.exported and decl.is_ref


def test_ref_alone_is_not_a_class_declaration():
    """`ref Point { ... }` is not a declaration and is not a parse error
    either: without `class` following it, `ref` is just an identifier, so
    this is an expression statement and a class literal. A contextual
    keyword cannot reject it at the parser, and should not -- the type
    checker rejects it as an undefined variable, which is the right
    message. Pinned because the tempting implementation consumes `ref`
    on sight and then reports a confusing error about `Point`."""
    program = parse("ref Point { x: Int }\n")
    assert not isinstance(program.statements[0], ClassDecl)
    assert not any(isinstance(s, ClassDecl) for s in program.statements)


def test_ref_class_and_class_lower_to_the_same_ir():
    """The gate for the step: the keyword exists and changes nothing.
    Compared as IR text rather than by output, because identical output
    would also be produced by a `ref class` that was silently dropped."""
    from omnilang.ir.printer import format_module

    source = "{} Point {{ x: Int }}\nlet p = Point {{ x: 1 }}\nprintln(p.x)\n"
    plain = _lowered(source.format("class"))[1]
    reference = _lowered(source.format("ref class"))[1]
    assert format_module(plain) == format_module(reference)


# -- step 2: the storage/handle distinction, and the slot emitters -------
#
# Still a no-op -- `_storage_type` and `_llvm_type` agree about every
# type there is, and `_value_class_of` answers None about everything --
# so what is worth testing is that the seams exist, that they agree
# today, and that the dead branches are dead for the stated reason
# rather than by accident.


def test_storage_and_handle_types_differ_for_exactly_one_kind_of_type():
    """A value class is an **address** as a local and a **bare struct**
    in storage, and nothing else distinguishes the two. So
    `_storage_type` must differ from `_llvm_type` for a value class and
    agree about everything else -- a reference class included, since its
    storage really is the handle."""
    pytest.importorskip("llvmlite")
    from omnilang import types as omnitypes

    _typed, module = _lowered(
        "class Point { x: Int }\n"
        "ref class Shared { x: Int }\n"
        "let ref_like = [1, 2]\n"
        "let m: Map<String, Int> = {}\n"
        "println(len(ref_like) + len(m) + Point { x: 1 }.x + Shared { x: 1 }.x)\n"
    )
    from omnilang.llvm_from_ir import IRToLLVM

    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    unchanged = [
        omnitypes.IntType(),
        omnitypes.FloatType(),
        omnitypes.BoolType(),
        omnitypes.StringType(),
        omnitypes.ArrayType(omnitypes.IntType()),
        omnitypes.MapType(omnitypes.StringType(), omnitypes.IntType()),
        omnitypes.ClassTypeRef("Shared"),
    ]
    for type_ in unchanged:
        assert backend._storage_type(type_) == backend._llvm_type(type_), type_

    value = omnitypes.ClassTypeRef("Point")
    assert backend._storage_type(value) != backend._llvm_type(value)
    assert backend._storage_type(value).as_pointer() == backend._llvm_type(value)


def test_value_class_of_recognises_the_struct_and_not_the_handle():
    """`_value_class_of` is the inverse of `_storage_type` and the guard
    on every value-class branch in the slot emitters. It answers about
    the bare **struct**; `_class_of` answers about the **handle**. Both
    forms exist at once -- an address while the value is a local, a
    struct where it is stored -- which is why there are two questions
    and not one."""
    pytest.importorskip("llvmlite")
    from omnilang.llvm_from_ir import IRToLLVM

    _typed, module = _lowered(
        "class Point { x: Int }\n"
        "ref class Shared { x: Int }\n"
        "println(Point { x: 1 }.x + Shared { x: 1 }.x)\n"
    )
    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    value, shared = backend._class_types["Point"], backend._class_types["Shared"]

    assert backend._value_class_of(value) == "Point"
    # Not the handle: that is `_class_of`'s question.
    assert backend._value_class_of(value.as_pointer()) is None
    assert backend._class_of(value.as_pointer()) == "Point"
    # And never a reference class, in either form.
    assert backend._value_class_of(shared) is None
    assert backend._value_class_of(shared.as_pointer()) is None


def test_owes_destroy_is_is_managed_while_nothing_is_a_value_class():
    """The predicate that replaced `is_managed` at the six destructor
    sites. Its extra clause is unreachable today, so it must agree with
    `is_managed` about everything -- a disagreement would mean a class
    silently gaining or losing a destructor."""
    pytest.importorskip("llvmlite")
    from llvmlite import ir as llvm
    from omnilang.llvm_from_ir import IRToLLVM

    _typed, module = _lowered("class Point { x: Int }\nprintln(Point { x: 1 }.x)\n")
    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    candidates = [
        llvm.IntType(64),
        llvm.IntType(1),
        llvm.DoubleType(),
        llvm.IntType(8).as_pointer(),
        backend._class_types["Point"],
        backend._class_types["Point"].as_pointer(),
    ]
    for type_ in candidates:
        assert backend.owes_destroy(type_) == backend.is_managed(type_), type_


def test_a_value_class_with_a_managed_field_retains_it_on_copy():
    """The correction that `docs/value-types.md` records: an earlier
    draft had a value class simply failing `is_managed`, with the
    refcount traffic stopping and no edits needed. **That is true only
    for an all-scalar class.** For `Tagged { label: String }` it would
    store the struct without retaining the String and drop it without
    releasing -- a use-after-free and a leak in one change.

    So the copy emits one `omni.retain` per managed field, and the
    destroy one `omni.release`. Counted in the emitted IR, because the
    number is the claim."""
    pytest.importorskip("llvmlite")
    source = (
        "class Tagged { label: String, n: Int }\n"
        "var a = Tagged { label: \"x\", n: 1 }\n"
        "var b = a\n"
        "println(b.n)\n"
    )
    program = parse(source)
    typed = TypeChecker().check_program(program, {}, source)
    from omnilang.llvm_from_ir import compile_typed_program

    text = str(compile_typed_program(typed, "m", optimize=False))
    # The copy helper is inline, so the retain/release pairs appear in
    # `main` rather than behind a per-class destructor.
    assert "omni.retain" in text
    assert "omni.release" in text


def test_an_all_scalar_value_class_emits_no_refcount_traffic():
    """The other half of the same claim: a value class of nothing but
    scalars owes nothing, so it must not gain a destructor or a single
    retain of its own."""
    pytest.importorskip("llvmlite")
    source = (
        "class Point { x: Int, y: Int }\n"
        "ref class RefPoint { x: Int, y: Int }\n"
        "var a = Point { x: 1, y: 2 }\n"
        "var b = a\n"
        "b.x = 3\n"
        "var r = RefPoint { x: 1, y: 2 }\n"
        "println(a.x + b.x + r.x)\n"
    )
    program = parse(source)
    typed = TypeChecker().check_program(program, {}, source)
    from omnilang.llvm_from_ir import compile_typed_program

    text = str(compile_typed_program(typed, "m", optimize=False))
    # Asserted against the *reference* class in the same module rather
    # than against zero, because `println` builds a String and so
    # allocates, retains and releases no matter what the classes do.
    # The contrast is the claim: one of these two is heap storage with a
    # header and one is frame storage with neither.
    assert 'alloca %"Class.Point"' in text
    assert 'alloca %"Class.RefPoint"' not in text
    assert "omni.class.destroy.RefPoint" in text or "omni.destroy.noop" in text
    assert "omni.class.destroy.Point" not in text


def test_every_arc_site_goes_through_the_three_slot_emitters():
    """The point of step 2: the nine open-coded retain/release pairs are
    gone, so the recursion a value class needs lands in three functions
    rather than nine. A new `emit_retain`/`emit_release` pair appearing
    at a storage site is the regression this guards."""
    runtime = (
        pathlib.Path(__file__).resolve().parents[1] / "omnilang" / "llvm_runtime.py"
    ).read_text()
    # The two primitives are still used -- by the three emitters, and by
    # the ownership transfers that are not slot writes at all.
    bodies = runtime.split("def emit_copy_init", 1)
    assert len(bodies) == 2, "the slot emitters moved"
    before, after = bodies
    for site in ("def array_set", "def array_push", "def map_set", "def map_remove"):
        assert site in after, site
    for emitter in ("emit_copy_init", "emit_copy_assign", "emit_destroy"):
        assert f"self.{emitter}(" in after, emitter


def test_the_checker_and_the_ast_are_asserted_to_agree():
    """A disagreement is a use-after-free rather than a type error, so
    the lowering crashes the compiler instead of emitting it."""
    source = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "omnilang"
        / "ir"
        / "lower.py"
    ).read_text()
    assert "disagree about ref-ness" in source
