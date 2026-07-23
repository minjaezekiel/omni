import pytest

from omnilang.ast_nodes import (
    ArrayLiteral,
    AssignExpr,
    AwaitExpr,
    BinaryExpr,
    Block,
    BoolLiteral,
    BreakStmt,
    CallExpr,
    ContinueStmt,
    ExprStmt,
    ForStmt,
    FunctionDecl,
    Identifier,
    IfStmt,
    IndexExpr,
    IntLiteral,
    InterpolatedStringExpr,
    LetStmt,
    MapLiteral,
    MemberExpr,
    NilCoalesceExpr,
    OptionalChainExpr,
    Param,
    RangeExpr,
    ReturnStmt,
    StringLiteral,
    ClassDecl,
    ClassField,
    ClassLiteral,
    SpawnExpr,
    TraitDecl,
    TryExpr,
    TypeExpr,
    TypeParam,
    UnaryExpr,
    VarStmt,
    WhileStmt,
)
from omnilang.errors import ParseError
from omnilang.parser import Parser, parse
from omnilang.lexer import tokenize


def test_let_with_inferred_type():
    program = parse("let x = 42")
    assert program.statements == (LetStmt("x", None, IntLiteral(42)),)


def test_let_with_explicit_type():
    program = parse("let x: Int = 42")
    assert program.statements == (LetStmt("x", TypeExpr("Int"), IntLiteral(42)),)


def test_var_declaration():
    program = parse("var name = \"hi\"")
    assert program.statements == (VarStmt("name", None, StringLiteral("hi")),)


def test_semicolons_are_optional():
    program = parse("let x = 1;\nlet y = 2")
    assert len(program.statements) == 2


def test_binary_precedence_mul_before_add():
    program = parse("let x = 1 + 2 * 3")
    expected = BinaryExpr("+", IntLiteral(1), BinaryExpr("*", IntLiteral(2), IntLiteral(3)))
    assert program.statements[0].value == expected


def test_comparison_and_logic_precedence():
    program = parse("let ok = 1 < 2 && 3 > 2")
    stmt = program.statements[0]
    assert isinstance(stmt.value, BinaryExpr) and stmt.value.op == "&&"
    assert stmt.value.left == BinaryExpr("<", IntLiteral(1), IntLiteral(2))
    assert stmt.value.right == BinaryExpr(">", IntLiteral(3), IntLiteral(2))


def test_unary_not_and_negation():
    program = parse("let a = !true\nlet b = -5")
    assert program.statements[0].value == UnaryExpr("!", BoolLiteral(True))
    assert program.statements[1].value == UnaryExpr("-", IntLiteral(5))


def test_grouping_overrides_precedence():
    program = parse("let x = (1 + 2) * 3")
    expected = BinaryExpr("*", BinaryExpr("+", IntLiteral(1), IntLiteral(2)), IntLiteral(3))
    assert program.statements[0].value == expected


def test_assignment_expression():
    program = parse("x = 5")
    assert program.statements == (ExprStmt(AssignExpr(Identifier("x"), IntLiteral(5))),)


def test_call_expression_with_arguments():
    program = parse("print(1, \"hi\")")
    stmt = program.statements[0]
    assert stmt == ExprStmt(CallExpr(Identifier("print"), (IntLiteral(1), StringLiteral("hi"))))


def test_function_decl_with_params_and_return_type():
    program = parse("def add(a: Int, b: Int) -> Int { return a + b }")
    fn = program.statements[0]
    assert isinstance(fn, FunctionDecl)
    assert fn.name == "add"
    assert fn.params == (Param("a", TypeExpr("Int")), Param("b", TypeExpr("Int")))
    assert fn.return_type == TypeExpr("Int")
    assert fn.body == Block((ReturnStmt(BinaryExpr("+", Identifier("a"), Identifier("b"))),))


def test_function_decl_no_return_type_untyped_params():
    program = parse("def greet(name) { return name }")
    fn = program.statements[0]
    assert fn.params == (Param("name", None),)
    assert fn.return_type is None


def test_if_else_chain():
    program = parse("""
    if x < 0 {
        return 1
    } else if x == 0 {
        return 2
    } else {
        return 3
    }
    """)
    stmt = program.statements[0]
    assert isinstance(stmt, IfStmt)
    assert isinstance(stmt.else_block, IfStmt)
    assert isinstance(stmt.else_block.else_block, Block)


def test_nested_blocks():
    program = parse("def f() { { let x = 1 } }")
    fn = program.statements[0]
    inner = fn.body.statements[0]
    assert isinstance(inner, Block)
    assert inner.statements == (LetStmt("x", None, IntLiteral(1)),)


def test_class_decl_fields_and_methods_parse():
    program = parse("""
    class Player: PlayerActions {
        name: String,
        health: Int
        def move() {}
    }
    """)
    decl = program.statements[0]
    assert decl == ClassDecl(
        "Player",
        "PlayerActions",
        (ClassField("name", TypeExpr("String")), ClassField("health", TypeExpr("Int"))),
        (FunctionDecl("move", (), None, Block(())),),
    )


def test_trait_decl_with_default_methods():
    program = parse("""
    trait PlayerActions {
        def move() {}
        def jump() {}
    }
    """)
    decl = program.statements[0]
    assert decl == TraitDecl(
        "PlayerActions",
        (
            FunctionDecl("move", (), None, Block(())),
            FunctionDecl("jump", (), None, Block(())),
        ),
    )


def test_array_literal():
    program = parse("let xs = [1, 2, 3]")
    assert program.statements[0].value == ArrayLiteral((IntLiteral(1), IntLiteral(2), IntLiteral(3)))


def test_empty_array_literal():
    program = parse("let xs = []")
    assert program.statements[0].value == ArrayLiteral(())


def test_map_literal():
    program = parse('let m = {"a": 1, "b": 2}')
    assert program.statements[0].value == MapLiteral(
        ((StringLiteral("a"), IntLiteral(1)), (StringLiteral("b"), IntLiteral(2)))
    )


def test_index_expression():
    program = parse("let x = xs[0]")
    assert program.statements[0].value == IndexExpr(Identifier("xs"), IntLiteral(0))


def test_index_assignment():
    program = parse("xs[0] = 5")
    stmt = program.statements[0]
    assert stmt == ExprStmt(AssignExpr(IndexExpr(Identifier("xs"), IntLiteral(0)), IntLiteral(5)))


def test_compound_assignment_desugars_to_binary():
    program = parse("x += 1")
    stmt = program.statements[0]
    assert stmt == ExprStmt(AssignExpr(Identifier("x"), BinaryExpr("+", Identifier("x"), IntLiteral(1))))


def test_while_loop():
    program = parse("while x < 10 { x = x + 1 }")
    stmt = program.statements[0]
    assert isinstance(stmt, WhileStmt)
    assert stmt.condition == BinaryExpr("<", Identifier("x"), IntLiteral(10))


def test_for_loop_over_range():
    program = parse("for i in 0..10 { print(i) }")
    stmt = program.statements[0]
    assert isinstance(stmt, ForStmt)
    assert stmt.var_name == "i"
    assert stmt.iterable == RangeExpr(IntLiteral(0), IntLiteral(10))


def test_for_loop_over_array_identifier():
    program = parse("for item in items { print(item) }")
    stmt = program.statements[0]
    assert stmt.iterable == Identifier("items")


def test_break_and_continue():
    program = parse("while true { break }\nwhile true { continue }")
    assert isinstance(program.statements[0].body.statements[0], BreakStmt)
    assert isinstance(program.statements[1].body.statements[0], ContinueStmt)


def test_class_literal():
    program = parse('let p = Point { x: 1, y: 2 }')
    assert program.statements[0].value == ClassLiteral(
        "Point", (("x", IntLiteral(1)), ("y", IntLiteral(2)))
    )


def test_empty_class_literal():
    program = parse("let p = Empty {}")
    assert program.statements[0].value == ClassLiteral("Empty", ())


def test_member_access():
    program = parse("let x = p.name")
    assert program.statements[0].value == MemberExpr(Identifier("p"), "name")


def test_method_call():
    program = parse("p.move(1, 2)")
    stmt = program.statements[0]
    assert stmt == ExprStmt(CallExpr(MemberExpr(Identifier("p"), "move"), (IntLiteral(1), IntLiteral(2))))


def test_field_assignment():
    program = parse("p.name = \"new\"")
    stmt = program.statements[0]
    assert stmt == ExprStmt(AssignExpr(MemberExpr(Identifier("p"), "name"), StringLiteral("new")))


def test_if_condition_is_not_swallowed_by_class_literal():
    # `if x { ... }` must parse as condition `x` + block, not `x { ... }` as a class literal.
    program = parse('if x { print("yes") }')
    stmt = program.statements[0]
    assert isinstance(stmt, IfStmt)
    assert stmt.condition == Identifier("x")
    assert stmt.then_block.statements == (ExprStmt(CallExpr(Identifier("print"), (StringLiteral("yes"),))),)


def test_class_literal_allowed_inside_parens_in_condition():
    program = parse('if (Point { x: 1, y: 2 }).x > 0 { print("yes") }')
    stmt = program.statements[0]
    assert isinstance(stmt, IfStmt)
    assert stmt.condition == BinaryExpr(
        ">",
        MemberExpr(ClassLiteral("Point", (("x", IntLiteral(1)), ("y", IntLiteral(2)))), "x"),
        IntLiteral(0),
    )


def test_class_decl_with_trait_conformance_parses():
    program = parse("""
    class Player: PlayerActions {
        name: String
        def move() { return 1 }
    }
    """)
    decl = program.statements[0]
    assert decl.trait_name == "PlayerActions"


def test_try_operator_on_call():
    program = parse("let x = foo()?")
    assert program.statements[0].value == TryExpr(CallExpr(Identifier("foo"), ()))


def test_try_operator_chains_with_member_access():
    program = parse("let x = foo()?.bar")
    assert program.statements[0].value == MemberExpr(TryExpr(CallExpr(Identifier("foo"), ())), "bar")


def test_compute_modifier_is_recorded_on_function_decl():
    program = parse("compute(pure) def total(items: Int) -> Int { return items }")
    fn = program.statements[0]
    assert isinstance(fn, FunctionDecl)
    assert fn.compute == "pure"


def test_function_without_compute_modifier_defaults_to_none():
    program = parse("def f() { return 1 }")
    assert program.statements[0].compute is None


def test_compute_modifier_on_a_method():
    program = parse("""
    class Calc {
        compute(pure) def square(n: Int) -> Int { return n * n }
    }
    """)
    method = program.statements[0].methods[0]
    assert method.compute == "pure"


def test_unknown_compute_modifier_raises_parse_error():
    with pytest.raises(ParseError, match="unknown compute intent 'wat'"):
        parse("compute(wat) def f() { return 1 }")


def test_missing_closing_brace_raises_parse_error():
    with pytest.raises(ParseError):
        parse("def f() { return 1")


def test_invalid_assignment_target_raises_parse_error():
    with pytest.raises(ParseError):
        parse("1 = 2")


def test_async_modifier_is_recorded_on_function_decl():
    program = parse("async def fetch() -> Int { return 1 }")
    fn = program.statements[0]
    assert isinstance(fn, FunctionDecl)
    assert fn.is_async is True


def test_function_without_async_defaults_to_false():
    program = parse("def f() { return 1 }")
    assert program.statements[0].is_async is False


def test_async_follows_compute_modifier():
    program = parse("compute(pure) async def f() { return 1 }")
    fn = program.statements[0]
    assert fn.compute == "pure"
    assert fn.is_async is True


def test_async_modifier_on_a_method():
    program = parse("""
    class Calc {
        async def square(n: Int) -> Int { return n * n }
    }
    """)
    method = program.statements[0].methods[0]
    assert method.is_async is True


def test_await_expression():
    program = parse("let x = await foo()")
    assert program.statements[0].value == AwaitExpr(CallExpr(Identifier("foo"), ()))


def test_spawn_expression():
    program = parse("let x = spawn foo()")
    assert program.statements[0].value == SpawnExpr(CallExpr(Identifier("foo"), ()))


def test_await_binds_tighter_than_binary_plus():
    program = parse("let x = await a + await b")
    assert program.statements[0].value == BinaryExpr(
        "+", AwaitExpr(Identifier("a")), AwaitExpr(Identifier("b"))
    )


def test_plain_string_still_parses_as_string_literal():
    program = parse('let x = "no interpolation"')
    assert program.statements[0].value == StringLiteral("no interpolation")


def test_interpolated_string_parses_alternating_parts():
    program = parse('let x = "hi ${1 + 2} there"')
    assert program.statements[0].value == InterpolatedStringExpr((
        StringLiteral("hi "),
        BinaryExpr("+", IntLiteral(1), IntLiteral(2)),
        StringLiteral(" there"),
    ))


def test_interpolated_string_with_multiple_interpolations():
    program = parse('let x = "${a}-${b}"')
    assert program.statements[0].value == InterpolatedStringExpr((
        StringLiteral(""),
        Identifier("a"),
        StringLiteral("-"),
        Identifier("b"),
        StringLiteral(""),
    ))


def test_generic_function_type_params():
    program = parse("def identity<T>(x: T) -> T { return x }")
    fn = program.statements[0]
    assert fn.type_params == (TypeParam("T", None),)


def test_generic_function_type_param_with_bound():
    program = parse("def show<T: Displayable>(x: T) { }")
    fn = program.statements[0]
    assert fn.type_params == (TypeParam("T", "Displayable"),)


def test_generic_function_multiple_type_params():
    program = parse("def pair<T, U>(a: T, b: U) { }")
    fn = program.statements[0]
    assert fn.type_params == (TypeParam("T", None), TypeParam("U", None))


def test_non_generic_function_has_empty_type_params():
    program = parse("def f() { }")
    assert program.statements[0].type_params == ()


def test_generic_class_type_params():
    program = parse("class Box<T> { value: T }")
    cls = program.statements[0]
    assert cls.type_params == (TypeParam("T", None),)
    assert cls.fields[0].type_annotation == TypeExpr("T")


def test_generic_class_type_params_before_trait_conformance():
    program = parse("class Box<T>: Container { value: T }")
    cls = program.statements[0]
    assert cls.type_params == (TypeParam("T", None),)
    assert cls.trait_name == "Container"


def test_generic_type_annotation_with_args():
    program = parse("let b: Box<Int> = x")
    assert program.statements[0].type_annotation == TypeExpr("Box", (TypeExpr("Int"),))


def test_optional_type_annotation_desugars_to_option():
    program = parse("let x: Int? = none")
    assert program.statements[0].type_annotation == TypeExpr("Option", (TypeExpr("Int"),))


def test_optional_type_annotation_on_generic_arg():
    program = parse("let b: Box<Int?> = x")
    assert program.statements[0].type_annotation == TypeExpr(
        "Box", (TypeExpr("Option", (TypeExpr("Int"),)),)
    )


def test_optional_chain_expression():
    program = parse("let y = a.?b")
    assert program.statements[0].value == OptionalChainExpr(Identifier("a"), "b")


def test_nil_coalesce_expression():
    program = parse("let z = a ?? b")
    assert program.statements[0].value == NilCoalesceExpr(Identifier("a"), Identifier("b"))


def test_try_operator_then_member_access_still_parses_as_member_of_try():
    # Regression guard: '?' (try) followed by '.' (member access) must
    # keep meaning "unwrap then dot-access" — NOT get swallowed as
    # optional chaining, which is spelled '.?' specifically to avoid this
    # collision. See spec/03-types-and-inference.md.
    program = parse("let x = foo()?.bar")
    assert program.statements[0].value == MemberExpr(TryExpr(CallExpr(Identifier("foo"), ())), "bar")


def test_nil_coalesce_binds_looser_than_logic_or():
    program = parse("let z = a || b ?? c")
    assert program.statements[0].value == NilCoalesceExpr(
        BinaryExpr("||", Identifier("a"), Identifier("b")), Identifier("c")
    )


# -- Phase B discovery: trailing commas were rejected everywhere ----------


def test_trailing_comma_in_array_literal():
    program = parse("let x = [1, 2, 3,]")
    assert program.statements[0].value == ArrayLiteral((IntLiteral(1), IntLiteral(2), IntLiteral(3)))


def test_trailing_comma_in_map_literal():
    program = parse('let x = {"a": 1,}')
    assert program.statements[0].value == MapLiteral(((StringLiteral("a"), IntLiteral(1)),))


def test_trailing_comma_in_class_literal():
    program = parse("let x = Box { value: 1, }")
    assert program.statements[0].value == ClassLiteral("Box", (("value", IntLiteral(1)),))


def test_trailing_comma_in_function_params():
    program = parse("def f(a: Int, b: Int,) { }")
    assert program.statements[0].params == (Param("a", TypeExpr("Int")), Param("b", TypeExpr("Int")))


def test_trailing_comma_in_call_args():
    program = parse("let x = f(1, 2,)")
    assert program.statements[0].value == CallExpr(Identifier("f"), (IntLiteral(1), IntLiteral(2)))


def test_trailing_comma_in_type_param_list():
    program = parse("def f<T,>(x: T) { }")
    assert program.statements[0].type_params == (TypeParam("T", None),)


def test_trailing_comma_in_generic_type_args():
    program = parse("let x: Map<String, Int,> = y")
    assert program.statements[0].type_annotation == TypeExpr("Map", (TypeExpr("String"), TypeExpr("Int")))


# -- Phase B prerequisite: `import "./other.om"` textual include ----------


def _parse_file(path):
    source = path.read_text()
    return Parser(tokenize(source), source, file_path=path).parse_program()


def test_import_splices_in_the_target_files_declarations(tmp_path):
    (tmp_path / "helper.om").write_text("def double(x: Int) -> Int { return x * 2 }\nlet GREETING = 1")
    main = tmp_path / "main.om"
    main.write_text('import "./helper.om"\nprintln(double(1))')
    program = _parse_file(main)
    names = [getattr(s, "name", None) for s in program.statements]
    assert "double" in names
    assert "GREETING" in names
    # the import itself never appears in the resulting AST
    assert len(program.statements) == 3  # double, GREETING, println(...)


def test_diamond_import_is_deduped(tmp_path):
    (tmp_path / "helper.om").write_text("def double(x: Int) -> Int { return x * 2 }")
    (tmp_path / "a.om").write_text('import "./helper.om"\ndef a_fn() -> Int { return double(1) }')
    (tmp_path / "b.om").write_text('import "./helper.om"\ndef b_fn() -> Int { return double(2) }')
    main = tmp_path / "main.om"
    main.write_text('import "./a.om"\nimport "./b.om"\nprintln(1)')
    program = _parse_file(main)
    names = [getattr(s, "name", None) for s in program.statements]
    assert names.count("double") == 1  # not duplicated despite two import paths reaching it


def test_import_of_missing_file_is_a_parse_error(tmp_path):
    main = tmp_path / "main.om"
    main.write_text('import "./nope.om"')
    with pytest.raises(ParseError, match="cannot import"):
        _parse_file(main)


def test_import_without_a_file_path_is_a_parse_error():
    with pytest.raises(ParseError, match="'import' can only be used when parsing from a real file"):
        parse('import "./x.om"')
