"""Tests for `resolve.py` — the pass that gives Omni a module system.

This pass renames a module's top-level declarations to module-qualified
symbols and every reference to them to match, so that two packages can
each declare `parse`. It runs between parse and typecheck, which is the
one place both runtimes see the same result: a scoping rule implemented
twice would be a permanent source of disagreement between the
interpreter and the native backend, in the subsystem where a
disagreement is a silently wrong answer rather than a crash.

**The most valuable test here asserts a non-event.** While
`MANGLING_ENABLED` is False the pass does the complete walk — every
scope, every node — and returns the AST it was given, *object for
object*. That is how the risk gets paid before any behaviour changes:
the walk is exercised on every parse in the whole test suite and on
every program in the corpus, with the generated LLVM IR diffed before
and after, and none of it can break anything yet.

Identity preservation is load-bearing beyond allocation.
`Parser.positions` is keyed by `id(node)` — AST nodes are
structurally-equal frozen dataclasses, so two `return 1` statements
would collide as dict keys — which means a node rebuilt for no reason
silently loses its source position and moves every diagnostic about it.
"""

from __future__ import annotations

import dataclasses
import inspect
from pathlib import Path

import pytest

from omnilang import ast_nodes as ast
from omnilang import resolve as resolve_mod
from omnilang.lexer import tokenize
from omnilang.parser import Parser, parse
from omnilang.resolve import (
    SEPARATOR,
    Resolver,
    display_name,
    mangle,
    module_symbols,
    resolve_module,
)
from omnilang.resolver import ModuleId

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples"
STRESS = Path(__file__).resolve().parents[1] / "stress"

_CORPUS = sorted(
    [p for p in EXAMPLES.glob("*.om") if not p.name.startswith("._")]
    + [p for p in STRESS.glob("*.om") if not p.name.startswith("._")],
    key=lambda p: p.name,
)


def _resolved(source: str, prefix: str):
    """Resolve with a real prefix, regardless of the staging gate."""
    program = parse(source)
    symbols = module_symbols(program.statements, prefix)
    return Resolver(symbols, {}).module(program.statements), symbols


# -- the no-op property ---------------------------------------------------


@pytest.mark.parametrize("path", _CORPUS, ids=lambda p: p.name)
def test_an_empty_prefix_returns_the_very_same_objects(path):
    """Not "equal to": *is*.

    An empty prefix maps every name to itself, so every rebuild is
    skipped and the result is the input tree, node for node. Structural
    equality would not be enough to say that — two distinct nodes
    compare equal — and it is identity that keeps `positions` attached.
    """
    source = path.read_text()
    parser = Parser(tokenize(source), source, file_path=path)
    program = parser.parse_program()
    out = resolve_module(program.statements, ModuleId("", ()))
    assert out is program.statements


def test_mangling_is_on_and_the_root_module_is_still_unprefixed():
    """Both halves of the compatibility promise.

    Mangling is on, so imports are file-scoped — and the root module's
    prefix is still empty, which is why all 41 corpus programs that
    import nothing emit byte-identical LLVM IR to before the module
    system existed. The parametrized no-op test above checks the second
    half on every one of them.
    """
    assert resolve_mod.MANGLING_ENABLED is True
    assert resolve_mod.active_prefix(ModuleId("", ())) == ""
    assert resolve_mod.active_prefix(ModuleId("geo", ("vec",))) == "geo::vec"


# -- coverage of the AST --------------------------------------------------


def test_every_ast_node_is_handled():
    """The walk is default-deny, and this is what keeps it honest.

    A node type `resolve.py` has not been taught about raises rather
    than passing through, because a name silently left unrewritten would
    compile and call the wrong function — the worst failure mode
    available here. That guard only helps for nodes the corpus actually
    contains, so this closes the gap: every `Expr`/`Stmt` dataclass in
    `ast_nodes.py` must be named in `resolve.py`.

    It already found one. `TypeParam.bound` is a bare trait-name string
    rather than a `TypeExpr`, so `<T: Displayable>` raised instead of
    quietly leaving the trait reference unqualified.
    """
    source = (Path(resolve_mod.__file__)).read_text()
    missing = []
    for name in dir(ast):
        node = getattr(ast, name)
        if not inspect.isclass(node) or not dataclasses.is_dataclass(node):
            continue
        if not issubclass(node, (ast.Expr, ast.Stmt, ast.Pattern)):
            continue
        if node in (ast.Expr, ast.Stmt, ast.Pattern):
            continue
        if f"ast.{name}" not in source:
            missing.append(name)
    assert missing == [], f"resolve.py never mentions: {missing}"


# -- renaming, with a real prefix -----------------------------------------


def test_a_declaration_and_its_references_are_renamed_together():
    statements, symbols = _resolved(
        "def helper() -> Int { return 1 }\n"
        "def caller() -> Int { return helper() + helper() }\n",
        "geo::vec",
    )
    assert symbols == {"helper": "geo::vec::helper", "caller": "geo::vec::caller"}
    names = [s.name for s in statements if isinstance(s, ast.FunctionDecl)]
    assert names == ["geo::vec::helper", "geo::vec::caller"]
    caller = statements[1]
    call = caller.body.statements[0].value
    assert call.left.callee.name == "geo::vec::helper"


def test_a_local_binding_shadows_a_module_symbol():
    """The precedence rule, and it is the existing one.

    `ir/lower.py` already lets a user's `let args` win over the `args`
    builtin. A local winning over a module symbol is the same rule, and
    it is what makes `def f(geo: Point) { geo.x }` a field access in a
    file that also imports a module called `geo`.
    """
    statements, _ = _resolved(
        "def value() -> Int { return 1 }\n"
        "def f() -> Int { let value = 2\n return value }\n",
        "m",
    )
    body = statements[1].body.statements
    assert body[1].value.name == "value", "the local, not m::value"


def test_a_parameter_shadows_a_module_symbol():
    statements, _ = _resolved(
        "def size() -> Int { return 1 }\ndef f(size: Int) -> Int { return size }\n", "m"
    )
    assert statements[1].body.statements[0].value.name == "size"


def test_a_builtin_is_never_renamed():
    """Builtins are not declared by the module, so nothing renames them."""
    statements, _ = _resolved('def f() { println("hi")\n let n = len("ab") }\n', "m")
    body = statements[0].body.statements
    assert body[0].expr.callee.name == "println"
    assert body[1].value.callee.name == "len"


def test_a_class_its_type_annotations_and_its_literal_are_renamed():
    statements, _ = _resolved(
        "class Point { x: Int }\n"
        "def make() -> Point { return Point { x: 1 } }\n",
        "geo",
    )
    assert statements[0].name == "geo::Point"
    maker = statements[1]
    assert maker.return_type.name == "geo::Point"
    assert maker.body.statements[0].value.class_name == "geo::Point"


def test_a_method_keeps_its_bare_name():
    """A method is reached through its class.

    `ir/lower.py` builds a method's symbol as `Class.method`, and since
    `.` and `::` are different separators that composes with a mangled
    class name without either side knowing about the other:
    `geo::Point.area` splits unambiguously at the last `.`.
    """
    statements, _ = _resolved(
        "class Point { x: Int\n def area() -> Int { return self.x } }\n", "geo"
    )
    cls = statements[0]
    assert cls.name == "geo::Point"
    assert [m.name for m in cls.methods] == ["area"]


def test_an_enum_its_variants_and_their_patterns_are_renamed():
    """Variants are global bindings, so they are part of the namespace.

    `infer.py` hoists each variant as an ordinary global — `case North`
    and `Circle(3.0)` reference them by bare name — so a module that
    declares `enum Direction { North }` owns the name `North`.
    """
    statements, symbols = _resolved(
        "enum Direction { North, South }\n"
        "def flip(d: Direction) -> Direction {\n"
        "    match d {\n"
        "        case North => return South\n"
        "        case South => return North\n"
        "    }\n"
        "}\n",
        "nav",
    )
    assert symbols["North"] == "nav::North"
    assert statements[0].name == "nav::Direction"
    assert [v.name for v in statements[0].variants] == ["nav::North", "nav::South"]
    arms = statements[1].body.statements[0].arms
    assert [a.pattern.variant_name for a in arms] == ["nav::North", "nav::South"]
    assert arms[0].body.value.name == "nav::South"


def test_a_variant_payload_binding_is_a_local_not_a_symbol():
    statements, _ = _resolved(
        "enum Shape { Circle(Float) }\n"
        "def r(s: Shape) -> Float {\n"
        "    match s {\n"
        "        case Circle(radius) => return radius\n"
        "    }\n"
        "}\n",
        "geo",
    )
    arm = statements[1].body.statements[0].arms[0]
    assert arm.pattern.bindings == ("radius",)
    assert arm.body.value.name == "radius"


def test_a_generic_parameter_shadows_a_class_of_the_same_name():
    """`T` inside `def f<T>` is the parameter, not a class called `T`."""
    statements, _ = _resolved(
        "class T { x: Int }\ndef f<T>(value: T) -> T { return value }\n", "m"
    )
    fn = statements[1]
    assert fn.params[0].type_annotation.name == "T"
    assert fn.return_type.name == "T"
    # ...while the class itself still got renamed.
    assert statements[0].name == "m::T"


def test_a_trait_bound_is_renamed():
    """The case the default-deny walk caught."""
    statements, _ = _resolved(
        "trait Displayable { def show() -> String { return \"\" } }\n"
        "def render<T: Displayable>(x: T) -> String { return x.show() }\n",
        "ui",
    )
    assert statements[0].name == "ui::Displayable"
    assert statements[1].type_params[0].bound == "ui::Displayable"


def test_a_generic_type_argument_is_renamed():
    statements, _ = _resolved(
        "class Point { x: Int }\nlet points: Array<Point> = []\n", "geo"
    )
    annotation = statements[1].type_annotation
    assert annotation.name == "Array"  # a builtin container
    assert annotation.args[0].name == "geo::Point"


def test_an_externs_c_symbol_is_never_renamed():
    """The half of an extern that must not move.

    Renaming the C symbol would make the linker look for something that
    does not exist. The *Omni binding* is renamed — see
    `test_an_extern_gets_a_module_binding_but_keeps_its_c_symbol` for
    why that is required rather than merely allowed.
    """
    statements, symbols = _resolved(
        'extern def sqrt(x: Float) -> Float from "libm"\n', "m"
    )
    assert statements[0].symbol == "sqrt", "what the linker resolves"
    assert statements[0].c_name == "sqrt"
    assert symbols["sqrt"] == "m::sqrt", "the Omni binding is module-local"


def test_a_class_field_keeps_its_name_but_not_its_type():
    statements, _ = _resolved(
        "class Inner { n: Int }\nclass Outer { inner: Inner }\n", "m"
    )
    field = statements[1].fields[0]
    assert field.name == "inner"
    assert field.type_annotation.name == "m::Inner"


def test_a_member_access_renames_the_object_and_not_the_field():
    statements, _ = _resolved(
        "class Point { x: Int }\n"
        "let origin: Point = Point { x: 0 }\n"
        "def read() -> Int { return origin.x }\n",
        "geo",
    )
    member = statements[2].body.statements[0].value
    assert member.name == "x"
    assert member.object.name == "geo::origin"


def test_a_closure_body_resolves_and_its_params_shadow():
    statements, _ = _resolved(
        "def base() -> Int { return 1 }\n"
        "def outer() { let f = def (base: Int) -> Int { return base }\n"
        "              let g = def () -> Int { return base() } }\n",
        "m",
    )
    body = statements[1].body.statements
    shadowed = body[0].value.body.statements[0].value
    assert shadowed.name == "base", "the closure parameter"
    captured = body[1].value.body.statements[0].value.callee
    assert captured.name == "m::base", "the module function"


# -- display names --------------------------------------------------------


def test_display_name_recovers_the_source_spelling():
    """Needed because a declaration's name reaches program output.

    Both runtimes print a class name when an instance is stringified, so
    without this `println(r)` on an imported class would print
    `std::regex::Regex { … }` — and it would print that *identically in
    both runtimes*, so the differential oracle would pass and only a
    golden-output test would notice.
    """
    assert display_name("std::regex::Regex") == "Regex"
    assert display_name("geo::vec::Point") == "Point"
    assert display_name("add") == "add"
    assert display_name("") == ""


def test_display_name_survives_a_method_symbol():
    assert display_name("geo::vec::Point.area") == "Point.area"


def test_mangle_and_display_name_round_trip():
    for name in ("add", "Point", "_private", "x1"):
        assert display_name(mangle("geo::vec", name)) == name
        assert display_name(mangle("", name)) == name



# -- the extern split ----------------------------------------------------


def test_an_extern_gets_a_module_binding_but_keeps_its_c_symbol():
    """Two packages may each declare `extern def sqrt`.

    That is the normal case, not an edge case — and it was a hard
    "'sqrt' is already in use" error, because the Omni binding and the C
    symbol were the same string. They are now two things: the binding is
    module-qualified like any other declaration, and `c_name` holds the
    symbol the linker and `ctypes` actually resolve, unmangled, because
    it belongs to whichever library provides it.
    """
    statements, symbols = _resolved(
        'extern def sqrt(x: Float) -> Float from "libm"\n'
        "def hypot_ish(a: Float) -> Float { return sqrt(a) }\n",
        "geo",
    )
    extern = statements[0]
    assert extern.name == "geo::sqrt", "the Omni binding is qualified"
    assert extern.c_name == "sqrt", "the C symbol is not"
    assert extern.symbol == "sqrt"
    # And the call inside the module reaches the module's own binding.
    assert statements[1].body.statements[0].value.callee.name == "geo::sqrt"
    assert symbols["sqrt"] == "geo::sqrt"


def test_an_unmangled_extern_reports_its_own_name_as_the_symbol():
    """With no prefix the two are the same, and `c_name` stays None."""
    statements, _ = _resolved('extern def sqrt(x: Float) -> Float from "libm"\n', "")
    assert statements[0].name == "sqrt"
    assert statements[0].c_name is None
    assert statements[0].symbol == "sqrt"


def test_both_runtimes_read_the_same_extern_symbol():
    """`ffi.bind` and `ir/lower.py` must agree, or the runtimes diverge.

    If one resolved `decl.name` and the other `decl.symbol`, `omni run`
    would find `sqrt` in libm while `omni build` linked `geo::sqrt` and
    failed — the exact shape of bug the differential oracle exists for,
    except that it would surface as a link error rather than wrong
    output.
    """
    ffi_source = Path(__file__).resolve().parents[1] / "omnilang" / "ffi.py"
    lower_source = Path(__file__).resolve().parents[1] / "omnilang" / "ir" / "lower.py"
    assert "decl.symbol" in ffi_source.read_text()
    assert "stmt.symbol" in lower_source.read_text()


# -- display names reach program output ----------------------------------


def test_the_monomorphization_suffix_is_stripped_for_display():
    """A divergence that predates modules, found while building them.

    `println(b)` on a `Box<Int>` printed `Box { value: 42 }` under
    `omni run` and `Box$Int { value: 42 }` from a compiled binary. Two
    runtimes disagreeing in shipped code, and no program in the corpus
    printed a generic instance, so no oracle had anything to compare.
    `stress/display_names.om` now does.
    """
    assert display_name("Box$Int") == "Box"
    assert display_name("Pair$Int$String") == "Pair"


def test_a_module_qualified_generic_strips_both_layers():
    assert display_name("geo::vec::Box$Int") == "Box"


def test_a_type_argument_that_is_itself_qualified_does_not_confuse_it():
    """The case that argues for stripping the suffix first.

    `Box$geo::vec::Point` is `Box<Point>` where `Point` came from a
    module. Taking the module prefix off first would leave `Point` and
    report the wrong class entirely.
    """
    assert display_name("Box$geo::vec::Point") == "Box"


def test_the_separator_is_not_the_monomorphization_separator():
    """The reason this is `::` and not `$`.

    `ir/lower.py` owns `$` for monomorphization and closures and `.` for
    method qualification. Two schemes sharing a separator makes a symbol
    ambiguous to take apart — `geo$vec$Point` wants its last component
    and `Box$Int` wants its first, and those are the same shape.
    Trying it produced `cannot use a Int value where Int is expected`,
    because the display rule had reduced `Box$Int` to `Int`.
    """
    from omnilang.resolve import _MONOMORPHIZATION_SEPARATOR

    assert SEPARATOR == "::"
    assert _MONOMORPHIZATION_SEPARATOR == "$"
    assert SEPARATOR != _MONOMORPHIZATION_SEPARATOR


def test_a_type_name_stays_lossless():
    """`types.py` must *not* shorten a name, and that is deliberate.

    `ir/lower.py`'s `_mangle` uses `str(Type)` as the discriminant that
    tells two instantiations of a generic apart, so shortening it would
    make `Box<a::Point>` and `Box<b::Point>` the same specialization.
    """
    from omnilang.types import ClassTypeRef, EnumTypeRef, IntType

    assert str(ClassTypeRef("geo::vec::Point")) == "geo::vec::Point"
    assert str(EnumTypeRef("nav::Direction")) == "nav::Direction"
    assert str(ClassTypeRef("geo::Box", (IntType(),))) == "geo::Box<Int>"
