import pathlib

import pytest

from omnilang.errors import OmniRuntimeError
from omnilang.interpreter import ExitSignal, Interpreter
from omnilang.parser import parse


def run(source: str) -> None:
    Interpreter().run_sync(parse(source))


def run_with_args(source: str, program_args: list[str]) -> None:
    Interpreter(program_args=program_args).run_sync(parse(source))


def test_print_hello(capsys):
    run('print("hi")')
    assert capsys.readouterr().out == "hi\n"


def test_arithmetic_precedence(capsys):
    run("print(1 + 2 * 3)")
    assert capsys.readouterr().out == "7\n"


def test_var_can_be_reassigned(capsys):
    run("var x = 1\nx = x + 1\nprint(x)")
    assert capsys.readouterr().out == "2\n"


def test_let_reassignment_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="cannot assign to 'x'"):
        run("let x = 1\nx = 2")


def test_undefined_variable_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="undefined variable 'y'"):
        run("print(y)")


def test_division_by_zero_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="division by zero"):
        run("print(1 / 0)")


def test_modulo_by_zero_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="division by zero"):
        run("print(1 % 0)")


def test_int_division_truncates_toward_zero_not_python_float_division(capsys):
    # Stabilization pass, S4 (ADR #19): Int/Int used to silently run
    # real Python float division (`7 / 2 == 3.5`) despite the static
    # checker calling the result Int -- a genuine soundness bug. Now
    # matches C/Rust/Java: truncating division, and a genuine Int
    # value, not a mistyped Float.
    run(
        """
        println(7 / 2)
        println(-7 / 2)
        println(7 / -2)
        println(-7 / -2)
        """
    )
    assert capsys.readouterr().out == "3\n-3\n-3\n3\n"


def test_int_modulo_truncates_consistently_with_division(capsys):
    # The remainder's sign always matches the dividend's (C convention,
    # LLVM's `srem`), not Python's `%` (which floors and matches the
    # *divisor*'s sign) -- and `a == (a/b)*b + a%b` holds throughout.
    run(
        """
        println(7 % 2)
        println(-7 % 2)
        println(7 % -2)
        println(-7 % -2)
        """
    )
    assert capsys.readouterr().out == "1\n-1\n1\n-1\n"


def test_let_int_declared_type_matches_the_actual_runtime_value():
    # The exact bug that motivated S4: `let x: Int = 7 / 2` used to
    # type-check as Int but hold 3.5 (a Float) at runtime. Now x is a
    # genuine Int.
    run(
        """
        let x: Int = 7 / 2
        assert(x == 3, "expected a truncated Int, not a Float")
        """
    )


def test_float_division_and_modulo_are_unaffected_by_the_int_truncation_fix(capsys):
    run(
        """
        println(7.0 / 2)
        println(-7.0 / 2)
        println(7.0 % 2)
        """
    )
    assert capsys.readouterr().out == "3.5\n-3.5\n1.0\n"


def test_calling_a_non_function_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="is not callable"):
        run("let x = 1\nx()")


def test_wrong_argument_count_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="expects 1 argument"):
        run("def f(a) { return a }\nf(1, 2)")


def test_function_call_and_recursion(capsys):
    run(
        """
        def fact(n: Int) -> Int {
            if n <= 1 {
                return 1
            }
            return n * fact(n - 1)
        }
        print(fact(5))
        """
    )
    assert capsys.readouterr().out == "120\n"


def test_let_var_int_to_float_widening_actually_converts_at_runtime(capsys):
    # Found while resuming M23: native codegen's new Float-parameter
    # support performed a real `sitofp` widening while the interpreter
    # silently left the value as a Python int -- `let x: Float = 5`
    # used to print "5", not "5.0", despite being statically Float.
    run(
        """
        let a: Float = 5
        var b: Float = 3
        println(a)
        println(b)
        """
    )
    assert capsys.readouterr().out == "5.0\n3.0\n"


def test_function_parameter_int_to_float_widening_actually_converts(capsys):
    run(
        """
        def describe(x: Float) -> String {
            return "${x}"
        }
        println(describe(5))
        """
    )
    assert capsys.readouterr().out == "5.0\n"


def test_function_return_int_to_float_widening_actually_converts(capsys):
    run(
        """
        def widen(n: Int) -> Float {
            return n
        }
        println(widen(7))
        """
    )
    assert capsys.readouterr().out == "7.0\n"


def test_constructor_parameter_int_to_float_widening_actually_converts(capsys):
    run(
        """
        class Point {
            x: Float
            def __init__(x: Float) { self.x = x }
        }
        let p = Point(5)
        println(p.x)
        """
    )
    assert capsys.readouterr().out == "5.0\n"


def test_method_parameter_int_to_float_widening_actually_converts(capsys):
    run(
        """
        class Adder {
            def addToFloat(base: Float) -> Float { return base + 1 }
        }
        let a = Adder { }
        println(a.addToFloat(5))
        """
    )
    assert capsys.readouterr().out == "6.0\n"


def test_array_float_literal_elements_widen_at_runtime(capsys):
    # The broader gap named in ADR #20's follow-up, now closed:
    # `_coerce_int_to_declared_float` recurses into Array<T> so element
    # widening comes for free from the same let/var/param/return fix.
    run(
        """
        let xs: Array<Float> = [1, 2, 3]
        println(xs)
        """
    )
    assert capsys.readouterr().out == "[1.0, 2.0, 3.0]\n"


def test_nested_array_float_elements_widen_at_runtime(capsys):
    run(
        """
        let xs: Array<Array<Float>> = [[1, 2], [3]]
        println(xs)
        """
    )
    assert capsys.readouterr().out == "[[1.0, 2.0], [3.0]]\n"


def test_map_float_values_widen_at_runtime(capsys):
    run(
        """
        let m: Map<String, Float> = {"a": 1, "b": 2}
        println(m)
        """
    )
    assert capsys.readouterr().out == '{"a": 1.0, "b": 2.0}\n'


def test_class_float_field_widens_at_construction(capsys):
    run(
        """
        class Point { x: Float }
        let p = Point { x: 5 }
        println(p.x)
        """
    )
    assert capsys.readouterr().out == "5.0\n"


def test_class_float_field_widens_on_reassignment(capsys):
    run(
        """
        class Point { x: Float }
        var p = Point { x: 1 }
        p.x = 10
        println(p.x)
        """
    )
    assert capsys.readouterr().out == "10.0\n"


def test_array_int_elements_are_unaffected_by_the_widening_fix(capsys):
    # A declared Array<Int>/Array<String> must not be touched at all —
    # the coercion is a no-op whenever Float isn't the declared type.
    run(
        """
        let xs: Array<Int> = [1, 2, 3]
        println(xs)
        """
    )
    assert capsys.readouterr().out == "[1, 2, 3]\n"


def test_function_returning_a_function_type_does_not_crash_the_widening_fix(capsys):
    # A real bug, found by stress-testing: a function-typed return
    # annotation (`-> () -> Int`, a FunctionTypeExpr, not a plain
    # TypeExpr -- it has `params`/`ret`, no `.name`) crashed
    # `_coerce_int_to_declared_float` with a raw AttributeError instead
    # of just passing the function value through unchanged (a function
    # value is never itself something to Float-widen).
    run(
        """
        def makeAdder(base: Int) -> (Int) -> Int {
            def addBase(x: Int) -> Int {
                return x + base
            }
            return addBase
        }
        let add10 = makeAdder(10)
        println(add10(5))
        """
    )
    assert capsys.readouterr().out == "15\n"


def test_closures_capture_enclosing_scope(capsys):
    run(
        """
        let base = 10
        def add_base(x: Int) -> Int {
            return x + base
        }
        print(add_base(5))
        """
    )
    assert capsys.readouterr().out == "15\n"


def test_block_scoping_does_not_leak(capsys):
    run(
        """
        let x = 1
        {
            let x = 2
            print(x)
        }
        print(x)
        """
    )
    assert capsys.readouterr().out == "2\n1\n"


def test_non_bool_condition_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="expected a Bool"):
        run('if 1 { print("no") }')


def test_string_concatenation(capsys):
    run('print("a" + "b")')
    assert capsys.readouterr().out == "ab\n"


def test_adding_string_and_int_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="cannot add"):
        run('print("a" + 1)')


def test_array_literal_and_indexing(capsys):
    run("let xs = [10, 20, 30]\nprint(xs[1])")
    assert capsys.readouterr().out == "20\n"


def test_array_index_assignment(capsys):
    run("var xs = [1, 2, 3]\nxs[0] = 99\nprint(xs[0])")
    assert capsys.readouterr().out == "99\n"


def test_array_index_out_of_range_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="out of range"):
        run("let xs = [1, 2]\nprint(xs[5])")


def test_map_literal_and_indexing(capsys):
    run('let m = {"a": 1, "b": 2}\nprint(m["b"])')
    assert capsys.readouterr().out == "2\n"


def test_map_index_assignment_creates_new_key(capsys):
    run('var m = {"a": 1}\nm["b"] = 2\nprint(m["b"])')
    assert capsys.readouterr().out == "2\n"


def test_map_missing_key_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="not found"):
        run('let m = {"a": 1}\nprint(m["z"])')


def test_while_loop(capsys):
    run(
        """
        var i = 0
        while i < 3 {
            print(i)
            i = i + 1
        }
        """
    )
    assert capsys.readouterr().out == "0\n1\n2\n"


def test_for_loop_over_range(capsys):
    run("for i in 0..3 { print(i) }")
    assert capsys.readouterr().out == "0\n1\n2\n"


def test_for_loop_over_array(capsys):
    run('for x in [10, 20] { print(x) }')
    assert capsys.readouterr().out == "10\n20\n"


def test_break_exits_loop(capsys):
    run(
        """
        for i in 0..10 {
            if i == 3 { break }
            print(i)
        }
        """
    )
    assert capsys.readouterr().out == "0\n1\n2\n"


def test_continue_skips_iteration(capsys):
    run(
        """
        for i in 0..4 {
            if i == 2 { continue }
            print(i)
        }
        """
    )
    assert capsys.readouterr().out == "0\n1\n3\n"


def test_compound_assignment(capsys):
    run("var x = 5\nx += 3\nx *= 2\nprint(x)")
    assert capsys.readouterr().out == "16\n"


def test_print_array_and_map(capsys):
    run('print([1, 2, 3])\nprint({"a": 1})')
    assert capsys.readouterr().out == '[1, 2, 3]\n{"a": 1}\n'


def test_class_literal_field_access(capsys):
    run(
        """
        class Point { x: Int, y: Int }
        let p = Point { x: 1, y: 2 }
        print(p.x)
        print(p.y)
        """
    )
    assert capsys.readouterr().out == "1\n2\n"


def test_class_field_mutation(capsys):
    run(
        """
        class Point { x: Int, y: Int }
        var p = Point { x: 1, y: 2 }
        p.x = 99
        print(p.x)
        """
    )
    assert capsys.readouterr().out == "99\n"


def test_class_literal_missing_field_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="missing field"):
        run("class Point { x: Int, y: Int }\nlet p = Point { x: 1 }")


def test_class_literal_unknown_field_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="unknown field"):
        run("class Point { x: Int }\nlet p = Point { x: 1, z: 2 }")


def test_own_method_overrides_trait_default(capsys):
    run(
        """
        trait PlayerActions {
            def move() { print("default move") }
            def jump() { print("default jump") }
        }
        class Player: PlayerActions {
            def move() { print("sprinting") }
        }
        let p = Player {}
        p.move()
        p.jump()
        """
    )
    assert capsys.readouterr().out == "sprinting\ndefault jump\n"


def test_method_can_access_self_fields(capsys):
    run(
        """
        class Counter {
            count: Int
            def show() { print(self.count) }
        }
        let c = Counter { count: 42 }
        c.show()
        """
    )
    assert capsys.readouterr().out == "42\n"


def test_calling_undefined_method_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="has no field or method 'fly'"):
        run("class Point { x: Int }\nlet p = Point { x: 1 }\np.fly()")


def test_class_conforming_to_unknown_trait_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="unknown trait"):
        run("class Player: Nope { }")


def test_class_hoisting_allows_forward_trait_reference(capsys):
    # Class declared before the trait it conforms to still resolves,
    # since top-level traits/classes/functions are hoisted.
    run(
        """
        class Player: PlayerActions {
            def move() { print("moving") }
        }
        trait PlayerActions {
            def jump() { print("jumping") }
        }
        let p = Player {}
        p.move()
        p.jump()
        """
    )
    assert capsys.readouterr().out == "moving\njumping\n"


def test_ok_and_err_construction_and_print(capsys):
    run('print(Ok(1))\nprint(Err("bad"))')
    assert capsys.readouterr().out == 'Ok(1)\nErr("bad")\n'


def test_try_unwraps_ok(capsys):
    run(
        """
        def safe_div(a: Int, b: Int) {
            if b == 0 { return Err("division by zero") }
            return Ok(a / b)
        }
        def run_it() {
            let result = safe_div(10, 2)?
            print(result)
            return Ok(result)
        }
        print(run_it())
        """
    )
    # 10 / 2 is Int/Int truncating division (stabilization pass, S4) —
    # a real Int result (5), not the old, unsound real-float division.
    assert capsys.readouterr().out == "5\nOk(5)\n"


def test_try_propagates_err_immediately(capsys):
    run(
        """
        def safe_div(a: Int, b: Int) {
            if b == 0 { return Err("division by zero") }
            return Ok(a / b)
        }
        def run_it() {
            let result = safe_div(10, 0)?
            print("never reached")
            return Ok(result)
        }
        print(run_it())
        """
    )
    assert capsys.readouterr().out == 'Err("division by zero")\n'


def test_try_propagates_through_three_levels_unmodified(capsys):
    run(
        """
        def level3() {
            return Err("deep failure")
        }
        def level2() {
            let x = level3()?
            return Ok(x)
        }
        def level1() {
            let x = level2()?
            return Ok(x)
        }
        print(level1())
        """
    )
    assert capsys.readouterr().out == 'Err("deep failure")\n'


def test_try_on_non_result_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="'\\?' can only be used on a Result value"):
        run("def f() { let x = 5? }\nf()")


def test_try_outside_function_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="only be used inside a function"):
        run('let x = Err("boom")?')


def test_class_equality_is_structural(capsys):
    run(
        """
        class Point { x: Int, y: Int }
        print(Point { x: 1, y: 2 } == Point { x: 1, y: 2 })
        print(Point { x: 1, y: 2 } == Point { x: 1, y: 3 })
        """
    )
    assert capsys.readouterr().out == "true\nfalse\n"


def test_async_function_runs_and_returns_value(capsys):
    run(
        """
        async def square(n: Int) -> Int {
            return n * n
        }
        println(square(6))
        """
    )
    assert capsys.readouterr().out == "36\n"


def test_spawn_and_await_sums_concurrently(capsys):
    run(
        """
        async def square(n: Int) -> Int {
            return n * n
        }
        async def total() -> Int {
            let a = spawn square(2)
            let b = spawn square(3)
            let c = spawn square(4)
            return (await a) + (await b) + (await c)
        }
        println(total())
        """
    )
    assert capsys.readouterr().out == "29\n"


def test_await_on_direct_call_passes_through(capsys):
    run(
        """
        async def five() -> Int {
            return 5
        }
        async def run_it() -> Int {
            return await five()
        }
        println(run_it())
        """
    )
    assert capsys.readouterr().out == "5\n"


def test_child_task_completes_before_parent_returns(capsys):
    # spawn schedules the child but doesn't run it inline — the parent
    # keeps running until it hits an await point (or, here, the implicit
    # join when its own task scope exits), so "parent" legitimately prints
    # before "child". What structured concurrency guarantees is only that
    # the child has *finished* by the time total() returns — which is why
    # "child" still lands before "after".
    run(
        """
        async def announce() -> Int {
            print("child")
            return 1
        }
        async def total() {
            let t = spawn announce()
            print("parent")
        }
        total()
        print("after")
        """
    )
    assert capsys.readouterr().out == "parent\nchild\nafter\n"


def test_array_push_and_pop(capsys):
    run(
        """
        let arr = [1, 2]
        push(arr, 3)
        println(arr)
        println(pop(arr))
        println(arr)
        """
    )
    assert capsys.readouterr().out == "[1, 2, 3]\n3\n[1, 2]\n"


def test_pop_on_empty_array_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="'pop' called on an empty Array"):
        run("pop([])")


def test_len_on_array_map_and_string(capsys):
    run(
        """
        println(len([1, 2, 3]))
        println(len({"a": 1}))
        println(len("hello"))
        """
    )
    assert capsys.readouterr().out == "3\n1\n5\n"


def test_map_keys_values_has_remove(capsys):
    run(
        """
        let m = {"a": 1, "b": 2}
        println(keys(m))
        println(values(m))
        println(has(m, "a"))
        remove(m, "a")
        println(m)
        """
    )
    assert capsys.readouterr().out == '["a", "b"]\n[1, 2]\ntrue\n{"b": 2}\n'


def test_map_has_uses_structural_equality_not_raw_python_equality(capsys):
    # A previously-flagged, real bug (ADR #17): raw Python dict lookup
    # treats `1` and `true` as the same key (`hash(True) == hash(1)`
    # and `True == 1`), so `key in dict` would wrongly report a match
    # for a Bool query against an Int-keyed entry. `has`/`in`/index
    # access must agree with Omni's own structural `equals`, which
    # treats Bool and Int as distinct types.
    run(
        """
        var m: Map<Any, String> = {}
        m[1] = "int-one"
        println(has(m, true))
        println(has(m, 1))
        println(1 in m)
        println(true in m)
        """
    )
    assert capsys.readouterr().out == "false\ntrue\ntrue\nfalse\n"


def test_map_index_read_uses_structural_equality(capsys):
    run(
        """
        var m: Map<Any, String> = {}
        m[1] = "int-one"
        """
    )
    with pytest.raises(OmniRuntimeError, match="key true not found in Map"):
        run(
            """
            var m: Map<Any, String> = {}
            m[1] = "int-one"
            println(m[true])
            """
        )


def test_map_literal_with_unhashable_key_is_a_clean_runtime_error():
    # Array/ClassInstance/EnumInstance have no __hash__, so a raw
    # `dict[key] = value` used to crash with an unhandled Python
    # TypeError instead of a typed Omni error — the same "internal
    # exception leaks straight through" bug class already fixed
    # elsewhere this session for RecursionError.
    with pytest.raises(OmniRuntimeError, match="Map keys must be Int, Float, String, or Bool"):
        run('let m = {[1, 2]: "x"}')


def test_map_index_assignment_with_unhashable_key_is_a_clean_runtime_error():
    with pytest.raises(OmniRuntimeError, match="Map keys must be Int, Float, String, or Bool"):
        run(
            """
            var m: Map<Array<Int>, String> = {}
            m[[1, 2]] = "x"
            """
        )


def test_map_filter_reduce(capsys):
    run(
        """
        def double(n: Int) -> Int { return n * 2 }
        def is_even(n: Int) -> Bool { return n % 2 == 0 }
        def add(acc: Int, n: Int) -> Int { return acc + n }
        println(map([1, 2, 3], double))
        println(filter([1, 2, 3, 4], is_even))
        println(reduce([1, 2, 3, 4], add, 0))
        """
    )
    assert capsys.readouterr().out == "[2, 4, 6]\n[2, 4]\n10\n"


def test_assert_passes_silently_and_fails_loudly(capsys):
    run('assert(1 + 1 == 2, "unused")\nprint("ok")')
    assert capsys.readouterr().out == "ok\n"
    with pytest.raises(OmniRuntimeError, match="assertion failed: nope"):
        run('assert(1 == 2, "nope")')


def test_panic_always_raises():
    with pytest.raises(OmniRuntimeError, match="panic: boom"):
        run('panic("boom")')


def test_option_some_and_none(capsys):
    run(
        """
        let a = Some(5)
        let b = none
        println(is_some(a))
        println(is_none(b))
        println(unwrap(a))
        """
    )
    assert capsys.readouterr().out == "true\ntrue\n5\n"


def test_unwrap_on_none_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="called 'unwrap' on a 'none' value"):
        run("unwrap(none)")


def test_unwrap_also_works_on_ok(capsys):
    run('println(unwrap(Ok(5)))')
    assert capsys.readouterr().out == "5\n"


def test_unwrap_on_err_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="called 'unwrap' on an Err value: bad"):
        run('unwrap(Err("bad"))')


def test_option_structural_equality(capsys):
    run(
        """
        print(Some(1) == Some(1))
        print(Some(1) == Some(2))
        print(none == none)
        """
    )
    assert capsys.readouterr().out == "true\nfalse\ntrue\n"


def test_string_interpolation(capsys):
    run(
        """
        let name = "Aria"
        print("hello ${name}, 1+2=${1 + 2}")
        """
    )
    assert capsys.readouterr().out == "hello Aria, 1+2=3\n"


def test_string_interpolation_stringifies_non_string_values(capsys):
    run('print("arr=${[1, 2, 3]} flag=${true}")')
    assert capsys.readouterr().out == "arr=[1, 2, 3] flag=true\n"


def test_plain_string_without_interpolation_still_works(capsys):
    run('print("no interpolation here")')
    assert capsys.readouterr().out == "no interpolation here\n"


def test_escaped_dollar_prints_literal_interpolation_syntax(capsys):
    run(r'print("price: \${5}")')
    assert capsys.readouterr().out == "price: ${5}\n"


def test_escaped_dollar_and_real_interpolation_together(capsys):
    run(
        r"""
        let name = "Aria"
        print("literal \${x}, real ${name}")
        """
    )
    assert capsys.readouterr().out == "literal ${x}, real Aria\n"


def test_spawn_outside_task_scope_is_a_runtime_error():
    # run() bypasses the type checker (which would already reject this),
    # so this exercises the interpreter's own runtime guard directly.
    with pytest.raises(OmniRuntimeError, match="'spawn' can only be used inside an async function"):
        run(
            """
            async def fetch() -> Int { return 1 }
            def greet() {
                spawn fetch()
            }
            greet()
            """
        )


# -- M6b: generics (runtime is type-erased — these just prove calling a
# generic function/class with different concrete types "just works", with
# no new interpreter machinery involved) -------------------------------


def test_generic_function_works_with_different_types(capsys):
    run(
        """
        def identity<T>(x: T) -> T { return x }
        println(identity(5))
        println(identity("hello"))
        println(identity(true))
        """
    )
    assert capsys.readouterr().out == "5\nhello\ntrue\n"


def test_generic_class_works_with_different_types(capsys):
    run(
        """
        class Box<T> {
            value: T
            def get() -> T { return self.value }
        }
        let a = Box { value: 5 }
        let b = Box { value: "hi" }
        println(a.get())
        println(b.get())
        """
    )
    assert capsys.readouterr().out == "5\nhi\n"


def test_bounded_generic_calls_trait_method_at_runtime(capsys):
    run(
        """
        trait Displayable { def describe() -> String {} }
        class Greeter: Displayable {
            name: String
            def describe() -> String { return "hi " + self.name }
        }
        def show<T: Displayable>(x: T) { println(x.describe()) }
        show(Greeter { name: "Aria" })
        """
    )
    assert capsys.readouterr().out == "hi Aria\n"


# -- M6b: Option<T> sugar (.?, ??) ---------------------------------------


def test_optional_chain_on_some_rewraps_result(capsys):
    run(
        """
        class Box { value: Int }
        let b = Some(Box { value: 5 })
        println(b.?value)
        """
    )
    assert capsys.readouterr().out == "Some(5)\n"


def test_optional_chain_on_none_short_circuits(capsys):
    run(
        """
        let b = none
        println(b.?value)
        """
    )
    assert capsys.readouterr().out == "none\n"


def test_optional_chain_on_non_class_option_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="cannot access '.value' on a Int value"):
        run("println(Some(5).?value)")


def test_nil_coalesce_on_some_returns_inner_value(capsys):
    run('println(Some(5) ?? 0)')
    assert capsys.readouterr().out == "5\n"


def test_nil_coalesce_on_none_returns_fallback(capsys):
    run("println(none ?? 0)")
    assert capsys.readouterr().out == "0\n"


def test_optional_chain_method_call_through_some(capsys):
    run(
        """
        class Box {
            value: Int
            def doubled() -> Int { return self.value * 2 }
        }
        let b = Some(Box { value: 5 })
        let m = b.?doubled
        println(m)
        """
    )
    # b.?doubled looks up the bound method (not calling it) and re-wraps
    # it in Some — mirrors how plain .method access without a call also
    # yields a BoundMethod, just Option-wrapped here.
    out = capsys.readouterr().out
    assert out.startswith("Some(")


# -- Phase B prerequisite: file I/O + args -------------------------------


def test_args_defaults_to_empty_array(capsys):
    run("println(args)")
    assert capsys.readouterr().out == "[]\n"


def test_args_reflects_program_args(capsys):
    run_with_args("println(args)", ["alpha", "beta"])
    assert capsys.readouterr().out == '["alpha", "beta"]\n'


def test_write_file_then_read_file_round_trips(capsys, tmp_path):
    path = (tmp_path / "out.txt").as_posix()
    run(
        f"""
        write_file("{path}", "hello from omni")?
        println(read_file("{path}")?)
        """
    )
    assert capsys.readouterr().out == "hello from omni\n"
    assert (tmp_path / "out.txt").read_text() == "hello from omni"


def test_read_file_missing_path_returns_err(capsys, tmp_path):
    missing = (tmp_path / "does_not_exist.txt").as_posix()
    run(f'println(read_file("{missing}"))')
    assert capsys.readouterr().out.startswith("Err(")


# -- M13: enum + match ------------------------------------------------------


def test_enum_construction_and_stringify(capsys):
    run(
        """
        enum Shape { Circle(Float), Square(Float) }
        println(Circle(2.0))
        """
    )
    assert capsys.readouterr().out == "Circle(2.0)\n"


def test_payload_less_variant_stringifies_bare(capsys):
    run(
        """
        enum Direction { North, South }
        println(North)
        """
    )
    assert capsys.readouterr().out == "North\n"


def test_match_dispatches_to_matching_arm_and_binds_payload(capsys):
    run(
        """
        enum Shape { Circle(Float), Square(Float) }
        def area(s: Shape) -> Float {
            match s {
                case Circle(r) => return 3.0 * r * r
                case Square(side) => return side * side
            }
        }
        println(area(Circle(2.0)))
        println(area(Square(3.0)))
        """
    )
    assert capsys.readouterr().out == "12.0\n9.0\n"


def test_match_else_arm_is_the_fallback(capsys):
    run(
        """
        enum Shape { Circle(Float), Square(Float), Triangle(Float, Float) }
        def label(s: Shape) -> String {
            match s {
                case Circle(r) => return "circle"
                else => return "other"
            }
        }
        println(label(Square(1.0)))
        """
    )
    assert capsys.readouterr().out == "other\n"


def test_match_over_option(capsys):
    run(
        """
        let found: Int? = Some(5)
        let missing: Int? = none
        match found {
            case Some(x) => println(x)
            case none => println("nothing")
        }
        match missing {
            case Some(x) => println(x)
            case none => println("nothing")
        }
        """
    )
    assert capsys.readouterr().out == "5\nnothing\n"


def test_match_over_result(capsys):
    run(
        """
        def describe(r: Result<Int, String>) -> String {
            match r {
                case Ok(v) => return "ok: ${v}"
                case Err(e) => return "err: ${e}"
            }
        }
        println(describe(Ok(42)))
        println(describe(Err("bad")))
        """
    )
    assert capsys.readouterr().out == "ok: 42\nerr: bad\n"


def test_recursive_enum_construction_and_matching(capsys):
    run(
        """
        enum Tree { Leaf, Node(Int, Tree, Tree) }
        def total(t: Tree) -> Int {
            match t {
                case Leaf => return 0
                case Node(v, l, r) => return v + total(l) + total(r)
            }
        }
        let t = Node(1, Node(2, Leaf, Leaf), Leaf)
        println(total(t))
        """
    )
    assert capsys.readouterr().out == "3\n"


def test_enum_equality_compares_variant_and_payload(capsys):
    run(
        """
        enum Shape { Circle(Float), Square(Float) }
        println(Circle(2.0) == Circle(2.0))
        println(Circle(2.0) == Circle(3.0))
        println(Circle(2.0) == Square(2.0))
        """
    )
    assert capsys.readouterr().out == "true\nfalse\nfalse\n"


def test_match_arm_bindings_do_not_leak_into_outer_scope(capsys):
    with pytest.raises(OmniRuntimeError, match="undefined variable 'r'"):
        run(
            """
            enum Shape { Circle(Float) }
            match Circle(2.0) {
                case Circle(r) => println(r)
            }
            println(r)
            """
        )


# -- M15: weak / unowned ----------------------------------------------------


def test_weak_field_reads_back_normally_while_target_is_alive(capsys):
    run(
        """
        ref class Node { name: String, weak parent: Node? }
        let root = Node { name: "root", parent: none }
        let leaf = Node { name: "leaf", parent: Some(root) }
        match leaf.parent {
            case Some(p) => println(p.name)
            case none => println("none")
        }
        """
    )
    assert capsys.readouterr().out == "root\n"


def test_weak_field_auto_nils_after_target_deallocates(capsys):
    run(
        """
        ref class Node { name: String, weak parent: Node? }
        var leaf_ref: Node? = none
        def build() {
            let root = Node { name: "root", parent: none }
            let leaf = Node { name: "leaf", parent: Some(root) }
            leaf_ref = Some(leaf)
        }
        build()
        match leaf_ref {
            case Some(leaf) => match leaf.parent {
                case Some(p) => println(p.name)
                case none => println("none")
            }
            case none => println("leaf_ref is none")
        }
        """
    )
    assert capsys.readouterr().out == "none\n"


def test_weak_field_does_not_keep_its_target_alive(capsys):
    # Refcount-observable version of the same behavior, via --trace-arc's
    # underlying mechanism (Interpreter always tracks ARC as of M15).
    interp = Interpreter()
    interp.run_sync(
        parse(
            """
            ref class Node { name: String, weak parent: Node? }
            let root = Node { name: "root", parent: none }
            let leaf = Node { name: "leaf", parent: Some(root) }
            """
        )
    )
    # Both still alive at the program's last statement (bound at top
    # level) — but the weak field never incremented root's refcount, so
    # it should be exactly 1 (from its own `let` binding), not 2.
    assert len(interp.arc.counts_at_exit) == 2
    assert set(interp.arc.counts_at_exit.values()) == {1}
    # And the weak edge is not a cycle, so the program ends clean.
    assert interp.arc.leak_report() == ([], [])


def test_unowned_field_reads_back_normally_while_target_is_alive(capsys):
    run(
        """
        ref class Owner { name: String }
        ref class Badge { unowned owner: Owner }
        let owner = Owner { name: "Aria" }
        let badge = Badge { owner: owner }
        println(badge.owner.name)
        """
    )
    assert capsys.readouterr().out == "Aria\n"


def test_unowned_field_read_after_target_deallocates_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="accessed 'unowned' field 'owner' after its target was already deallocated"):
        run(
            """
            ref class Owner { name: String }
            ref class Badge { unowned owner: Owner }
            var leak: Badge? = none
            def build() {
                let owner = Owner { name: "Aria" }
                leak = Some(Badge { owner: owner })
            }
            build()
            match leak {
                case Some(b) => println(b.owner.name)
                case none => println("none")
            }
            """
        )


# -- M16: exit() -------------------------------------------------------------


def test_exit_raises_exit_signal_with_the_given_code(capsys):
    with pytest.raises(ExitSignal) as exc_info:
        run('println("before")\nexit(3)\nprintln("after")')
    assert exc_info.value.code == 3
    # the statement after exit() never ran
    assert capsys.readouterr().out == "before\n"


def test_exit_propagates_past_nested_function_calls(capsys):
    with pytest.raises(ExitSignal) as exc_info:
        run(
            """
            def inner() { exit(5) }
            def outer() { inner(); println("never") }
            outer()
            """
        )
    assert exc_info.value.code == 5
    assert capsys.readouterr().out == ""


def test_exit_propagates_past_a_loop(capsys):
    with pytest.raises(ExitSignal) as exc_info:
        run(
            """
            for x in [1, 2, 3] {
                println(x)
                if x == 2 { exit(0) }
            }
            println("never")
            """
        )
    assert exc_info.value.code == 0
    assert capsys.readouterr().out == "1\n2\n"


def test_exit_with_non_int_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="'exit' expects an Int exit code, got String"):
        run('exit("nope")')


def test_cli_run_returns_exits_code_as_the_process_exit_code(tmp_path, capsys):
    # cli.py's cmd_run is what actually turns ExitSignal into a real
    # process exit code — the ExitSignal-raises tests above only cover
    # the interpreter layer.
    from omnilang.cli import cmd_run

    path = tmp_path / "prog.om"
    path.write_text('println("before")\nexit(42)\nprintln("after")')
    assert cmd_run(str(path)) == 42
    assert capsys.readouterr().out == "before\n"


def test_sized_int_arithmetic_produces_correct_values(capsys):
    run(
        """
        let a: Int8 = 100
        let b: Int8 = 27
        println(a + b)
        let x: UInt8 = 200
        let y: UInt8 = 55
        println(x + y)
        """
    )
    assert capsys.readouterr().out == "127\n255\n"


def test_sized_int_runtime_arithmetic_overflow_is_not_checked(capsys):
    # M17's documented scope cut: runtime overflow isn't caught (only an
    # out-of-range *literal* is, at compile time) — sized ints are
    # type-erased at runtime, exactly like plain Int, so this just
    # silently produces 300 rather than panicking or wrapping. See
    # spec/03-types-and-inference.md.
    run(
        """
        let x: UInt8 = 200
        let y: UInt8 = 100
        println(x + y)
        """
    )
    assert capsys.readouterr().out == "300\n"


def test_extern_declaration_does_not_prevent_the_rest_of_the_program_running(capsys):
    run('extern def sqrt(x: Float) -> Float from "libm"\nprintln("hello")')
    assert capsys.readouterr().out == "hello\n"


def test_calling_an_extern_function_calls_the_real_c_function(capsys):
    """M38 — the reference interpreter reaches libm through `ctypes`,
    the stdlib's own C ABI. It has to actually *call* it: the native
    backend links the same symbol, and a simulated answer here would be
    a second implementation free to disagree with the real one."""
    run(
        """
        extern def sqrt(x: Float) -> Float from "libm"
        extern def pow(base: Float, exponent: Float) -> Float from "libm"
        println(sqrt(16.0))
        println(pow(2.0, 10.0))
        """
    )
    assert capsys.readouterr().out == "4.0\n1024.0\n"


def test_an_extern_symbol_that_does_not_exist_fails_at_the_declaration(capsys):
    """Where a compiled binary fails — at link time, before the program
    prints anything — rather than on the first call."""
    with pytest.raises(OmniRuntimeError, match="was not found"):
        run(
            """
            println("before")
            extern def omni_no_such_symbol(x: Int) -> Int from "libc"
            """
        )


def _refuse(source: str, fragment: str) -> None:
    from omnilang.cli import _parse
    from omnilang.errors import OmniTypeError
    from omnilang.infer import TypeChecker

    program, positions = _parse(source, pathlib.Path("t.om"))
    with pytest.raises(OmniTypeError, match=fragment):
        TypeChecker().check_program(program, positions, source)


def test_a_type_that_cannot_cross_the_ffi_boundary_is_refused(capsys):
    """The FFI's whole safety story: Omni has no `unsafe`, so a type
    whose layout or ownership a C function could violate is refused at
    the declaration instead of trusted at the call."""
    _refuse(
        'extern def sum(xs: Array<Int>) -> Int from "libc"',
        "can't cross the FFI boundary",
    )


def test_a_string_argument_crosses_but_a_string_return_does_not(capsys):
    """ADR #55. An Omni String *is* a NUL-terminated `i8*` with no
    interior NUL, so as an argument it is already a `const char*` and
    nothing transfers. A returned `char*` carries no ownership the C
    signature can express — `strdup` expects the caller to free it and
    `getenv` crashes if you do — so it is refused."""
    run('extern def strlen(s: String) -> Int from "libc"\nprintln(strlen("hello"))')
    assert capsys.readouterr().out == "5\n"

    _refuse(
        'extern def getenv(name: String) -> String from "libc"',
        "can't be returned across the FFI boundary",
    )


def test_an_out_of_range_argument_is_refused_rather_than_truncated(capsys):
    with pytest.raises(OmniRuntimeError, match="doesn't fit in Int32"):
        run(
            """
            extern def abs(x: Int32) -> Int32 from "libc"
            println(abs(0 - 5000000000))
            """
        )


def test_cli_run_exit_from_spawned_async_task_still_propagates(tmp_path, capsys):
    from omnilang.cli import cmd_run

    path = tmp_path / "prog.om"
    path.write_text(
        """
        async def worker() -> Int {
            exit(9)
            return 0
        }
        async def main_task() -> Int {
            let t = spawn worker()
            return await t
        }
        println(main_task())
        """
    )
    assert cmd_run(str(path)) == 9


# -- and/or/in: additive syntax (docs/decisions.md ADR) -------------------


def test_and_or_produce_identical_results_to_symbol_forms(capsys):
    run("println(true and false)\nprintln(true && false)")
    a, b = capsys.readouterr().out.splitlines()
    assert a == b == "false"


def test_and_or_short_circuit_like_the_symbol_forms(capsys):
    # A right-hand side that would error if evaluated must not run when
    # the left side already determines the result.
    run(
        """
        def boom() -> Bool {
            panic("should not run")
        }
        println(false and boom())
        println(true or boom())
        """
    )
    assert capsys.readouterr().out == "false\ntrue\n"


def test_in_against_array(capsys):
    run("let numbers = [1, 2, 3]\nprintln(2 in numbers)\nprintln(5 in numbers)")
    assert capsys.readouterr().out == "true\nfalse\n"


def test_in_against_array_uses_equals_not_raw_python_equality(capsys):
    # True == 1 in raw Python — _equals (and therefore `in`) must not
    # conflate them, the same guarantee `==` already has.
    run(
        """
        def check(nums: Any, x: Any) -> Bool {
            return x in nums
        }
        println(check([0, 1, 2], true))
        """
    )
    assert capsys.readouterr().out == "false\n"


def test_in_against_map_tests_keys(capsys):
    run('let m = {"a": 1, "b": 2}\nprintln("a" in m)\nprintln("z" in m)')
    assert capsys.readouterr().out == "true\nfalse\n"


def test_in_against_string_tests_substring(capsys):
    run('println("ell" in "hello")\nprintln("xyz" in "hello")')
    assert capsys.readouterr().out == "true\nfalse\n"


def test_in_against_unsupported_right_side_is_a_runtime_error():
    with pytest.raises(OmniRuntimeError, match="'in' expects an Array, Map, or String"):
        run("let x: Any = 5\nlet y: Any = 1\nprintln(y in x)")


# -- M22: real encapsulation, __init__ constructors, nested classes -------


def test_init_constructor_runs_end_to_end(capsys):
    run("""
    class Player {
        private name: String
        private health: Int
        def __init__(name: String, health: Int) {
            self.name = name
            self.health = health
        }
        def show() {
            println(self.name)
            println(self.health)
        }
        def takeDamage(amount: Int) {
            self.health = self.health - amount
        }
    }
    let p = Player("Aria", 100)
    p.show()
    p.takeDamage(25)
    p.show()
    """)
    assert capsys.readouterr().out == "Aria\n100\nAria\n75\n"


def test_trait_private_helper_runs_end_to_end(capsys):
    run("""
    trait Greeter {
        private def helper() -> String { return "hi" }
        def greet() -> String { return self.helper() }
    }
    class Person: Greeter {
        name: String
    }
    let p = Person { name: "A" }
    println(p.greet())
    """)
    assert capsys.readouterr().out == "hi\n"


def test_nested_class_used_inside_its_enclosing_function(capsys):
    run("""
    def make() -> Int {
        class Box {
            value: Int
        }
        let b = Box { value: 42 }
        return b.value
    }
    println(make())
    """)
    assert capsys.readouterr().out == "42\n"


def test_class_with_no_private_fields_is_unaffected_by_m22(capsys):
    # Default/public behavior is completely unchanged -- no __init__, no
    # private fields, literal construction and external field mutation
    # both still work exactly as before M22.
    run("""
    class Player {
        name: String
        health: Int
    }
    var p = Player { name: "Aria", health: 100 }
    p.health = p.health - 25
    println(p.health)
    """)
    assert capsys.readouterr().out == "75\n"


# -- deep recursion (found while stress-testing) --------------------------


def test_moderate_deep_recursion_succeeds_via_cli_run(tmp_path, capsys):
    # Found by stress testing: an ordinary (not pathological) ~2000-deep
    # recursive function used to leak a raw RecursionError straight out
    # of `omni run` -- measured empirically that this needs ~40000 real
    # Python stack frames (the tree-walking interpreter passes through
    # many nested Python calls per single Omni-level recursive step).
    from omnilang.cli import cmd_run

    path = tmp_path / "prog.om"
    path.write_text(
        """
        def sum_to(n: Int) -> Int {
            if n <= 0 { return 0 }
            return n + sum_to(n - 1)
        }
        println(sum_to(2000))
        """
    )
    assert cmd_run(str(path)) == 0
    assert capsys.readouterr().out == "2001000\n"


def test_pathologically_deep_recursion_fails_cleanly_via_cli_run(tmp_path, capsys):
    # Genuinely runaway recursion must still fail -- but cleanly (a typed
    # error message), not a raw Python traceback.
    from omnilang.cli import cmd_run

    path = tmp_path / "prog.om"
    path.write_text(
        """
        def sum_to(n: Int) -> Int {
            if n <= 0 { return 0 }
            return n + sum_to(n - 1)
        }
        println(sum_to(500000))
        """
    )
    assert cmd_run(str(path)) == 1
    assert "recursed too deeply" in capsys.readouterr().err


def test_pathologically_deep_recursion_inside_async_fails_cleanly(tmp_path, capsys):
    # Same check through the BaseExceptionGroup path (async/spawn wraps
    # exceptions escaping a task scope) -- see _unwrap_exception_group.
    from omnilang.cli import cmd_run

    path = tmp_path / "prog.om"
    path.write_text(
        """
        async def sum_to(n: Int) -> Int {
            if n <= 0 { return 0 }
            return n + await sum_to(n - 1)
        }
        async def main_task() -> Int {
            return await sum_to(500000)
        }
        println(main_task())
        """
    )
    assert cmd_run(str(path)) == 1
    assert "recursed too deeply" in capsys.readouterr().err


# -- file I/O carries bytes, not text ------------------------------------
#
# Found by running `compiler/bootstrap.sh` — Phase B's self-hosting
# fixed-point proof — which could not complete at all. `omnic` reads its
# own source, slices it bytewise (`s[i]` indexes bytes, spec/09), and
# writes the result with `write_file`; a slice that cut a multi-byte
# character in half holds surrogate escapes, and Python's text layer
# refuses to encode those. The native `write_file` is a `write(2)` of the
# String's bytes and never had the problem, so this was a divergence
# between the two runtimes of exactly the `len("Ω")` kind (ADR #43).


def test_write_file_carries_bytes_that_are_not_valid_utf8(tmp_path, capsys):
    """The crash that stopped the self-hosting proof.

    `substring(text, 1, ...)` cuts the two-byte `Ω` in half, which is
    what the native backend does to any multi-byte character because
    bytes are what it has. The resulting String is not valid UTF-8, and
    writing it has to work anyway.
    """
    target = tmp_path / "halved.bin"
    source = f'''
let text = "Ω ohms"
let half = substring(text, 1, len(text))
match write_file("{target.as_posix()}", half) {{
    case Ok(_) => println("wrote ${{len(half)}}")
    case Err(e) => println("failed: ${{e}}")
}}
'''
    run(source)
    assert capsys.readouterr().out == "wrote 6\n"
    # The bytes on disk are the String's bytes: the second byte of `Ω`
    # (0xA9) followed by " ohms". Six bytes, not the seven `Ω ohms` has
    # — which is the point: `substring` cut a character in half.
    assert target.read_bytes() == b"\xa9 ohms"


def test_read_file_accepts_a_file_that_is_not_valid_utf8(tmp_path, capsys):
    """The other half of the same divergence.

    A compiled binary's `read_file` is a `read(2)` into an `i8*`, so it
    reads any file at all. The text layer raised an uncaught
    `UnicodeDecodeError` rather than returning an `Err` or the bytes —
    so a program that worked compiled crashed under `omni run`.
    """
    target = tmp_path / "raw.bin"
    target.write_bytes(b"\xff\xfe ohms")
    source = f'''
match read_file("{target.as_posix()}") {{
    case Ok(text) => println("read ${{len(text)}}")
    case Err(e) => println("failed: ${{e}}")
}}
'''
    run(source)
    assert capsys.readouterr().out == "read 7\n"


def test_a_byte_sliced_string_survives_a_file_round_trip(tmp_path, capsys):
    target = tmp_path / "trip.bin"
    source = f'''
let text = "Ω — ohms"
let half = substring(text, 1, len(text))
match write_file("{target.as_posix()}", half) {{
    case Ok(_) => match read_file("{target.as_posix()}") {{
        case Ok(back) => println("${{len(back)}} ${{back == half}}")
        case Err(e) => println("read failed: ${{e}}")
    }}
    case Err(e) => println("write failed: ${{e}}")
}}
'''
    run(source)
    assert capsys.readouterr().out == "10 true\n"
