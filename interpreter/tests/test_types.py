import pytest

from omnilang.errors import OmniTypeError
from omnilang.infer import TypeChecker
from omnilang.parser import Parser
from omnilang.lexer import tokenize


def check(source: str) -> None:
    parser = Parser(tokenize(source), source)
    program = parser.parse_program()
    TypeChecker().check_program(program, parser.positions, source)


def test_untyped_let_infers_from_initializer():
    check("let x = 5\nlet y: Int = x")


def test_int_widens_to_float_in_let_annotation():
    check("let x: Float = 5")


def test_float_does_not_narrow_to_int():
    with pytest.raises(OmniTypeError, match="declared as Int but assigned a Float value"):
        check("let x: Int = 5.0")


def test_int_plus_float_widens_to_float():
    check("let x: Float = 1 + 2.5")


def test_array_type_annotation():
    check("let xs: Array<Int> = [1, 2, 3]")


def test_array_type_annotation_wrong_element_type():
    with pytest.raises(OmniTypeError):
        check('let xs: Array<Int> = ["a", "b"]')


def test_map_type_annotation():
    check('let m: Map<String, Int> = {"a": 1}')


def test_array_generic_requires_exactly_one_arg():
    with pytest.raises(OmniTypeError, match="needs exactly one type argument"):
        check("let xs: Array<Int, String> = []")


# -- Stabilization pass, S5: bidirectional container-literal synthesis --
# (ADR #19) — `_synth_ArrayLiteral`/`_synth_MapLiteral` used to be purely
# bottom-up: a mixed-type literal was checked by unifying its own
# elements against *each other* first, which fails for a genuinely mixed
# literal even when a known expected type (e.g. an `Any`-typed slot)
# would trivially accept every element. `_synth_with_expected` now
# threads the expected type down from `let`/`var` annotations, `return`,
# call arguments, and class-literal fields so each element is checked
# against *that* instead.


def test_mixed_type_map_literal_against_any_typed_let_annotation():
    # Previously an error: `_unify_all` rejected Int/String/Bool map
    # values as "must all have the same type" even though the
    # annotation says every value is `Any`.
    check('let m: Map<String, Any> = {"a": 1, "b": "text", "c": true}')


def test_mixed_type_array_literal_against_any_typed_let_annotation():
    check('let xs: Array<Any> = [1, "two", true]')


def test_empty_array_literal_returned_from_a_typed_function():
    check(
        """
        def make_list() -> Array<Int> {
            return []
        }
        """
    )


def test_empty_map_literal_returned_from_a_typed_function():
    check(
        """
        def make_map() -> Map<String, Int> {
            return {}
        }
        """
    )


def test_mixed_type_array_literal_passed_as_a_call_argument():
    check(
        """
        def describe(xs: Array<Any>) -> Int { return len(xs) }
        describe([1, "two", true])
        """
    )


def test_mixed_type_array_literal_as_a_class_literal_field():
    check(
        """
        class Bag { items: Array<Any> }
        let b = Bag { items: [1, "two", true] }
        """
    )


def test_nested_container_literal_benefits_from_expected_type():
    check('let xss: Array<Array<Any>> = [[1, "two"], [true]]')


def test_generic_function_with_array_literal_argument_still_infers_type_var():
    # Regression guard: the naive version of this fix broke generic
    # calls like `map_array([1, 2, 3], describe)` where the parameter
    # type is `Array<T>` with `T` still unbound at the call site --
    # `assignable()` has no case for a bare TypeVar, so checking a
    # literal's elements against one directly raised. `expected` must
    # be fully concrete (no unbound TypeVar anywhere inside it, see
    # `_contains_type_var`) before bidirectional checking kicks in;
    # otherwise this falls back to the original bottom-up synthesis +
    # `_unify_type_var` binding, exactly as before this milestone.
    check(
        """
        def map_array<T, U>(xs: Array<T>, f: (T) -> U) -> Array<U> {
            var result: Array<U> = []
            for x in xs { push(result, f(x)) }
            return result
        }
        def double(n: Int) -> Int { return n * 2 }
        let ys: Array<Int> = map_array([1, 2, 3], double)
        """
    )


def test_bottom_up_synthesis_still_works_with_no_expected_type_available():
    # No annotation/return/param type in scope for this literal at
    # all -- must still fall back to ordinary bottom-up unification,
    # unaffected by S5.
    check("println([1, 2, 3])")
    with pytest.raises(OmniTypeError, match="array elements must all have the same type"):
        check('println([1, "two"])')


def test_indexed_assignment_into_empty_map_workaround_still_works():
    # The CHANGELOG-documented old workaround for building a mixed-type
    # map (assigning into an Any-typed slot one key at a time) must
    # keep working unchanged as an alternate path, not just the new
    # direct-literal form.
    check(
        """
        var m: Map<String, Any> = {}
        m["a"] = 1
        m["b"] = "text"
        """
    )


def test_unknown_type_name_is_an_error():
    with pytest.raises(OmniTypeError, match="unknown type 'Nope'"):
        check("let x: Nope = 1")


def test_untyped_function_param_is_any_and_unchecked():
    # No annotation on `x` means it's an escape hatch from static checking.
    check("def identity(x) { return x }\nidentity(\"anything\")\nidentity(1)")


def test_function_return_type_mismatch():
    with pytest.raises(OmniTypeError, match="declared to return Int"):
        check('def f() -> Int { return "oops" }')


def test_recursive_function_type_checks():
    check(
        """
        def fact(n: Int) -> Int {
            if n <= 1 { return 1 }
            return n * fact(n - 1)
        }
        """
    )


def test_forward_referenced_function_type_checks():
    check(
        """
        def a() -> Int { return b() }
        def b() -> Int { return 1 }
        """
    )


def test_class_method_return_type_mismatch():
    with pytest.raises(OmniTypeError, match="declared to return String"):
        check(
            """
            class Point {
                x: Int
                def label() -> String { return self.x }
            }
            """
        )


def test_accessing_undeclared_field_in_method_is_an_error():
    with pytest.raises(OmniTypeError, match="'Point' has no field or method 'z'"):
        check(
            """
            class Point {
                x: Int
                def show() { print(self.z) }
            }
            """
        )


def test_calling_non_function_is_an_error():
    with pytest.raises(OmniTypeError, match="'x' is not callable"):
        check("let x = 5\nx()")


def test_comparing_incompatible_types_is_an_error():
    with pytest.raises(OmniTypeError, match="cannot compare"):
        check('print(1 == "one")')


def test_numeric_equality_across_int_and_float_is_allowed():
    check("print(1 == 1.0)")


def test_for_loop_binds_element_type_from_array():
    check("for n in [1, 2, 3] { let doubled: Int = n * 2 }")


def test_for_loop_over_range_binds_int():
    check("for i in 0..10 { let x: Int = i }")


def test_result_annotation_and_ok_construction():
    check(
        """
        def safe_div(a: Int, b: Int) -> Result<Float, String> {
            if b == 0 { return Err("division by zero") }
            return Ok(a / b)
        }
        """
    )


def test_try_unwraps_ok_type():
    check(
        """
        def safe_div(a: Int, b: Int) -> Result<Float, String> {
            return Ok(a / b)
        }
        def run_it() -> Result<Float, String> {
            let x: Float = safe_div(10, 2)?
            return Ok(x)
        }
        """
    )


def test_try_with_incompatible_error_type_is_a_type_error():
    with pytest.raises(OmniTypeError, match="propagates String"):
        check(
            """
            def safe_div(a: Int, b: Int) -> Result<Float, String> {
                return Ok(a / b)
            }
            def run_it() -> Result<Float, Int> {
                let x = safe_div(10, 2)?
                return Ok(x)
            }
            """
        )


def test_try_outside_a_result_function_is_a_type_error():
    with pytest.raises(OmniTypeError, match="function that returns a Result"):
        check(
            """
            def safe_div(a: Int, b: Int) -> Result<Float, String> {
                return Ok(a / b)
            }
            def run_it() -> Int {
                let x = safe_div(10, 2)?
                return 1
            }
            """
        )


def test_result_generic_requires_exactly_two_args():
    with pytest.raises(OmniTypeError, match="needs exactly two type arguments"):
        check("let x: Result<Int> = Ok(1)")


def test_pure_function_mutating_captured_var_is_a_type_error():
    with pytest.raises(OmniTypeError, match="compute\\(pure\\) function cannot mutate 'total'"):
        check(
            """
            var total = 0
            compute(pure) def add(n: Int) -> Int {
                total = total + n
                return total
            }
            """
        )


def test_pure_function_calling_print_is_a_type_error():
    with pytest.raises(OmniTypeError, match="compute\\(pure\\) function cannot call 'print'"):
        check(
            """
            compute(pure) def noisy(n: Int) -> Int {
                print(n)
                return n
            }
            """
        )


def test_pure_function_with_only_local_mutation_is_fine():
    check(
        """
        compute(pure) def total(items: Array<Int>) -> Int {
            var sum = 0
            for x in items {
                sum = sum + x
            }
            return sum
        }
        """
    )


def test_gpu_and_unsafe_modifiers_are_unchecked_no_ops():
    check(
        """
        var counter = 0
        compute(gpu) def bump_gpu() {
            counter = counter + 1
            print(counter)
        }
        compute(unsafe) def bump_unsafe() {
            counter = counter + 1
            print(counter)
        }
        """
    )


def test_calling_async_function_yields_task_type():
    check(
        """
        async def fetch() -> Int { return 1 }
        async def run_it() {
            let x: Task<Int> = fetch()
        }
        """
    )


def test_await_unwraps_task_to_inner_type():
    check(
        """
        async def fetch() -> Int { return 1 }
        async def run_it() -> Int {
            return await fetch()
        }
        """
    )


def test_forgetting_to_await_is_a_type_error():
    with pytest.raises(OmniTypeError, match="declared as Int but assigned a Task<Int> value"):
        check(
            """
            async def fetch() -> Int { return 1 }
            async def run_it() {
                let x: Int = fetch()
            }
            """
        )


def test_await_outside_async_function_is_a_type_error():
    with pytest.raises(OmniTypeError, match="'await' can only be used inside an async function"):
        check(
            """
            def greet() {
                await 5
            }
            """
        )


def test_spawn_requires_a_call_to_an_async_function():
    with pytest.raises(OmniTypeError, match="'spawn' can only be used on a call to an async function"):
        check(
            """
            def double(n: Int) -> Int { return n * 2 }
            async def run_it() {
                let x = spawn double(5)
            }
            """
        )


def test_spawn_returns_a_task_of_the_same_inner_type():
    check(
        """
        async def fetch() -> Int { return 1 }
        async def run_it() -> Int {
            let t: Task<Int> = spawn fetch()
            return await t
        }
        """
    )


def test_push_requires_matching_element_type():
    with pytest.raises(OmniTypeError, match="'push' argument 2 expects Int"):
        check('let arr: Array<Int> = [1, 2]\npush(arr, "no")')


def test_pop_returns_the_element_type():
    check("let arr: Array<Int> = [1, 2]\nlet x: Int = pop(arr)")


def test_len_accepts_array_map_or_string():
    check('let a: Int = len([1, 2])\nlet b: Int = len({"a": 1})\nlet c: Int = len("hi")')


def test_len_rejects_non_container():
    with pytest.raises(OmniTypeError, match="'len' expects an Array, Map, or String"):
        check("len(5)")


def test_keys_and_values_return_arrays_of_the_right_type():
    check(
        """
        let m: Map<String, Int> = {"a": 1}
        let ks: Array<String> = keys(m)
        let vs: Array<Int> = values(m)
        """
    )


def test_map_callback_element_type_mismatch():
    with pytest.raises(OmniTypeError, match="'map' callback expects String"):
        check(
            """
            def greet(s: String) -> String { return s }
            let x = map([1, 2, 3], greet)
            """
        )


def test_filter_callback_must_return_bool():
    with pytest.raises(OmniTypeError, match="'filter' callback must return a Bool"):
        check(
            """
            def double(n: Int) -> Int { return n * 2 }
            let x = filter([1, 2, 3], double)
            """
        )


def test_reduce_returns_the_initial_value_type():
    check(
        """
        def add(acc: Int, n: Int) -> Int { return acc + n }
        let total: Int = reduce([1, 2, 3], add, 0)
        """
    )


def test_some_and_none_produce_option_type():
    check(
        """
        let a: Option<Int> = Some(5)
        let b: Option<Int> = none
        """
    )


def test_unwrap_requires_option_type():
    with pytest.raises(OmniTypeError, match="'unwrap' expects an Option or Result value, got Int"):
        check("unwrap(5)")


def test_unwrap_also_works_on_result():
    check('let x: Int = unwrap(Ok(5))')


def test_assert_requires_bool_condition():
    with pytest.raises(OmniTypeError, match="'assert' expects a Bool condition"):
        check('assert(5, "msg")')


def test_panic_unifies_with_any_return_type():
    check(
        """
        def always_fails() -> Int {
            return panic("unreachable")
        }
        """
    )


def test_interpolated_string_is_a_string():
    check('let x: String = "value is ${1 + 2}"')


# -- M6b: user-defined generics ----------------------------------------


def test_generic_function_infers_type_var_from_argument():
    check(
        """
        def identity<T>(x: T) -> T { return x }
        let a: Int = identity(5)
        let b: String = identity("hi")
        """
    )


def test_generic_function_same_type_var_must_match_across_arguments():
    with pytest.raises(OmniTypeError, match="expected T to be Int \\(inferred earlier\\), but argument 2 is String"):
        check(
            """
            def pair<T>(a: T, b: T) -> Array<T> { return [a, b] }
            let x = pair(1, "two")
            """
        )


def test_generic_function_type_var_inferred_through_array():
    check(
        """
        def first<T>(arr: Array<T>) -> T { return arr[0] }
        let x: Int = first([1, 2, 3])
        """
    )


def test_generic_class_infers_type_args_from_literal_fields():
    check(
        """
        class Box<T> { value: T }
        let b: Box<Int> = Box { value: 5 }
        """
    )


def test_generic_class_literal_type_mismatch_caught_by_enclosing_annotation():
    # Box { value: "no" } alone infers T=String (nothing constrains T at
    # the literal itself) — the mismatch instead surfaces where the
    # inferred Box<String> meets the declared Box<Int>, one level up.
    with pytest.raises(OmniTypeError, match="declared as Box<Int> but assigned a Box<String> value"):
        check(
            """
            class Box<T> { value: T }
            let b: Box<Int> = Box { value: "no" }
            """
        )


def test_generic_class_method_uses_receivers_type_arg():
    check(
        """
        class Box<T> {
            value: T
            def get() -> T { return self.value }
        }
        let b: Box<Int> = Box { value: 5 }
        let x: Int = b.get()
        """
    )


def test_generic_class_invariant_not_assignable_across_type_args():
    with pytest.raises(OmniTypeError, match="declared as Box<String> but assigned a Box<Int> value"):
        check(
            """
            class Box<T> { value: T }
            let a: Box<Int> = Box { value: 1 }
            let b: Box<String> = a
            """
        )


def test_generic_class_annotation_requires_type_args():
    with pytest.raises(OmniTypeError, match="'Box' needs type argument"):
        check(
            """
            class Box<T> { value: T }
            let b: Box = Box { value: 5 }
            """
        )


def test_bounded_type_var_can_call_trait_method():
    check(
        """
        trait Displayable { def describe() -> String {} }
        class Greeter: Displayable {
            name: String
            def describe() -> String { return self.name }
        }
        def show<T: Displayable>(x: T) { println(x.describe()) }
        show(Greeter { name: "Aria" })
        """
    )


def test_bound_not_satisfied_is_a_type_error():
    with pytest.raises(OmniTypeError, match="T is bound to 'Displayable', but Widget doesn't conform to it"):
        check(
            """
            trait Displayable { def describe() -> String {} }
            class Widget { id: Int }
            def show<T: Displayable>(x: T) { println(x.describe()) }
            show(Widget { id: 1 })
            """
        )


def test_unbound_type_var_member_access_is_an_error():
    with pytest.raises(OmniTypeError, match="it has no trait bound"):
        check(
            """
            def show<T>(x: T) { println(x.describe()) }
            """
        )


# -- M6b: Option<T> sugar (T?, .?, ??) -----------------------------------


def test_optional_annotation_sugar_matches_option_type():
    check(
        """
        let a: Int? = Some(5)
        let b: Option<Int> = a
        """
    )


def test_optional_chain_on_class_field():
    check(
        """
        class Box { value: Int }
        let b: Option<Box> = Some(Box { value: 5 })
        let x: Int? = b.?value
        """
    )


def test_optional_chain_on_non_option_is_an_error():
    with pytest.raises(OmniTypeError, match="'\\.\\?' can only be used on an Option value, got Box"):
        check(
            """
            class Box { value: Int }
            let b = Box { value: 5 }
            println(b.?value)
            """
        )


def test_nil_coalesce_unwraps_option():
    check(
        """
        let x: Int? = Some(5)
        let y: Int = x ?? 0
        """
    )


def test_nil_coalesce_fallback_type_mismatch_is_an_error():
    with pytest.raises(OmniTypeError, match="'\\?\\?' fallback expects Int, got String"):
        check(
            """
            let x: Int? = Some(5)
            println(x ?? "not a number")
            """
        )


def test_nil_coalesce_requires_option_on_left():
    with pytest.raises(OmniTypeError, match="'\\?\\?' left side must be an Option value, got Int"):
        check("println(5 ?? 0)")


# -- Phase B prerequisite: file I/O + args -------------------------------


def test_args_is_array_of_string():
    check("let a: Array<String> = args")


def test_read_file_returns_result_of_string():
    check('let r: Result<String, String> = read_file("x.txt")')


def test_read_file_requires_string_path():
    with pytest.raises(OmniTypeError, match="'read_file' expects a String path, got Int"):
        check("read_file(5)")


def test_write_file_returns_a_result():
    check('let r = write_file("x.txt", "hi")')


def test_write_file_requires_string_contents():
    with pytest.raises(OmniTypeError, match="'write_file' expects String contents, got Int"):
        check('write_file("x.txt", 5)')


def test_any_is_a_spellable_type_for_class_fields():
    check(
        """
        class Box { value: Any }
        let b1 = Box { value: 5 }
        let b2 = Box { value: "hello" }
        """
    )


# -- Phase B discovery: class methods couldn't see top-level functions/lets


def test_method_can_call_a_top_level_function():
    check(
        """
        def helper(x: Int) -> Int { return x * 2 }
        class Box {
            value: Int
            def doubled() -> Int { return helper(self.value) }
        }
        """
    )


def test_method_can_read_a_top_level_let_declared_before_the_class():
    check(
        """
        let FACTOR = 2
        class Box {
            value: Int
            def scaled() -> Int { return self.value * FACTOR }
        }
        """
    )


def test_method_can_read_a_top_level_let_declared_after_the_class():
    # Methods are only ever invoked after the whole top-level file has run
    # (there's no way to call a method before its class literal has even
    # been constructed), so this is consistent, not a forward-reference
    # loophole — see infer.py's check_program for the ordering rationale.
    check(
        """
        class Box {
            value: Int
            def scaled() -> Int { return self.value * FACTOR }
        }
        let FACTOR = 2
        """
    )


def test_method_calling_undefined_free_function_is_still_an_error():
    with pytest.raises(OmniTypeError, match="undefined variable 'nope'"):
        check(
            """
            class Box {
                value: Int
                def bad() -> Int { return nope(self.value) }
            }
            """
        )


# -- M13: enum + match ------------------------------------------------------


def test_exhaustive_match_over_enum_type_checks():
    check(
        """
        enum Shape { Circle(Float), Square(Float) }
        def area(s: Shape) -> Float {
            match s {
                case Circle(r) => return r * r
                case Square(side) => return side * side
            }
        }
        """
    )


def test_match_with_else_need_not_cover_every_variant():
    check(
        """
        enum Shape { Circle(Float), Square(Float), Triangle(Float, Float) }
        def area(s: Shape) -> Float {
            match s {
                case Circle(r) => return r * r
                else => return 0.0
            }
        }
        """
    )


def test_non_exhaustive_match_without_else_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't cover variant.*Triangle"):
        check(
            """
            enum Shape { Circle(Float), Square(Float), Triangle(Float, Float) }
            def area(s: Shape) -> Float {
                match s {
                    case Circle(r) => return r * r
                    case Square(side) => return side * side
                }
            }
            """
        )


def test_match_unknown_variant_is_an_error():
    with pytest.raises(OmniTypeError, match="'Shape' has no variant 'Pentagon'"):
        check(
            """
            enum Shape { Circle(Float) }
            match Circle(1.0) {
                case Pentagon(x) => return
            }
            """
        )


def test_match_wrong_binding_count_is_an_error():
    with pytest.raises(OmniTypeError, match="has 2 payload value\\(s\\), but the pattern binds 1"):
        check(
            """
            enum Shape { Triangle(Float, Float) }
            match Triangle(1.0, 2.0) {
                case Triangle(base) => return
            }
            """
        )


def test_match_binds_payload_with_correct_types():
    check(
        """
        enum Pair { Two(Int, String) }
        match Two(1, "x") {
            case Two(a, b) => {
                let n: Int = a
                let s: String = b
            }
        }
        """
    )


def test_match_over_option_supports_some_and_none():
    check(
        """
        let x: Int? = Some(5)
        match x {
            case Some(v) => println(v)
            case none => println("nothing")
        }
        """
    )


def test_match_over_result_supports_ok_and_err():
    check(
        """
        def describe(r: Result<Int, String>) -> String {
            match r {
                case Ok(v) => return "ok"
                case Err(e) => return e
            }
        }
        """
    )


def test_match_over_option_missing_none_is_not_exhaustive():
    with pytest.raises(OmniTypeError, match="doesn't cover variant.*none"):
        check(
            """
            let x: Int? = Some(5)
            match x {
                case Some(v) => println(v)
            }
            """
        )


def test_recursive_enum_type_checks():
    check(
        """
        enum Tree { Leaf, Node(Int, Tree, Tree) }
        def sum(t: Tree) -> Int {
            match t {
                case Leaf => return 0
                case Node(v, l, r) => return v + sum(l) + sum(r)
            }
        }
        """
    )


def test_duplicate_variant_name_is_an_error():
    with pytest.raises(OmniTypeError, match="declares variant 'Circle' more than once"):
        check("enum Shape { Circle(Float), Circle(Float, Float) }")


def test_enum_and_class_name_collision_is_an_error():
    with pytest.raises(OmniTypeError, match="already declared as an enum"):
        check(
            """
            enum Shape { Circle(Float) }
            class Shape { x: Int }
            """
        )


def test_enum_variant_colliding_with_function_name_is_an_error():
    with pytest.raises(OmniTypeError, match="'Circle' is already in use"):
        check(
            """
            enum Shape { Circle(Float) }
            def Circle(x: Float) -> Float { return x }
            """
        )


def test_payload_less_variant_is_a_plain_value_of_the_enum_type():
    check(
        """
        enum Direction { North, South }
        let d: Direction = North
        """
    )


# -- M15: weak / unowned ----------------------------------------------------
#
# Every fixture here is a `ref class`, and has to be: `weak` and
# `unowned` exist to *not* keep a target alive, and a value type has no
# reference count for anyone to hold or drop, so M6 rejects the
# combination outright (see test_value_types.py). These tests are about
# the *shape* rules -- weak must be Optional-of-a-class, unowned must be
# a non-Optional one -- which only have anything to say once both ends
# are reference types.


def test_weak_field_must_be_optional_class_type():
    check("ref class Node { weak parent: Node? }")


def test_weak_field_on_non_optional_is_an_error():
    with pytest.raises(OmniTypeError, match="'weak' field 'parent' must be an Optional class type"):
        check("ref class Node { weak parent: Node }")


def test_weak_field_on_optional_scalar_is_an_error():
    with pytest.raises(OmniTypeError, match="'weak' field 'x' must be an Optional class type"):
        check("ref class Node { weak x: Int? }")


def test_unowned_field_must_be_non_optional_class_type():
    check(
        """
        ref class Owner { name: String }
        ref class Dependent { unowned owner: Owner }
        """
    )


def test_unowned_field_on_optional_is_an_error():
    with pytest.raises(OmniTypeError, match="'unowned' field 'owner' must be a \\(non-Optional\\) class type"):
        check(
            """
            ref class Owner { name: String }
            ref class Dependent { unowned owner: Owner? }
            """
        )


def test_unowned_field_on_scalar_is_an_error():
    with pytest.raises(OmniTypeError, match="'unowned' field 'x' must be a \\(non-Optional\\) class type"):
        check("ref class Node { unowned x: Int }")


# -- M16: exit() -------------------------------------------------------------


def test_exit_accepts_an_int():
    check("exit(0)")


def test_exit_rejects_a_non_int():
    with pytest.raises(OmniTypeError, match="'exit' expects an Int exit code, got String"):
        check('exit("nope")')


def test_exit_unifies_with_any_expected_type():
    check("def f() -> Int { exit(1) }")  # never returns normally, like panic


def test_exit_inside_compute_pure_is_an_error():
    with pytest.raises(OmniTypeError, match="compute\\(pure\\) function cannot call 'exit'"):
        check(
            """
            compute(pure)
            def bad() -> Int {
                exit(1)
                return 0
            }
            """
        )


# -- M17: sized integers ------------------------------------------------


@pytest.mark.parametrize(
    "name,lo,hi",
    [
        ("Int8", -128, 127),
        ("Int16", -32768, 32767),
        ("Int32", -2147483648, 2147483647),
        ("Int64", -9223372036854775808, 9223372036854775807),
        ("UInt8", 0, 255),
        ("UInt16", 0, 65535),
        ("UInt32", 0, 4294967295),
        ("UInt64", 0, 18446744073709551615),
    ],
)
def test_sized_int_literal_at_bounds_is_accepted(name, lo, hi):
    check(f"let lo: {name} = {lo}\nlet hi: {name} = {hi}")


def test_sized_int_literal_one_over_bound_is_rejected():
    with pytest.raises(OmniTypeError, match="doesn't fit its range \\(-128..127\\)"):
        check("let x: Int8 = 128")


def test_sized_int_literal_one_under_bound_is_rejected():
    with pytest.raises(OmniTypeError, match="doesn't fit its range \\(-128..127\\)"):
        check("let x: Int8 = -129")


def test_unsigned_sized_int_rejects_negative_literal():
    with pytest.raises(OmniTypeError, match="doesn't fit its range \\(0..255\\)"):
        check("let x: UInt8 = -1")


def test_same_sized_type_arithmetic_type_checks():
    check("let a: Int8 = 100\nlet b: Int8 = 27\nlet c: Int8 = a + b")


def test_mismatched_sized_types_cannot_add():
    with pytest.raises(OmniTypeError, match="cannot add Int8 and Int16"):
        check("let a: Int8 = 1\nlet b: Int16 = 1\nlet c = a + b")


def test_sized_int_cannot_mix_with_plain_int_in_arithmetic():
    with pytest.raises(OmniTypeError, match="cannot add Int8 and Int"):
        check("let a: Int8 = 1\nlet b: Int = 1\nlet c = a + b")


def test_sized_int_cannot_mix_with_float_in_arithmetic():
    with pytest.raises(OmniTypeError, match="operator '\\*' expects numbers, got Int8 and Float"):
        check("let a: Int8 = 1\nlet b: Float = 1.0\nlet c = a * b")


def test_mismatched_sized_types_cannot_compare():
    with pytest.raises(OmniTypeError, match="operator '<' expects matching sized-integer types"):
        check("let a: Int8 = 1\nlet b: UInt8 = 1\nprintln(a < b)")


def test_sized_int_compares_against_plain_int_literal():
    check("let a: Int8 = 5\nprintln(a < 10)\nprintln(a == 5)")


def test_sized_int_widens_to_plain_int():
    check("let a: Int8 = 5\nlet b: Int = a")


def test_plain_int_narrows_to_sized_int():
    check("let a: Int = 5\nlet b: Int8 = a")


def test_unary_minus_on_sized_int():
    check("let a: Int8 = 5\nlet b: Int8 = -a")


def test_sized_int_as_function_param_and_return():
    check(
        """
        def add8(a: Int8, b: Int8) -> Int8 {
            return a + b
        }
        let x: Int8 = add8(1, 2)
        """
    )


# -- M18: extern (FFI) -------------------------------------------------------


def test_extern_decl_type_checks():
    check('extern def sqrt(x: Float) -> Float from "libm"')


def test_extern_call_checks_argument_types():
    check('extern def sqrt(x: Float) -> Float from "libm"\nlet y: Float = sqrt(4.0)')


def test_extern_call_with_wrong_argument_type_is_an_error():
    with pytest.raises(OmniTypeError, match="'sqrt' argument 1 expects Float, got String"):
        check('extern def sqrt(x: Float) -> Float from "libm"\nsqrt("nope")')


def test_extern_call_with_wrong_arity_is_an_error():
    with pytest.raises(OmniTypeError, match="'sqrt' expects 1 argument"):
        check('extern def sqrt(x: Float) -> Float from "libm"\nsqrt(1.0, 2.0)')


def test_extern_without_return_type_is_any():
    check('extern def getpid() -> Int from "libc"\nlet p: Int = getpid()')


def test_and_or_keywords_type_check_like_symbols():
    check("let ok: Bool = true and false")
    check("let ok: Bool = true or false")


def test_in_against_array_of_matching_element_type():
    check("let numbers: Array<Int> = [1, 2, 3]\nlet ok: Bool = 5 in numbers")


def test_in_against_array_of_mismatched_element_type_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't match the Array's element type"):
        check('let numbers: Array<Int> = [1, 2, 3]\nlet ok: Bool = "x" in numbers')


def test_in_against_map_checks_the_key_type():
    check('let m: Map<String, Int> = {"a": 1}\nlet ok: Bool = "a" in m')


def test_in_against_map_of_mismatched_key_type_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't match the Map's key type"):
        check('let m: Map<String, Int> = {"a": 1}\nlet ok: Bool = 1 in m')


def test_in_against_string_requires_a_string_on_the_left():
    check('let ok: Bool = "ell" in "hello"')


def test_in_against_string_with_non_string_left_is_an_error():
    with pytest.raises(OmniTypeError, match="expects a String on the left"):
        check('let ok: Bool = 1 in "hello"')


def test_in_against_a_non_container_right_side_is_an_error():
    with pytest.raises(OmniTypeError, match="'in' expects an Array, Map, or String"):
        check("let ok: Bool = 1 in 5")


# -- M22: real encapsulation -----------------------------------------------


def test_private_field_accessible_from_own_method():
    check("""
    class Player {
        private health: Int
        def show() { print(self.health) }
    }
    """)


def test_private_field_accessible_from_a_different_same_class_instance():
    # The boundary is "this class," not "this instance" -- matches Java.
    check("""
    class Player {
        private health: Int
        def sameHealth(other: Player) -> Bool { return self.health == other.health }
    }
    """)


def test_private_field_access_from_outside_the_class_is_an_error():
    # Constructed via __init__ (external construction with a private
    # field and no __init__ is its own, separately-tested rejection —
    # see test_external_literal_construction_once_init_exists_is_an_error
    # and the private-field-no-init case below) so this test isolates
    # the *read* boundary specifically.
    with pytest.raises(OmniTypeError, match="'health' is a private field of 'Player'"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) { self.health = h }
        }
        let p = Player(100)
        print(p.health)
        """)


def test_private_field_class_with_no_init_cannot_be_constructed_from_outside():
    with pytest.raises(OmniTypeError, match="cannot construct 'Player' with a literal from here"):
        check("""
        class Player {
            private health: Int
        }
        let p = Player { health: 100 }
        """)


def test_private_method_access_from_outside_the_class_is_an_error():
    with pytest.raises(OmniTypeError, match="'secret' is a private method of 'Player'"):
        check("""
        class Player {
            private def secret() -> Int { return 1 }
            def show() { print(self.secret()) }
        }
        let p = Player { }
        print(p.secret())
        """)


def test_private_method_accessible_from_own_class():
    check("""
    class Player {
        private def secret() -> Int { return 1 }
        def show() { print(self.secret()) }
    }
    """)


def test_trait_private_method_is_unreachable_from_outside():
    with pytest.raises(OmniTypeError, match="'Person' has no field or method 'helper'"):
        check("""
        trait Greeter {
            private def helper() -> String { return "hi" }
            def greet() -> String { return self.helper() }
        }
        class Person: Greeter {
            name: String
        }
        let p = Person { name: "A" }
        print(p.helper())
        """)


def test_trait_public_method_using_private_helper_internally_type_checks():
    check("""
    trait Greeter {
        private def helper() -> String { return "hi" }
        def greet() -> String { return self.helper() }
    }
    class Person: Greeter {
        name: String
    }
    let p = Person { name: "A" }
    print(p.greet())
    """)


# -- M22: __init__ constructors ---------------------------------------------


def test_init_straight_line_assignment_type_checks():
    check("""
    class Player {
        private name: String
        private health: Int
        def __init__(name: String, health: Int) {
            self.name = name
            self.health = health
        }
    }
    let p = Player("Aria", 100)
    """)


def test_init_missing_field_at_end_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't definitely assign field\\(s\\) health"):
        check("""
        class Player {
            private name: String
            private health: Int
            def __init__(name: String, health: Int) {
                self.name = name
            }
        }
        """)


def test_init_both_if_else_branches_assign_type_checks():
    check("""
    class Player {
        private health: Int
        def __init__(h: Int) {
            if h > 0 {
                self.health = h
            } else {
                self.health = 0
            }
        }
    }
    """)


def test_init_only_one_branch_assigns_with_no_else_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't definitely assign field\\(s\\) health"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) {
                if h > 0 {
                    self.health = h
                }
            }
        }
        """)


def test_init_panic_branch_is_excluded_from_the_intersection():
    check("""
    class Player {
        private health: Int
        def __init__(h: Int) {
            if h < 0 {
                panic("bad")
            } else {
                self.health = h
            }
        }
    }
    """)


def test_init_field_assigned_only_inside_a_while_loop_is_an_error():
    # Conservative by design -- see infer.py's _check_init_definite_assignment.
    with pytest.raises(OmniTypeError, match="doesn't definitely assign field\\(s\\) health"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) {
                while h > 0 {
                    self.health = h
                }
            }
        }
        """)


def test_init_return_before_full_assignment_is_an_error():
    with pytest.raises(OmniTypeError, match="doesn't definitely assign field\\(s\\) health before this 'return'"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) {
                if h > 0 {
                    return
                }
                self.health = h
            }
        }
        """)


def test_literal_construction_from_own_methods_still_works_once_init_exists():
    check("""
    class Player {
        private health: Int
        private name: String
        def __init__(name: String, health: Int) {
            self.name = name
            self.health = health
        }
        def clone() -> Player {
            return Player { name: self.name, health: self.health }
        }
    }
    let p = Player("Aria", 100)
    let p2 = p.clone()
    """)


def test_external_literal_construction_once_init_exists_is_an_error():
    with pytest.raises(OmniTypeError, match="has a constructor"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) { self.health = h }
        }
        let p = Player { health: 5 }
        """)


def test_calling_a_class_with_no_init_as_a_function_is_an_error():
    with pytest.raises(OmniTypeError, match="has no constructor"):
        check("""
        class Player {
            health: Int
        }
        let p = Player(5)
        """)


def test_init_wrong_argument_count_is_an_error():
    with pytest.raises(OmniTypeError, match="constructor expects 1 argument"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) { self.health = h }
        }
        let p = Player(1, 2)
        """)


def test_init_wrong_argument_type_is_an_error():
    with pytest.raises(OmniTypeError, match="constructor argument 1 expects Int"):
        check("""
        class Player {
            private health: Int
            def __init__(h: Int) { self.health = h }
        }
        let p = Player("nope")
        """)


# -- M22: nested classes/traits/enums ----------------------------------------


def test_nested_class_registers_and_is_usable_within_its_enclosing_function():
    check("""
    def make() -> Int {
        class Box {
            value: Int
        }
        let b = Box { value: 42 }
        return b.value
    }
    """)


def test_two_same_named_nested_classes_in_unrelated_functions_collide():
    # Flat, global namespace -- same collision rule as two top-level
    # classes sharing a name (a deliberate, narrower scope cut; see
    # docs/decisions.md's ADR).
    with pytest.raises(OmniTypeError, match="'Box' is already declared elsewhere"):
        check("""
        def a() -> Int {
            class Box { value: Int }
            return Box { value: 1 }.value
        }
        def b() -> Int {
            class Box { value: Int }
            return Box { value: 2 }.value
        }
        """)


# -- function-type annotations (found missing during stress testing) -------


def test_function_type_parameter_type_checks():
    check("""
    def apply(f: (Int) -> Int, x: Int) -> Int { return f(x) }
    def double(x: Int) -> Int { return x * 2 }
    print(apply(double, 5))
    """)


def test_function_type_parameter_wrong_signature_is_an_error():
    with pytest.raises(OmniTypeError):
        check("""
        def apply(f: (Int) -> Int, x: Int) -> Int { return f(x) }
        def describe(x: Int) -> String { return "n" }
        print(apply(describe, 5))
        """)


def test_generic_higher_order_function_infers_return_type_var():
    # Regression test: _unify_type_var previously had no case for
    # FunctionType, so U silently defaulted to Any instead of being
    # inferred from the callback argument's actual return type.
    check("""
    def map_array<T, U>(xs: Array<T>, f: (T) -> U) -> Array<U> {
        var out: Array<U> = []
        for x in xs {
            push(out, f(x))
        }
        return out
    }
    def double(x: Int) -> Int { return x * 2 }
    let ys: Array<Int> = map_array([1, 2, 3], double)
    """)


def test_generic_higher_order_function_infers_a_string_return_type_var():
    check("""
    def map_array<T, U>(xs: Array<T>, f: (T) -> U) -> Array<U> {
        var out: Array<U> = []
        for x in xs {
            push(out, f(x))
        }
        return out
    }
    def describe(x: Int) -> String { return "n=${x}" }
    let ys: Array<String> = map_array([1, 2, 3], describe)
    """)


# -- D2d: a value-returning function must return on every path ----------
#
# The rule lived in the AST tree walk alone until D2d's cleanup. When
# OmniIR became the shipping backend it left with the tree walk, and
# `def f(x: Int) -> Int { if x > 0 { return 1 } }` compiled to a
# fall-through marked `unreachable` — undefined behaviour LLVM is
# entitled to optimise around. Found by migrating the codegen tests onto
# the path that actually ships.
#
# It belongs here rather than in either backend: `omni run` and
# `omni build` now agree, and the interpreter never has to invent a nil
# for a function declared to return an Int. Rust, Java, Go and C# reject
# the same program.


def test_a_value_returning_function_must_return_on_every_path():
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check("def f(x: Int) -> Int { if x > 0 { return 1 } }")


def test_an_empty_else_does_not_count_as_returning():
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check("def f(x: Int) -> Int {\n    if x > 0 { return 1 }\n    else { }\n}")


def test_both_arms_returning_is_total():
    check("def f(x: Int) -> Int { if x > 0 { return 1 } else { return 2 } }")


def test_a_trailing_return_makes_a_partial_if_total():
    check("def f(x: Int) -> Int {\n    if x > 0 { return 1 }\n    return 0\n}")


def test_panic_counts_as_leaving_the_function():
    # `panic` and `exit` end the process, so control never reaches the
    # end of the function — the same exemption the ARC verifier's
    # cleanup-coverage check makes for them.
    check('def f(x: Int) -> Int {\n    if x > 0 { return 1 }\n    panic("negative")\n}')


def test_a_loop_that_cannot_finish_counts_as_returning():
    # Java's rule for `while (true)`, and for the same reason: a loop
    # with a constant-true condition and no `break` has no normal exit,
    # so `loop { ... return ... }` stays writable.
    check("def f() -> Int { while true { return 1 } }")


def test_a_while_true_with_a_break_does_not_count():
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check("def f() -> Int { while true { break } }")


def test_a_for_loop_never_counts_as_returning():
    # It may iterate zero times. Conservative in the same place, and for
    # the same reason, as the __init__ definite-assignment analysis.
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check("def f(xs: Array<Int>) -> Int { for x in xs { return x } }")


def test_an_exhaustive_match_whose_arms_all_return_is_total():
    # examples/11 is written this way — a `match` over every variant of
    # an enum with no `else`, as the whole body of a value-returning
    # function. The checker has already proved exhaustiveness by the
    # time the every-path rule runs, so the rule may rely on it.
    check(
        "enum Shape { Circle, Square }\n"
        "def area(s: Shape) -> Int {\n"
        "    match s {\n"
        "        case Circle => return 3\n"
        "        case Square => return 4\n"
        "    }\n"
        "}"
    )


def test_an_exhaustive_match_with_a_falling_through_arm_is_not_total():
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check(
            "enum Shape { Circle, Square }\n"
            "def area(s: Shape) -> Int {\n"
            "    match s {\n"
            "        case Circle => return 3\n"
            '        case Square => println("square")\n'
            "    }\n"
            "}"
        )


def test_a_void_function_may_fall_off_its_end():
    check("def f(x: Int) { if x > 0 { return } }")


def test_an_unannotated_function_may_fall_off_its_end():
    # No declared return type means nil is the value, which is what
    # falling off the end produces — nothing to enforce.
    check("def f(x: Int) { if x > 0 { return } }\nf(1)")


def test_a_method_must_also_return_on_every_path():
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        check(
            "class Counter {\n"
            "    n: Int\n"
            "    def sign(self) -> Int { if self.n > 0 { return 1 } }\n"
            "}"
        )


# -- M45: a generic class literal takes the expected type ----------------
#
# `Bag { items: [] }` has nothing in the literal to bind `T` from, so
# bottom-up it synthesizes `Array<Any>` and the class comes out `Bag$Any`
# where a `Bag$Int` was asked for. The reference interpreter does not
# care — it is untyped at runtime — but the native backend refuses, so it
# was a two-runtime divergence on an ordinary line of code. The fix
# pre-binds the class's type parameters from the expected type, which is
# only enough to make each field's declared type concrete before the
# field's value is synthesized; the existing unification then arrives at
# the right binding by itself. See ADR #76.


def test_empty_array_literal_in_a_generic_class_literal():
    check(
        """
        class Bag<T> { items: Array<T> }
        let b: Bag<Int> = Bag { items: [] }
        push(b.items, 1)
        """
    )


def test_empty_map_literal_in_a_generic_class_literal():
    check(
        """
        class Table<K, V> { rows: Map<K, V> }
        let t: Table<String, Int> = Table { rows: {} }
        t.rows["k"] = 1
        """
    )


def test_a_generic_class_with_one_empty_field_and_one_given():
    check(
        """
        class Pair<A, B> { first: A, second: B }
        let p: Pair<Array<Int>, String> = Pair { first: [], second: "x" }
        push(p.first, 1)
        """
    )


def test_a_nested_generic_class_literal():
    check(
        """
        class Bag<T> { items: Array<T> }
        let b: Bag<Array<Int>> = Bag { items: [] }
        push(b.items, [1])
        """
    )


def test_an_expected_type_does_not_override_a_wrong_field():
    """The pre-binding must not make a wrong field pass. With `T` bound
    to `Int`, `["x"]` is checked against `Array<Int>` and has to fail —
    otherwise this change would have traded a refusal for a miscompile.
    """
    with pytest.raises(OmniTypeError):
        check(
            """
            class Bag<T> { items: Array<T> }
            let b: Bag<Int> = Bag { items: ["x"] }
            """
        )


def test_inference_from_content_still_wins_without_an_annotation():
    """No expectation to pre-bind from, so this is the untouched
    bottom-up path. Pinned because the fix must be additive: the
    docstring on `_synth_with_expected` records that the bottom-up
    machinery already handles the non-empty case correctly, and that is
    the claim being kept."""
    check(
        """
        class Bag<T> { items: Array<T> }
        let b = Bag { items: [1, 2] }
        push(b.items, 3)
        """
    )


def test_an_any_argument_does_not_pre_bind():
    """`Bag<Any>` carries `Any` because inference failed or because the
    programmer asked for `Any`; either way, taking it as a binding would
    spread it. Bottom-up still produces `Bag$Any` here, which is what
    the annotation says."""
    check(
        """
        class Bag<T> { items: Array<T> }
        let b: Bag<Any> = Bag { items: [] }
        push(b.items, 1)
        """
    )
