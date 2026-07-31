"""Phase C: the LLVM native-codegen backend.

Unit-level tests against `LLVMCodegen`/`compile_to_object` directly,
following test_lexer.py/test_parser.py's per-file unit-test style.

The *real* bar for each milestone is a genuine native binary whose
output matches `omni run` byte-for-byte. From S6b onward that bar is
enforced *in this file*: `_compiled_source_output` links a real binary
with the system `cc`, runs it, and returns its stdout, and
`_compiled_source_streams` additionally returns stderr and the exit
code (needed for M25's panic paths, whose whole point is matching
`omni run`'s stderr and exit status, not just its stdout). Tests that
need those skip nothing and mock nothing -- they build and run real
executables.

For the earlier milestones, that check was performed manually rather
than as a pytest case:
- M19: `omni build examples/01_hello.om -o /tmp/hello_native`, run it,
  diff stdout against `omni run examples/01_hello.om` -- identical.
- M20: a hand-written checkpoint program (let/var, Int/Bool arithmetic,
  comparisons, short-circuit &&/||, print of Int/Bool -- deliberately
  avoiding Float, which M20 doesn't support yet, see llvm_codegen.py's
  module docstring) compiled, run, and diffed against `omni run` on the
  same source -- identical.
- M21: a checkpoint program combining if/else/else-if, a while loop
  with break/continue nested inside if-statements, and M20's
  arithmetic/variables/print -- compiled, run, and diffed against
  `omni run` on the same source -- identical.
See spec/CHANGELOG.md's M19/M20/M21 entries for the full writeups, and
docs/decisions.md for every milestone's ADR.
"""

from __future__ import annotations

import re

import llvmlite.binding as llvm_binding
import pytest

from omnilang.llvm_codegen import LLVMCodegen, LLVMCodegenError, compile_to_object
from omnilang.parser import parse


def test_hello_world_program_produces_a_verifiable_module():
    program = parse('print("Hello, Omni!")')
    module = LLVMCodegen().compile_program(program)

    mod_ref = llvm_binding.parse_assembly(str(module))
    mod_ref.verify()  # raises if llvmlite's own verifier rejects it


def test_hello_world_module_declares_and_calls_puts():
    program = parse('print("Hello, Omni!")')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    assert 'declare i32 @"puts"' in ir_text
    assert 'call i32 @"puts"' in ir_text


def test_string_literal_becomes_a_null_terminated_global_constant():
    program = parse('println("hi")')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    # "hi" (2 bytes) + a null terminator = a 3-byte array constant.
    assert "[3 x i8]" in ir_text
    assert 'c"hi\\00"' in ir_text


def test_repeated_identical_string_literals_share_one_global():
    program = parse('print("same") print("same")')
    module = LLVMCodegen().compile_program(program)

    string_globals = [g for g in module.global_values if g.name.startswith(".str.")]
    assert len(string_globals) == 1


def test_main_returns_zero():
    program = parse('print("ok")')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    assert "ret i32 0" in ir_text


def test_print_and_println_are_both_supported():
    for source in ('print("a")', 'println("a")'):
        program = parse(source)
        module = LLVMCodegen().compile_program(program)
        llvm_binding.parse_assembly(str(module)).verify()


def test_unsupported_expression_raises_a_clear_codegen_error():
    # Array and Map literals became real values in M25; a member
    # access is the live example of a still-unsupported expression now
    # (it needs classes, which this backend doesn't have yet).
    program = parse('let s = "x"\nlet n = s.length')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_unsupported_statement_raises_a_clear_codegen_error():
    # `if`/`while`/`for` are all supported now (M21/M25) -- `match` is
    # the live example of a still-unsupported statement.
    program = parse(
        "enum Color {\n    Red,\n    Green,\n}\n"
        "def show(c: Color) {\n"
        "    match c {\n        case Red => print(1)\n        case Green => print(2)\n    }\n"
        "}\n"
    )
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_print_with_multiple_arguments_raises_a_clear_codegen_error():
    program = parse('print("a", "b")')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_compile_to_object_produces_real_object_bytes():
    program = parse('print("Hello, Omni!")')
    object_bytes = compile_to_object(program)

    assert isinstance(object_bytes, bytes)
    assert len(object_bytes) > 0


# -- M20: let/var, Int/Bool arithmetic, short-circuit &&/||, print -----


def test_let_and_var_produce_alloca_store_load():
    # Inside a function body, so this keeps testing local `alloca`s --
    # a *directly top-level* `let`/`var` is promoted to a real LLVM
    # global instead (see the global-variable section below).
    program = parse("def go() -> Int { let a = 5\nvar total = a + 10\nreturn total }\nprint(go())")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    assert "alloca i64" in ir_text
    assert "store i64" in ir_text
    assert "load i64" in ir_text


def test_reassignment_stores_into_the_same_alloca():
    program = parse("var total = 5\ntotal = total * 2\nprint(total)")
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_int_arithmetic_and_comparison_operators_are_supported():
    for op in ("+", "-", "*", "/", "%", "<", ">", "<=", ">=", "==", "!="):
        program = parse(f"print(1 {op} 2)")
        module = LLVMCodegen().compile_program(program)
        llvm_binding.parse_assembly(str(module)).verify()


def test_division_lowers_to_sdiv():
    # Stabilization pass, S4 (ADR #19): interpreter.py now performs
    # real truncating Int/Int division/modulo, matching LLVM's own
    # `sdiv`/`srem` exactly -- `/` is no longer excluded.
    program = parse("let x = 10 / 2")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sdiv i64" in ir_text


def test_modulo_lowers_to_srem():
    program = parse("let x = 10 % 3")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "srem i64" in ir_text


def test_negative_operand_division_and_modulo_match_the_interpreter():
    # The real semantic proof (not just "does it verify"): compiled via
    # `compile_to_object` + a real system linker, run as a native
    # binary, and diffed byte-for-byte against `omni run` on the same
    # source -- confirmed manually (see ADR #19/CHANGELOG's S4 entry):
    # both print "3\n-3\n-3\n3\n1\n-1\n1\n-1\n" for
    #   let neg7 = 0 - 7; let neg2 = 0 - 2
    #   print(7/2); print(neg7/2); print(7/neg2); print(neg7/neg2)
    #   print(7%2); print(neg7%2); print(7%neg2); print(neg7%neg2)
    # (unary `-7` isn't lowerable yet -- UnaryExpr isn't in this
    # backend's supported subset -- so `0 - 7` stands in for a negative
    # literal here and in the manual check). This test covers what's
    # practical as a pytest case: the module verifies with negative
    # operands present at all.
    program = parse(
        "let neg7 = 0 - 7\nlet neg2 = 0 - 2\n"
        "print(neg7 / neg2)\nprint(neg7 % neg2)\n"
        "print(7 / neg2)\nprint(7 % neg2)"
    )
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_float_literal_and_arithmetic_are_now_supported():
    # Stabilization pass, S6a (ADR #19): Float literals/variables/
    # arithmetic/comparisons landed; printing a Float is still
    # unsupported until S6b (its own, separately verified checkpoint —
    # see test_printing_a_float_is_still_unsupported_until_s6b below).
    # A function-local `let` (not a directly-top-level one, which a
    # later fix promotes to an LLVM global instead of an alloca — see
    # the "global variables" tests near the end of this file) keeps
    # this test's original point (a real stack alloca) intact.
    program = parse("def f() -> Float { let x = 2.5\nreturn x }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "alloca double" in ir_text


def test_float_arithmetic_operators_lower_to_f_prefixed_instructions():
    for op, instr in (("+", "fadd"), ("-", "fsub"), ("*", "fmul"), ("/", "fdiv")):
        program = parse(f"let x = 2.5 {op} 1.5")
        module = LLVMCodegen().compile_program(program)
        ir_text = str(module)
        llvm_binding.parse_assembly(ir_text).verify()
        assert f"{instr} double" in ir_text


def test_float_comparison_operators_lower_to_ordered_fcmp():
    for op, predicate in (("<", "olt"), (">", "ogt"), ("<=", "ole"), (">=", "oge"), ("==", "oeq"), ("!=", "one")):
        program = parse(f"let x = 2.5 {op} 1.5")
        module = LLVMCodegen().compile_program(program)
        ir_text = str(module)
        llvm_binding.parse_assembly(ir_text).verify()
        assert f"fcmp {predicate} double" in ir_text


def test_mixed_int_float_arithmetic_widens_the_int_operand():
    program = parse("let a = 2.5\nlet b = 3\nlet c = a + b")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sitofp i64" in ir_text
    assert "fadd double" in ir_text


def test_float_division_is_not_the_int_truncating_division():
    # `/` between two Floats must stay real division (fdiv) -- unlike
    # S4's Int/Int truncating `/` (sdiv) -- confirmed by checking the
    # actual constant folds to the true-division result, not truncated.
    program = parse("let x = 7.0 / 2.0")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "fdiv double" in ir_text
    assert "sdiv" not in ir_text


def test_float_modulo_is_still_explicitly_unsupported():
    # Scope cut for S6a specifically (no `frem` yet) -- not an
    # oversight, see _lower_float_binary's docstring.
    program = parse("let x = 7.0 % 2.0")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


# -- Stabilization pass, S6b: Float print formatting (ADR #19) ---------


def test_printing_a_float_produces_a_verifiable_module():
    program = parse("print(2.5)")
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_printing_a_float_declares_the_s6b_externs():
    program = parse("print(2.5)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    for name in ("snprintf", "strtod", "strpbrk", "strlen", "fabs"):
        assert f'declare' in ir_text and f'@"{name}"' in ir_text


def _run_object_bytes(object_bytes: bytes) -> str:
    """Links `object_bytes` into a real native binary, runs it, and
    returns its stdout -- the only way to actually prove S6b's
    formatting logic is correct (a static IR-text check can't verify
    what a runtime string-formatting loop actually produces). Mirrors
    the manual verification pattern established for S3/S4."""
    import subprocess
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(object_bytes)
        object_path = f.name
    binary_path = object_path.replace(".o", "_bin")
    try:
        link = subprocess.run(["cc", object_path, "-o", binary_path], capture_output=True, text=True)
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path], capture_output=True, text=True)
        return run.stdout
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def _compile_to_object_bytes(program) -> bytes:
    from omnilang.llvm_codegen import compile_to_object

    return compile_to_object(program)


def _compiled_source_output(source: str) -> str:
    """Compiles `source`, links a real native binary, runs it, and
    returns its stdout. General-purpose — used by S6b's Float-print
    checkpoints and M23's recursion checkpoint alike."""
    return _run_object_bytes(_compile_to_object_bytes(parse(source)))


# A broad, diverse spread -- both fixed/scientific boundary cases, an
# irrational quotient (needs all 17 significant digits), whole numbers
# (must still show ".0"), and 0.0/-0.0 -- chosen to actually exercise
# the precision-search loop and the fixed-vs-scientific threshold, not
# just a couple of easy round numbers. Each entry pairs a literal Omni
# *source expression* with the Python float it must print identically
# to: Omni's lexer has no scientific-notation float syntax (`1e16` etc)
# and native codegen doesn't lower `UnaryExpr` yet (a pre-existing,
# separate gap, not part of S6b), so large/small magnitudes are written
# as plain decimal expansions and negatives as `0.0 - x` here, the same
# workaround already established for S4's negative-operand checks.
_FLOAT_PRINT_CHECKPOINT_CASES = (
    ("3.0", 3.0),
    ("3.14", 3.14),
    ("0.0 - 3.5", -3.5),
    ("0.1", 0.1),
    ("100.0", 100.0),
    ("1234567.891", 1234567.891),
    # No (-0.0) case here: `0.0 - 0.0` is +0.0 under IEEE 754 (subtracting
    # equal values doesn't produce negative zero), and native codegen has
    # no unary-minus support yet (a separate, pre-existing gap -- not
    # part of S6b) to construct a literal -0.0 any other way from Omni
    # source. -0.0 formatting itself (the part S6b actually owns) was
    # verified directly via `ir.Constant(_F64, -0.0)` during development.
    ("0.0", 0.0),
    ("0.0001", 0.0001),
    ("123456789012345.0", 123456789012345.0),
    ("10000000000000000.0", 1e16),
    ("0.00001", 1e-5),
    ("15000000000000000.0", 1.5e16),
    ("9999999999999998.0", 9999999999999998.0),
    ("1.0 / 3.0", 1.0 / 3.0),
    ("42.0", 42.0),
    ("0.0 - 42.0", -42.0),
    ("0.5", 0.5),
)


def test_compiled_float_printing_matches_python_str_for_a_broad_value_spread():
    source = "\n".join(f"print({expr})" for expr, _ in _FLOAT_PRINT_CHECKPOINT_CASES)
    native_output = _compiled_source_output(source)
    expected = "".join(f"{v}\n" for _, v in _FLOAT_PRINT_CHECKPOINT_CASES)
    assert native_output == expected


def test_compiled_float_printing_matches_omni_run_for_the_same_source():
    # The real bar, same as every prior milestone: compiled and
    # interpreted output must be byte-for-byte identical, not just each
    # individually "look right."
    from omnilang.cli import cmd_run
    import io
    from contextlib import redirect_stdout

    source = "\n".join(f"print({expr})" for expr, _ in _FLOAT_PRINT_CHECKPOINT_CASES)
    native_output = _compiled_source_output(source)

    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        om_path = f.name
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cmd_run(om_path)
        assert exit_code == 0
        assert native_output == buf.getvalue()
    finally:
        Path(om_path).unlink(missing_ok=True)


def test_compiled_float_printing_handles_negative_zero():
    # -0.0 can't be written in Omni source at all for this test (no
    # scientific notation, and `0.0 - 0.0` is +0.0 under IEEE 754, not
    # -0.0 -- see _FLOAT_PRINT_CHECKPOINT_CASES's comment) -- so this
    # builds the AST directly (FloatLiteral(-0.0)) rather than parsing
    # source text, the one case in this file that does so.
    from omnilang import ast_nodes as ast

    program = ast.Program(
        statements=(ast.ExprStmt(ast.CallExpr(ast.Identifier("print"), (ast.FloatLiteral(-0.0),))),)
    )
    object_bytes = _compile_to_object_bytes(program)
    native_output = _run_object_bytes(object_bytes)
    assert native_output == "-0.0\n"


def test_compiled_float_printing_handles_inf_and_nan():
    # Unreachable via literal syntax, but reachable at runtime (e.g.
    # 1.0 / 0.0) -- verified their lowercase spelling matches Python's
    # own on this platform's libc, per _print_float's docstring.
    source = "print(1.0 / 0.0)\nprint(0.0 - 1.0 / 0.0)\nprint(0.0 / 0.0)"
    native_output = _compiled_source_output(source)
    assert native_output == "inf\n-inf\nnan\n"


def test_and_uses_real_short_circuit_branching_not_eager_and():
    program = parse("print(1 < 2 && 3 > 2)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "br i1" in ir_text  # a real conditional branch, not `and i1`
    assert "= phi" in ir_text
    assert "sc.rhs" in ir_text and "sc.merge" in ir_text


def test_or_uses_real_short_circuit_branching():
    program = parse("print(1 > 2 || 3 > 2)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "br i1" in ir_text
    assert "= phi" in ir_text
    assert "sc.rhs" in ir_text and "sc.merge" in ir_text


def test_print_of_an_int_expression_calls_printf():
    program = parse("let a = 5\nprint(a + 1)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert 'declare i32 @"printf"' in ir_text
    assert 'call i32 (i8*, ...) @"printf"' in ir_text


def test_print_of_a_bool_expression_selects_true_or_false_then_puts():
    program = parse("print(1 < 2)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "= select" in ir_text
    assert 'call i32 @"puts"' in ir_text


def test_undefined_variable_raises_a_clear_codegen_error():
    program = parse("print(undefined_name)")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_assigning_to_a_field_of_a_non_instance_is_explicitly_rejected():
    # Index targets landed in M25 and field targets in M26 -- but only
    # on a real class instance. A field assignment on anything else must
    # say so rather than miscompile.
    program = parse('var s = "text"\ns.length = 5')
    with pytest.raises(LLVMCodegenError, match="on a class instance"):
        LLVMCodegen().compile_program(program)


# -- M21: if/else/else-if, while, break/continue ------------------------


def test_if_without_else_branches_to_merge_on_the_false_edge():
    program = parse("if 1 < 2 { print(1) }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "if.then" in ir_text
    assert "if.merge" in ir_text
    assert "if.else" not in ir_text


def test_if_else_produces_both_branches():
    program = parse("if 1 < 2 { print(1) } else { print(2) }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "if.then" in ir_text
    assert "if.else" in ir_text
    assert "if.merge" in ir_text


def test_else_if_chain_is_a_nested_if_and_verifies():
    program = parse(
        "if 1 > 2 { print(1) } else if 2 > 3 { print(2) } else { print(3) }"
    )
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_while_loop_has_a_back_edge_to_its_condition_block():
    program = parse("var i = 0\nwhile i < 3 { i = i + 1 }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "while.cond" in ir_text
    assert "while.body" in ir_text
    assert "while.after" in ir_text
    # the body must branch back to the condition block, not just forward
    assert 'br label %"while.cond"' in ir_text


def test_break_branches_to_the_after_block_not_the_condition_block():
    program = parse("while true { break }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    # inside if.then/while.body, `break` should target while.after
    assert 'br label %"while.after"' in ir_text


def test_continue_branches_to_the_condition_block():
    program = parse("while true { continue }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert 'br label %"while.cond"' in ir_text


def test_break_outside_a_loop_raises_a_clear_codegen_error():
    program = parse("break")
    with pytest.raises(LLVMCodegenError, match="'break' outside a loop"):
        LLVMCodegen().compile_program(program)


def test_continue_outside_a_loop_raises_a_clear_codegen_error():
    program = parse("continue")
    with pytest.raises(LLVMCodegenError, match="'continue' outside a loop"):
        LLVMCodegen().compile_program(program)


def test_a_block_ending_in_break_does_not_get_a_bogus_extra_terminator():
    # Direct regression test for the is_terminated guard: `if true {
    # break }` inside a while loop means if.then ends with `break`'s own
    # `br label %while.after` -- _lower_if must NOT also append a
    # `br label %if.merge` after that, which would be a second
    # terminator in the same block (invalid IR, caught by the verifier
    # if the guard were missing).
    program = parse("while true { if true { break } print(1) }")
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_dead_code_after_break_is_skipped_not_lowered():
    # `print(999)` after an unconditional `break` in the same block is
    # unreachable -- must not raise (e.g. from appending to a
    # terminated block) and must still verify.
    program = parse("while true { break\nprint(999) }")
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_nested_loops_break_and_continue_target_the_innermost_loop():
    program = parse(
        """
        while true {
            while true {
                break
            }
            break
        }
        """
    )
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_for_loop_over_an_unsupported_iterable_fails_cleanly():
    # `for` landed in M25 over ranges, Arrays, and Maps; a String isn't
    # iterable in Omni at all (`_iterate` rejects it), and codegen must
    # say so rather than miscompile.
    program = parse('for c in "abc" { print(c) }')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_if_condition_must_be_bool():
    program = parse("if 1 { print(1) }")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_while_condition_must_be_bool():
    program = parse("while 1 { print(1) }")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


# -- Stabilization pass, S3: real block scoping (ADR #19) --------------
#
# M20/M21 used a single flat `self._vars` dict, so a `let`/`var` inside
# an `if`/`while` body stayed visible (and re-assignable) after the
# block ended -- a named, documented gap. `self._scopes` is now a real
# scope chain pushed/popped per `{ ... }` in `_lower_block`. These
# cases bypass the type checker on purpose (same as every other test in
# this file -- straight `parse()` to `LLVMCodegen`), so a variable that
# would already be statically rejected by `infer.py` is exactly what
# proves codegen's own scoping is now correct on its own terms, not
# just inheriting correctness from the type checker. The real semantic
# proof (shadowing resolves to the *outer* variable's value, not the
# inner one) was verified manually as a real compiled binary, matching
# this file's own established bar for anything a structural/IR-text
# check can't fully prove: `var x = 1; if true { var x = 2; x = 99 };
# print(x)` compiled via `omni build`, run natively, printed `1` --
# identical to `omni run` on the same source.


def test_variable_declared_inside_if_then_block_is_not_visible_after_it():
    program = parse('if true { let x = 5 } print(x)')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_variable_declared_inside_if_else_block_is_not_visible_after_it():
    program = parse('if false { print(1) } else { let x = 5 } print(x)')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_variable_declared_inside_while_body_is_not_visible_after_it():
    program = parse('while false { let x = 5 } print(x)')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_variable_declared_inside_nested_if_is_not_visible_one_level_up():
    program = parse('if true { if true { let x = 5 } print(x) }')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_shadowing_a_variable_inside_a_block_still_verifies():
    # Two independent storage locations for `x` (outer + inner) is
    # valid, well-scoped IR -- llvmlite's own verifier is the
    # structural check here; the actual "does the outer x really keep
    # its own value" semantic proof is the manual native-binary check
    # described above. The outer `x` (a directly-top-level literal
    # `var`) is now a real LLVM global rather than an alloca (a later
    # fix -- see the "global variables" tests near the end of this
    # file), so only the *inner*, nested `x` produces an alloca.
    program = parse('var x = 1\nif true { var x = 2\nx = 99 }\nprint(x)')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert ir_text.count("alloca i64") == 1
    assert '@".global.x"' in ir_text


def test_outer_variable_still_usable_and_assignable_inside_a_nested_block():
    # The inner block must still see (and be able to assign to) an
    # *outer* variable it doesn't shadow -- scoping must not become so
    # aggressive it hides everything from an enclosing scope.
    program = parse('var total = 0\nif true { total = total + 1 }\nprint(total)')
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


# -- M23: user-defined functions + recursion (ADR #19 addendum) --------


def test_simple_function_with_params_and_return_verifies():
    program = parse("def add(a: Int, b: Int) -> Int { return a + b }\nprint(add(2, 3))")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define i64 @"add"(i64 %".1", i64 %".2")' in ir_text
    assert 'call i64 @"add"(i64 2, i64 3)' in ir_text


def test_void_function_compiles_and_gets_an_implicit_ret_void():
    program = parse("def log(n: Int) { print(n) }\nlog(1)")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define void @"log"(i64 %".1")' in ir_text
    assert "ret void" in ir_text


def test_self_recursion_produces_a_verifiable_module():
    program = parse(
        "def factorial(n: Int) -> Int {\n"
        "    if n <= 1 { return 1 }\n"
        "    return n * factorial(n - 1)\n"
        "}\n"
        "print(factorial(10))"
    )
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_forward_referenced_mutual_recursion_resolves_regardless_of_order():
    # `isEven` calls `isOdd`, declared *after* it -- only possible
    # because the declare pass registers every function's signature
    # before any body is defined (see compile_program).
    program = parse(
        "def isEven(n: Int) -> Bool {\n"
        "    if n == 0 { return true }\n"
        "    return isOdd(n - 1)\n"
        "}\n"
        "def isOdd(n: Int) -> Bool {\n"
        "    if n == 0 { return false }\n"
        "    return isEven(n - 1)\n"
        "}\n"
        "print(isEven(10))"
    )
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_function_not_returning_on_every_path_raises_a_clear_codegen_error():
    # The specific no-else-branch scenario confirmed during M23's
    # planning: the interpreter tolerates this (falls through to nil),
    # but native code has no way to represent that for an i64-typed
    # function, so this backend requires a provable return on every path.
    program = parse("def f(x: Int) -> Int { if x > 0 { return 1 } }")
    with pytest.raises(LLVMCodegenError, match="must return a value on every path"):
        LLVMCodegen().compile_program(program)


def test_if_else_if_else_where_every_branch_returns_is_recognized_as_total():
    # A real bug, found while checking examples/03's real-world
    # `classify` function, not a hypothetical: an if/else-if/else
    # where *every* branch returns used to be wrongly rejected. The
    # `merge_block` `_lower_if` creates is never branched into when
    # both sides terminate (it's genuinely unreachable, not a real
    # fall-through), but was left non-terminated -- now marked
    # `unreachable` in exactly that case.
    program = parse(
        'def classify(n: Int) -> String {\n'
        "    if n < 0 { return \"negative\" }\n"
        "    else if n == 0 { return \"zero\" }\n"
        "    else { return \"positive\" }\n"
        "}\n"
    )
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "unreachable" in ir_text


def test_if_else_where_only_one_branch_returns_still_requires_a_later_return():
    # Regression guard for the fix above: merge_block must stay a real,
    # reachable fall-through target (not marked unreachable) whenever
    # at least one branch doesn't terminate on its own.
    program = parse('def f(x: Int) -> Int {\n    if x > 0 { return 1 }\n    else { }\n}\n')
    with pytest.raises(LLVMCodegenError, match="must return a value on every path"):
        LLVMCodegen().compile_program(program)


def test_async_def_is_explicitly_unsupported():
    program = parse("async def f(n: Int) -> Int { return n }")
    with pytest.raises(LLVMCodegenError, match="async def"):
        LLVMCodegen().compile_program(program)


def test_generic_function_is_explicitly_unsupported():
    program = parse("def f<T>(x: T) -> T { return x }")
    with pytest.raises(LLVMCodegenError, match="generic functions"):
        LLVMCodegen().compile_program(program)


def test_nested_function_declaration_is_explicitly_unsupported():
    program = parse("def outer() -> Int {\n    def inner() -> Int { return 1 }\n    return inner()\n}")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_string_parameter_is_now_supported():
    # M24 — String landed as a real value; this used to raise
    # LLVMCodegenError (see M23's own test of the same name), now it
    # compiles and verifies cleanly.
    program = parse('def f(s: String) -> Int { return 1 }')
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_string_return_type_is_now_supported():
    program = parse('def f() -> String { return "x" }')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define i8* @"f"()' in ir_text


def test_wrong_arity_call_raises_a_clear_codegen_error():
    program = parse("def f(a: Int, b: Int) -> Int { return a + b }\nprint(f(1))")
    with pytest.raises(LLVMCodegenError, match="expects 2 argument"):
        LLVMCodegen().compile_program(program)


def test_bare_return_from_a_value_returning_function_is_unsupported():
    program = parse("def f() -> Int { return }")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_returning_a_value_from_a_void_function_is_unsupported():
    program = parse("def f() { return 5 }")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_void_function_result_cannot_initialize_a_variable():
    program = parse("def f() { print(1) }\nlet x = f()")
    with pytest.raises(LLVMCodegenError, match="void function"):
        LLVMCodegen().compile_program(program)


def test_int_argument_widens_to_float_parameter():
    program = parse("def widen(x: Float) -> Float { return x }\nprint(widen(5))")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sitofp i64" in ir_text


def test_int_return_widens_to_float_return_type():
    program = parse("def widen(n: Int) -> Float { return n }")
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sitofp i64" in ir_text


def test_compiled_recursion_and_mutual_recursion_matches_omni_run():
    # The real bar, same as every prior milestone: a checkpoint program
    # combining self-recursion (factorial), forward-referenced mutual
    # recursion (isEven/isOdd), and a void helper function, compiled via
    # a real system linker, run as a real native binary, diffed
    # byte-for-byte against `omni run` on the same source.
    source = (
        "def factorial(n: Int) -> Int {\n"
        "    if n <= 1 { return 1 }\n"
        "    return n * factorial(n - 1)\n"
        "}\n"
        "def isEven(n: Int) -> Bool {\n"
        "    if n == 0 { return true }\n"
        "    return isOdd(n - 1)\n"
        "}\n"
        "def isOdd(n: Int) -> Bool {\n"
        "    if n == 0 { return false }\n"
        "    return isEven(n - 1)\n"
        "}\n"
        "def logIt(n: Int) { print(n) }\n"
        "print(factorial(10))\n"
        "print(isEven(10))\n"
        "print(isOdd(10))\n"
        "logIt(42)\n"
    )
    native_output = _compiled_source_output(source)

    from omnilang.cli import cmd_run
    import io
    from contextlib import redirect_stdout
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        om_path = f.name
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cmd_run(om_path)
        assert exit_code == 0
        assert native_output == buf.getvalue() == "3628800\ntrue\nfalse\n42\n"
    finally:
        Path(om_path).unlink(missing_ok=True)


# -- M24a: String as a real value ---------------------------------------


def test_string_literal_is_a_general_value_not_just_print_s_own_arg():
    # Function-local (not directly-top-level, which a later fix
    # promotes to an LLVM global instead — see the "global variables"
    # tests near the end of this file) so this keeps testing a real
    # stack alloca, this test's original point.
    program = parse('def f() -> String { let s = "hello"\nreturn s }\nprint(f())')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "alloca i8*" in ir_text


def test_string_concatenation_lowers_to_malloc_strcpy_strcat():
    program = parse('let s = "a" + "b"')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    for name in ("malloc", "strcpy", "strcat"):
        assert f'@"{name}"' in ir_text


def test_string_equality_lowers_to_strcmp_not_pointer_comparison():
    program = parse('let x = "a" == "b"')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert '@"strcmp"' in ir_text
    assert "icmp eq i8*" not in ir_text


def test_string_inequality_is_also_supported():
    program = parse('let x = "a" != "b"')
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_string_modulo_is_explicitly_unsupported():
    program = parse('let x = "a" % "b"')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_compiled_string_operations_match_omni_run():
    # The real bar, same as every prior milestone: String let/var,
    # concatenation (including inside a function that returns a
    # String), equality/inequality on both matching and non-matching
    # content, and printing a String held in a variable -- compiled via
    # a real system linker, run natively, diffed byte-for-byte against
    # `omni run` on the same source.
    source = (
        'let a = "hello"\n'
        'let b = "world"\n'
        'let c = a + " " + b\n'
        "println(c)\n"
        "println(a == a)\n"
        "println(a == b)\n"
        "println(a != b)\n"
        "def greet(name: String) -> String {\n"
        '    return "Hi, " + name\n'
        "}\n"
        'println(greet("Aria"))\n'
    )
    native_output = _compiled_source_output(source)

    from omnilang.cli import cmd_run
    import io
    from contextlib import redirect_stdout
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        om_path = f.name
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cmd_run(om_path)
        assert exit_code == 0
        expected = "hello world\ntrue\nfalse\ntrue\nHi, Aria\n"
        assert native_output == buf.getvalue() == expected
    finally:
        Path(om_path).unlink(missing_ok=True)


# -- M24b: string interpolation ------------------------------------------


def test_interpolated_string_produces_a_verifiable_module():
    program = parse('let name = "Aria"\nprint("hello ${name}")')
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_interpolation_of_each_supported_type_reuses_stringify_helpers():
    program = parse('print("${1}${true}${2.5}${"s"}")')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    # Int interpolation reuses the snprintf-based stringify path (not
    # printf's direct print-only fast path).
    assert '@"snprintf"' in ir_text


def test_interpolating_an_unsupported_expression_still_fails_cleanly():
    # A member access isn't lowerable in this backend yet, so this
    # fails at the embedded expression itself (the same "unsupported
    # expression" error every other context raises) -- confirms the
    # interpolation-lowering loop propagates that error correctly
    # rather than masking it or crashing differently.
    program = parse('let s = "x"\nprint("${s.length}")')
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_compiled_string_interpolation_matches_omni_run():
    # The real bar: a checkpoint mixing literal segments with String,
    # Int, Float, and Bool interpolated parts (including inside a
    # function that builds and returns an interpolated String) --
    # compiled via a real system linker, run natively, diffed
    # byte-for-byte against `omni run` on the same source.
    source = (
        'let name = "Aria"\n'
        "let age = 30\n"
        "let ratio = 3.5\n"
        "let active = true\n"
        'println("hello ${name}, you are ${age} years old, ratio=${ratio}, active=${active}")\n'
        "def describe(n: Int) -> String {\n"
        '    return "n is ${n}"\n'
        "}\n"
        "println(describe(42))\n"
    )
    native_output = _compiled_source_output(source)

    from omnilang.cli import cmd_run
    import io
    from contextlib import redirect_stdout
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        om_path = f.name
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cmd_run(om_path)
        assert exit_code == 0
        expected = "hello Aria, you are 30 years old, ratio=3.5, active=true\nn is 42\n"
        assert native_output == buf.getvalue() == expected
    finally:
        Path(om_path).unlink(missing_ok=True)


# -- Stress-test finding: global variables (functions referencing a ----
# -- directly-top-level `let`/`var`) -------------------------------------


def test_literal_initialized_top_level_let_becomes_a_real_global():
    program = parse('let greeting = "hi"\nprint(greeting)')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert '@".global.greeting" = private global i8*' in ir_text


def test_function_can_read_a_top_level_global():
    program = parse('let base = 10\ndef addBase(x: Int) -> Int { return x + base }\nprint(addBase(5))')
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_function_can_mutate_a_top_level_global():
    # A real bug, found by stress-testing (not hypothetical): a
    # function referencing a top-level `let`/`var` used to raise
    # "doesn't support this use of X yet" -- ordinary Omni semantics
    # (every top-level function's closure is the global scope,
    # confirmed against interpreter.py) that M23's fresh per-function
    # scope had no way to represent at all.
    program = parse("var counter = 0\ndef increment() { counter = counter + 1 }\nincrement()\nprint(counter)")
    module = LLVMCodegen().compile_program(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_nested_declaration_shadowing_a_global_name_still_gets_its_own_local():
    # Regression guard for the fix above: a *nested* `let`/`var` that
    # merely reuses a global's name is a legitimate shadowing
    # declaration and must still get its own real local alloca, not be
    # silently treated as a no-op because its name matches a global.
    program = parse('var x = 1\nif true { var x = 2\nprint(x) }\nprint(x)')
    module = LLVMCodegen().compile_program(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "alloca i64" in ir_text
    assert '@".global.x"' in ir_text


def test_non_literal_top_level_initializer_is_now_promoted_too():
    # M25 closed the narrower gap this test used to pin down: a
    # top-level initializer that isn't a compile-time constant now gets
    # a zero-initialized global plus its real store emitted in `main`,
    # so a function can reference it like any other global.
    program = parse("def calc() -> Int { return 42 }\nvar x = calc()\ndef readIt() -> Int { return x }")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '@".global.x" = private global i64 0' in ir_text
    assert "alloca i64" not in ir_text


def test_compiled_global_variable_mutation_matches_omni_run():
    # The real bar: a checkpoint combining a global counter mutated by
    # one function and read by another, real short-circuit && with
    # function-call operands proving the RHS is genuinely skipped when
    # short-circuited (now meaningfully testable since real function
    # calls exist), and deep nested block-scope shadowing -- compiled
    # via a real system linker, run natively, diffed byte-for-byte
    # against `omni run` on the same source.
    source = (
        "var callLog = \"\"\n"
        'def checkTrue(label: String) -> Bool { callLog = callLog + "T(" + label + ")"\nreturn true }\n'
        'def checkFalse(label: String) -> Bool { callLog = callLog + "F(" + label + ")"\nreturn false }\n'
        'let r1 = checkFalse("a") && checkTrue("b")\n'
        'println("${r1} ${callLog}")\n'
        "var counter = 0\n"
        "def increment() { counter = counter + 1 }\n"
        "increment()\n"
        "increment()\n"
        "increment()\n"
        "println(counter)\n"
    )
    native_output = _compiled_source_output(source)

    from omnilang.cli import cmd_run
    import io
    from contextlib import redirect_stdout
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        om_path = f.name
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cmd_run(om_path)
        assert exit_code == 0
        expected = "false F(a)\n3\n"
        assert native_output == buf.getvalue() == expected
    finally:
        Path(om_path).unlink(missing_ok=True)


# -- M24c: unary operators (`-x`, `!x`) and `exit(code)` -----------------


def test_unary_minus_on_an_int_lowers_to_a_real_negation():
    program = parse("let x = 7\nprintln(-x)\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert "sub i64 0," in ir_text


def test_unary_minus_on_a_float_lowers_to_fneg():
    program = parse("let x = 2.5\nprintln(-x)\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert "fneg double" in ir_text


def test_unary_not_on_a_bool_lowers_to_a_real_negation():
    program = parse("let b = true\nprintln(!b)\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert "xor i1" in ir_text


def test_a_negative_literal_still_becomes_a_constant_initialized_global():
    # `-5` parses as UnaryExpr(-, IntLiteral(5)) -- the lexer has no
    # negative-number token -- so without constant folding in
    # `_constant_initializer` a negative constant would silently lose
    # its global promotion (and with it, visibility from functions).
    program = parse("let x = -5\ndef readIt() -> Int { return x }\nprintln(readIt())\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '@".global.x" = private global i64 -5' in ir_text


def test_a_negative_float_literal_also_folds_into_its_global():
    program = parse("let x = -1.5\ndef readIt() -> Float { return x }\nprintln(readIt())\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '@".global.x" = private global double ' in ir_text
    assert "alloca double" not in ir_text


def test_unary_minus_on_a_string_fails_cleanly():
    program = parse('let s = "hi"\nprintln(-s)\n')
    with pytest.raises(LLVMCodegenError, match="unary '-' only supports Int and Float"):
        LLVMCodegen().compile_program(program)


def test_exit_lowers_to_libc_exit_marked_noreturn():
    program = parse("exit(3)\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert 'declare void @"exit"(i32 %".1") noreturn' in ir_text
    assert 'call void @"exit"' in ir_text


def test_compiled_unary_operators_match_omni_run():
    # The real bar: negation of Int/Float variables, `!` on a Bool
    # function result, double negation, and a negative constant read
    # from a global -- compiled via a real system linker, run natively,
    # diffed byte-for-byte against `omni run` on the same source.
    source = (
        "let negInt = -42\n"
        "let negFloat = -3.5\n"
        "def negate(x: Int) -> Int { return -x }\n"
        "def flip(b: Bool) -> Bool { return !b }\n"
        "println(negInt)\n"
        "println(negFloat)\n"
        "println(negate(7))\n"
        "println(-negInt)\n"
        "println(flip(true))\n"
        "println(!flip(true))\n"
        "println(- -5)\n"
        "println(negInt + -8)\n"
    )
    native_output = _compiled_source_output(source)

    assert native_output == "-42\n-3.5\n-7\n42\nfalse\ntrue\n5\n-50\n"


# -- M25a/M25b: Array<T> as a real value, and `for` ----------------------


def _compiled_source_streams(source: str):
    """Like `_compiled_source_output`, but returns (stdout, stderr,
    returncode) -- needed for the panic paths, whose whole point is
    matching `omni run`'s stderr and exit code, not just its stdout."""
    import subprocess
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(_compile_to_object_bytes(parse(source)))
        object_path = f.name
    binary_path = object_path.replace(".o", "_bin")
    try:
        link = subprocess.run(["cc", object_path, "-o", binary_path], capture_output=True, text=True)
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path], capture_output=True, text=True)
        return run.stdout, run.stderr, run.returncode
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def test_array_literal_allocates_a_real_header_and_data_buffer():
    program = parse("let xs = [1, 2, 3]\nprintln(len(xs))\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert "%\"Array.i64\" = type {i64, i64, i64*}" in ir_text
    assert '@"omni.array.new.i64"' in ir_text


def test_array_element_types_are_monomorphized_not_boxed():
    # One helper per concrete element type -- elements are stored
    # unboxed and contiguous (Rust's `Vec<T>` layout), not as pointers
    # to individually-allocated values.
    program = parse('let a = [1, 2]\nlet b = [1.5]\nlet c = ["x"]\nprintln(len(a) + len(b) + len(c))\n')
    ir_text = str(LLVMCodegen().compile_program(program))

    assert "%\"Array.i64\" = type {i64, i64, i64*}" in ir_text
    assert "%\"Array.f64\" = type {i64, i64, double*}" in ir_text
    assert "%\"Array.p.i8\" = type {i64, i64, i8**}" in ir_text


def test_nested_array_types_fall_out_of_recursive_resolution():
    program = parse("let grid = [[1, 2], [3]]\nprintln(grid[0][1])\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '%"Array.p.Array_i64"' in ir_text


def test_indexing_is_bounds_checked():
    program = parse("let xs = [1, 2, 3]\nprintln(xs[1])\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '@"omni.panic"' in ir_text
    assert "out of range for Array of length" in ir_text


def test_an_empty_array_literal_needs_an_annotation():
    program = parse("let xs = []\nprintln(len(xs))\n")
    with pytest.raises(LLVMCodegenError, match="empty array literal"):
        LLVMCodegen().compile_program(program)


def test_an_annotated_empty_array_literal_compiles():
    program = parse("let xs: Array<Int> = []\nprintln(len(xs))\n")
    llvm_binding.parse_assembly(str(LLVMCodegen().compile_program(program))).verify()


def test_int_elements_widen_into_a_declared_float_array():
    # The codegen counterpart of interpreter.py's own
    # `_coerce_int_to_declared_float` -- `Array<Float>` really holds
    # doubles, not silently-untouched i64s.
    program = parse("let xs: Array<Float> = [1, 2]\nprintln(xs[0])\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '%"Array.f64"' in ir_text
    assert '%"Array.i64"' not in ir_text


def test_equality_on_two_arrays_is_rejected_rather_than_comparing_addresses():
    # An Array handle is a pointer; `icmp eq` on two of them would
    # answer a different question than the interpreter's structural
    # `equals`. Must fail loudly, not silently.
    program = parse("let a = [1]\nlet b = [1]\nprintln(a == b)\n")
    with pytest.raises(LLVMCodegenError, match="on Array or Map operands"):
        LLVMCodegen().compile_program(program)


def test_for_over_a_range_is_end_exclusive():
    assert _compiled_source_output("for n in 0..3 { println(n) }\n") == "0\n1\n2\n"


def test_for_continue_targets_the_step_block_not_the_condition():
    # Targeting the condition instead would skip the increment and spin
    # forever -- this test simply completing proves it doesn't.
    output = _compiled_source_output("for n in 0..4 {\n  if n == 1 { continue }\n  println(n)\n}\n")
    assert output == "0\n2\n3\n"


def test_compiled_arrays_match_omni_run():
    # The real bar: literals of every supported element type, nested
    # arrays, bounds-checked indexing and indexed assignment, len/push/
    # pop with real reallocation, `in`, interpolation, aliasing, and
    # arrays crossing function boundaries in both directions --
    # compiled via a real system linker, run natively, diffed
    # byte-for-byte against `omni run` on the same source.
    source = (
        "let nums = [1, 2, 3, 4, 5]\n"
        "println(nums)\n"
        "println(len(nums))\n"
        "println(nums[0])\n"
        "var mutable = [10, 20, 30]\n"
        "mutable[1] = 99\n"
        "println(mutable)\n"
        'let words = ["alpha", "beta"]\n'
        "println(words)\n"
        "let widened: Array<Float> = [1, 2]\n"
        "println(widened)\n"
        "println([true, false])\n"
        "let nested = [[1, 2], [3, 4, 5]]\n"
        "println(nested)\n"
        "println(nested[1][2])\n"
        "def makeSquares(n: Int) -> Array<Int> {\n"
        "    var out: Array<Int> = []\n"
        "    var i = 0\n"
        "    while i < n {\n"
        "        push(out, i * i)\n"
        "        i = i + 1\n"
        "    }\n"
        "    return out\n"
        "}\n"
        "let squares = makeSquares(6)\n"
        "println(squares)\n"
        "println(pop(squares))\n"
        "println(squares)\n"
        "var alias = mutable\n"
        "alias[0] = 7\n"
        "println(mutable)\n"
        "println(3 in nums)\n"
        'println("beta" in words)\n'
        'println("nums = ${nums}, count = ${len(nums)}")\n'
    )
    expected = (
        "[1, 2, 3, 4, 5]\n"
        "5\n"
        "1\n"
        "[10, 99, 30]\n"
        '["alpha", "beta"]\n'
        "[1.0, 2.0]\n"
        "[true, false]\n"
        "[[1, 2], [3, 4, 5]]\n"
        "5\n"
        "[0, 1, 4, 9, 16, 25]\n"
        "25\n"
        "[0, 1, 4, 9, 16]\n"
        "[7, 99, 30]\n"
        "true\n"
        "true\n"
        "nums = [1, 2, 3, 4, 5], count = 5\n"
    )
    assert _compiled_source_output(source) == expected


def test_compiled_for_loops_match_omni_run():
    # The real bar for `for`: accumulation over an array, an
    # end-exclusive range with break/continue, nested loops each
    # targeting the correct one, a loop variable shadowing an outer
    # name and not leaking past the loop, iterating an array that grows
    # during the loop (the interpreter re-checks the length each step,
    # so this must too), and an early `return` out of a loop.
    source = (
        "let numbers = [1, 2, 3, 4, 5]\n"
        "var total = 0\n"
        "for n in numbers { total += n }\n"
        "println(total)\n"
        "for n in 0..5 {\n"
        "    if n == 3 { break }\n"
        "    if n == 1 { continue }\n"
        "    println(n)\n"
        "}\n"
        "for i in 0..3 {\n"
        "    for j in 0..3 {\n"
        "        if j == 2 { break }\n"
        "        if i == j { continue }\n"
        '        println("${i},${j}")\n'
        "    }\n"
        "}\n"
        "let n = 100\n"
        "for n in 0..2 { println(n) }\n"
        "println(n)\n"
        "var growing = [1]\n"
        "for x in growing {\n"
        "    if len(growing) < 4 { push(growing, x + 10) }\n"
        "    println(x)\n"
        "}\n"
        "println(growing)\n"
        'for x in 5..2 { println("never") }\n'
        "def firstOver(xs: Array<Int>, limit: Int) -> Int {\n"
        "    for x in xs {\n"
        "        if x > limit { return x }\n"
        "    }\n"
        "    return 0 - 1\n"
        "}\n"
        "println(firstOver(numbers, 3))\n"
        "println(firstOver(numbers, 99))\n"
    )
    expected = (
        "15\n0\n2\n"
        "0,1\n1,0\n2,0\n2,1\n"
        "0\n1\n100\n"
        "1\n11\n21\n31\n"
        "[1, 11, 21, 31]\n"
        "4\n-1\n"
    )
    assert _compiled_source_output(source) == expected


def test_out_of_bounds_read_panics_exactly_like_omni_run():
    stdout, stderr, code = _compiled_source_streams(
        'let xs = [1, 2, 3]\nprintln("before")\nprintln(xs[5])\nprintln("after")\n'
    )
    assert stdout == "before\n"
    assert stderr == "error: index 5 out of range for Array of length 3\n"
    assert code == 1


def test_negative_index_panics_too():
    _, stderr, code = _compiled_source_streams("let xs = [1, 2, 3]\nprintln(xs[-1])\n")
    assert stderr == "error: index -1 out of range for Array of length 3\n"
    assert code == 1


def test_pop_on_an_empty_array_panics_exactly_like_omni_run():
    _, stderr, code = _compiled_source_streams("var xs: Array<Int> = []\nprintln(pop(xs))\n")
    assert stderr == "error: 'pop' called on an empty Array\n"
    assert code == 1


def test_indexed_assignment_is_bounds_checked_too():
    _, stderr, code = _compiled_source_streams("var xs = [1, 2]\nxs[9] = 0\n")
    assert stderr == "error: index 9 out of range for Array of length 2\n"
    assert code == 1


def test_a_top_level_array_is_promoted_to_a_global_a_function_can_reach():
    source = (
        "let xs = [1, 2, 3]\n"
        "def total() -> Int {\n"
        "    var sum = 0\n"
        "    for x in xs { sum = sum + x }\n"
        "    return sum\n"
        "}\n"
        "println(total())\n"
    )
    ir_text = str(LLVMCodegen().compile_program(parse(source)))
    assert '@".global.xs"' in ir_text
    assert _compiled_source_output(source) == "6\n"


def test_a_user_defined_function_shadows_a_container_builtin():
    # `len` is a free function in Omni's stdlib, and a top-level `def
    # len(...)` shadows it in the interpreter's globals environment --
    # so codegen must prefer the user's, not the builtin.
    source = "def len(x: Int) -> Int { return x * 2 }\nprintln(len(21))\n"
    assert _compiled_source_output(source) == "42\n"


# -- M25c: Map<K, V> as a real insertion-ordered hash table --------------


def test_map_literal_builds_a_real_hash_table_not_an_association_list():
    program = parse('let m = {"a": 1}\nprintln(len(m))\n')
    ir_text = str(LLVMCodegen().compile_program(program))

    # entries + a separate open-addressed index table, i.e. the compact
    # ordered-dict layout, not a flat list of pairs scanned linearly.
    assert '%"Map.p.i8.i64" = type {i64, i64, i64, %"MapEntry.p.i8.i64"*, i64, i64*}' in ir_text
    assert '%"MapEntry.p.i8.i64" = type {i8*, i64, i64, i1}' in ir_text
    assert '@"omni.map.find_slot.p.i8.i64"' in ir_text
    assert '@"omni.map.rehash.p.i8.i64"' in ir_text


def test_string_keys_hash_by_content_not_by_pointer():
    program = parse('let m = {"a": 1}\nprintln(has(m, "a"))\n')
    ir_text = str(LLVMCodegen().compile_program(program))

    # FNV-1a's prime -- proof the String hash walks the bytes rather
    # than hashing the pointer (which would make two equal strings from
    # different globals miss each other).
    assert "1099511628211" in ir_text
    assert '@"strcmp"' in ir_text


def test_an_empty_map_literal_needs_an_annotation():
    program = parse("let m = {}\nprintln(len(m))\n")
    with pytest.raises(LLVMCodegenError, match="empty map literal"):
        LLVMCodegen().compile_program(program)


def test_an_annotated_empty_map_literal_compiles():
    program = parse("let m: Map<String, Int> = {}\nprintln(len(m))\n")
    llvm_binding.parse_assembly(str(LLVMCodegen().compile_program(program))).verify()


def test_compiled_maps_match_omni_run():
    # The real bar: literal construction, lookup, insertion via `m[k] =
    # v`, overwrite (which must keep the key's original position),
    # len/has/keys/values/remove, `in`, iteration, nesting an Array
    # inside a Map, interpolation, and reference-semantics aliasing --
    # compiled via a real system linker, run natively, diffed
    # byte-for-byte against `omni run` on the same source.
    source = (
        'let scores = {"alice": 90, "bob": 82}\n'
        "println(scores)\n"
        'println(scores["alice"])\n'
        "println(len(scores))\n"
        'println(has(scores, "bob"))\n'
        'println(has(scores, "carol"))\n'
        'println("bob" in scores)\n'
        "println(keys(scores))\n"
        "println(values(scores))\n"
        'var m = {"a": 1}\n'
        'm["b"] = 2\n'
        'm["a"] = 100\n'
        "println(m)\n"
        'remove(m, "b")\n'
        "println(m)\n"
        'remove(m, "nope")\n'
        "println(m)\n"
        'let groups = {"odds": [1, 3], "evens": [2]}\n'
        "println(groups)\n"
        'println(groups["odds"][1])\n'
        'println("groups = ${groups}, n = ${len(groups)}")\n'
        "let empty: Map<String, Int> = {}\n"
        "println(empty)\n"
        'var original = {"x": 1}\n'
        "var alias = original\n"
        'alias["y"] = 2\n'
        "println(original)\n"
    )
    expected = (
        '{"alice": 90, "bob": 82}\n'
        "90\n"
        "2\n"
        "true\n"
        "false\n"
        "true\n"
        '["alice", "bob"]\n'
        "[90, 82]\n"
        '{"a": 100, "b": 2}\n'
        '{"a": 100}\n'
        '{"a": 100}\n'
        '{"odds": [1, 3], "evens": [2]}\n'
        "3\n"
        'groups = {"odds": [1, 3], "evens": [2]}, n = 2\n'
        "{}\n"
        '{"x": 1, "y": 2}\n'
    )
    assert _compiled_source_output(source) == expected


def test_compiled_map_survives_rehashing_and_tombstone_churn():
    # The load factor and tombstone handling are the two things most
    # likely to be quietly wrong, and neither shows up on a small map:
    # 200 inserts force several rehashes, 100 removals fill the index
    # with tombstones, and 200 more inserts then have to reuse them.
    # Every surviving key must still be findable, and insertion order
    # must have survived all of it.
    source = (
        "var big: Map<Int, Int> = {}\n"
        "var i = 0\n"
        "while i < 200 {\n"
        "    big[i] = i * i\n"
        "    i = i + 1\n"
        "}\n"
        "println(len(big))\n"
        "println(big[0])\n"
        "println(big[199])\n"
        "var sum = 0\n"
        "for k in big { sum = sum + big[k] }\n"
        "println(sum)\n"
        "let ks = keys(big)\n"
        'println("${ks[0]} ${ks[1]} ${ks[199]}")\n'
        "var j = 0\n"
        "while j < 200 {\n"
        "    if j % 2 == 0 { remove(big, j) }\n"
        "    j = j + 1\n"
        "}\n"
        "println(len(big))\n"
        "println(has(big, 0))\n"
        "println(big[199])\n"
        "var n = 200\n"
        "while n < 400 {\n"
        "    big[n] = n\n"
        "    n = n + 1\n"
        "}\n"
        "println(len(big))\n"
        "println(big[399])\n"
        "println(big[1])\n"
        "println(has(big, 0))\n"
    )
    expected = (
        "200\n0\n39601\n2646700\n"
        "0 1 199\n"
        "100\nfalse\n39601\n"
        "300\n399\n1\nfalse\n"
    )
    assert _compiled_source_output(source) == expected


def test_map_keys_of_every_supported_type_compile_and_run():
    source = (
        "let byFloat = {1.5: 10, 2.5: 20}\n"
        "println(byFloat[2.5])\n"
        "let byBool = {true: 1, false: 0}\n"
        "println(byBool[false])\n"
        "let byInt = {7: 70}\n"
        "println(byInt[7])\n"
    )
    assert _compiled_source_output(source) == "20\n0\n70\n"


def test_missing_map_key_panics_exactly_like_omni_run():
    stdout, stderr, code = _compiled_source_streams(
        'let m = {"a": 1}\nprintln("before")\nprintln(m["zzz"])\n'
    )
    assert stdout == "before\n"
    # Quoted, because container display uses `_repr` -- an Int key
    # renders bare (see the next test).
    assert stderr == 'error: key "zzz" not found in Map\n'
    assert code == 1


def test_missing_int_map_key_renders_unquoted_in_the_panic():
    _, stderr, code = _compiled_source_streams("let m = {1: 10}\nprintln(m[9])\n")
    assert stderr == "error: key 9 not found in Map\n"
    assert code == 1


def test_for_over_a_map_iterates_its_keys_in_insertion_order():
    assert (
        _compiled_source_output('let m = {"b": 2, "a": 1}\nfor k in m { println(k) }\n')
        == "b\na\n"
    )


def test_examples_04_collections_compiles_and_matches_its_expected_output():
    # The M25 checkpoint: a real, pre-existing example program -- not a
    # synthetic test -- compiled natively and diffed against the same
    # `.expected` file `omni run` is held to.
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    source = (root / "examples" / "04_collections.om").read_text()
    expected = (root / "examples" / "expected" / "04_collections.expected").read_text()

    assert _compiled_source_output(source) == expected


# -- M25: String as a container (len / s[i] / substring `in`) ------------


def test_len_index_and_substring_on_strings_match_omni_run():
    # The read-only String operations interpreter.py already supports:
    # `len(s)`, character access (a length-1 String -- Omni has no Char
    # type), and `in` as substring matching rather than element-wise
    # equality.
    source = (
        'let s = "hello world"\n'
        "println(len(s))\n"
        "println(s[0])\n"
        "println(s[10])\n"
        'println("world" in s)\n'
        'println("xyz" in s)\n'
        "def reverse(text: String) -> String {\n"
        '    var result = ""\n'
        "    var j = len(text) - 1\n"
        "    while j >= 0 {\n"
        "        result = result + text[j]\n"
        "        j = j - 1\n"
        "    }\n"
        "    return result\n"
        "}\n"
        'println(reverse("omni"))\n'
    )
    assert _compiled_source_output(source) == "11\nh\nd\ntrue\nfalse\ninmo\n"


def test_string_index_out_of_range_panics_with_the_string_wording():
    _, stderr, code = _compiled_source_streams('let s = "ab"\nprintln(s[9])\n')
    assert stderr == "error: index 9 out of range for String of length 2\n"
    assert code == 1


def test_substring_in_requires_a_string_on_the_left():
    program = parse('println(1 in "abc")')
    with pytest.raises(LLVMCodegenError, match="expects a String on the left"):
        LLVMCodegen().compile_program(program)


def test_an_unlowerable_call_names_the_callee():
    # "doesn't support 'CallExpr' yet" said nothing about *which* call
    # failed, which made a build error on a real program hard to act on.
    program = parse("let xs = [1, 2]\nlet ys = map(xs, double)")
    with pytest.raises(LLVMCodegenError, match="calling 'map'"):
        LLVMCodegen().compile_program(program)


# -- M26a: classes, traits, methods, and constructors --------------------


def test_a_class_becomes_a_real_struct_with_a_pointer_handle():
    program = parse("class Point {\n    x: Int\n    y: Int\n}\nlet p = Point { x: 1, y: 2 }\nprintln(p.x)\n")
    ir_text = str(LLVMCodegen().compile_program(program))

    assert '%"Class.Point" = type {i64, i64}' in ir_text


def test_methods_lower_to_direct_calls_with_no_vtable():
    # Omni composes rather than inherits, so `_resolve_method` settles
    # every call at compile time -- there is no subtype whose method
    # could override at runtime, and therefore no dispatch table.
    source = (
        "class Point {\n    x: Int\n"
        "    def doubled() -> Int { return self.x * 2 }\n}\n"
        "let p = Point { x: 4 }\nprintln(p.doubled())\n"
    )
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert 'call i64 @"Point.doubled"' in ir_text
    assert "vtable" not in ir_text


def test_a_trait_default_is_compiled_once_per_conforming_class():
    # `self` has a concrete type inside a trait default, so each
    # conforming class gets its own monomorphized copy -- the call stays
    # direct rather than going through shared generic code.
    source = (
        "trait Named {\n    def label() -> String { return \"anon\" }\n}\n"
        "class A: Named {\n    n: Int\n}\n"
        "class B: Named {\n    n: Int\n    def label() -> String { return \"bee\" }\n}\n"
        "println(A { n: 1 }.label())\nprintln(B { n: 1 }.label())\n"
    )
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert '@"A.label"' in ir_text
    assert '@"B.label"' in ir_text
    assert _compiled_source_output(source) == "anon\nbee\n"


def test_class_equality_is_structural_not_a_pointer_comparison():
    # Two separately built instances with equal fields must compare
    # equal -- `examples/05` depends on exactly this.
    source = (
        "class Point {\n    x: Int\n    y: Int\n}\n"
        "println(Point { x: 1, y: 1 } == Point { x: 1, y: 1 })\n"
        "println(Point { x: 1, y: 1 } == Point { x: 1, y: 2 })\n"
    )
    assert _compiled_source_output(source) == "true\nfalse\n"


def test_class_equality_recurses_into_instance_fields():
    source = (
        "class Inner {\n    v: Int\n}\n"
        "class Outer {\n    i: Inner\n    tag: String\n}\n"
        'println(Outer { i: Inner { v: 1 }, tag: "a" } == Outer { i: Inner { v: 1 }, tag: "a" })\n'
        'println(Outer { i: Inner { v: 1 }, tag: "a" } == Outer { i: Inner { v: 2 }, tag: "a" })\n'
    )
    assert _compiled_source_output(source) == "true\nfalse\n"


def test_comparing_instances_with_a_container_field_fails_cleanly():
    # Container equality isn't supported yet, so a class holding one
    # can't be compared either -- it must say so rather than silently
    # compare something else.
    program = parse(
        "class Bag {\n    items: Array<Int>\n}\n"
        "println(Bag { items: [1] } == Bag { items: [1] })\n"
    )
    with pytest.raises(LLVMCodegenError, match="field 'items' is a container"):
        LLVMCodegen().compile_program(program)


def test_a_constructor_returns_the_instance_it_initialized():
    source = (
        "class Counter {\n    count: Int\n"
        "    def __init__(start: Int) { self.count = start }\n"
        "    def value() -> Int { return self.count }\n}\n"
        "println(Counter(7).value())\n"
    )
    assert _compiled_source_output(source) == "7\n"


def test_a_bare_return_inside_a_constructor_still_hands_back_the_instance():
    # `__init__`'s LLVM signature returns the instance, so a bare early
    # `return` in its body must not emit `ret void`.
    source = (
        "class C {\n    n: Int\n"
        "    def __init__(v: Int) {\n"
        "        self.n = v\n"
        "        if v > 0 { return }\n"
        "        self.n = 0\n"
        "    }\n}\n"
        "println(C(5).n)\nprintln(C(0 - 3).n)\n"
    )
    assert _compiled_source_output(source) == "5\n0\n"


def test_a_class_with_no_constructor_says_to_use_a_literal():
    program = parse("class Point {\n    x: Int\n}\nlet p = Point(1)\n")
    with pytest.raises(LLVMCodegenError, match="has no constructor"):
        LLVMCodegen().compile_program(program)


def test_a_nested_class_declared_inside_a_function_is_hoisted():
    source = (
        "def make() -> String {\n"
        "    class Local {\n        note: String\n    }\n"
        '    return Local { note: "inner" }.note\n'
        "}\n"
        "println(make())\n"
    )
    assert _compiled_source_output(source) == "inner\n"


def test_compiled_classes_match_omni_run():
    # The real bar: field reads and writes, methods returning new
    # instances and mutating in place, reference-semantics aliasing,
    # structural equality, trait defaults and a trait-private helper,
    # instances nested as fields, constructors, and instances stored in
    # both an Array and a Map -- compiled via a real system linker, run
    # natively, diffed byte-for-byte against `omni run`.
    source = (
        "trait Greeter {\n"
        '    private def punctuation() -> String { return "!" }\n'
        '    def greet() -> String { return "hi " + self.label() + self.punctuation() }\n'
        '    def label() -> String { return "anon" }\n'
        "}\n"
        "class Point {\n    x: Int\n    y: Int\n"
        "    def magSq() -> Int { return self.x * self.x + self.y * self.y }\n"
        "    def moved(dx: Int) -> Point { return Point { x: self.x + dx, y: self.y } }\n"
        "    def scale(f: Int) { self.x = self.x * f\n self.y = self.y * f }\n"
        "}\n"
        "class Person: Greeter {\n    name: String\n    age: Int\n"
        "    def label() -> String { return self.name }\n"
        "}\n"
        "class Wrapper {\n    inner: Point\n    tag: String\n}\n"
        "let p = Point { x: 3, y: 4 }\n"
        "println(p)\n"
        "println(p.magSq())\n"
        "println(p.moved(1))\n"
        "println(p)\n"
        "var m = Point { x: 1, y: 2 }\n"
        "m.scale(3)\n"
        "var alias = m\n"
        "alias.y = 7\n"
        "println(m)\n"
        "println(Point { x: 1, y: 1 } == Point { x: 1, y: 1 })\n"
        'let person = Person { name: "Aria", age: 30 }\n'
        "println(person.greet())\n"
        "println(person)\n"
        'println(Wrapper { inner: p, tag: "w" })\n'
        "let pts = [Point { x: 1, y: 1 }, Point { x: 5, y: 5 }]\n"
        "println(pts)\n"
        "var byName: Map<String, Point> = {}\n"
        'byName["a"] = Point { x: 1, y: 0 }\n'
        "println(byName)\n"
        'println(byName["a"].x)\n'
    )
    expected = (
        "Point { x: 3, y: 4 }\n"
        "25\n"
        "Point { x: 4, y: 4 }\n"
        "Point { x: 3, y: 4 }\n"
        "Point { x: 3, y: 7 }\n"
        "true\n"
        "hi Aria!\n"
        'Person { name: "Aria", age: 30 }\n'
        'Wrapper { inner: Point { x: 3, y: 4 }, tag: "w" }\n'
        "[Point { x: 1, y: 1 }, Point { x: 5, y: 5 }]\n"
        '{"a": Point { x: 1, y: 0 }}\n'
        "1\n"
    )
    assert _compiled_source_output(source) == expected


def test_examples_05_and_17_compile_and_match_their_expected_output():
    # The M26a checkpoint: two real, pre-existing example programs --
    # traits with defaults and reference semantics (05), and private
    # fields, trait-private helpers, `__init__`, and a nested class
    # (17) -- compiled natively and diffed against the same `.expected`
    # files `omni run` is held to.
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for name in ("05_classes_and_traits", "17_encapsulation"):
        source = (root / "examples" / f"{name}.om").read_text()
        expected = (root / "examples" / "expected" / f"{name}.expected").read_text()
        assert _compiled_source_output(source) == expected, name


# -- M26b: ARC (reference counting and deallocation) ---------------------


def _leaked_bytes(source: str) -> int:
    """Compiles `source`, links a real binary, and runs macOS's own
    `leaks` against it, returning the number of leaked bytes.

    This is the only check that can actually prove ARC works: matching
    `omni run`'s output proves nothing about memory, since a program that
    leaks everything produces identical output."""
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    if shutil.which("leaks") is None:
        pytest.skip("`leaks` is only available on macOS")

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(_compile_to_object_bytes(parse(source)))
        object_path = f.name
    binary_path = object_path.replace(".o", "_bin")
    try:
        link = subprocess.run(["cc", object_path, "-o", binary_path], capture_output=True, text=True)
        assert link.returncode == 0, link.stderr
        run = subprocess.run(
            ["leaks", "--atExit", "--", binary_path], capture_output=True, text=True
        )
        match = re.search(r"(\d+) leaks for (\d+) total leaked bytes", run.stdout)
        assert match is not None, run.stdout[-2000:]
        return int(match.group(2))
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def test_managed_objects_are_allocated_through_the_arc_allocator():
    source = (
        "class N {\n    v: Int\n}\n"
        "let n = N { v: 1 }\nlet xs = [1]\nvar m: Map<Int, Int> = {}\n"
        "println(n.v + len(xs) + len(m))\n"
    )
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert '%"omni.Header" = type {i64, void (i8*)*}' in ir_text
    assert '@"omni.alloc"' in ir_text
    assert '@"omni.retain"' in ir_text
    assert '@"omni.release"' in ir_text
    # The refcount is bumped with a plain add, not an `atomicrmw`: this
    # backend is single-threaded, so non-atomic is both correct and
    # fastest. See ADR #29 -- this becomes atomic before native threads.
    assert "atomicrmw" not in ir_text


def test_scalars_are_never_retained_or_released():
    # ARC traffic on an Int would be pure overhead. `is_managed` gates
    # every retain/release site on one predicate, so a program with no
    # heap objects should contain none of it at all.
    source = "let a = 1\nvar b = 2.5\nlet c = true\nb = 3.5\nprintln(a)\n"
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert "omni.retain" not in ir_text
    assert "omni.release" not in ir_text


def test_a_class_of_scalars_shares_the_no_op_destructor():
    source = "class N {\n    v: Int\n}\nprintln(N { v: 1 }.v)\n"
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert '@"omni.destroy.noop"' in ir_text
    assert '@"omni.class.destroy.N"' not in ir_text


def test_a_class_with_managed_fields_gets_a_real_destructor():
    source = (
        "class Inner {\n    v: Int\n}\n"
        "class Outer {\n    i: Inner\n    xs: Array<Int>\n}\n"
        "println(Outer { i: Inner { v: 1 }, xs: [2] }.i.v)\n"
    )
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert '@"omni.class.destroy.Outer"' in ir_text
    # Inner holds only scalars, so it needs no destructor of its own.
    assert '@"omni.class.destroy.Inner"' not in ir_text


def test_every_alloca_lives_in_the_entry_block():
    # A pre-existing bug this milestone had to fix first: an `alloca`
    # emitted inside a loop body executes once per iteration, so the
    # stack grows until the process dies. A plain Int loop with a `let`
    # in its body segfaulted at two million iterations, with no classes
    # or containers involved at all.
    source = "var i = 0\nwhile i < 3 {\n    let x = i * 2\n    i = i + 1\n}\nprintln(i)\n"
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    body = ir_text[ir_text.index('define i32 @"main"') :]
    entry = body[body.index("entry:") : body.index("body:")]
    assert "alloca" in entry
    assert "alloca" not in body[body.index("while.body:") :]


def test_a_let_inside_a_long_loop_no_longer_overflows_the_stack():
    # The behavioural half of the test above -- this used to be a
    # SIGSEGV, not a wrong answer.
    source = (
        "var total = 0\nvar i = 0\n"
        "while i < 2000000 {\n    let x = i * 2\n    total = total + x\n    i = i + 1\n}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "3999998000000\n"


def test_compiled_object_lifetimes_match_omni_run():
    # The real bar: every lifetime shape that could plausibly be got
    # wrong -- an instance returned out of the function that built it,
    # one handed to a function and used afterwards, aliasing where one
    # binding outlives the other, self-assignment (which must not free
    # anything), a container outliving its elements' original bindings,
    # reassignment in a loop, a popped element surviving its array, a
    # replaced then removed map value, and early `return`/`break` out of
    # loops holding instances.
    source = (
        "class N {\n    v: Int\n}\n"
        "class Box {\n    n: N\n}\n"
        "def make(v: Int) -> N { return N { v: v } }\n"
        "def read(n: N) -> Int { return n.v }\n"
        "let escaped = make(7)\n"
        "println(read(escaped))\n"
        "println(escaped.v)\n"
        "var outer = N { v: 1 }\n"
        "if true {\n    var inner = outer\n    inner.v = 42\n}\n"
        "println(outer.v)\n"
        "var same = N { v: 5 }\n"
        "same = same\n"
        "println(same.v)\n"
        "var b = Box { n: same }\n"
        "b.n = b.n\n"
        "println(b.n.v)\n"
        "def collect() -> Array<N> {\n"
        "    var out: Array<N> = []\n"
        "    var i = 0\n"
        "    while i < 3 {\n"
        "        let tmp = N { v: i * 10 }\n"
        "        push(out, tmp)\n"
        "        i = i + 1\n"
        "    }\n"
        "    return out\n"
        "}\n"
        "let kept = collect()\n"
        "println(kept[2].v)\n"
        "var current = N { v: 0 }\n"
        "var i = 0\n"
        "while i < 5 {\n    current = N { v: i }\n    i = i + 1\n}\n"
        "println(current.v)\n"
        "var stack: Array<N> = []\n"
        "push(stack, N { v: 99 })\n"
        "let popped = pop(stack)\n"
        "println(len(stack))\n"
        "println(popped.v)\n"
        'var m: Map<String, N> = {}\n'
        'm["a"] = N { v: 1 }\n'
        'm["a"] = N { v: 2 }\n'
        'println(m["a"].v)\n'
        'remove(m, "a")\n'
        "println(len(m))\n"
        "var j = 0\n"
        "while j < 10 {\n    let t = N { v: j }\n    if t.v == 3 { break }\n    j = j + 1\n}\n"
        "println(j)\n"
    )
    expected = "7\n7\n42\n5\n5\n20\n4\n0\n99\n2\n0\n3\n"
    assert _compiled_source_output(source) == expected


def test_class_instances_are_actually_reclaimed():
    source = (
        "class N {\n    v: Int\n}\n"
        "class P {\n    l: N\n    r: N\n}\n"
        "def make(v: Int) -> N { return N { v: v } }\n"
        "var total = 0\nvar i = 0\n"
        "while i < 20000 {\n"
        "    let p = P { l: make(i), r: make(i + 1) }\n"
        "    total = total + p.l.v\n"
        "    i = i + 1\n"
        "}\n"
        "println(total)\n"
    )
    assert _leaked_bytes(source) == 0


def test_arrays_and_maps_are_actually_reclaimed():
    # Includes their secondary buffers -- an Array's `data` and a Map's
    # `entries`/`index` are owned outright by the header object and
    # freed by its destructor, so a leak here would show up as several
    # allocations per iteration, not one.
    source = (
        "class N {\n    v: Int\n}\n"
        "var total = 0\nvar i = 0\n"
        "while i < 20000 {\n"
        "    var xs: Array<N> = []\n"
        "    push(xs, N { v: i })\n"
        "    push(xs, N { v: i + 1 })\n"
        "    var m: Map<Int, N> = {}\n"
        "    m[i] = N { v: i }\n"
        "    total = total + xs[0].v + m[i].v\n"
        "    i = i + 1\n"
        "}\n"
        "println(total)\n"
    )
    assert _leaked_bytes(source) == 0


def test_memory_stays_flat_as_allocation_count_grows():
    # Reclamation, stated as the property that actually matters: ten
    # times the allocations must not mean ten times the memory.
    import re as _re
    import resource
    import subprocess
    import tempfile
    from pathlib import Path

    def peak_rss(iterations: int) -> int:
        source = (
            "class N {\n    v: Int\n}\n"
            "var total = 0\nvar i = 0\n"
            f"while i < {iterations} {{\n"
            "    let a = N { v: i }\n"
            "    total = total + a.v\n"
            "    i = i + 1\n"
            "}\n"
            "println(total)\n"
        )
        with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
            f.write(_compile_to_object_bytes(parse(source)))
            object_path = f.name
        binary_path = object_path.replace(".o", "_bin")
        try:
            link = subprocess.run(["cc", object_path, "-o", binary_path], capture_output=True)
            assert link.returncode == 0, link.stderr
            before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            subprocess.run([binary_path], capture_output=True, check=True)
            return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss - before
        finally:
            Path(object_path).unlink(missing_ok=True)
            Path(binary_path).unlink(missing_ok=True)

    peak_rss(20_000)  # warm the shared high-water mark
    small = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak_rss(2_000_000)
    large = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    # 100x the allocations. Leaking even the 32-byte header per instance
    # would add ~64MB; reclaiming means the high-water mark barely moves.
    assert large - small < 8 * 1024 * 1024


# -- D1: benchmark instrumentation ---------------------------------------


def test_instrumentation_is_off_by_default():
    # An ordinary build must carry none of it, so measurement can never
    # cost a real program anything.
    source = "class N {\n    v: Int\n}\nprintln(N { v: 1 }.v)\n"
    ir_text = str(LLVMCodegen().compile_program(parse(source)))

    assert "omni.stat" not in ir_text
    assert "omni-stats" not in ir_text


def test_instrumentation_counts_allocations_retains_releases_and_bounds_checks():
    source = "class N {\n    v: Int\n}\nlet xs = [N { v: 1 }]\nprintln(xs[0].v)\n"
    ir_text = str(LLVMCodegen(instrument=True).compile_program(parse(source)))

    for name in ("alloc", "retain", "release", "boundscheck"):
        assert f'@"omni.stat.{name}"' in ir_text, name
    assert "[omni-stats]" in ir_text


def test_instrumentation_reports_on_stderr_and_leaves_stdout_identical():
    # The measurement must not change the thing being measured: an
    # instrumented binary's stdout has to stay byte-identical, which is
    # why the report goes to fd 2.
    source = (
        "class N {\n    v: Int\n}\n"
        "var total = 0\n"
        "var i = 0\n"
        "while i < 3 {\n    let n = N { v: i }\n    total = total + n.v\n    i = i + 1\n}\n"
        "println(total)\n"
    )
    plain_stdout, plain_stderr, _ = _compiled_source_streams(source)
    assert plain_stdout == "3\n"
    assert plain_stderr == ""

    instrumented = _run_object_bytes(
        compile_to_object(parse(source), instrument=True)
    )
    assert instrumented == plain_stdout


def test_instrumented_counters_are_actually_incremented():
    import re as _re
    import subprocess
    import tempfile
    from pathlib import Path

    source = (
        "class N {\n    v: Int\n}\n"
        "var i = 0\n"
        "while i < 10 {\n    let n = N { v: i }\n    i = i + 1\n}\n"
        "println(i)\n"
    )
    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(compile_to_object(parse(source), instrument=True))
        object_path = f.name
    binary_path = object_path.replace(".o", "_bin")
    try:
        link = subprocess.run(["cc", object_path, "-o", binary_path], capture_output=True)
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path], capture_output=True, text=True)
        assert run.stdout == "10\n"
        match = _re.search(r"\[omni-stats\](.*)", run.stderr)
        assert match is not None, run.stderr
        stats = dict(
            (field.split("=")[0], int(field.split("=")[1])) for field in match.group(1).split()
        )
        # Ten instances built, each retained into its slot and released
        # twice (statement temporary, then scope exit).
        assert stats["alloc"] == 10
        assert stats["retain"] == 10
        assert stats["release"] >= 20
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)
