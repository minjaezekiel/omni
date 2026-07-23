import pytest

from omnilang.errors import OmniRuntimeError
from omnilang.interpreter import Interpreter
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
    assert capsys.readouterr().out == "5.0\nOk(5.0)\n"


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
    path = str(tmp_path / "out.txt")
    run(
        f"""
        write_file("{path}", "hello from omni")?
        println(read_file("{path}")?)
        """
    )
    assert capsys.readouterr().out == "hello from omni\n"
    assert (tmp_path / "out.txt").read_text() == "hello from omni"


def test_read_file_missing_path_returns_err(capsys, tmp_path):
    missing = str(tmp_path / "does_not_exist.txt")
    run(f'println(read_file("{missing}"))')
    assert capsys.readouterr().out.startswith("Err(")
