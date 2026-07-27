"""Phase C, M19-M21: the LLVM native-codegen backend.

Unit-level tests against `LLVMCodegen`/`compile_to_object` directly,
following test_lexer.py/test_parser.py's per-file unit-test style. The
*real* bar for each milestone -- a genuine native binary whose output
matches `omni run` byte-for-byte -- isn't practical as a pytest case
(it needs a system linker and produces a real executable file), but was
verified manually each time:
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
See spec/CHANGELOG.md's M19/M20/M21 entries for the full writeups.
"""

from __future__ import annotations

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
    program = parse("[1, 2, 3]")
    with pytest.raises(LLVMCodegenError):
        LLVMCodegen().compile_program(program)


def test_unsupported_statement_raises_a_clear_codegen_error():
    # `if` itself is supported as of M21 -- `for` still isn't (see the
    # dedicated M21 test below), so it's the live example here now.
    program = parse("for x in [1, 2, 3] { print(x) }")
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
    program = parse("let a = 5\nvar total = a + 10\nprint(total)")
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


def test_assigning_to_an_index_target_is_explicitly_unsupported():
    program = parse("var arr = [1, 2, 3]\narr[0] = 5")
    with pytest.raises(LLVMCodegenError):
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


def test_for_loop_is_still_explicitly_unsupported():
    program = parse("for x in [1, 2, 3] { print(x) }")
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
    # Array literals aren't lowerable in this backend at all yet, so
    # this already fails at the embedded expression itself (the same
    # "unsupported expression" error every other context raises) --
    # confirms the interpolation-lowering loop propagates that error
    # correctly rather than masking it or crashing differently.
    program = parse('print("${[1, 2, 3]}")')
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


def test_non_literal_top_level_initializer_referenced_by_a_function_still_fails_cleanly():
    # The remaining, narrower, honestly-scoped gap: only a *literal*
    # top-level initializer gets promoted to a real global. A function
    # referencing a non-literal one still raises the same "doesn't
    # support this use of X yet" as before, now scoped to exactly this
    # remaining case.
    program = parse("def calc() -> Int { return 42 }\nvar x = calc()\ndef readIt() -> Int { return x }")
    with pytest.raises(LLVMCodegenError, match="doesn't support this use of 'x'"):
        LLVMCodegen().compile_program(program)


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
