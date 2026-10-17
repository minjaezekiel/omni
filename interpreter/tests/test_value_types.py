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
