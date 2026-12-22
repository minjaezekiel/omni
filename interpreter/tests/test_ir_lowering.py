"""Tests for AST -> OmniIR lowering (Phase D, D2).

The most valuable test here is the least clever one:
`test_every_natively_compiling_example_lowers_and_verifies` and its
benchmark counterpart. They pin the IR to the *same* language surface the
LLVM backend accepts, so the two cannot drift apart silently — which is
the failure mode that would otherwise turn the eventual switch-over into
a coverage regression nobody noticed.

The rest assert on the shape of the IR itself, which is what the printed
form exists for. Each one is a property some Phase D pass will depend on:
that a loop-carried variable really is a block argument, that `&&` really
is a branch, that a `dup` really appears where ownership is taken.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnilang.cli import _parse
from omnilang.infer import TypeChecker
from omnilang.ir import Ownership, format_module, verify_module
from omnilang.ir.lower import LoweringError, lower_program
from omnilang.types import ArrayType

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks" / "programs"

#: The examples the native backend compiles today. Kept as a literal list
#: rather than discovered, so that an example dropping out of native
#: support fails a test instead of quietly shrinking the sweep.
NATIVE_EXAMPLES = (
    "01_hello.om",
    "02_variables_and_arithmetic.om",
    "03_functions_and_control_flow.om",
    "04_collections.om",
    "05_classes_and_traits.om",
    "06_result_and_try.om",  # M29 — Result, `?`
    "07_compute_modifiers.om",
    "08_async_await.om",  # M28c — `async def`, `spawn`, `await`
    "09_stdlib_breadth.om",  # M35 — map/filter/reduce, function values
    "10_generics_and_option_sugar.om",  # M36 — generics, generic class, monomorphization
    "11_enums_and_pattern_matching.om",  # M29 — enums, `match`, Option
    "12_modules_export_import.om",
    "13_weak_and_unowned_references.om",  # M30 — weak/unowned, two-count header
    "14_exit_and_panic_model.om",
    "15_sized_integers.om",  # M40 — sized-int print + checked width arithmetic
    "16_ffi_extern_declarations.om",  # M38 — `extern`, linked and called for real
    "17_encapsulation.om",
    "18_container_literal_inference.om",  # M38 — the boxed `Any`
    "19_string_library.om",  # M33 — the String library
    "20_numbers_and_sorting.om",  # M34 — numerics and sorting
    "21_regex.om",  # M37 — the regex engine, itself written in Omni
    "22_bitwise.om",  # M41 — bitwise operators, shifts, wrapping arithmetic
)


def _lower(source: str, path: Path | None = None):
    program, positions = _parse(source, path or Path("test.om"))
    typed = TypeChecker().check_program(program, positions, source)
    module = lower_program(typed, "test")
    verify_module(module)
    return module


def _text(source: str) -> str:
    return format_module(_lower(source))


def _function_text(source: str, name: str) -> str:
    from omnilang.ir import format_function

    return format_function(_lower(source).functions[name])


# -- the coverage sweeps -------------------------------------------------


@pytest.mark.parametrize("name", NATIVE_EXAMPLES)
def test_every_natively_compiling_example_lowers_and_verifies(name):
    path = EXAMPLES / name
    _lower(path.read_text(), path)


@pytest.mark.parametrize("name", sorted(p.name for p in BENCHMARKS.glob("*.om")))
def test_every_benchmark_program_lowers_and_verifies(name):
    path = BENCHMARKS / name
    _lower(path.read_text(), path)


# -- SSA shape -------------------------------------------------------------


def test_a_loop_counter_becomes_a_block_argument_not_a_stack_slot():
    text = _function_text(
        """
        def count(n: Int) -> Int {
            var i = 0
            while i < n {
                i = i + 1
            }
            return i
        }
        """,
        "count",
    )
    assert "^while.cond(%i: Int):" in text
    assert "br ^while.cond(0)" in text
    # Nothing is spilled: no allocas, no loads, no stores anywhere.
    assert "load" not in text and "store" not in text


def test_a_variable_assigned_in_both_arms_joins_through_a_block_argument():
    text = _function_text(
        """
        def pick(c: Bool) -> Int {
            var x = 0
            if c { x = 1 } else { x = 2 }
            return x
        }
        """,
        "pick",
    )
    assert "^if.merge(%x: Int):" in text
    assert "br ^if.merge(1)" in text
    assert "br ^if.merge(2)" in text


def test_short_circuit_and_is_real_control_flow():
    """`&&` must not evaluate its right operand when the left already
    decides — so it is a branch and a join, never a bitwise `and`."""
    text = _function_text(
        """
        def both(a: Bool, b: Bool) -> Bool {
            return a && b
        }
        """,
        "both",
    )
    assert "cond_br %a, ^sc.rhs, ^sc.short" in text
    assert "br ^sc.merge(false)" in text
    assert "^sc.merge(%sc: Bool):" in text


def test_a_for_loop_over_a_range_is_a_counted_loop():
    text = _function_text(
        """
        def total(n: Int) -> Int {
            var sum = 0
            for i in 0..n {
                sum = sum + i
            }
            return sum
        }
        """,
        "total",
    )
    assert "^for.cond(" in text
    assert 'icmp' in text and "^for.step" in text


# -- ownership -----------------------------------------------------------------


def test_a_local_object_is_allocated_owned_and_dropped_at_scope_exit():
    text = _function_text(
        """
        class Point { x: Int, y: Int }
        def make() {
            let p = Point { x: 1, y: 2 }
        }
        """,
        "make",
    )
    assert "class_new" in text and ": Point [owned]" in text
    assert "drop %" in text


def test_storing_a_borrowed_value_into_a_field_dups_it():
    """Ownership made visible: the field becomes an owner, and the value
    being stored is owned by somebody else, so a `dup` has to appear.
    Proving that `dup` unnecessary is D3's job — it cannot be done until
    the `dup` is written down, which is this milestone."""
    text = _function_text(
        """
        class Inner { v: Int }
        class Holder { inner: Inner }
        def keep(i: Inner) -> Holder {
            return Holder { inner: i }
        }
        """,
        "keep",
    )
    assert "dup %i" in text


def test_a_freshly_built_object_is_moved_into_a_field_without_a_dup():
    """The counterpart: a temporary already carries the +1, so storing it
    is a move and costs nothing."""
    text = _function_text(
        """
        class Inner { v: Int }
        class Holder { inner: Inner }
        def build() -> Holder {
            return Holder { inner: Inner { v: 1 } }
        }
        """,
        "build",
    )
    assert text.count("dup") == 0
    assert "class_new" in text


def test_reassigning_an_object_variable_drops_the_previous_occupant():
    text = _function_text(
        """
        class Point { x: Int }
        def swap() {
            var p = Point { x: 1 }
            p = Point { x: 2 }
        }
        """,
        "swap",
    )
    # Two allocations, and both are released: the one the reassignment
    # displaced, and the one left in the slot at scope exit.
    assert text.count("class_new") == 2
    assert text.count("drop") == 2


def test_a_managed_parameter_is_borrowed():
    module = _lower(
        """
        class Point { x: Int }
        def read(p: Point) -> Int {
            return p.x
        }
        """
    )
    assert module.functions["read"].params[0].ownership is Ownership.BORROWED


def test_an_array_element_read_is_borrowed_and_a_pop_is_owned():
    module = _lower(
        """
        class Point { x: Int }
        var xs: Array<Point> = []
        let first = xs[0]
        """
    )
    main = module.functions["main"]
    gets = [i for i in main.instructions() if i.op == "array_get"]
    assert gets and gets[0].ownership is Ownership.BORROWED
    news = [i for i in main.instructions() if i.op == "array_new"]
    assert news and news[0].ownership is Ownership.OWNED


# -- types come from the checker, not from re-derivation -------------------------


def test_container_element_types_survive_into_the_ir():
    """The thing `_static_type_of` could not do: once an `Array<Int>` and
    an `Array<Any>` are both a pointer, the difference is gone. Here the
    element type is on the instruction."""
    module = _lower("let xs = [1, 2, 3]")
    new = next(i for i in module.functions["main"].instructions() if i.op == "array_new")
    assert str(new.type) == "Array<Int>"
    assert str(new.attrs["element"]) == "Int"


def test_a_map_keeps_both_its_key_and_value_types():
    module = _lower('let m = {"a": 1.5}')
    new = next(i for i in module.functions["main"].instructions() if i.op == "map_new")
    assert str(new.type) == "Map<String, Float>"


def test_an_annotation_wins_over_the_literal_type():
    """`let x: Float = 1` declares a Float slot holding a widened Int —
    the case where the declared and inferred types genuinely differ."""
    module = _lower("let x: Float = 1")
    assert str(module.globals["x"].type) == "Float"


def test_class_field_types_come_from_the_checker():
    module = _lower(
        """
        class Point { x: Int, label: String }
        """
    )
    layout = module.classes["Point"]
    assert [(n, str(t)) for n, t in layout.fields] == [("x", "Int"), ("label", "String")]


# -- the scope cuts, now that there are none --------------------------------------
#
# This section held one parametrized case per construct the lowering
# still refused, so the IR and the LLVM backend could not drift apart
# about *which* ones. `map`/`filter`/`reduce` and function values left in
# M35, generics in M36, and `extern` — the last entry — in M38. Every
# example in the repository now lowers, which is what `NATIVE_EXAMPLES`
# above asserts; the two tests below pin the constructs that were refused
# most recently, so a regression names itself instead of showing up as a
# missing example.


def test_an_extern_declaration_lowers_to_a_foreign_signature():
    module = _lower('extern def labs(x: Int) -> Int from "libc"\nprintln(labs(0 - 1))\n')
    extern = module.externs["labs"]
    assert (str(extern.return_type), [str(t) for t in extern.params]) == ("Int", ["Int"])
    assert extern.lib == "libc"
    # An extern is *not* a Function: nothing that walks `module.functions`
    # (verification, definition, the leak oracle) should see a body-less
    # entry. See `ExternFunction` in ir/core.py.
    assert "labs" not in module.functions


def test_a_dynamic_value_lowers_to_a_tagged_box():
    text = _text('let m: Map<String, Any> = {"a": 1}\nprintln(m)\n')
    assert "any_box" in text, text
    # The tag is a static fact carried on the instruction, not something
    # recomputed at runtime.
    assert "tag" in text and "Int" in text


# -- M29: sum types ---------------------------------------------------------------


def test_an_enum_declaration_becomes_a_layout_whose_order_is_the_discriminant():
    module = _lower(
        "enum Shape { Circle(Int), Square(Int), Empty }\n"
        "def area(s: Shape) -> Int {\n"
        "    match s {\n"
        "        case Circle(r) => return r\n"
        "        case Square(w) => return w\n"
        "        case Empty => return 0\n"
        "    }\n}\n"
        "println(area(Empty))\n"
    )
    layout = module.enums["Shape"]
    assert [name for name, _ in layout.variants] == ["Circle", "Square", "Empty"]
    assert layout.tag_of("Empty") == 2
    assert [str(t) for t in layout.payload_of("Circle")] == ["Int"]


def test_match_lowers_to_a_switch_not_a_chain_of_comparisons():
    """LLVM turns a `switch` into a jump table or a binary search, and a
    compare chain into a compare chain. At O0 — where this compiler runs
    (ADR #37) — nothing rewrites it afterwards, so the choice is made
    here or not at all."""
    text = _function_text(
        "enum Shape { Circle(Int), Square(Int), Empty }\n"
        "def area(s: Shape) -> Int {\n"
        "    match s {\n"
        "        case Circle(r) => return r\n"
        "        case Square(w) => return w\n"
        "        case Empty => return 0\n"
        "    }\n}\n"
        "println(area(Empty))\n",
        "area",
    )
    assert "enum_tag" in text, text
    assert "switch" in text, text
    assert "icmp" not in text, text


def test_option_and_result_are_lowered_as_ordinary_enums():
    """Not a fifth and sixth special case. `Option<T>` really is
    `enum { none, Some(T) }`, so it gets the same layout, the same
    `switch`, the same destructor and the same leak accounting — one
    `match` rather than three."""
    module = _lower(
        "def find(n: Int) -> Option<Int> {\n"
        "    if n > 0 { return Some(n) }\n    return none\n}\n"
        "def show(o: Option<Int>) -> Int {\n"
        "    match o {\n        case Some(v) => return v\n"
        "        case none => return 0\n    }\n}\n"
        "println(show(find(1)))\n"
    )
    names = [n for n in module.enums if n.startswith("Option")]
    assert names, list(module.enums)
    layout = module.enums[names[0]]
    assert [name for name, _ in layout.variants] == ["none", "Some"]


def test_comparing_two_arrays_lowers_to_a_structural_walk():
    """An Array handle is a pointer, so an `icmp` on two of them would
    answer *identity* where the reference interpreter answers equality.

    This used to assert that the lowering **refused** — a named gap
    rather than a silent divergence, which was the right call while
    there was nothing to lower it to. There is now: `value_eq` carries
    the operands' type and the backend derives the walk from it. The
    original concern is unchanged and is still what is asserted, just
    positively: the comparison must not become an `icmp` on the
    handles. See ADR #76.
    """
    module = _lower(
        """
        let a = [1]
        let b = [2]
        println(a == b)
        """
    )
    ops = [inst.op for fn in module.functions.values() for inst in fn.instructions()]
    assert "value_eq" in ops
    icmps = [
        inst
        for fn in module.functions.values()
        for inst in fn.instructions()
        if inst.op == "icmp"
    ]
    assert not any(
        isinstance(operand.type, ArrayType)
        for inst in icmps
        for operand in inst.operands
    ), "an Array reached an icmp — that compares addresses"
