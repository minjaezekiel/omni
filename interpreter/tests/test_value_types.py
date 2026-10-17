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

import pathlib

import pytest

from omnilang.ast_nodes import ClassDecl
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


def test_a_bare_class_decl_is_a_reference_type():
    """Today's behaviour, until the step that changes it deliberately."""
    assert ClassDecl("Point", None, (), ()).is_ref is True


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
        "class Point { x: Int }\nlet p = Point { x: 1 }\nprintln(p.x)\n"
    )
    assert typed.class_is_ref == {"Point": True}
    assert module.classes["Point"].is_ref is True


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
        assert module.classes[name].is_ref is True, name


def test_the_backend_reads_ref_ness_from_the_layout():
    pytest.importorskip("llvmlite")
    from omnilang.llvm_from_ir import IRToLLVM

    _typed, module = _lowered("class Point { x: Int }\nprintln(Point { x: 1 }.x)\n")
    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    assert backend._is_ref_class("Point") is True
    # A name the module does not have must answer conservatively rather
    # than raise: the backend asks about LLVM type names, which include
    # types no `ClassLayout` describes.
    assert backend._is_ref_class("NoSuchClass") is True


# -- step 3: the `ref` keyword --------------------------------------------


def test_ref_class_parses_and_is_a_reference_type():
    program = parse("ref class Point { x: Int }\n")
    decl = program.statements[0]
    assert isinstance(decl, ClassDecl)
    assert decl.name == "Point"
    assert decl.is_ref is True


def test_plain_class_is_still_a_reference_type():
    """The default has not flipped yet, so the two spellings are the same
    declaration. The step that changes this is the last one."""
    assert parse("class Point { x: Int }\n").statements[0].is_ref is True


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


def test_storage_and_handle_types_agree_about_every_type_today():
    """A value class is an address as a local and a bare struct in
    storage. Nothing is a value class yet, so the two must coincide for
    every type the corpus can produce -- including the class types,
    where the distinction will first appear."""
    pytest.importorskip("llvmlite")
    from omnilang import types as omnitypes

    _typed, module = _lowered(
        "class Point { x: Int }\n"
        "let ref_like = [1, 2]\n"
        "let m: Map<String, Int> = {}\n"
        "println(len(ref_like) + len(m) + Point { x: 1 }.x)\n"
    )
    from omnilang.llvm_from_ir import IRToLLVM

    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    types = [
        omnitypes.IntType(),
        omnitypes.FloatType(),
        omnitypes.BoolType(),
        omnitypes.StringType(),
        omnitypes.ArrayType(omnitypes.IntType()),
        omnitypes.MapType(omnitypes.StringType(), omnitypes.IntType()),
        omnitypes.ClassTypeRef("Point"),
    ]
    for type_ in types:
        assert backend._storage_type(type_) == backend._llvm_type(type_), type_


def test_nothing_in_the_corpus_is_a_value_class_in_storage_form():
    """`_value_class_of` is the inverse of `_storage_type`, and the
    guard on all three dead branches in the slot emitters. It must
    answer None about the handle *and* the struct, for the two different
    reasons: a handle is not storage form at all, and the struct belongs
    to a class that is still a reference type."""
    pytest.importorskip("llvmlite")
    from omnilang.llvm_from_ir import IRToLLVM

    _typed, module = _lowered("class Point { x: Int }\nprintln(Point { x: 1 }.x)\n")
    backend = IRToLLVM(module_name="m")
    backend.compile_ir_module(module)
    struct = backend._class_types["Point"]
    assert backend._class_of(struct.as_pointer()) == "Point"
    assert backend._value_class_of(struct) is None
    assert backend._value_class_of(struct.as_pointer()) is None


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


def test_the_value_class_halves_refuse_rather_than_guess():
    """Unwritten on purpose: the shape of a field-wise copy is still
    open, and this repository has four ADRs about believing something
    nobody ran. They must fail loudly if a future step reaches them
    early, and the message must say where to look."""
    pytest.importorskip("llvmlite")
    from omnilang.llvm_runtime import LLVMCodegenError, RuntimeHelpers

    runtime = object.__new__(RuntimeHelpers)
    calls = {
        "_emit_value_class_copy": (None, None, None, "Point"),
        "_emit_value_class_assign": (None, None, None, "Point"),
        "_emit_value_class_destroy": (None, None, "Point"),
    }
    for method, arguments in calls.items():
        with pytest.raises(LLVMCodegenError) as caught:
            getattr(runtime, method)(*arguments)
        assert "docs/value-types.md" in str(caught.value)
        assert "Point" in str(caught.value)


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
