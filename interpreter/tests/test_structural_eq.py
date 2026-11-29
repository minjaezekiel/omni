"""M45 — `==` on every shape that is a pointer at runtime.

A class instance, an enum box (so `Option` and `Result` too), an Array
and a Map are all pointers, so lowering `==` to a pointer compare for
any of them would compile, run, and quietly answer a different question
than the reference interpreter's `values.equals`.

**Why this file exists.** Before it, the native backend's `==` handled
`Int`, `String` and `Float` and refused everything else, while the
interpreter compared all of it — five two-runtime divergences, found by
re-checking a claim rather than by any test. `a == b` on two `Bool`s was
a compile error. So every case here runs through **both** runtimes and
asserts they agree, which is the only check that could have caught it:
a test that ran one runtime would have passed throughout.

The oracle is the reference interpreter (ADR #1) and, behind it,
Python's own `==` — `values.equals` defers to it for lists and dicts, so
`[1,2] == [1,2]` and `{"a":1} == {"a":1}` mean here what they mean in
Python. Cases are written so the expected answer is obvious by
inspection and the two runtimes are compared to each other besides.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
from ast import literal_eval

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Declarations every case shares. A `ref class` and a value class both
#: appear because they have different storage — a pointer to a heap box
#: and an address of inline storage — and the walk has to read fields
#: the same way through either.
PRELUDE = """ref class Boxed { label: String, items: Array<Int> }
class Point { x: Int, y: Int }
enum Tree { Leaf(Int), Node(Array<Tree>) }
enum Plain { Red, Green }
"""


def _run(body: str, *, native: bool) -> str:
    source = PRELUDE + body
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "driver.om"
        path.write_text(source)
        from omnilang.cli import main as omni_main

        if native:
            binary = pathlib.Path(tmp) / "driver"
            assert omni_main(["build", str(path), "-o", str(binary)]) == 0, source
            done = subprocess.run(
                [str(binary)], capture_output=True, text=True, input=""
            )
        else:
            done = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                    "run",
                    str(path),
                ],
                capture_output=True,
                text=True,
                input="",
                cwd=str(ROOT / "interpreter"),
            )
        assert done.returncode == 0, done.stderr
        return done.stdout


def _both(body: str) -> str:
    """The output of `body`, asserted identical in both runtimes.

    Returning one string rather than taking a `native` parameter is
    deliberate here: the divergences this file exists for were *between*
    the runtimes, so comparing them is the assertion, not a parametrised
    repetition of the same assertion twice.
    """
    interpreted = _run(body, native=False)
    native = _run(body, native=True)
    assert interpreted == native, (
        f"the runtimes disagree:\n  omni run: {interpreted!r}\n  native:   {native!r}"
    )
    return interpreted


def _answers(cases: list[tuple[str, str]]) -> None:
    """Each `(expression, expected)` must print `expected` in both
    runtimes. One program for the whole list, so the cost is two
    compiles rather than two per case."""
    body = "".join(f"println(to_string({expr}))\n" for expr, _ in cases)
    got = _both(body).splitlines()
    expected = [want for _, want in cases]
    assert got == expected, "\n".join(
        f"{expr}: expected {want}, got {real}"
        for (expr, want), real in zip(cases, got)
        if want != real
    )


# -- Bool ----------------------------------------------------------------


def test_bool_equality():
    """`a == b` on two Bools was a compile error in the native backend:
    a Bool is an `i1`, so it reached an Int-only refusal because
    `_is_int` says no to it. The most ordinary expression there is."""
    _answers(
        [
            ("true == true", "true"),
            ("true == false", "false"),
            ("true != false", "true"),
            ("false != false", "false"),
        ]
    )


def test_ordering_a_bool_is_still_refused():
    """`==` and `!=` only. `true < false` has no meaning to give."""
    with pytest.raises(Exception) as caught:
        _run("println(to_string(true < false))\n", native=True)
    assert "Bool" in str(caught.value) or "<" in str(caught.value)


# -- classes -------------------------------------------------------------


def test_class_equality_is_structural_not_identity():
    """Two separately built instances with equal fields are equal —
    `examples/05` prints `hero == Player { ... }` expecting exactly
    that."""
    _answers(
        [
            ("Point { x: 1, y: 2 } == Point { x: 1, y: 2 }", "true"),
            ("Point { x: 1, y: 2 } == Point { x: 1, y: 3 }", "false"),
            ("Point { x: 1, y: 2 } != Point { x: 9, y: 2 }", "true"),
        ]
    )


def test_a_class_whose_fields_are_containers():
    """**Refused outright before.** The old walk read field types off the
    LLVM struct, where an `i8*` could be a String or an object, so it
    had to reject any field whose type was a container: `class Bag {
    items: Array<Int> }` could not be compared at all. The walk now
    recurses on the field's *declared* type, so this costs nothing
    extra."""
    _answers(
        [
            (
                'Boxed { label: "a", items: [1, 2] } == Boxed { label: "a", items: [1, 2] }',
                "true",
            ),
            (
                'Boxed { label: "a", items: [1, 2] } == Boxed { label: "a", items: [1, 3] }',
                "false",
            ),
            (
                'Boxed { label: "a", items: [1, 2] } == Boxed { label: "z", items: [1, 2] }',
                "false",
            ),
            ('Boxed { label: "a", items: [] } == Boxed { label: "a", items: [] }', "true"),
        ]
    )


# -- Option and Result ---------------------------------------------------


def test_option_equality():
    _answers(
        [
            ("Some(3) == Some(3)", "true"),
            ("Some(3) == Some(4)", "false"),
            ('Some("x") == Some("x")', "true"),
            ('Some("x") == Some("y")', "false"),
        ]
    )


def test_none_equals_none_and_differs_from_some():
    """Two payload-less variants are equal once their tags are, so
    `none == none` never reaches the payload switch."""
    body = """let empty: Option<Int> = none
let other: Option<Int> = none
let full: Option<Int> = Some(1)
println(to_string(empty == other))
println(to_string(empty == full))
println(to_string(full == empty))
println(to_string(empty != full))
"""
    assert _both(body).splitlines() == ["true", "false", "false", "true"]


def test_result_equality_distinguishes_ok_from_err():
    """`Ok(1)` and `Err(1)` differ even with an identical payload: the
    tag is compared first, which is `values.equals`'s own rule for
    `OkValue` against `ErrValue`."""
    body = """let good: Result<Int, Int> = Ok(1)
let same: Result<Int, Int> = Ok(1)
let bad: Result<Int, Int> = Err(1)
println(to_string(good == same))
println(to_string(good == bad))
println(to_string(bad == bad))
"""
    assert _both(body).splitlines() == ["true", "false", "true"]


def test_option_of_a_container():
    body = """let a: Option<Array<Int>> = Some([1, 2])
let b: Option<Array<Int>> = Some([1, 2])
let c: Option<Array<Int>> = Some([1, 9])
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


# -- user enums ----------------------------------------------------------


def test_enum_with_no_payload_anywhere():
    body = """let a: Plain = Red
let b: Plain = Red
let c: Plain = Green
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


def test_a_recursive_enum_compares_without_diverging():
    """`Tree` holds `Array<Tree>`, so generating its comparison requests
    its own comparison partway through building it. That terminates
    because `define_helper` registers the function before building its
    body — the same property `_enum_destroy` relies on. Without it this
    is an infinite recursion *in the compiler*, not a wrong answer."""
    body = """let a: Tree = Node([Leaf(1), Node([Leaf(2)])])
let b: Tree = Node([Leaf(1), Node([Leaf(2)])])
let c: Tree = Node([Leaf(1), Node([Leaf(9)])])
let d: Tree = Leaf(1)
println(to_string(a == b))
println(to_string(a == c))
println(to_string(a == d))
println(to_string(d == Leaf(1)))
"""
    assert _both(body).splitlines() == ["true", "false", "false", "true"]


# -- Array ---------------------------------------------------------------


def test_array_equality_matches_pythons_list_equality():
    """`values.equals` hands a list to Python's `==`, so this is what
    Python says — including that order matters and length is checked
    first."""
    pairs = [
        ("[1, 2, 3]", "[1, 2, 3]"),
        ("[1, 2, 3]", "[1, 2]"),
        ("[1, 2, 3]", "[1, 2, 4]"),
        ("[1, 2, 3]", "[3, 2, 1]"),
        ('["a", "b"]', '["a", "b"]'),
        ('["a", "b"]', '["a", "c"]'),
    ]
    # The expected column is **computed by Python**, not written down:
    # these literals are valid Python too, so `ast.literal_eval` makes
    # Python itself say what the answer is. A hand-written column would
    # be this test asserting its author's belief.
    expected = [
        "true" if literal_eval(left) == literal_eval(right) else "false"
        for left, right in pairs
    ]
    _answers(
        [(f"{left} == {right}", want) for (left, right), want in zip(pairs, expected)]
    )


def test_empty_arrays_are_equal():
    body = """let a: Array<Int> = []
let b: Array<Int> = []
let c: Array<Int> = [1]
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


def test_nested_arrays():
    body = """let a: Array<Array<String>> = [["a"], ["b", "c"]]
let b: Array<Array<String>> = [["a"], ["b", "c"]]
let c: Array<Array<String>> = [["a"], ["b", "z"]]
let d: Array<Array<String>> = [["a"]]
println(to_string(a == b))
println(to_string(a == c))
println(to_string(a == d))
"""
    assert _both(body).splitlines() == ["true", "false", "false"]


def test_an_array_of_class_instances():
    body = """let a: Array<Point> = [Point { x: 1, y: 1 }, Point { x: 2, y: 2 }]
let b: Array<Point> = [Point { x: 1, y: 1 }, Point { x: 2, y: 2 }]
let c: Array<Point> = [Point { x: 1, y: 1 }, Point { x: 2, y: 9 }]
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


# -- Map -----------------------------------------------------------------


def test_map_equality_ignores_insertion_order():
    """Two maps with the same pairs are equal however they were built —
    which is what Python's `dict.__eq__` says, and what the walk's
    key-lookup strategy gives rather than a positional comparison."""
    body = """let a: Map<String, Int> = {"a": 1, "b": 2}
let b: Map<String, Int> = {}
b["b"] = 2
b["a"] = 1
println(to_string(a == b))
"""
    assert _both(body).splitlines() == ["true"]


def test_map_equality_cases():
    body = """let a: Map<String, Int> = {"a": 1, "b": 2}
let b: Map<String, Int> = {"a": 1, "b": 2}
let fewer: Map<String, Int> = {"a": 1}
let other_value: Map<String, Int> = {"a": 1, "b": 9}
let other_key: Map<String, Int> = {"a": 1, "z": 2}
let empty: Map<String, Int> = {}
let empty2: Map<String, Int> = {}
println(to_string(a == b))
println(to_string(a == fewer))
println(to_string(a == other_value))
println(to_string(a == other_key))
println(to_string(empty == empty2))
println(to_string(empty == a))
"""
    assert _both(body).splitlines() == [
        "true",
        "false",
        "false",
        "false",
        "true",
        "false",
    ]


def test_a_map_with_a_different_key_but_the_same_count():
    """The one case a count check alone would pass. Comparing counts and
    then checking containment in *one* direction is only sufficient
    because keys are unique: a key the right has and the left does not
    would make the right's count larger. This is the case that fails if
    that reasoning is wrong."""
    body = """let a: Map<String, Int> = {"x": 1, "y": 2}
let b: Map<String, Int> = {"x": 1, "z": 2}
println(to_string(a == b))
println(to_string(b == a))
"""
    assert _both(body).splitlines() == ["false", "false"]


def test_a_map_still_compares_after_a_removal():
    """`remove` leaves a dead slot in the entry array. The walk skips
    those by reading the live flag; reading one anyway would compare a
    key that is not in the map."""
    body = """let a: Map<String, Int> = {"a": 1, "b": 2, "c": 3}
remove(a, "b")
let b: Map<String, Int> = {"a": 1, "c": 3}
println(to_string(a == b))
println(to_string(b == a))
remove(a, "a")
println(to_string(a == b))
"""
    assert _both(body).splitlines() == ["true", "true", "false"]


def test_maps_with_non_string_keys_and_container_values():
    body = """let a: Map<Int, Array<Int>> = {1: [1], 2: [2, 3]}
let b: Map<Int, Array<Int>> = {2: [2, 3], 1: [1]}
let c: Map<Int, Array<Int>> = {1: [1], 2: [2, 9]}
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


def test_nested_maps():
    body = """let a: Map<String, Map<String, Int>> = {"o": {"i": 1}}
let b: Map<String, Map<String, Int>> = {"o": {"i": 1}}
let c: Map<String, Map<String, Int>> = {"o": {"i": 2}}
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


# -- Any, the tagged box -------------------------------------------------


def test_any_equality_compares_the_tag_before_the_payload():
    """Every scalar shares one `i64` payload slot in the box, so an
    `Int` 1 and a `Bool` true are the same bits there. Comparing the
    words alone would answer `true == 1` with true — the quirk
    `values.equals` opens by ruling out."""
    body = """let one: Any = 1
let also_one: Any = 1
let yes: Any = true
let text: Any = "1"
println(to_string(one == also_one))
println(to_string(one == yes))
println(to_string(one == text))
println(to_string(yes == yes))
println(to_string(text == text))
"""
    # The box's fifth tag, `None`, is not reachable from source: `none`
    # is an `Option`, and `None` is not spellable as a type. The arm
    # exists and is the switch's default, so two `None` boxes compare
    # equal without touching the payload -- there is just no way to
    # write one yet. Noted rather than skipped silently.
    assert _both(body).splitlines() == [
        "true",
        "false",
        "false",
        "true",
        "true",
    ]


def test_any_floats_compare_as_floats_not_as_bits():
    body = """let a: Any = 1.5
let b: Any = 1.5
let c: Any = 2.5
println(to_string(a == b))
println(to_string(a == c))
"""
    assert _both(body).splitlines() == ["true", "false"]


def test_a_bool_and_an_int_inside_a_container_are_not_equal():
    """The interpreter said **true** here while saying false for the
    same two values compared directly: it handed the Array to Python's
    `==`, which hashes `True` and `1` alike and calls them equal, so the
    guard at the top of `values.equals` stopped applying one level in.
    The interpreter contradicted itself, and disagreed with the native
    backend, which has no Python to defer to."""
    body = """let yes: Array<Any> = [true]
let one: Array<Any> = [1]
let yes_map: Map<String, Any> = {"k": true}
let one_map: Map<String, Any> = {"k": 1}
println(to_string(yes == one))
println(to_string(yes_map == one_map))
"""
    assert _both(body).splitlines() == ["false", "false"]


def test_nan_in_a_container_is_unequal_in_both_runtimes():
    """`[nan] == [nan]` was **true** in the interpreter and false in the
    native backend, while `nan == nan` was false in both — Python's list
    comparison checks identity before equality, so the element never got
    compared. Rust and Swift both answer false here."""
    body = """let nan: Float = 0.0 / 0.0
let a: Array<Float> = [nan]
let b: Array<Float> = [nan]
println(to_string(nan == nan))
println(to_string(a == b))
"""
    assert _both(body).splitlines() == ["false", "false"]


def test_a_class_field_holding_nan_is_unequal_too():
    """The same defect reached class fields through
    `left.fields == right.fields`, and enum payloads through
    `left.values == right.values`."""
    body = """class Holder { value: Float }
let nan: Float = 0.0 / 0.0
let a = Holder { value: nan }
let b = Holder { value: nan }
let c: Option<Float> = Some(nan)
let d: Option<Float> = Some(nan)
println(to_string(a == b))
println(to_string(c == d))
"""
    assert _both(body).splitlines() == ["false", "false"]


# -- `x == none`, which was a type error ---------------------------------


def test_comparing_an_option_against_bare_none():
    """`none` is defined as `Option<Any>`, so `x == none` used to fail
    to unify against an `Option<Int>` and came back as
    `cannot compare Option<Int> and Option<Any>`. The obvious way to
    ask whether an option is empty was a type error, in both runtimes,
    and the answer was to know about `is_none()` instead."""
    body = """let full: Option<Int> = Some(3)
let empty: Option<Int> = none
println(to_string(full == none))
println(to_string(empty == none))
println(to_string(none == full))
println(to_string(none == empty))
println(to_string(full != none))
println(to_string(empty != none))
"""
    assert _both(body).splitlines() == [
        "false",
        "true",
        "false",
        "true",
        "true",
        "false",
    ]


def test_bare_none_adopts_a_container_payload_too():
    body = """let a: Option<Array<Int>> = Some([1])
let b: Option<Array<Int>> = none
let c: Option<Map<String, Int>> = none
println(to_string(a == none))
println(to_string(b == none))
println(to_string(c == none))
"""
    assert _both(body).splitlines() == ["false", "true", "true"]


def test_none_compared_against_none():
    """Neither side has anything to adopt, so both stay `Option<Any>`
    and the comparison is between two equal types."""
    body = "println(to_string(none == none))\n"
    assert _both(body).splitlines() == ["true"]


def test_an_option_of_any_variable_is_not_restamped():
    """Only the **literal** `none` adopts. A variable that genuinely
    holds an `Option<Any>` is a different type from an `Option<Int>` —
    it holds a different thing — so restamping it would hand the backend
    a box whose payload is not what its type claims. Comparing the two
    stays refused, and that refusal is the point of this test."""
    body = """let loose: Option<Any> = Some(1)
let exact: Option<Int> = Some(1)
println(to_string(loose == exact))
"""
    with pytest.raises(Exception) as caught:
        _run(body, native=False)
    assert "Option" in str(caught.value)


# -- type errors ---------------------------------------------------------


def test_comparing_two_different_container_types_is_refused():
    with pytest.raises(Exception):
        _run(
            """let a: Array<Int> = [1]
let b: Array<String> = ["1"]
println(to_string(a == b))
""",
            native=True,
        )


# -- `in`, which has to mean the same thing ------------------------------


def test_membership_uses_the_same_equality():
    """`x in a` is a linear scan whose comparison *is* `==`. In the
    native backend it was a separate one, dispatched on the LLVM type,
    so `in` failed to compile for **every** composite element type — an
    Array of Arrays, of class instances, of `Option`s, of `Any` — all of
    which the reference interpreter handled. Four more divergences, and
    the comment in the runtime asserted the opposite.

    spec/09 fixes the case that matters most: `true in [0, 1, 2]` is
    `false`, not conflated with `1`.
    """
    body = """let nested: Array<Array<Int>> = [[1, 2], [3]]
let points: Array<Point> = [Point { x: 1, y: 1 }]
let opts: Array<Option<Int>> = [Some(1), none]
let anys: Array<Any> = [0, 1, 2]
println(to_string([3] in nested))
println(to_string([9] in nested))
println(to_string(Point { x: 1, y: 1 } in points))
println(to_string(Point { x: 9, y: 1 } in points))
println(to_string(Some(1) in opts))
println(to_string(Some(9) in opts))
println(to_string(1 in anys))
println(to_string(true in anys))
"""
    assert _both(body).splitlines() == [
        "true",
        "false",
        "true",
        "false",
        "true",
        "false",
        "true",
        "false",
    ]


def test_membership_of_a_nan_is_false():
    """Falls out of `in` and `==` sharing one comparison rather than
    being a rule written twice."""
    body = """let nan: Float = 0.0 / 0.0
let values: Array<Float> = [nan, 1.0]
println(to_string(nan in values))
println(to_string(1.0 in values))
"""
    assert _both(body).splitlines() == ["false", "true"]


# -- mechanism: the things that could silently revert --------------------


def test_one_equality_helper_per_type_not_per_comparison():
    """The helpers are cached by type, so comparing the same type twenty
    times emits **one** function. Output cannot show this: twenty copies
    of a correct walk give identical answers and a much larger binary.
    """
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program
    from omnilang.parser import parse

    body = "".join(f"println(to_string([{i}] == [{i}]))\n" for i in range(20))
    module = compile_typed_program(
        TypeChecker().check_program(parse(body), {}, "")
    )
    text = str(module)
    defined = [
        line
        for line in text.splitlines()
        if line.startswith("define") and "omni.eq." in line
    ]
    assert len(defined) == 1, defined
    assert "omni.eq.p.Array_i64" in defined[0], defined[0]


def test_the_walk_is_derived_from_the_type_not_a_symbol_name():
    """The lowering emits one `value_eq` opcode carrying the operands'
    type. What this replaced emitted a `call` to a synthesized symbol
    name (`Point.__eq__`) that the backend parsed back out of the
    string — which is why it could only ever name the one shape someone
    had spelled, and why `Bool`, `Option`, `Result`, `Array` and `Map`
    were all missing. Pinned because re-introducing a name-encoded
    helper would pass every behavioural test above."""
    from omnilang.infer import TypeChecker
    from omnilang.ir.lower import lower_program
    from omnilang.parser import parse

    source = PRELUDE + "println(to_string(Point { x: 1, y: 2 } == Point { x: 1, y: 2 }))\n"
    module = lower_program(TypeChecker().check_program(parse(source), {}, ""))
    ops = {inst.op for fn in module.functions.values() for inst in fn.instructions()}
    assert "value_eq" in ops
    names = {
        operand.func_name
        for fn in module.functions.values()
        for inst in fn.instructions()
        for operand in inst.operands
        if hasattr(operand, "func_name")
    }
    assert not any("__eq__" in name for name in names), names


def test_equality_borrows_both_operands():
    """`==` reads its operands and owns neither. A walk that retained
    what it loaded would leak one reference per element compared, and
    **the output would be identical** — so this counts objects rather
    than reading answers."""
    from test_llvm_codegen import _live_objects

    source = PRELUDE + """let left: Array<String> = []
let right: Array<String> = []
var i: Int = 0
while i < 60 {
    push(left, "item-" + to_string(i))
    push(right, "item-" + to_string(i))
    i = i + 1
}
var same: Int = 0
var j: Int = 0
while j < 40 {
    if left == right {
        same = same + 1
    }
    j = j + 1
}
let boxed: Map<String, Array<Int>> = {"k": [1, 2]}
let other: Map<String, Array<Int>> = {"k": [1, 2]}
var k: Int = 0
while k < 40 {
    if boxed == other {
        same = same + 1
    }
    k = k + 1
}
println(to_string(same))
"""
    assert _live_objects(source) == 0
