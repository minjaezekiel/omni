from pathlib import Path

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
    ElsePattern,
    EnumDecl,
    EnumVariant,
    ExprStmt,
    ExternFunctionDecl,
    ForStmt,
    FunctionDecl,
    FunctionTypeExpr,
    Identifier,
    IfStmt,
    IndexExpr,
    IntLiteral,
    InterpolatedStringExpr,
    LetStmt,
    MapLiteral,
    MatchArm,
    MatchStmt,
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
    VariantPattern,
    WhileStmt,
)
from omnilang.errors import OmniError, ParseError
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


def test_and_or_keywords_produce_the_same_ast_as_symbols():
    assert parse("let ok = true and false").statements[0].value == parse(
        "let ok = true && false"
    ).statements[0].value
    assert parse("let ok = true or false").statements[0].value == parse(
        "let ok = true || false"
    ).statements[0].value


def test_in_membership_operator_produces_a_binary_expr():
    program = parse("let ok = 5 in numbers")
    stmt = program.statements[0]
    assert stmt.value == BinaryExpr("in", IntLiteral(5), Identifier("numbers"))


def test_in_shares_precedence_with_comparisons():
    # `1 < 2 and 3 in numbers` should group as (1 < 2) and (3 in numbers),
    # matching Python's own grouping of `in` alongside comparisons.
    program = parse("let ok = 1 < 2 and 3 in numbers")
    value = program.statements[0].value
    assert value.op == "&&"
    assert value.left == BinaryExpr("<", IntLiteral(1), IntLiteral(2))
    assert value.right == BinaryExpr("in", IntLiteral(3), Identifier("numbers"))


def test_for_loop_in_is_unaffected_by_the_new_membership_operator():
    # The for-loop's own `in` is consumed directly by _for_statement(),
    # a separate grammatical position from expression-level `in` — this
    # is the direct regression check that the two don't conflict.
    program = parse("for x in numbers { print(x) }")
    stmt = program.statements[0]
    assert isinstance(stmt, ForStmt)
    assert stmt.var_name == "x"
    assert stmt.iterable == Identifier("numbers")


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


# -- M22: real encapsulation (private fields/methods) --------------------


def test_private_field_is_recorded_on_class_field():
    program = parse("class Player { private health: Int\nname: String }")
    decl = program.statements[0]
    fields = {f.name: f for f in decl.fields}
    assert fields["health"].private is True
    assert fields["name"].private is False


def test_private_combines_with_weak():
    program = parse("class Node { private weak parent: Node? }")
    field = program.statements[0].fields[0]
    assert field.private is True
    assert field.weak is True


def test_private_method_is_recorded_on_class_method():
    program = parse("class Player { private def secret() -> Int { return 1 } }")
    method = program.statements[0].methods[0]
    assert isinstance(method, FunctionDecl)
    assert method.private is True


def test_public_method_defaults_to_not_private():
    program = parse("class Player { def show() { } }")
    method = program.statements[0].methods[0]
    assert method.private is False


def test_private_method_inside_a_trait_is_recorded():
    program = parse("trait Helper { private def util() -> Int { return 1 } }")
    method = program.statements[0].methods[0]
    assert isinstance(method, FunctionDecl)
    assert method.private is True


# -- function-type annotations (found missing during stress testing) -----


def test_function_type_annotation_on_a_parameter():
    program = parse("def apply(f: (Int) -> Int, x: Int) -> Int { return f(x) }")
    param = program.statements[0].params[0]
    assert param.type_annotation == FunctionTypeExpr((TypeExpr("Int"),), TypeExpr("Int"))


def test_function_type_annotation_with_no_parameters():
    program = parse("def call(f: () -> Bool) -> Bool { return f() }")
    param = program.statements[0].params[0]
    assert param.type_annotation == FunctionTypeExpr((), TypeExpr("Bool"))


def test_function_type_annotation_with_multiple_parameters():
    program = parse("def combine(f: (Int, Int) -> Int) -> Int { return f(1, 2) }")
    param = program.statements[0].params[0]
    assert param.type_annotation == FunctionTypeExpr((TypeExpr("Int"), TypeExpr("Int")), TypeExpr("Int"))


def test_private_on_a_top_level_function_is_a_parse_error():
    # `private` only makes sense on a field/method declared directly
    # inside a class/trait body — there's no enclosing class/trait for a
    # top-level function to be private *to*.
    with pytest.raises(ParseError):
        parse("private def f() { }")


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
    # Spliced, and module-qualified: `helper.om` is not the entry module,
    # so its declarations carry its prefix. `main.om` reaches them
    # because it imported the file, under the names it was written with.
    assert "helper::double" in names
    assert "helper::GREETING" in names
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
    assert names.count("helper::double") == 1  # not duplicated despite two import paths reaching it


def test_import_of_missing_file_is_a_parse_error(tmp_path):
    main = tmp_path / "main.om"
    main.write_text('import "./nope.om"')
    with pytest.raises(ParseError, match="cannot import"):
        _parse_file(main)


def test_import_without_a_file_path_is_a_parse_error():
    with pytest.raises(ParseError, match="'import' can only be used when parsing from a real file"):
        parse('import "./x.om"')


# -- M13: enum + match ----------------------------------------------------


def test_enum_decl_with_payload_and_payload_less_variants():
    program = parse(
        """
        enum Shape {
            Circle(Float),
            Triangle(Float, Float),
            Empty,
        }
        """
    )
    assert program.statements == (
        EnumDecl(
            "Shape",
            (
                EnumVariant("Circle", (TypeExpr("Float"),)),
                EnumVariant("Triangle", (TypeExpr("Float"), TypeExpr("Float"))),
                EnumVariant("Empty", ()),
            ),
        ),
    )


def test_enum_decl_allows_trailing_commas():
    program = parse("enum Color { Red, Green, Blue, }")
    assert len(program.statements[0].variants) == 3


def test_match_statement_with_case_and_else_arms():
    program = parse(
        """
        match s {
            case Circle(r) => return r
            case Empty => return 0
            else => return -1
        }
        """
    )
    stmt = program.statements[0]
    assert isinstance(stmt, MatchStmt)
    assert stmt.subject == Identifier("s")
    assert stmt.arms == (
        MatchArm(VariantPattern("Circle", ("r",)), ReturnStmt(Identifier("r"))),
        MatchArm(VariantPattern("Empty", ()), ReturnStmt(IntLiteral(0))),
        MatchArm(ElsePattern(), ReturnStmt(UnaryExpr("-", IntLiteral(1)))),
    )


def test_match_arm_body_can_be_a_block_with_multiple_statements():
    program = parse(
        """
        match s {
            case Circle(r) => {
                print(r)
                return r
            }
        }
        """
    )
    body = program.statements[0].arms[0].body
    assert isinstance(body, Block)
    assert len(body.statements) == 2


def test_match_arm_pattern_allows_trailing_comma_in_bindings():
    program = parse("match t { case Node(a, b,) => return a }")
    assert program.statements[0].arms[0].pattern == VariantPattern("Node", ("a", "b"))


def test_match_arm_requires_case_or_else():
    with pytest.raises(ParseError, match="expected 'case' or 'else'"):
        parse("match s { Circle(r) => return r }")


# -- M14: export + from...import -----------------------------------------


def test_export_marks_the_declaration():
    program = parse("export def add(a: Int, b: Int) -> Int { return a + b }")
    assert program.statements[0].exported is True
    assert program.statements[0].name == "add"


def test_unexported_declaration_defaults_to_false():
    program = parse("def add(a: Int, b: Int) -> Int { return a + b }")
    assert program.statements[0].exported is False


def test_export_works_on_let_var_class_trait_enum():
    program = parse(
        """
        export let x = 1
        export var y = 2
        export class Box { value: Int }
        export trait Greet { def hi() {} }
        export enum Color { Red, Green }
        """
    )
    assert all(s.exported for s in program.statements)


def test_export_rejects_non_declaration():
    with pytest.raises(ParseError, match="'export' must be followed by"):
        parse("export if true { }")


def test_from_import_splices_only_requested_names_are_checked(tmp_path):
    (tmp_path / "math.om").write_text(
        "export def add(a: Int, b: Int) -> Int { return a + b }\n"
        "def internal_only() -> Int { return 0 }\n"
    )
    main = tmp_path / "main.om"
    main.write_text('from "./math.om" import add\nprintln(add(1, 2))')
    program = _parse_file(main)
    names = [getattr(s, "name", None) for s in program.statements]
    # The whole target file is still *spliced* — textual-include
    # semantics are unchanged, and `internal_only`'s declaration is in
    # the program even though it was not named.
    assert "math::add" in names
    assert "math::internal_only" in names
    # What changed is that being spliced is no longer the same as being
    # *in scope*. `from ... import add` binds `add` in `main.om` and
    # nothing else, so `internal_only` is no longer callable from here
    # — which is what `export` always claimed to do and never did.
    call = program.statements[-1].expr.args[0]
    assert call.callee.name == "math::add"


def test_from_import_of_non_exported_name_is_a_parse_error(tmp_path):
    (tmp_path / "math.om").write_text("def internal_only() -> Int { return 0 }")
    main = tmp_path / "main.om"
    main.write_text('from "./math.om" import internal_only')
    with pytest.raises(ParseError, match="is not exported"):
        _parse_file(main)


def test_from_import_of_unknown_name_is_a_parse_error(tmp_path):
    (tmp_path / "math.om").write_text("export def add(a: Int, b: Int) -> Int { return a + b }")
    main = tmp_path / "main.om"
    main.write_text('from "./math.om" import subtract')
    with pytest.raises(ParseError, match="is not declared in"):
        _parse_file(main)


def test_from_import_after_plain_import_of_same_file_still_validates(tmp_path):
    (tmp_path / "math.om").write_text("export def add(a: Int, b: Int) -> Int { return a + b }")
    main = tmp_path / "main.om"
    main.write_text('import "./math.om"\nfrom "./math.om" import add\nprintln(add(1, 2))')
    program = _parse_file(main)
    # 'add' isn't duplicated even though it was named twice (plain import,
    # then also from-imported) — the from-import contributes nothing new
    names = [getattr(s, "name", None) for s in program.statements]
    assert names.count("math::add") == 1


def test_circular_from_import_is_a_clear_parse_error(tmp_path):
    (tmp_path / "a.om").write_text('from "./b.om" import y\nexport let x = 1')
    (tmp_path / "b.om").write_text('from "./a.om" import x\nexport let y = 2')
    with pytest.raises(ParseError, match="circular 'from' import"):
        _parse_file(tmp_path / "a.om")


def test_a_bare_package_import_is_accepted_and_resolved_by_the_resolver(tmp_path):
    """The reservation is over.

    `import http` was a deliberate parse error holding this syntax open
    for a package manager (ADR #12). The syntax is real now, so the
    parser records a package path; whether that package *exists* is a
    question only the resolver can answer, because it is the only thing
    that knows where packages live. See tests/test_packages.py.
    """
    entry = tmp_path / "main.om"
    source = "import http\n"
    entry.write_text(source)
    module = Parser(tokenize(source), source, file_path=entry).parse_module()
    assert module.imports[0].package == ("http",)
    assert module.imports[0].alias == "http"

    source = "from http import get\n"
    entry.write_text(source)
    module = Parser(tokenize(source), source, file_path=entry).parse_module()
    assert module.imports[0].package == ("http",)
    assert module.imports[0].names == ("get",)


def test_a_package_import_without_a_package_map_is_a_clear_error(tmp_path):
    """Still a clear error, just a truthful one.

    "Package imports aren't supported yet" was accurate and is not any
    more. What a bare file lacks is somewhere to look, so that is what
    the message says — and it offers the quoted path that does work.
    """
    main = tmp_path / "main.om"
    main.write_text("from http import get")
    with pytest.raises(OmniError, match="no package named 'http' is available"):
        _parse_file(main)


# -- M18: extern (FFI) ------------------------------------------------------


def test_extern_decl_parses():
    program = parse('extern def sqrt(x: Float) -> Float from "libm"')
    assert program.statements == (
        ExternFunctionDecl("sqrt", (Param("x", TypeExpr("Float")),), TypeExpr("Float"), "libm"),
    )


def test_extern_decl_without_return_type():
    program = parse('extern def getpid() -> Int from "libc"')
    stmt = program.statements[0]
    assert stmt.params == ()
    assert stmt.return_type == TypeExpr("Int")


def test_extern_decl_requires_from_clause():
    with pytest.raises(ParseError, match="expected 'from \"libname\"'"):
        parse("extern def sqrt(x: Float) -> Float")


def test_extern_decl_requires_string_lib_name():
    with pytest.raises(ParseError, match="expected a string literal library name"):
        parse("extern def sqrt(x: Float) -> Float from libm")


# -- M15: weak / unowned field modifiers -----------------------------------


def test_weak_field_parses():
    program = parse("class Node { weak parent: Node? }")
    field = program.statements[0].fields[0]
    assert field == ClassField("parent", TypeExpr("Option", (TypeExpr("Node"),)), weak=True, unowned=False)


def test_unowned_field_parses():
    program = parse("class Dependent { unowned owner: Owner }")
    field = program.statements[0].fields[0]
    assert field == ClassField("owner", TypeExpr("Owner"), weak=False, unowned=True)


def test_plain_field_defaults_to_neither_weak_nor_unowned():
    program = parse("class Node { value: Int }")
    field = program.statements[0].fields[0]
    assert field.weak is False
    assert field.unowned is False


# -- the source-spelling side tables ----------------------------------

_REPO = Path(__file__).resolve().parents[2]
#: Real Omni, not snippets: the tables only fill up on code that uses
#: the constructs they record, and a hand-written sample would exercise
#: two of the seven.
_CORPUS = sorted(
    path
    for path in _REPO.rglob("*.om")
    if "graphify-out" not in path.parts
)


def _reachable_ids(root: object) -> set[int]:
    """Every object id reachable from a parsed tree."""
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, (list, tuple, set, frozenset)):
            stack.extend(node)
        elif isinstance(node, dict):
            stack.extend(node.values())
        elif hasattr(node, "__dict__"):
            stack.extend(vars(node).values())
    return seen


_SIDE_TABLES = (
    "positions",
    "block_ends",
    "parenthesised",
    "raw_literals",
    "trailing_commas",
    "compound_assigns",
    "optional_sugar",
)


@pytest.mark.parametrize("path", _CORPUS, ids=lambda p: str(p.relative_to(_REPO)))
def test_every_recorded_node_outlives_the_parse(path):
    """The contract behind the `id()`-keyed tables `omni fmt` reads.

    CPython hands out a freed object's `id()` again. So a node that is
    recorded and then dropped -- by a speculative parse, a backtrack, a
    discarded branch -- leaves its row behind for whatever is allocated
    at that address next, and the formatter reads *that* node's source
    spelling: another literal's digits, another expression's
    parentheses. Silent, and wrong only sometimes.

    `Parser._key` pins each one so this cannot happen. This asserts the
    pinning is actually covering the tables, rather than the invariant
    merely happening to hold.
    """
    source = path.read_text(encoding="utf-8")
    parser = Parser(tokenize(source), source, file_path=path)
    try:
        module = parser.parse_module()
    except OmniError:
        # `examples/errors/` is full of programs that are supposed not
        # to parse. A parse that raised built no tree and published no
        # tables, so there is no invariant to check.
        pytest.skip("not a parseable program")

    recorded: set[int] = set()
    for name in _SIDE_TABLES:
        recorded |= set(getattr(parser, name))

    pinned = {id(node) for node in parser._pinned}
    assert recorded <= pinned, (
        f"{len(recorded - pinned)} row(s) in {path.name} key a node that "
        "Parser._key never pinned — its id() can be reused"
    )
    # And the pinning is not hiding a node that fell out of the tree:
    # one that did would be a parser bug even though the table is safe.
    assert recorded <= _reachable_ids(module), (
        f"{path.name} records a node unreachable from the parsed module"
    )


def test_every_side_table_is_actually_filled():
    """The invariant test above passes trivially on empty tables.

    Each of the seven is checked by name, so a table that silently
    stops being populated -- a recording site dropped in a refactor --
    shows up here rather than as formatting that quietly reverts to
    the desugared spelling.
    """
    source = (
        'export enum Tag { A, B }\n'
        'class P { x: Int, y: Int }\n'
        'def f(n: Int) -> Int {\n'
        '    var t = 0x1F\n'
        '    t += (n + 1)\n'
        '    let xs = [\n        1, 2,\n        3,\n    ]\n'
        '    let m = { "k": 1 }\n'
        '    let maybe: Int? = none\n'
        '    return t + xs[0] + m["k"]\n'
        '}\n'
        'println(f(1))\n'
    )
    parser = Parser(tokenize(source), source)
    parser.parse_module()
    for name in _SIDE_TABLES:
        assert getattr(parser, name), f"{name} was never written to"
