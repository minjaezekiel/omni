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

import pathlib
import re

import llvmlite.binding as llvm_binding
import pytest

from omnilang.ffi import link_flags
from omnilang.errors import OmniTypeError
from omnilang.infer import TypeChecker
from omnilang.linker import executable_path, have_linker
from omnilang.linker import link as link_object
from omnilang.llvm_codegen import (
    IMMORTAL_REFCOUNT,
    LLVMCodegenError,
    compile_to_object,
    run_pass_pipeline,
)
from omnilang.llvm_from_ir import compile_typed_program
from omnilang.parser import parse


def _module(program, *, instrument: bool = False):
    """Source or AST -> checked -> OmniIR -> LLVM module.

    Every test in this file goes through here, which is the same route
    `compile_to_object` takes, so an assertion about the emitted LLVM is
    an assertion about what `omni build` actually produces. Before D2d's
    cleanup these tests called `LLVMCodegen().compile_program`, a second
    backend that had already stopped being the one that ships.
    """
    if isinstance(program, str):
        program = parse(program)
    typed = TypeChecker().check_program(program, {}, "")
    return compile_typed_program(typed, instrument=instrument)


def test_hello_world_program_produces_a_verifiable_module():
    program = parse('print("Hello, Omni!")')
    module = _module(program)

    mod_ref = llvm_binding.parse_assembly(str(module))
    mod_ref.verify()  # raises if llvmlite's own verifier rejects it


def test_hello_world_module_declares_and_calls_puts():
    program = parse('print("Hello, Omni!")')
    module = _module(program)
    ir_text = str(module)

    assert 'declare i32 @"puts"' in ir_text
    assert 'call i32 @"puts"' in ir_text


def test_string_literal_becomes_a_null_terminated_global_constant():
    program = parse('println("hi")')
    module = _module(program)
    ir_text = str(module)

    # "hi" (2 bytes) + a null terminator = a 3-byte array constant.
    assert "[3 x i8]" in ir_text
    assert 'c"hi\\00"' in ir_text


def test_repeated_identical_string_literals_share_one_global():
    program = parse('print("same") print("same")')
    module = _module(program)

    string_globals = [g for g in module.global_values if g.name.startswith(".str.")]
    assert len(string_globals) == 1


def test_main_returns_zero():
    program = parse('print("ok")')
    module = _module(program)
    ir_text = str(module)

    assert "ret i32 0" in ir_text


def test_print_and_println_are_both_supported():
    for source in ('print("a")', 'println("a")'):
        program = parse(source)
        module = _module(program)
        llvm_binding.parse_assembly(str(module)).verify()


def test_unsupported_expression_raises_a_clear_codegen_error():
    # Array and Map literals became real values in M25; a member
    # access is the live example of a still-unsupported expression now
    # (it needs classes, which this backend doesn't have yet).
    program = parse('let s = "x"\nlet n = s.length')
    with pytest.raises(OmniTypeError, match="cannot access '.length' on a String"):
        _module(program)


def test_every_statement_the_checker_accepts_now_lowers():
    """The counterpart of the test this replaces.

    `if`/`while`/`for` landed in M21/M25, `match` in M29, generic
    functions in M36 and `extern` in M38 — so there is no statement left
    for "unsupported statement" to point at. The `doesn't support
    '<Node>'` diagnostic stays as the fallback for a *future* node; what
    is worth asserting now is that the last one on that list really did
    close, which is what a compiled `extern` proves.
    """
    program = parse('extern def labs(x: Int) -> Int from "libc"\nprintln(labs(0 - 1))\n')
    ir_text = str(_module(program))
    assert "declare i64 @\"labs\"(i64" in ir_text


def test_print_with_multiple_arguments_raises_a_clear_codegen_error():
    program = parse('print("a", "b")')
    with pytest.raises(LLVMCodegenError):
        _module(program)


def test_compile_to_object_produces_real_object_bytes():
    program = parse('print("Hello, Omni!")')
    object_bytes = compile_to_object(program)

    assert isinstance(object_bytes, bytes)
    assert len(object_bytes) > 0


# -- M20: let/var, Int/Bool arithmetic, short-circuit &&/||, print -----


def test_a_function_local_is_an_ssa_value_with_no_stack_slot():
    # This asserted `alloca i64`/`store i64`/`load i64` until D2d's
    # cleanup, because the AST tree walk gave every `let`/`var` a stack
    # slot: walking an AST, it could not tell a binding from a mutable
    # location. OmniIR builds SSA (Braun et al.), so a local that is
    # never reassigned is just a value — which is where D2's -85.7% in
    # RC operations came from, not from any optimisation pass.
    #
    # A *directly top-level* `let`/`var` is still promoted to a real
    # LLVM global (see the global-variable section below); this one is
    # inside a function body.
    program = parse("def go() -> Int { let a = 5\nvar total = a + 10\nreturn total }\nprint(go())")
    ir_text = str(_module(program))

    body = ir_text[ir_text.index('define i64 @"go"') :]
    body = body[: body.index("\n}\n")]
    assert "alloca" not in body, body
    # Both operands reach the addition as SSA values — as *constants*
    # here, since neither local needed a slot to be read back out of.
    # M39 made the addition itself a call to the checked helper; the
    # point of this test is the absence of the slot, not the opcode.
    assert 'call i64 @"omni.int.add"(i64 5, i64 10)' in body, body


def test_reassignment_stores_into_the_same_alloca():
    program = parse("var total = 5\ntotal = total * 2\nprint(total)")
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_int_arithmetic_and_comparison_operators_are_supported():
    for op in ("+", "-", "*", "/", "%", "<", ">", "<=", ">=", "==", "!="):
        program = parse(f"print(1 {op} 2)")
        module = _module(program)
        llvm_binding.parse_assembly(str(module)).verify()


def test_division_lowers_to_sdiv():
    # Stabilization pass, S4 (ADR #19): interpreter.py now performs
    # real truncating Int/Int division/modulo, matching LLVM's own
    # `sdiv`/`srem` exactly -- `/` is no longer excluded.
    program = parse("let x = 10 / 2")
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sdiv i64" in ir_text


def test_modulo_lowers_to_srem():
    program = parse("let x = 10 % 3")
    module = _module(program)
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
    module = _module(program)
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
    # `alloca double` until D2d's cleanup — see
    # test_a_function_local_is_an_ssa_value_with_no_stack_slot for why
    # a local is no longer a stack slot. What matters here is unchanged:
    # a Float local is a real f64, not an i64 with a cast.
    program = parse("def f(n: Float) -> Float { let x = n * 2.5\nreturn x }")
    ir_text = str(_module(program))
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define double @"f"(double' in ir_text
    assert "fmul double" in ir_text


def test_float_arithmetic_operators_lower_to_f_prefixed_instructions():
    for op, instr in (("+", "fadd"), ("-", "fsub"), ("*", "fmul"), ("/", "fdiv")):
        program = parse(f"let x = 2.5 {op} 1.5")
        module = _module(program)
        ir_text = str(module)
        llvm_binding.parse_assembly(ir_text).verify()
        assert f"{instr} double" in ir_text


def test_float_comparison_operators_lower_to_ordered_fcmp():
    for op, predicate in (("<", "olt"), (">", "ogt"), ("<=", "ole"), (">=", "oge"), ("==", "oeq"), ("!=", "one")):
        program = parse(f"let x = 2.5 {op} 1.5")
        module = _module(program)
        ir_text = str(module)
        llvm_binding.parse_assembly(ir_text).verify()
        assert f"fcmp {predicate} double" in ir_text


def test_mixed_int_float_arithmetic_widens_the_int_operand():
    program = parse("let a = 2.5\nlet b = 3\nlet c = a + b")
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sitofp i64" in ir_text
    assert "fadd double" in ir_text


def test_float_division_is_not_the_int_truncating_division():
    # `/` between two Floats must stay real division (fdiv) -- unlike
    # S4's Int/Int truncating `/` (sdiv) -- confirmed by checking the
    # actual constant folds to the true-division result, not truncated.
    program = parse("let x = 7.0 / 2.0")
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "fdiv double" in ir_text
    assert "sdiv" not in ir_text


def test_float_modulo_truncates_like_c_not_like_python():
    """`%` on Floats was an S6a scope cut until M34 implemented it as
    `frem`.

    It truncates, so the remainder takes the sign of the **dividend** —
    C's `fmod`, LLVM's `frem`, and the rule Int `%` has always
    documented. Python's `%` floors and answers `1.0` for the first case
    here, which is why the reference interpreter routes through
    `builtins.float_remainder` rather than through the operator.
    """
    source = (
        "println(-7.0 % 2.0)\n"
        "println(7.0 % -2.0)\n"
        "println(7.5 % 2.0)\n"
        "println(-7.5 % -2.0)\n"
    )
    assert _compiled_source_output(source) == "-1.0\n1.0\n1.5\n-1.5\n"
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "-1.0\n1.0\n1.5\n-1.5\n"


# -- Stabilization pass, S6b: Float print formatting (ADR #19) ---------


def test_printing_a_float_produces_a_verifiable_module():
    program = parse("print(2.5)")
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_printing_a_float_declares_the_s6b_externs():
    program = parse("print(2.5)")
    module = _module(program)
    ir_text = str(module)
    for name in ("snprintf", "strtod", "strpbrk", "strlen", "fabs"):
        assert f'declare' in ir_text and f'@"{name}"' in ir_text


def _runtime_libs() -> "list[str]":
    """Omni's own `-l` flags, for the many places in this file that link
    a binary directly.

    They all passed nothing, which worked on macOS (libm is inside
    libSystem) and failed on Linux with `undefined reference to 'fabs'`.
    `ffi.runtime_link_flags` is the single place that knows which
    libraries the runtime needs.
    """
    from omnilang.ffi import runtime_link_flags

    return runtime_link_flags()


def _run_object_bytes(
    object_bytes: bytes,
    link_libs: "list[str] | None" = None,
    stdin: str = "",
) -> str:
    """Links `object_bytes` into a real native binary, runs it, and
    returns its stdout -- the only way to actually prove S6b's
    formatting logic is correct (a static IR-text check can't verify
    what a runtime string-formatting loop actually produces). Mirrors
    the manual verification pattern established for S3/S4.

    **Defaults to the runtime's own libraries, not to nothing.** This
    defaulted to `[]`, which was a third place the link line was decided
    besides `omni build` and `verify.py` -- and the one that drifted. It
    worked on macOS, where libm lives inside libSystem and `cc` resolves
    `fabs` with no flag, and failed on Linux with `undefined reference
    to 'fabs'` across 35 tests. `ffi.runtime_link_flags` is the one
    place that knows.
    """
    import subprocess
    import tempfile
    from pathlib import Path

    from omnilang.ffi import runtime_link_flags

    if link_libs is None:
        link_libs = runtime_link_flags()

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(object_bytes)
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, link_libs)
        assert link.returncode == 0, link.stderr
        # **`input=` always, even when it is empty.** Without it the
        # child inherits this process's stdin, so a program that reads
        # input blocks forever instead of seeing end of input — which is
        # exactly what happened the first time a `read_line` test ran
        # here. An empty string is a closed pipe, which is the right
        # answer for every test that does not read.
        run = subprocess.run(
            [binary_path], capture_output=True, text=True, input=stdin
        )
        return run.stdout
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def _compile_to_object_bytes(program) -> bytes:
    from omnilang.llvm_codegen import compile_to_object

    return compile_to_object(program)


def _compiled_source_output(source: str, stdin: str = "") -> str:
    """Compiles `source`, links a real native binary, runs it, and
    returns its stdout. General-purpose — used by S6b's Float-print
    checkpoints and M23's recursion checkpoint alike."""
    return _run_object_bytes(_compile_to_object_bytes(parse(source)), stdin=stdin)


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
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "br i1" in ir_text  # a real conditional branch, not `and i1`
    assert "= phi" in ir_text
    assert "sc.rhs" in ir_text and "sc.merge" in ir_text


def test_or_uses_real_short_circuit_branching():
    program = parse("print(1 > 2 || 3 > 2)")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "br i1" in ir_text
    assert "= phi" in ir_text
    assert "sc.rhs" in ir_text and "sc.merge" in ir_text


def test_print_of_an_int_expression_calls_printf():
    program = parse("let a = 5\nprint(a + 1)")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert 'declare i32 @"printf"' in ir_text
    assert 'call i32 (i8*, ...) @"printf"' in ir_text


def test_print_of_a_bool_expression_selects_true_or_false_then_puts():
    program = parse("print(1 < 2)")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "= select" in ir_text
    assert 'call i32 @"puts"' in ir_text


def test_undefined_variable_raises_a_clear_codegen_error():
    program = parse("print(undefined_name)")
    with pytest.raises(OmniTypeError, match="undefined variable 'undefined_name'"):
        _module(program)


def test_assigning_to_a_field_of_a_non_instance_is_explicitly_rejected():
    # Index targets landed in M25 and field targets in M26 -- but only
    # on a real class instance. A field assignment on anything else must
    # say so rather than miscompile.
    program = parse('var s = "text"\ns.length = 5')
    with pytest.raises(OmniTypeError, match="cannot assign a field on a String"):
        _module(program)


# -- M21: if/else/else-if, while, break/continue ------------------------


def test_if_without_else_branches_to_merge_on_the_false_edge():
    # The false edge must reach the merge — an `if` with no `else` is
    # not allowed to fall off a cliff. The tree walk expressed that by
    # branching straight to `if.merge` and emitting no `if.else` block
    # at all, which is what this used to assert. OmniIR always creates
    # both successors so the CFG has one shape regardless of source
    # form, and the empty `if.else` is a single unconditional branch
    # that LLVM folds away. The property is the same; only where the
    # edge is written down moved.
    ir_text = str(_module("if 1 < 2 { print(1) }"))

    llvm_binding.parse_assembly(ir_text).verify()
    assert "if.then" in ir_text
    assert "if.merge" in ir_text
    body = ir_text[ir_text.index("if.else:") :]
    assert body[: body.index("if.merge:")].count("br ") == 1, body


def test_if_else_produces_both_branches():
    program = parse("if 1 < 2 { print(1) } else { print(2) }")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "if.then" in ir_text
    assert "if.else" in ir_text
    assert "if.merge" in ir_text


def test_else_if_chain_is_a_nested_if_and_verifies():
    program = parse(
        "if 1 > 2 { print(1) } else if 2 > 3 { print(2) } else { print(3) }"
    )
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_while_loop_has_a_back_edge_to_its_condition_block():
    program = parse("var i = 0\nwhile i < 3 { i = i + 1 }")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert "while.cond" in ir_text
    assert "while.body" in ir_text
    assert "while.after" in ir_text
    # the body must branch back to the condition block, not just forward
    assert 'br label %"while.cond"' in ir_text


def test_break_branches_to_the_after_block_not_the_condition_block():
    program = parse("while true { break }")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    # inside if.then/while.body, `break` should target while.after
    assert 'br label %"while.after"' in ir_text


def test_continue_branches_to_the_condition_block():
    program = parse("while true { continue }")
    module = _module(program)
    ir_text = str(module)

    llvm_binding.parse_assembly(ir_text).verify()
    assert 'br label %"while.cond"' in ir_text


def test_break_outside_a_loop_raises_a_clear_codegen_error():
    program = parse("break")
    with pytest.raises(LLVMCodegenError, match="'break' outside of a loop"):
        _module(program)


def test_continue_outside_a_loop_raises_a_clear_codegen_error():
    program = parse("continue")
    with pytest.raises(LLVMCodegenError, match="'continue' outside of a loop"):
        _module(program)


def test_a_block_ending_in_break_does_not_get_a_bogus_extra_terminator():
    # Direct regression test for the is_terminated guard: `if true {
    # break }` inside a while loop means if.then ends with `break`'s own
    # `br label %while.after` -- _lower_if must NOT also append a
    # `br label %if.merge` after that, which would be a second
    # terminator in the same block (invalid IR, caught by the verifier
    # if the guard were missing).
    program = parse("while true { if true { break } print(1) }")
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_dead_code_after_break_is_skipped_not_lowered():
    # `print(999)` after an unconditional `break` in the same block is
    # unreachable -- must not raise (e.g. from appending to a
    # terminated block) and must still verify.
    program = parse("while true { break\nprint(999) }")
    module = _module(program)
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
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_for_loop_over_an_unsupported_iterable_fails_cleanly():
    # `for` landed in M25 over ranges, Arrays, and Maps; a String isn't
    # iterable in Omni at all (`_iterate` rejects it), and codegen must
    # say so rather than miscompile.
    program = parse('for c in "abc" { print(c) }')
    with pytest.raises(OmniTypeError, match="cannot iterate over String"):
        _module(program)


def test_if_condition_must_be_bool():
    program = parse("if 1 { print(1) }")
    with pytest.raises(OmniTypeError, match="'if' condition must be a Bool, got Int"):
        _module(program)


def test_while_condition_must_be_bool():
    program = parse("while 1 { print(1) }")
    with pytest.raises(OmniTypeError, match="'while' condition must be a Bool, got Int"):
        _module(program)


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
    with pytest.raises(OmniTypeError, match="undefined variable 'x'"):
        _module(program)


def test_variable_declared_inside_if_else_block_is_not_visible_after_it():
    program = parse('if false { print(1) } else { let x = 5 } print(x)')
    with pytest.raises(OmniTypeError, match="undefined variable 'x'"):
        _module(program)


def test_variable_declared_inside_while_body_is_not_visible_after_it():
    program = parse('while false { let x = 5 } print(x)')
    with pytest.raises(OmniTypeError, match="undefined variable 'x'"):
        _module(program)


def test_variable_declared_inside_nested_if_is_not_visible_one_level_up():
    program = parse('if true { if true { let x = 5 } print(x) }')
    with pytest.raises(OmniTypeError, match="undefined variable 'x'"):
        _module(program)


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
    ir_text = str(_module(program))
    llvm_binding.parse_assembly(ir_text).verify()
    # The outer `x` is a real LLVM global and the `print` reads *it*.
    # The inner `x` is now a dead SSA value rather than a second
    # `alloca i64` (what this counted before D2d's cleanup) — nothing
    # ever reads it, so nothing is emitted for it, and that it costs
    # zero instructions is a stronger statement of the same property
    # than counting its stack slot was.
    assert '@".global.x"' in ir_text
    assert "alloca" not in ir_text, ir_text
    assert ir_text.count('store i64 99') == 0, ir_text


def test_outer_variable_still_usable_and_assignable_inside_a_nested_block():
    # The inner block must still see (and be able to assign to) an
    # *outer* variable it doesn't shadow -- scoping must not become so
    # aggressive it hides everything from an enclosing scope.
    program = parse('var total = 0\nif true { total = total + 1 }\nprint(total)')
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


# -- M23: user-defined functions + recursion (ADR #19 addendum) --------


def test_simple_function_with_params_and_return_verifies():
    program = parse("def add(a: Int, b: Int) -> Int { return a + b }\nprint(add(2, 3))")
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define i64 @"add"(i64 %".1", i64 %".2")' in ir_text
    assert 'call i64 @"add"(i64 2, i64 3)' in ir_text


def test_void_function_compiles_and_gets_an_implicit_ret_void():
    program = parse("def log(n: Int) { print(n) }\nlog(1)")
    module = _module(program)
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
    module = _module(program)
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
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_function_not_returning_on_every_path_raises_a_clear_codegen_error():
    # The specific no-else-branch scenario confirmed during M23's
    # planning: the interpreter tolerates this (falls through to nil),
    # but native code has no way to represent that for an i64-typed
    # function, so this backend requires a provable return on every path.
    program = parse("def f(x: Int) -> Int { if x > 0 { return 1 } }")
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        _module(program)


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
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert "unreachable" in ir_text


def test_if_else_where_only_one_branch_returns_still_requires_a_later_return():
    # Regression guard for the fix above: merge_block must stay a real,
    # reachable fall-through target (not marked unreachable) whenever
    # at least one branch doesn't terminate on its own.
    program = parse('def f(x: Int) -> Int {\n    if x > 0 { return 1 }\n    else { }\n}\n')
    with pytest.raises(OmniTypeError, match="must return a value on every path"):
        _module(program)


# -- M28b: `async def` is an LLVM coroutine ------------------------------
#
# See ADR #37. `spec/06-concurrency.md` closed with "Phase C: native
# scheduler (open risk) — deferred"; this is the first half of paying it
# off. `spawn` and the scheduler are M28c, so everything here is the
# case spec/06 calls out as *not* concurrent: a directly called async
# function has already run to completion by the time `await` sees it.


def test_an_async_function_compiles_to_a_coroutine():
    ir_text = str(_module("async def square(n: Int) -> Int { return n * n }\nprintln(square(7))"))

    # The two halves of the shape. `presplitcoroutine` is what tells
    # LLVM's CoroSplit pass to rewrite this function at all, and the
    # handle is what the caller gets instead of the value.
    assert 'define i8* @"square"(i64 %".1") presplitcoroutine' in ir_text, ir_text
    assert "llvm.coro.id" in ir_text
    assert "llvm.coro.begin" in ir_text


def test_the_coroutine_frame_is_allocated_through_arc():
    """Not `malloc`. A frame is a heap object with a lifetime, and M27
    made `alloc - free` the portable leak oracle — a frame allocated
    behind the runtime's back would make that count a lie."""
    ir_text = str(_module("async def f() -> Int { return 1 }\nprintln(f())"))

    frame = [line for line in ir_text.splitlines() if "coro.frame" in line and "call" in line]
    assert frame, ir_text
    assert 'call i8* @"omni.alloc"' in frame[0], frame[0]
    assert 'call void @"omni.release"' in ir_text


def test_the_result_crosses_a_final_suspend():
    """The load-bearing detail. Without `isFinal = true` the coroutine
    runs straight through to its cleanup path and frees its own frame
    before returning, so the caller reads the promise out of memory that
    has already gone back to the allocator. C++20 spells this
    `final_suspend`; it is why a coroutine that never suspends still
    needs a suspend point."""
    ir_text = str(_module("async def f() -> Int { return 1 }\nprintln(f())"))

    assert 'call i8 @"llvm.coro.suspend"(token none, i1 1)' in ir_text, ir_text
    # The caller reads the value off the handle, then destroys it — in
    # that order, because the promise lives in the frame.
    promise = ir_text.index('@"llvm.coro.promise"')
    destroy = ir_text.index('@"llvm.coro.destroy"')
    assert promise < destroy, ir_text


def test_the_pass_pipeline_lowers_every_coroutine_intrinsic():
    """M28a exists for this. `llvm.coro.*` are placeholders that LLVM's
    own CoroSplit replaces; an object file emitted without running the
    pipeline references symbols that do not exist, and fails at link
    time rather than here."""
    import llvmlite.binding as binding

    from omnilang.llvm_codegen import run_pass_pipeline

    module = _module("async def f() -> Int { return 1 }\nprintln(f())")
    binding.initialize_native_target()
    binding.initialize_native_asmprinter()
    mod_ref = binding.parse_assembly(str(module))
    mod_ref.verify()
    target = binding.Target.from_triple(binding.get_process_triple())
    run_pass_pipeline(mod_ref, target.create_target_machine(reloc="pic", codemodel="small"))

    text = str(mod_ref)
    left = [
        line for line in text.splitlines()
        if "llvm.coro" in line and not line.strip().startswith("declare")
    ]
    assert left == [], left
    assert "f.resume" in text or "f.destroy" in text, text


_ASYNC_PROGRAM = (
    "async def square(n: Int) -> Int { return n * n }\n"
    "\n"
    "class Doubler {\n"
    "    factor: Int\n"
    "    async def apply(n: Int) -> Int { return n * self.factor }\n"
    "}\n"
    "\n"
    "async def double_both(d: Doubler, a: Int, b: Int) -> Int {\n"
    "    let x = await d.apply(a)\n"
    "    let y = await d.apply(b)\n"
    "    return x + y\n"
    "}\n"
    "\n"
    'async def greet(name: String) -> String { return "hi " + name }\n'
    "\n"
    'async def shout(n: Int) { println("shout ${n}") }\n'
    "\n"
    "println(square(7))\n"
    "let d = Doubler { factor: 3 }\n"
    "println(double_both(d, 5, 7))\n"
    'println(greet("omni"))\n'
    "shout(1)\n"
)


def test_a_real_async_binary_matches_omni_run():
    """The bar every milestone in this file is held to, now applied to
    coroutines: an Int-returning async function, an async *method* with
    a `self`, `await` on a direct call, a String return (a managed value
    crossing the promise), and a void async function."""
    assert _compiled_source_output(_ASYNC_PROGRAM) == "49\n36\nhi omni\nshout 1\n"


def test_async_leaves_no_coroutine_frame_alive():
    """A frame is allocated per call and reclaimed when the caller
    destroys the handle. `alloc - free` is the whole check — no
    sanitizer, every platform (M27)."""
    assert _live_objects(_ASYNC_PROGRAM) == 0


def test_async_is_leak_free_under_macos_leaks():
    assert _leaked_bytes(_ASYNC_PROGRAM) == 0


# -- M28c: spawn, await, and the scheduler -------------------------------

_SPAWN_PROGRAM = (
    "async def square(n: Int) -> Int { return n * n }\n"
    "\n"
    "async def sum_of_squares(a: Int, b: Int, c: Int) -> Int {\n"
    "    let ta = spawn square(a)\n"
    "    let tb = spawn square(b)\n"
    "    let tc = spawn square(c)\n"
    "    return (await ta) + (await tb) + (await tc)\n"
    "}\n"
    "\n"
    "println(sum_of_squares(2, 3, 4))\n"
)

#: The program from ADR #37 — the one that decides whether this is a
#: scheduler or a queue drainer. `A` and `B` each spawn a child and await
#: it, so each must *suspend* and let the other reach its own suspension
#: point before either resumes.
_INTERLEAVING_PROGRAM = (
    'async def child(tag: String) -> Int { println(tag)\n    return 1 }\n'
    "\n"
    "async def A() -> Int {\n"
    '    let c = spawn child("a1")\n'
    '    println("A-mid")\n'
    "    let v = await c\n"
    '    println("A-end")\n'
    "    return v\n"
    "}\n"
    "\n"
    "async def B() -> Int {\n"
    '    let c = spawn child("b1")\n'
    '    println("B-mid")\n'
    "    let v = await c\n"
    '    println("B-end")\n'
    "    return v\n"
    "}\n"
    "\n"
    "async def both() -> Int {\n"
    "    let x = spawn A()\n"
    "    let y = spawn B()\n"
    "    return (await x) + (await y)\n"
    "}\n"
    "\n"
    "println(both())\n"
)


def test_spawned_tasks_produce_the_right_answer():
    assert _compiled_source_output(_SPAWN_PROGRAM) == "29\n"


def test_tasks_interleave_the_way_omni_run_does():
    """**The test this milestone exists to pass.**

    Omni has no I/O, so the only suspension point is `await` on a
    spawned task — which invites a scheduler that just drains a queue,
    running each task to completion and needing no coroutines at all.
    This program tells the two apart:

        real suspension:      A-mid  B-mid  a1  b1  A-end  B-end
        drain-to-completion:  A-mid  a1  A-end  B-mid  b1  B-end

    `A` must park at its `await` and let `B` reach *its* await before
    either child runs. Anything less is observably not `omni run`.
    """
    assert _compiled_source_output(_INTERLEAVING_PROGRAM) == (
        "A-mid\nB-mid\na1\nb1\nA-end\nB-end\n2\n"
    )


def test_spawn_schedules_without_starting():
    """`asyncio.create_task` does not run the coroutine, it queues it —
    which is the entire reason every coroutine carries an initial
    suspend. The call returns at that suspend, and the handle goes on
    the ready queue."""
    ir_text = str(_module(_SPAWN_PROGRAM))

    assert 'call i8 @"llvm.coro.suspend"(token none, i1 0)' in ir_text, ir_text
    assert 'call void @"omni.sched.enqueue"' in ir_text


def test_awaiting_a_task_suspends_rather_than_blocks():
    """Blocking here would serialise the very tasks `spawn` exists to
    interleave. The await path stores the awaiting coroutine's own handle
    in the awaited task's waiter slot and yields; only *synchronous*
    callers block."""
    ir_text = str(_module(_SPAWN_PROGRAM))

    assert "await.suspend" in ir_text, ir_text
    assert "await.ready" in ir_text
    # The blocking driver exists, but for the top-level call — not for
    # `await` inside an async function.
    assert 'call void @"omni.task.await_blocking"' in ir_text


def test_a_spawned_task_and_its_frame_are_reclaimed():
    """Found by this check, not by review: `%omni.Task*` was not
    recognised by `is_managed`, so every release of a task was silently
    emitted as nothing and the counter read `alloc=7 free=1`. A missing
    release is invisible in the output and invisible in `leaks` on a
    program that exits promptly — this is the oracle that sees it."""
    assert _live_objects(_SPAWN_PROGRAM) == 0
    assert _live_objects(_INTERLEAVING_PROGRAM) == 0


def test_spawned_tasks_are_leak_free_under_macos_leaks():
    assert _leaked_bytes(_SPAWN_PROGRAM) == 0
    assert _leaked_bytes(_INTERLEAVING_PROGRAM) == 0


def test_example_08_compiles_natively_and_matches_its_expected_output():
    """`examples/08_async_await.om` was one of the nine examples the
    native backend could not compile *at all*. It exercises the whole
    milestone in the form a reader of the language actually meets it:
    three `spawn`s joined by `await`, and an async method awaited
    directly."""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / "08_async_await.om").read_text()
    expected = (root / "examples" / "expected" / "08_async_await.expected").read_text()

    assert _compiled_source_output(source) == expected


# -- M29: sum types natively ---------------------------------------------
#
# `match`, user enums, `Option`, `Result` and `?`. `Option` and `Result`
# are lowered *as enums* rather than as two more special cases: they are
# enums the language spells rather than the programmer, and giving them
# their own representation would mean a second `match`, a second
# destructor and a second set of bugs.


def test_a_user_enum_and_match_run_natively():
    source = (
        "enum Shape { Circle(Int), Square(Int), Empty }\n"
        "def area(s: Shape) -> Int {\n"
        "    match s {\n"
        "        case Circle(r) => return 3 * r * r\n"
        "        case Square(side) => return side * side\n"
        "        case Empty => return 0\n"
        "    }\n}\n"
        "println(area(Circle(2)))\n"
        "println(area(Square(5)))\n"
        "println(area(Empty))\n"
    )
    assert _compiled_source_output(source) == "12\n25\n0\n"
    assert _live_objects(source) == 0


def test_an_enum_is_allocated_at_its_own_variants_size():
    """Not at the widest variant's, which is what a Rust-style unboxed
    union costs. `omni.alloc` takes a runtime size, so a payload-less
    `Empty` is one word."""
    ir_text = str(
        _module(
            "enum Shape { Circle(Int), Empty }\n"
            "def f(s: Shape) -> Int {\n"
            "    match s {\n        case Circle(r) => return r\n"
            "        case Empty => return 0\n    }\n}\n"
            "println(f(Empty))\n"
        )
    )
    assert '%"Enum.Shape" = type {i64}' in ir_text, ir_text
    assert '%"Enum.Shape.Circle" = type {i64, i64}' in ir_text, ir_text


def test_an_enum_payload_is_released_with_the_value():
    """One destructor per enum, switching on the tag. A variant carrying
    a String releases it; one carrying only scalars releases nothing, and
    neither needs a special case anywhere else."""
    source = (
        'enum Msg { Text(String), Empty }\n'
        "def render(m: Msg) -> String {\n"
        '    match m {\n        case Text(s) => return "[" + s + "]"\n'
        '        case Empty => return "[]"\n    }\n}\n'
        'println(render(Text("hi")))\n'
        "println(render(Empty))\n"
    )
    assert _compiled_source_output(source) == "[hi]\n[]\n"
    assert _live_objects(source) == 0
    assert _leaked_bytes(source) == 0


def test_option_runs_natively():
    source = (
        "def find(n: Int) -> Option<Int> {\n"
        "    if n > 0 { return Some(n * 2) }\n    return none\n}\n"
        "def show(o: Option<Int>) -> Int {\n"
        "    match o {\n        case Some(v) => return v\n"
        "        case none => return 0 - 1\n    }\n}\n"
        "println(show(find(5)))\n"
        "println(show(find(-1)))\n"
    )
    assert _compiled_source_output(source) == "10\n-1\n"
    assert _live_objects(source) == 0


def test_result_and_the_try_operator_run_natively():
    """`?` becomes the same `switch` a `match` uses, with the `Err` arm
    returning instead of joining. The payload is retained *before* the
    original `Result` is dropped — on the error path it moves into a
    freshly built `Err` at this function's own return type."""
    source = (
        "def checked(n: Int) -> Result<Int, String> {\n"
        '    if n < 0 { return Err("negative") }\n    return Ok(n)\n}\n'
        "def scaled(n: Int) -> Result<Int, String> {\n"
        "    let v = checked(n)?\n    return Ok(v * 10)\n}\n"
        "def show(r: Result<Int, String>) -> String {\n"
        '    match r {\n        case Ok(v) => return "ok:${v}"\n'
        '        case Err(e) => return "err:${e}"\n    }\n}\n'
        "println(show(scaled(4)))\n"
        "println(show(scaled(-2)))\n"
    )
    assert _compiled_source_output(source) == "ok:40\nerr:negative\n"
    assert _live_objects(source) == 0
    assert _leaked_bytes(source) == 0


def test_printing_a_sum_value_matches_omni_run():
    """`Variant`, or `Variant(a, b)` with nested Strings quoted —
    `interpreter.py`'s `_repr`. `Ok`/`Err`/`Some`/`none` come out right
    for free, because they are variants of an ordinary enum here."""
    source = (
        "enum Shape { Circle(Int), Empty }\n"
        "println(Circle(3))\n"
        "println(Empty)\n"
        'let r: Result<Int, String> = Err("bad")\n'
        "println(r)\n"
        "let o: Option<Int> = Some(7)\n"
        "println(o)\n"
    )
    assert _compiled_source_output(source) == 'Circle(3)\nEmpty\nErr("bad")\nSome(7)\n'


@pytest.mark.parametrize(
    "name", ("06_result_and_try.om", "11_enums_and_pattern_matching.om")
)
def test_sum_type_examples_compile_natively_and_match_their_expected_output(name):
    """Two more of the nine examples the native backend could not compile
    at all. Six left, and the remaining blocker for `10` is generic
    functions rather than anything about sum types."""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / name).read_text()
    expected = (root / "examples" / "expected" / name.replace(".om", ".expected")).read_text()

    assert _compiled_source_output(source) == expected


# -- Found by stress/nested_scan.om (three levels of nesting) ------------
#
# Three findings, and only the third is about nesting as such. The other
# two are ordinary shapes that nothing had happened to write down yet —
# which is the same lesson the async programs taught, at a different
# depth.


_NESTED_BREAK_SHAPES = {
    "parameter read in the inner bound": (
        "class G { n: Int }\n"
        "def f(g: G) -> Int {\n"
        "    var hits = 0\n"
        "    for row in 0..2 {\n"
        "        for col in 0..g.n {\n"
        "            hits += 1\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "    return hits\n"
        "}\n"
        "println(f(G { n: 3 }))\n",
        "2\n",
    ),
    "three levels": (
        "class G { n: Int }\n"
        "def f(g: G) -> Int {\n"
        "    var hits = 0\n"
        "    for a in 0..2 {\n"
        "        for b in 0..2 {\n"
        "            for c in 0..g.n {\n"
        "                hits += 1\n"
        "                break\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    return hits\n"
        "}\n"
        "println(f(G { n: 3 }))\n",
        "4\n",
    ),
    "local string read in the inner body": (
        "def f(n: Int) -> Int {\n"
        "    var total = 0\n"
        '    let label = "row"\n'
        "    for row in 0..n {\n"
        "        for col in 0..n {\n"
        "            total += len(label)\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "    return total\n"
        "}\n"
        "println(f(3))\n",
        "9\n",
    ),
}


@pytest.mark.parametrize("kind", sorted(_NESTED_BREAK_SHAPES))
def test_a_break_in_a_nested_loop_over_a_managed_value_compiles(kind):
    """**A `break` in a nested loop did not compile** whenever the inner
    loop read a managed value from an enclosing scope. The message was an
    internal verifier error about a value being "consumed on some paths
    but leaks on this one" — for a reference that was never taken.

    `break` leaves the inner loop's step block unreachable, and that
    block still branches to the loop header passing `undef` for every
    variable it has no definition of. SSA construction compared `undef`
    against the one real incoming value, concluded the two disagreed, and
    kept a block argument that carries exactly one value on every path
    anyone can reach. A block argument of managed type is *owned*, so the
    verifier then demanded a release for a `dup` nobody had emitted.

    `undef` is the absence of information, not a second value, so it is
    now skipped in the triviality test exactly as the argument itself is
    — Braun et al.'s `tryRemoveTrivialPhi`, and what LLVM's own phi
    simplification does. The two-level case is the minimum reproduction;
    a single loop was fine, and so was a nest with no `break`.
    """
    source, expected = _NESTED_BREAK_SHAPES[kind]
    assert _compiled_source_output(source) == expected
    assert _live_objects(source) == 0


def test_try_on_a_result_with_a_managed_payload_does_not_leak():
    """`let s = f()?` leaked its String, and `Result<Int, _>` hid it.

    `?` handed back the `Ok` payload at +1 without registering it as a
    statement temporary, so the `let` could not claim it and emitted a
    second `dup` of its own — two references taken, neither released. An
    `Int` payload has no release to skip, which is why every existing
    test and `examples/06_result_and_try.om` passed.
    """
    source = (
        "def f(n: Int) -> Result<String, String> {\n"
        '    if n < 0 { return Err("neg") }\n'
        '    return Ok("v${n}")\n'
        "}\n"
        "def g(n: Int) -> Result<Int, String> {\n"
        "    let s = f(n)?\n"
        "    return Ok(len(s))\n"
        "}\n"
        "def h(n: Int) -> Result<Int, String> {\n"
        "    return Ok(len(f(n)?))\n"  # payload borrowed, never bound
        "}\n"
        "println(g(3))\n"
        "println(h(4))\n"
        "println(g(-1))\n"
    )
    assert _compiled_source_output(source) == 'Ok(2)\nOk(2)\nErr("neg")\n'
    assert _live_objects(source) == 0


def test_nil_coalescing_and_optional_chaining_lower_natively():
    """`??` and `.?` reached the native backend for the first time here.

    Both are two-arm `match`es on `Option` once M29 made that a real
    `switch`, so neither needed a representation of its own. The fallback
    gets its own cleanup scope for the reason `&&`'s right operand does:
    it runs on one path and not the other.
    """
    source = (
        "class Box { label: String }\n"
        "def pick(n: Int) -> String? {\n"
        '    if n % 2 == 0 { return Some("even${n}") }\n'
        "    return none\n"
        "}\n"
        "def boxed(n: Int) -> Box? {\n"
        '    if n > 0 { return Some(Box { label: "b${n}" }) }\n'
        "    return none\n"
        "}\n"
        'var out = ""\n'
        "for i in 0..4 {\n"
        '    out += pick(i) ?? ("odd" + "${i}")\n'
        '    out += boxed(i - 2).?label ?? "-"\n'
        "}\n"
        "println(out)\n"
    )
    assert _compiled_source_output(source) == "even0-odd1-even2-odd3b1\n"
    assert _live_objects(source) == 0


# -- Found by the async stress programs ----------------------------------
#
# Two of these three are not async bugs at all. They are bugs the async
# programs were simply the first code to reach, which is the argument for
# stress-testing a new feature *alongside* the language rather than on
# its own.

_BREAK_SHAPES = {
    "string": (
        'def f() -> String {\n'
        '    var out = ""\n'
        "    var i = 0\n"
        '    while i < 5 {\n        out = out + "x"\n'
        "        if i == 2 { break }\n        i = i + 1\n    }\n"
        "    return out\n}\nprintln(f())\n",
        "xxx\n",
    ),
    "array": (
        "def evens(n: Int) -> Array<Int> {\n    var a: Array<Int> = []\n    var i = 0\n"
        "    while i < n {\n        push(a, i * 2)\n        i = i + 1\n    }\n    return a\n}\n"
        "def f() -> Int {\n    var cur: Array<Int> = []\n    var i = 0\n"
        "    while i < 4 {\n        cur = evens(i)\n        if i == 2 { break }\n"
        "        i = i + 1\n    }\n    return len(cur)\n}\nprintln(f())\n",
        "2\n",
    ),
    "map": (
        "def f() -> Int {\n    var m: Map<String, Int> = {}\n    var i = 0\n"
        '    while i < 4 {\n        m = {"a": i}\n        if i == 2 { break }\n'
        "        i = i + 1\n    }\n    return len(keys(m))\n}\nprintln(f())\n",
        "1\n",
    ),
    "class instance": (
        "class P { x: Int }\n"
        "def f() -> Int {\n    var p = P { x: 0 }\n    var i = 0\n"
        "    while i < 4 {\n        p = P { x: i }\n        if i == 2 { break }\n"
        "        i = i + 1\n    }\n    return p.x\n}\nprintln(f())\n",
        "2\n",
    ),
}


@pytest.mark.parametrize("kind", sorted(_BREAK_SHAPES))
def test_a_managed_value_reassigned_in_a_loop_with_a_break_compiles(kind):
    """**This did not compile at all**, for any of the four managed
    types, and the message was an internal verifier error rather than
    anything a developer could act on.

    Two independent faults in one check, the first masking the second: a
    `cond_br`'s edge argument was treated as consumed on *every* path
    when it is consumed only on the edge that carries it, and dominance
    was used to order two consumes of a value that the loop redefines
    every iteration. See `tests/test_ir.py` for the verifier-level
    versions.

    An accumulator with an early exit is not an exotic program. It went
    unnoticed because nothing in the suite or the examples had written
    one — until an async stress program did.
    """
    source, expected = _BREAK_SHAPES[kind]
    assert _compiled_source_output(source) == expected
    assert _live_objects(source) == 0


def test_spawn_evaluates_its_arguments_at_the_spawn():
    """`spawn f(i)` inside a loop must capture `i` *now*, not when the
    task first runs.

    The native backend has always done this — `spawn` lowers to a call,
    and a call evaluates its arguments — but `omni run` handed
    `create_task` an unstarted coroutine, so every task read `i` after
    the loop had finished and they all saw the same value. Go specifies
    the eager rule for `go f(x)`, and Python's own `create_task(f(x))`
    has already bound `x` by the time the coroutine object exists.

    The native answer is the correct one here, so this pins the value
    rather than merely pinning the two paths together.
    """
    source = (
        'async def tag(n: Int) -> String { return "t${n}" }\n'
        "async def f() -> String {\n"
        '    var out = ""\n'
        "    var i = 0\n"
        "    var ts: Array<Task<String>> = []\n"
        "    while i < 4 {\n        push(ts, spawn tag(i))\n        i = i + 1\n    }\n"
        "    var j = 0\n"
        "    while j < len(ts) {\n        out = out + (await ts[j])\n        j = j + 1\n    }\n"
        "    return out\n}\n"
        "println(f())\n"
    )
    assert _compiled_source_output(source) == "t0t1t2t3\n"
    assert _live_objects(source) == 0


def test_tasks_can_be_stored_in_a_container():
    """`Array<Task<T>>` is the natural way to write "spawn N, then await
    them all", and could not be lowered. `Task<T>` is one machine type
    whatever `T` is — the value lives in the coroutine's promise, not in
    the task — so a container of them needs no monomorphization."""
    ir_text = str(
        _module(
            "async def n(v: Int) -> Int { return v }\n"
            "async def f() -> Int {\n"
            "    var ts: Array<Task<Int>> = []\n"
            "    push(ts, spawn n(1))\n"
            "    return await ts[0]\n}\n"
            "println(f())\n"
        )
    )
    assert '%"omni.Task"' in ir_text, ir_text


def test_an_unawaited_task_stops_loudly_rather_than_silently_vanishing():
    """The one thing M28c does not do, made impossible to hit by
    accident.

    Structured concurrency (ADR #7) says an `async def` joins every task
    it spawned before returning, so `omni run` prints the child's output
    even with no `await`. M28c has no join yet — the task would simply
    never run, and the program would print something `omni run` does
    not. A wrong answer that looks like a right one is the worst
    available outcome, so the task's destructor stops the program and
    says which milestone is missing. M28d deletes this check by making
    the situation unreachable.
    """
    source = (
        'async def child(tag: String) -> Int { println(tag)\n    return 1 }\n'
        "async def parent() -> Int {\n"
        '    let t = spawn child("never awaited")\n'
        '    println("parent done")\n'
        "    return 0\n"
        "}\n"
        "println(parent())\n"
    )
    stdout, stderr, returncode = _compiled_source_streams(source)

    assert returncode == 1
    assert "not implemented natively yet" in stderr, stderr
    # And it says what to do instead, rather than only what went wrong.
    assert "await it, or use 'omni run'" in stderr, stderr


def test_spawn_outside_an_async_function_is_rejected():
    with pytest.raises(OmniTypeError, match="'spawn' can only be used inside an async function"):
        _module("async def f() -> Int { return 1 }\nlet t = spawn f()")


def test_spawn_needs_a_call_to_an_async_function():
    with pytest.raises(OmniTypeError, match="'spawn' can only be used on a call to an async"):
        _module(
            "def plain() -> Int { return 1 }\n"
            "async def g() -> Int { let t = spawn plain()\n    return await t }\n"
            "println(g())"
        )


def test_generic_function_is_monomorphized_natively():
    # Was explicitly unsupported until M36. A generic function is now
    # compiled once per concrete instantiation — one `identity$Int`, one
    # `identity$String` — so both calls type their result concretely.
    source = (
        "def identity<T>(x: T) -> T { return x }\n"
        "println(identity(5))\n"
        "println(identity(\"hi\"))\n"
    )
    assert _compiled_source_output(source) == "5\nhi\n"


def test_nested_function_declaration_is_explicitly_unsupported():
    program = parse("def outer() -> Int {\n    def inner() -> Int { return 1 }\n    return inner()\n}")
    with pytest.raises(LLVMCodegenError):
        _module(program)


def test_string_parameter_is_now_supported():
    # M24 — String landed as a real value; this used to raise
    # LLVMCodegenError (see M23's own test of the same name), now it
    # compiles and verifies cleanly.
    program = parse('def f(s: String) -> Int { return 1 }')
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_string_return_type_is_now_supported():
    program = parse('def f() -> String { return "x" }')
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert 'define i8* @"f"()' in ir_text


def test_wrong_arity_call_raises_a_clear_codegen_error():
    program = parse("def f(a: Int, b: Int) -> Int { return a + b }\nprint(f(1))")
    with pytest.raises(OmniTypeError, match="expects 2 argument"):
        _module(program)


def test_bare_return_from_a_value_returning_function_is_unsupported():
    program = parse("def f() -> Int { return }")
    with pytest.raises(OmniTypeError, match="declared to return Int, but this returns None"):
        _module(program)


def test_returning_a_value_from_a_void_function_is_unsupported():
    program = parse("def f() { return 5 }")
    with pytest.raises(LLVMCodegenError):
        _module(program)


def test_void_function_result_cannot_initialize_a_variable():
    program = parse("def f() { print(1) }\nlet x = f()")
    with pytest.raises(LLVMCodegenError, match="is a void function — it returns no value"):
        _module(program)


def test_int_argument_widens_to_float_parameter():
    # The argument is deliberately *not* a literal: OmniIR folds
    # `widen(5)` to a `double 5.0` constant outright, which is better
    # code but tests constant folding rather than the widening this
    # test is named for.
    program = parse(
        "def widen(x: Float) -> Float { return x }\nvar n = 3\nn = n + 1\nprint(widen(n))"
    )
    ir_text = str(_module(program))
    llvm_binding.parse_assembly(ir_text).verify()
    assert "sitofp i64" in ir_text


def test_int_return_widens_to_float_return_type():
    program = parse("def widen(n: Int) -> Float { return n }")
    module = _module(program)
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
    ir_text = str(_module(program))
    llvm_binding.parse_assembly(ir_text).verify()
    # `alloca i8*` before D2d's cleanup; a String local is an SSA `i8*`
    # now. The point stands: a String is a first-class value that a
    # function can bind, return, and a caller can consume.
    assert 'define i8* @"f"()' in ir_text
    # The SSA name is deliberately not pinned: M38 gave `main` its C
    # `(argc, argv)` signature, which shifts every unnamed value in it.
    assert re.search(r'%"\.\d+" = call i8\* @"f"\(\)', ir_text), ir_text


def test_string_concatenation_lowers_to_malloc_and_memcpy():
    """Was `malloc`/`strcpy`/`strcat` through M42. `strcat` scans the
    destination to find its end -- a second O(n) pass over bytes the
    concatenation just chose the length of, with both lengths already in
    hand. See `_concat_strings`."""
    program = parse('let s = "a" + "b"')
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    for name in ("malloc", "memcpy"):
        assert f'@"{name}"' in ir_text
    assert '@"strcat"' not in ir_text, "strcat rescans the destination"


def test_string_equality_lowers_to_strcmp_not_pointer_comparison():
    program = parse('let x = "a" == "b"')
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert '@"strcmp"' in ir_text
    assert "icmp eq i8*" not in ir_text


def test_string_inequality_is_also_supported():
    program = parse('let x = "a" != "b"')
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_string_modulo_is_explicitly_unsupported():
    program = parse('let x = "a" % "b"')
    with pytest.raises(OmniTypeError, match="operator '%' expects numbers"):
        _module(program)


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
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_interpolation_of_each_supported_type_reuses_stringify_helpers():
    program = parse('print("${1}${true}${2.5}${"s"}")')
    module = _module(program)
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
    with pytest.raises(OmniTypeError, match="cannot access '.length' on a String"):
        _module(program)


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
    module = _module(program)
    ir_text = str(module)
    llvm_binding.parse_assembly(ir_text).verify()
    assert '@".global.greeting" = private global i8*' in ir_text


def test_function_can_read_a_top_level_global():
    program = parse('let base = 10\ndef addBase(x: Int) -> Int { return x + base }\nprint(addBase(5))')
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_function_can_mutate_a_top_level_global():
    # A real bug, found by stress-testing (not hypothetical): a
    # function referencing a top-level `let`/`var` used to raise
    # "doesn't support this use of X yet" -- ordinary Omni semantics
    # (every top-level function's closure is the global scope,
    # confirmed against interpreter.py) that M23's fresh per-function
    # scope had no way to represent at all.
    program = parse("var counter = 0\ndef increment() { counter = counter + 1 }\nincrement()\nprint(counter)")
    module = _module(program)
    llvm_binding.parse_assembly(str(module)).verify()


def test_nested_declaration_shadowing_a_global_name_still_gets_its_own_local():
    # Regression guard for the fix above: a *nested* `let`/`var` that
    # merely reuses a global's name is a legitimate shadowing
    # declaration and must still get its own real local alloca, not be
    # silently treated as a no-op because its name matches a global.
    program = parse('var x = 1\nif true { var x = 2\nprint(x) }\nprint(x)')
    ir_text = str(_module(program))
    llvm_binding.parse_assembly(ir_text).verify()
    assert '@".global.x"' in ir_text
    # The inner `print` must print the *local* 2, and the outer one must
    # load the global. Asserted directly rather than via "an alloca
    # exists" (what this checked before D2d's cleanup, when a local was
    # a stack slot) — this is the property that fix was actually about.
    then_block = ir_text[ir_text.index("if.then:") : ir_text.index("if.merge:")]
    assert "i64 2)" in then_block, then_block
    assert 'load i64, i64* @".global.x"' not in then_block, then_block
    assert ir_text.count('load i64, i64* @".global.x"') == 1, ir_text


def test_non_literal_top_level_initializer_is_now_promoted_too():
    # M25 closed the narrower gap this test used to pin down: a
    # top-level initializer that isn't a compile-time constant now gets
    # a zero-initialized global plus its real store emitted in `main`,
    # so a function can reference it like any other global.
    program = parse("def calc() -> Int { return 42 }\nvar x = calc()\ndef readIt() -> Int { return x }")
    ir_text = str(_module(program))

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
    ir_text = str(_module(program))

    # M39 — through the checked helper, because `-INT_MIN` is the same
    # overflow `abs(INT_MIN)` refuses. It is still a real negation: the
    # helper is `0 - x`, so the `sub` is there, one level down.
    assert 'call i64 @"omni.int.negate"' in ir_text
    assert 'call i64 @"omni.int.subtract"(i64 0,' in ir_text


def test_unary_minus_on_a_float_lowers_to_fneg():
    program = parse("let x = 2.5\nprintln(-x)\n")
    ir_text = str(_module(program))

    assert "fneg double" in ir_text


def test_unary_not_on_a_bool_lowers_to_a_real_negation():
    program = parse("let b = true\nprintln(!b)\n")
    ir_text = str(_module(program))

    assert "xor i1" in ir_text


def test_a_negative_literal_still_becomes_a_constant_initialized_global():
    # `-5` parses as UnaryExpr(-, IntLiteral(5)) -- the lexer has no
    # negative-number token -- so without constant folding in
    # `_constant_initializer` a negative constant would silently lose
    # its global promotion (and with it, visibility from functions).
    program = parse("let x = -5\ndef readIt() -> Int { return x }\nprintln(readIt())\n")
    ir_text = str(_module(program))

    assert '@".global.x" = private global i64 -5' in ir_text


def test_a_negative_float_literal_also_folds_into_its_global():
    program = parse("let x = -1.5\ndef readIt() -> Float { return x }\nprintln(readIt())\n")
    ir_text = str(_module(program))

    assert '@".global.x" = private global double ' in ir_text
    assert "alloca double" not in ir_text


def test_unary_minus_on_a_string_fails_cleanly():
    program = parse('let s = "hi"\nprintln(-s)\n')
    with pytest.raises(OmniTypeError, match="operator '-' expects a number, got String"):
        _module(program)


def test_exit_lowers_to_libc_exit_marked_noreturn():
    program = parse("exit(3)\n")
    ir_text = str(_module(program))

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
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, _runtime_libs())
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path], capture_output=True, text=True)
        return run.stdout, run.stderr, run.returncode
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def test_array_literal_allocates_a_real_header_and_data_buffer():
    program = parse("let xs = [1, 2, 3]\nprintln(len(xs))\n")
    ir_text = str(_module(program))

    assert "%\"Array.i64\" = type {i64, i64, i64*}" in ir_text
    assert '@"omni.array.new.i64"' in ir_text


def test_array_element_types_are_monomorphized_not_boxed():
    # One helper per concrete element type -- elements are stored
    # unboxed and contiguous (Rust's `Vec<T>` layout), not as pointers
    # to individually-allocated values.
    program = parse('let a = [1, 2]\nlet b = [1.5]\nlet c = ["x"]\nprintln(len(a) + len(b) + len(c))\n')
    ir_text = str(_module(program))

    assert "%\"Array.i64\" = type {i64, i64, i64*}" in ir_text
    assert "%\"Array.f64\" = type {i64, i64, double*}" in ir_text
    assert "%\"Array.p.i8\" = type {i64, i64, i8**}" in ir_text


def test_nested_array_types_fall_out_of_recursive_resolution():
    program = parse("let grid = [[1, 2], [3]]\nprintln(grid[0][1])\n")
    ir_text = str(_module(program))

    assert '%"Array.p.Array_i64"' in ir_text


def test_indexing_is_bounds_checked():
    program = parse("let xs = [1, 2, 3]\nprintln(xs[1])\n")
    ir_text = str(_module(program))

    assert '@"omni.panic"' in ir_text
    assert "out of range for Array of length" in ir_text


def test_an_empty_array_literal_needs_an_annotation():
    program = parse("let xs = []\nprintln(len(xs))\n")
    with pytest.raises(LLVMCodegenError, match="empty array literal needs a type annotation"):
        _module(program)


def test_an_annotated_empty_array_literal_compiles():
    program = parse("let xs: Array<Int> = []\nprintln(len(xs))\n")
    llvm_binding.parse_assembly(str(_module(program))).verify()


def test_int_elements_widen_into_a_declared_float_array():
    # The codegen counterpart of interpreter.py's own
    # `_coerce_int_to_declared_float` -- `Array<Float>` really holds
    # doubles, not silently-untouched i64s.
    program = parse("let xs: Array<Float> = [1, 2]\nprintln(xs[0])\n")
    ir_text = str(_module(program))

    assert '%"Array.f64"' in ir_text
    assert '%"Array.i64"' not in ir_text


def test_equality_on_two_arrays_compares_contents_not_addresses():
    """An Array handle is a pointer, so `icmp eq` on two of them answers
    *identity*. This asserted a refusal while there was nothing to
    lower the comparison to; the concern is the same and is now checked
    by the answer itself.

    `a` and `b` are separately built and equal, so a pointer compare
    says `false` and a structural one says `true` — which makes this a
    test only the correct implementation passes. See ADR #76.
    """
    source = """let a = [1, 2]
let b = [1, 2]
let c = [1, 3]
println(a == b)
println(a == c)
println(a != c)
"""
    assert _compiled_source_output(source) == "true\nfalse\ntrue\n"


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
    ir_text = str(_module(source))
    assert '@".global.xs"' in ir_text
    assert _compiled_source_output(source) == "6\n"


def test_a_user_defined_function_shadows_a_same_named_builtin():
    """`def len(x: Int)` compiles and wins — closed in M33.

    This test used to assert the opposite, and said so: the backend has
    always preferred a user-defined function over a same-named builtin,
    and so has the interpreter's environment lookup, but the *type
    checker* consulted its builtin table before the environment, so a
    builtin name was unshadowable during inference alone. It was
    recorded here as a known front-end gap rather than hidden.

    M33 is what made it worth fixing rather than recording: adding
    `find`, `replace`, `join`, `chars` and `repeat` to that table turned
    a curiosity about `def len` into a collision with ordinary function
    names. The checker now looks the name up first, which is what the
    other two layers already did.
    """
    source = (
        "def len(x: Int) -> Int { return x * 2 }\n"
        "def find(n: Int) -> Int? {\n"
        "    if n > 0 { return Some(n) }\n"
        "    return none\n"
        "}\n"
        "println(len(21))\n"
        "println(unwrap(find(5)))\n"
        "println(is_none(find(-1)))\n"
    )
    assert _compiled_source_output(source) == "42\n5\ntrue\n"

    # And the shadow covers the whole module, so `len` on an Array is
    # now a type error rather than quietly reaching the builtin. That is
    # the same rule Python applies to a module-level `def len`, and the
    # alternative — a name that means one thing for some argument types
    # and another for the rest — is worse than either.
    with pytest.raises(OmniTypeError, match="'len' argument 1 expects Int"):
        _module(parse(source + "println(len([1, 2, 3]))\n"))

    # A builtin nobody shadowed is untouched.
    assert _compiled_source_output('println(len("abcd"))\n') == "4\n"


# -- M25c: Map<K, V> as a real insertion-ordered hash table --------------


def test_map_literal_builds_a_real_hash_table_not_an_association_list():
    program = parse('let m = {"a": 1}\nprintln(len(m))\n')
    ir_text = str(_module(program))

    # entries + a separate open-addressed index table, i.e. the compact
    # ordered-dict layout, not a flat list of pairs scanned linearly.
    assert '%"Map.p.i8.i64" = type {i64, i64, i64, %"MapEntry.p.i8.i64"*, i64, i64*}' in ir_text
    assert '%"MapEntry.p.i8.i64" = type {i8*, i64, i64, i1}' in ir_text
    assert '@"omni.map.find_slot.p.i8.i64"' in ir_text
    assert '@"omni.map.rehash.p.i8.i64"' in ir_text


def test_string_keys_hash_by_content_not_by_pointer():
    program = parse('let m = {"a": 1}\nprintln(has(m, "a"))\n')
    ir_text = str(_module(program))

    # FNV-1a's prime -- proof the String hash walks the bytes rather
    # than hashing the pointer (which would make two equal strings from
    # different globals miss each other).
    assert "1099511628211" in ir_text
    assert '@"strcmp"' in ir_text


def test_an_empty_map_literal_needs_an_annotation():
    program = parse("let m = {}\nprintln(len(m))\n")
    with pytest.raises(LLVMCodegenError, match="empty map literal needs a type annotation"):
        _module(program)


def test_an_annotated_empty_map_literal_compiles():
    program = parse("let m: Map<String, Int> = {}\nprintln(len(m))\n")
    llvm_binding.parse_assembly(str(_module(program))).verify()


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
    with pytest.raises(OmniTypeError, match="expects a String on the left"):
        _module(program)


def test_every_builtin_the_checker_knows_lowers_natively():
    """What "an unlowerable call names the callee" became.

    That test pinned the wording of `doesn't support calling '<name>'`
    by naming whichever builtin was still a scope cut — `map` until M35,
    then `read_file` until M38. M38 closed the last one, so there is no
    builtin left to name, and the useful assertion inverted: *every*
    builtin the checker knows has a native lowering. A builtin added
    without one fails here rather than in whoever's program first calls
    it. The diagnostic itself stays as the fallback.
    """
    from omnilang.builtins import BUILTINS
    from omnilang.ir.lower import LoweringError

    missing = []
    for name, (arity, _) in BUILTINS.items():
        source = f'{name}({", ".join(["1"] * arity)})'
        try:
            _module(parse(source))
        except (LLVMCodegenError, LoweringError) as exc:
            if "doesn't support calling" in str(exc):
                missing.append(name)
        except Exception:
            pass  # a type error for these stand-in arguments; not this test's business
    assert missing == [], f"builtins with no native lowering: {missing}"


# -- M26a: classes, traits, methods, and constructors --------------------


def test_a_class_becomes_a_real_struct_with_a_pointer_handle():
    program = parse("class Point {\n    x: Int\n    y: Int\n}\nlet p = Point { x: 1, y: 2 }\nprintln(p.x)\n")
    ir_text = str(_module(program))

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
    ir_text = str(_module(source))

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
    ir_text = str(_module(source))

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


def test_comparing_instances_with_a_container_field():
    """A class holding a container could not be compared at all, because
    the walk read field types off the **LLVM struct** — where an `i8*`
    is a String or an object, indistinguishably — and so had to refuse
    any field whose type was a container.

    The walk now recurses on the field's *declared* OmniIR type, which
    makes a container field no different from a scalar one. This
    asserted the refusal; it asserts the capability. See ADR #76.
    """
    source = """class Bag { items: Array<Int>, tags: Map<String, String> }
let a = Bag { items: [1, 2], tags: {"k": "v"} }
let b = Bag { items: [1, 2], tags: {"k": "v"} }
let c = Bag { items: [1, 9], tags: {"k": "v"} }
let d = Bag { items: [1, 2], tags: {"k": "z"} }
println(a == b)
println(a == c)
println(a == d)
"""
    assert _compiled_source_output(source) == "true\nfalse\nfalse\n"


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
    with pytest.raises(OmniTypeError, match="has no constructor"):
        _module(program)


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
        "ref class Point {\n    x: Int\n    y: Int\n"
        "    def magSq() -> Int { return self.x * self.x + self.y * self.y }\n"
        "    def moved(dx: Int) -> Point { return Point { x: self.x + dx, y: self.y } }\n"
        "    def scale(f: Int) { self.x = self.x * f\n self.y = self.y * f }\n"
        "}\n"
        "ref class Person: Greeter {\n    name: String\n    age: Int\n"
        "    def label() -> String { return self.name }\n"
        "}\n"
        "ref class Wrapper {\n    inner: Point\n    tag: String\n}\n"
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


def _allocations(source: str) -> int:
    """How many ARC-managed objects the program allocated, in total.

    `_live_objects` answers "did anything leak?"; this answers "was
    anything built at all?", which is the only way to prove a *negative*
    about work the compiler was supposed to skip — an assertion message
    that is never constructed leaves no other trace. Used by M31's lazy
    -message check.
    """
    return _stat_counters(source)["alloc"]


def _live_objects(
    source: str,
    path: "pathlib.Path | None" = None,
    *,
    expect_panic: bool = False,
    stdin: str = "",
) -> int:
    """Omni-managed objects still alive when the program exits.

    `omni.alloc` is the only place one is created and the dealloc arm of
    `omni.release` the only place one goes back, so `alloc - free` from
    the instrumented build is exactly the live count. **Nonzero is a
    leak.**

    This is the leak oracle that works *everywhere*. Every other one in
    this file is `pytest.skip`ped without macOS `leaks`, and Apple's ASan
    refuses `detect_leaks=1` (docs/references.md §6.4) — so before this
    existed, a Linux or Windows run proved nothing at all about memory.
    It is also more precise than `leaks`: it counts Omni's own objects
    and is blind to libc's, so there is no noise to interpret, and it
    sees leaks *below* OmniIR that the verifier structurally cannot —
    a runtime helper abandoning a buffer is invisible to a check that
    only reads the IR.

    Requires the program to reach the end of `main`: `exit()` bypasses
    both the global teardown and the report, by design.

    A **panic** is the one case where a nonzero count is not a leak.
    Panics do not unwind (spec/07), so whatever the program was holding
    is abandoned deliberately; `omni.panic` reports the counters anyway,
    with `panicked=1`, so the two can be told apart. Pass
    `expect_panic=True` to read the number as abandonment. Without it a
    panicking program fails loudly here rather than being excluded from
    the gate — an excluded program is exactly where a real leak would
    hide.

    `path` is needed only by a program using `from "./x.om" import ...`,
    which resolves its imports relative to a real file.
    """
    counters = _stat_counters(source, path, stdin=stdin)
    panicked = bool(counters.get("panicked", 0))
    if panicked and not expect_panic:
        raise AssertionError(
            "this program panicked, and a panic abandons what it was holding "
            "rather than leaking it — pass expect_panic=True to read the count "
            "as abandonment, or fix the program so it exits normally"
        )
    if expect_panic and not panicked:
        raise AssertionError("expected this program to panic, and it did not")
    return counters["alloc"] - counters["free"]


def _stat_counters(
    source: str,
    path: "pathlib.Path | None" = None,
    *,
    optimize: bool = True,
    stdin: str = "",
) -> dict[str, int]:
    """The instrumented build's counters, as a dict — the one place that
    compiles, links, runs and parses the `[omni-stats]` line.

    `optimize=False` builds without Phase D's OmniIR passes, which is
    how a D3 test reads a before-and-after pair from two real binaries
    rather than from the IR."""
    import subprocess
    import tempfile
    from pathlib import Path

    from omnilang.cli import _parse
    from omnilang.ffi import link_flags

    program = _parse(source, path)[0] if path is not None else parse(source)
    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(compile_to_object(program, instrument=True, optimize=optimize))
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, link_flags(program))
        assert link.returncode == 0, link.stderr
        # See `_run_object_bytes` on why `input=` is always passed.
        run = subprocess.run(
            [binary_path], capture_output=True, text=True, input=stdin
        )
        reports = [l for l in run.stderr.splitlines() if l.startswith("[omni-stats]")]
        assert reports, f"no instrumentation report; stderr was {run.stderr!r}"
        return {
            name: int(value)
            for name, _, value in (
                entry.partition("=")
                for entry in reports[-1].removeprefix("[omni-stats] ").split()
            )
        }
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


def _leaked_bytes(source: str) -> int:
    """Compiles `source`, links a real binary, and runs macOS's own
    `leaks` against it, returning the number of leaked bytes.

    Complementary to `_live_objects`, not redundant with it: `leaks`
    sees every allocation including libc's and including the raw
    `malloc`s Omni's runtime still makes for secondary buffers, while
    `_live_objects` sees only ARC-managed objects but runs on every
    platform. A disagreement between them is information."""
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    if shutil.which("leaks") is None:
        pytest.skip("`leaks` is only available on macOS")

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(compile_to_object(parse(source)))
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, _runtime_libs())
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
    ir_text = str(_module(source))

    # M30 — `{ i32 strong, i32 weak, destroy* }`, still 16 bytes.
    assert '%"omni.Header" = type {i32, i32, void (i8*)*}' in ir_text
    assert '@"omni.alloc"' in ir_text
    assert '@"omni.retain"' in ir_text
    assert '@"omni.release"' in ir_text
    # **The refcount is atomic, and the orderings are the point.** ADR
    # #16 locked this in and ADR #29 deferred it on one condition: that
    # it land before native threads. A retain is `monotonic` (LLVM's
    # relaxed) because it publishes nothing -- the caller already holds
    # a reference, so the object is already visible to it. A release is
    # `release`, because everything this thread wrote must be visible to
    # whichever thread runs the destructor.
    assert 'atomicrmw add' in ir_text
    assert 'atomicrmw sub' in ir_text
    assert 'monotonic' in ir_text
    assert 'release' in ir_text
    # And an acquire fence before the destructor, pairing with that
    # release. Rust's `Arc::drop` has the same fence for the same
    # reason, and RustBelt found a real data race in `Arc` that everyone
    # believed correct -- so this is the one ordering in the runtime that
    # is load-bearing rather than defensive.
    assert 'fence acquire' in ir_text


def test_scalars_are_never_retained_or_released():
    # ARC traffic on an Int would be pure overhead. `is_managed` gates
    # every retain/release site on one predicate, so a program with no
    # heap objects should contain none of it at all.
    source = "let a = 1\nvar b = 2.5\nlet c = true\nb = 3.5\nprintln(a)\n"
    ir_text = str(_module(source))

    assert "omni.retain" not in ir_text
    assert "omni.release" not in ir_text


def test_a_class_of_scalars_shares_the_no_op_destructor():
    source = "ref class N {\n    v: Int\n}\nprintln(N { v: 1 }.v)\n"
    ir_text = str(_module(source))

    assert '@"omni.destroy.noop"' in ir_text
    assert '@"omni.class.destroy.N"' not in ir_text


def test_a_class_with_managed_fields_gets_a_real_destructor():
    source = (
        "ref class Inner {\n    v: Int\n}\n"
        "ref class Outer {\n    i: Inner\n    xs: Array<Int>\n}\n"
        "println(Outer { i: Inner { v: 1 }, xs: [2] }.i.v)\n"
    )
    ir_text = str(_module(source))

    assert '@"omni.class.destroy.Outer"' in ir_text
    # Inner holds only scalars, so it needs no destructor of its own.
    assert '@"omni.class.destroy.Inner"' not in ir_text


def test_every_alloca_lives_in_the_entry_block():
    # A pre-existing bug this milestone had to fix first: an `alloca`
    # emitted inside a loop body executes once per iteration, so the
    # stack grows until the process dies. A plain Int loop with a `let`
    # in its body segfaulted at two million iterations, with no classes
    # or containers involved at all.
    # The loop body prints a Float, which is what still needs an
    # `alloca` at all now that locals are SSA values: `snprintf` formats
    # into a stack buffer. Before D2d's cleanup this used `let x = i * 2`
    # — an Int local, which the tree walk gave a stack slot and OmniIR
    # does not, leaving the test asserting against an empty entry block.
    source = "var i = 0\nwhile i < 3 {\n    println(1.5)\n    i = i + 1\n}\n"
    ir_text = str(_module(source))

    body = ir_text[ir_text.index('define i32 @"main"') :]
    entry = body[body.index("entry:") : body.index("body:")]
    assert "alloca" in entry, entry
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
        "ref class N {\n    v: Int\n}\n"
        "ref class Box {\n    n: N\n}\n"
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


def _run_for_peak_rss(binary_path: str) -> int:
    """Run a program and return its peak resident memory. On macOS and
    Linux the number is the high-water mark across every child so far,
    which is all the caller's comparison needs."""
    import subprocess
    import sys

    if sys.platform != "win32":
        import resource

        subprocess.run([binary_path], capture_output=True, check=True)
        return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t)
            for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
            )
        ]  # fmt: skip

    process = subprocess.Popen([binary_path], stdout=subprocess.DEVNULL)
    assert process.wait() == 0
    counters = Counters(cb=ctypes.sizeof(Counters))
    query = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    assert query(int(process._handle), ctypes.byref(counters), counters.cb)
    return counters.PeakWorkingSetSize


def test_memory_stays_flat_as_allocation_count_grows():
    # Reclamation, stated as the property that actually matters: ten
    # times the allocations must not mean ten times the memory.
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
        binary_path = executable_path(object_path.replace(".o", "_bin"))
        try:
            link = link_object(object_path, binary_path, _runtime_libs())
            assert link.returncode == 0, link.stderr
            return _run_for_peak_rss(binary_path)
        finally:
            Path(object_path).unlink(missing_ok=True)
            Path(binary_path).unlink(missing_ok=True)

    small = peak_rss(20_000)
    large = peak_rss(2_000_000)
    # 100x the allocations. Leaking even the 32-byte header per instance
    # would add ~64MB; reclaiming means the high-water mark barely moves.
    assert large - small < 8 * 1024 * 1024


# -- D1: benchmark instrumentation ---------------------------------------


def test_instrumentation_is_off_by_default():
    # An ordinary build must carry none of it, so measurement can never
    # cost a real program anything.
    source = "class N {\n    v: Int\n}\nprintln(N { v: 1 }.v)\n"
    ir_text = str(_module(source))

    assert "omni.stat" not in ir_text
    assert "omni-stats" not in ir_text


def test_instrumentation_counts_allocations_retains_releases_and_bounds_checks():
    source = "class N {\n    v: Int\n}\nlet xs = [N { v: 1 }]\nprintln(xs[0].v)\n"
    ir_text = str(_module(source, instrument=True))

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
        "ref class N {\n    v: Int\n}\n"
        "var i = 0\n"
        "while i < 10 {\n    let n = N { v: i }\n    i = i + 1\n}\n"
        "println(i)\n"
    )
    # **`optimize=False`, because the subject here is the instrumentation
    # and not the optimiser.** D4 stack-promotes this exact loop — the
    # `N` never leaves the iteration — so an optimised build allocates
    # nothing at all, and counters reading zero for the right reason
    # would prove nothing about whether they increment. The end of this
    # test checks that zero separately, which is the honest way to have
    # both facts in one place.
    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(compile_to_object(parse(source), instrument=True, optimize=False))
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, _runtime_libs())
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path], capture_output=True, text=True)
        assert run.stdout == "10\n"
        match = _re.search(r"\[omni-stats\](.*)", run.stderr)
        assert match is not None, run.stderr
        stats = dict(
            (field.split("=")[0], int(field.split("=")[1])) for field in match.group(1).split()
        )
        # Ten instances built, and ten released — one each, at scope
        # exit.
        #
        # Through the AST backend this read `retain == 10, release == 30`:
        # every `let n = ...` retained the fresh instance into its stack
        # slot, released the statement temporary, and released the slot
        # again on scope exit and once more on the next iteration's
        # re-entry (a no-op on null, but still counted). Going through
        # OmniIR (D2), a local is an SSA value rather than a slot, so
        # binding a freshly built object to one is visibly a *move*:
        # no retain, and a single release when the binding dies.
        #
        # Same output, same `leaks` result, 30 fewer reference-count
        # operations — before D3, whose whole job this is, has started.
        assert stats["alloc"] == 10
        assert stats["retain"] == 0
        assert stats["release"] == 10
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)

    # And the same program with Phase D on: **nothing at all.** The `N`
    # never leaves its iteration, so D4 puts it in the frame and D4's
    # inert case removes the reference counting with it. Same output.
    optimized = _stat_counters(source)
    assert optimized["alloc"] == 0
    assert optimized["free"] == 0
    assert optimized["retain"] == 0
    assert optimized["release"] == 0


# -- DSA stress-test findings ---------------------------------------------
#
# Every test below is a bug a data-structures-and-algorithms stress
# program (`stress/dsa.om`, `stress/dsa_graphs.om`) found in code that
# had already shipped. None of them were reachable from the existing
# examples or benchmarks, because every `for` in those iterates a
# variable or a range and none of them ever compares two Strings.


def test_iterating_an_array_literal_does_not_free_it_after_one_iteration():
    """`for w in ["a", "b", "c"]` — a use-after-free in the AST backend.

    The iterable is a +1 temporary owned by the enclosing *statement*,
    and the first statement in the loop body drained that list, freeing
    the array. The next `array_len` then read freed memory and the loop
    stopped after one iteration. Silent: no crash, just a short loop.
    """
    source = 'for w in ["delta", "alpha", "bravo"] {\n    println(w)\n}\n'
    assert _compiled_source_output(source) == "delta\nalpha\nbravo\n"


def test_a_map_built_from_an_array_literal_loop_gets_every_key():
    """The same bug, in the shape that first exposed it: a set built by
    iterating a literal ended up with one entry instead of four."""
    source = (
        "var m: Map<String, Bool> = {}\n"
        'for w in ["delta", "alpha", "charlie", "alpha", "bravo"] {\n'
        "    m[w] = true\n"
        "}\n"
        "println(len(m))\n"
        'println(has(m, "alpha"))\n'
    )
    assert _compiled_source_output(source) == "4\ntrue\n"


def test_strings_compare_with_ordering_operators_not_just_equality():
    """Sorting an `Array<String>` needs `<`/`>`, which the type checker
    rejected even though both runtimes could already do it — the
    interpreter compares with Python's `<`, and the native backend's
    `strcmp` is three-way, so equality was already paying for ordering."""
    source = (
        'println("apple" < "banana")\n'
        'println("banana" < "apple")\n'
        'println("apple" <= "apple")\n'
        'println("b" > "a")\n'
        'println("Zebra" < "apple")\n'
    )
    assert _compiled_source_output(source) == "true\nfalse\ntrue\ntrue\ntrue\n"


def test_insertion_sorting_an_array_of_strings():
    source = (
        'var a = ["delta", "alpha", "charlie", "bravo"]\n'
        "var i = 1\n"
        "while i < len(a) {\n"
        "    let key = a[i]\n"
        "    var j = i - 1\n"
        "    while j >= 0 && a[j] > key {\n"
        "        a[j + 1] = a[j]\n"
        "        j = j - 1\n"
        "    }\n"
        "    a[j + 1] = key\n"
        "    i = i + 1\n"
        "}\n"
        "for v in a {\n    println(v)\n}\n"
    )
    assert _compiled_source_output(source) == "alpha\nbravo\ncharlie\ndelta\n"


def test_a_loop_carried_array_reassigned_from_a_call_is_not_a_leak():
    """An owned value passed across a control edge into an owned block
    argument is a *move*. OmniIR's verifier did not know that, so a
    `while` loop that reassigns an array from a call — radix sort's
    digit passes — was rejected as an unconsumed value."""
    source = (
        "def bump(xs: Array<Int>) -> Array<Int> {\n"
        "    var out: Array<Int> = []\n"
        "    for v in xs {\n        push(out, v + 1)\n    }\n"
        "    return out\n"
        "}\n"
        "var a = [1, 2, 3]\n"
        "var n = 0\n"
        "while n < 3 {\n"
        "    a = bump(a)\n"
        "    n = n + 1\n"
        "}\n"
        "for v in a {\n    println(v)\n}\n"
    )
    assert _compiled_source_output(source) == "4\n5\n6\n"


def test_nested_loops_over_the_same_outer_variable_keep_it_live():
    """SSA construction removed a block argument as trivial while a use
    of it was still to be created, because a recursive variable read
    cached a value that a *deeper* removal had already invalidated. The
    shape that found it is an insertion sort: an inner `while` that
    reads the outer loop's counter without touching it."""
    source = (
        "var total = 0\n"
        "var i = 0\n"
        "while i < 4 {\n"
        "    var j = i\n"
        "    while j > 0 {\n"
        "        total = total + i\n"
        "        j = j - 1\n"
        "    }\n"
        "    i = i + 1\n"
        "}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "14\n"


def test_returning_out_of_a_for_loop_releases_the_iterable():
    """`for x in f() { ... return ... }` leaked the array `f` built.

    The iterable was a statement temporary, and those are released at
    the end of the statement that created them — a point an early
    `return` never reaches. It is now scope-owned, so every exit path
    unwinds it. Found by a graph program whose `connected(a, b)` returns
    true from inside `for node in self.bfs(a)`.
    """
    source = (
        "def evens(n: Int) -> Array<Int> {\n"
        "    var out: Array<Int> = []\n"
        "    var i = 0\n"
        "    while i < n {\n        push(out, i * 2)\n        i = i + 1\n    }\n"
        "    return out\n"
        "}\n"
        "def has_value(n: Int, target: Int) -> Bool {\n"
        "    for v in evens(n) {\n"
        "        if v == target {\n            return true\n        }\n"
        "    }\n"
        "    return false\n"
        "}\n"
        "var found = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n"
        "    if has_value(50, 10) {\n        found = found + 1\n    }\n"
        "    k = k + 1\n"
        "}\n"
        "println(found)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


def test_breaking_out_of_a_for_loop_releases_the_iterable():
    source = (
        "def evens(n: Int) -> Array<Int> {\n"
        "    var out: Array<Int> = []\n"
        "    var i = 0\n"
        "    while i < n {\n        push(out, i * 2)\n        i = i + 1\n    }\n"
        "    return out\n"
        "}\n"
        "var total = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n"
        "    for v in evens(50) {\n"
        "        if v > 10 {\n            break\n        }\n"
        "        total = total + 1\n"
        "    }\n"
        "    k = k + 1\n"
        "}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "12000\n"
    assert _leaked_bytes(source) == 0


# -- M26b-2: Strings join the ARC header model ---------------------------
#
# Until this milestone a concatenated or interpolated buffer was
# `malloc`'d and never freed — the last unmanaged heap type, and the only
# thing `leaks` still reported anywhere. Every test below is a leak
# check, because output tells you nothing here: a program that leaks
# every string prints exactly what a correct one prints.


def test_concatenating_in_a_loop_does_not_leak():
    """The shape that made the gap impossible to ignore.

    Each iteration abandons the previous accumulator, so before M26b-2
    this leaked one buffer per iteration and grew without bound.
    """
    source = (
        "var out = \"\"\n"
        "var i = 0\n"
        "while i < 5000 {\n"
        "    out = out + \"x\"\n"
        "    i = i + 1\n"
        "}\n"
        "println(len(out))\n"
    )
    assert _compiled_source_output(source) == "5000\n"
    assert _leaked_bytes(source) == 0


def test_interpolation_releases_every_intermediate():
    """`"${a}-${b}"` folds parts pairwise, so an n-part interpolation
    builds n-1 buffers and keeps one. The other n-2 used to leak."""
    source = (
        "var total = 0\n"
        "var i = 0\n"
        "while i < 2000 {\n"
        "    let line = \"row ${i}: ${i * 2} and ${i % 7}\"\n"
        "    total = total + len(line)\n"
        "    i = i + 1\n"
        "}\n"
        "println(total > 0)\n"
    )
    assert _compiled_source_output(source) == "true\n"
    assert _leaked_bytes(source) == 0


def test_strings_stored_in_containers_are_released_with_them():
    """No string-specific code made this work: the container runtime
    already retained and released whatever `is_managed` called managed,
    so `Array<String>` and `Map<String, Int>` picked it up from the one
    predicate that changed."""
    source = (
        "var i = 0\n"
        "while i < 500 {\n"
        "    var names: Array<String> = []\n"
        "    var counts: Map<String, Int> = {}\n"
        "    var j = 0\n"
        "    while j < 8 {\n"
        "        let name = \"item-${j}\"\n"
        "        push(names, name)\n"
        "        counts[name] = j\n"
        "        j = j + 1\n"
        "    }\n"
        "    i = i + 1\n"
        "}\n"
        "println(i)\n"
    )
    assert _compiled_source_output(source) == "500\n"
    assert _leaked_bytes(source) == 0


def test_a_string_field_is_released_when_its_instance_is():
    source = (
        "ref class Tag {\n    name: String\n\n"
        "    def rename(next: String) {\n        self.name = next\n    }\n}\n"
        "var i = 0\n"
        "while i < 2000 {\n"
        "    let t = Tag { name: \"first-${i}\" }\n"
        "    t.rename(\"second-${i}\")\n"
        "    i = i + 1\n"
        "}\n"
        "println(i)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


def test_rendering_a_container_does_not_leak_the_text_it_prints():
    """`array_str`/`map_str` build their result by repeated
    concatenation, abandoning one buffer per element rendered. A
    2000-element array leaked 4000 of them."""
    source = (
        "var xs: Array<String> = []\n"
        "var i = 0\n"
        "while i < 200 {\n"
        "    push(xs, \"v${i}\")\n"
        "    i = i + 1\n"
        "}\n"
        "let text = \"${xs}\"\n"
        "println(len(text) > 200)\n"
    )
    assert _compiled_source_output(source) == "true\n"
    assert _leaked_bytes(source) == 0


def test_indexing_a_string_does_not_leak_the_character():
    """`s[i]` allocates a length-1 String, so a scan over a string
    allocates one per character."""
    source = (
        "let word = \"abcdefghij\"\n"
        "var count = 0\n"
        "var i = 0\n"
        "while i < 5000 {\n"
        "    var j = 0\n"
        "    while j < len(word) {\n"
        "        if word[j] == \"e\" {\n            count = count + 1\n        }\n"
        "        j = j + 1\n"
        "    }\n"
        "    i = i + 1\n"
        "}\n"
        "println(count)\n"
    )
    assert _compiled_source_output(source) == "5000\n"
    assert _leaked_bytes(source) == 0


def test_a_string_literal_is_immortal_rather_than_counted():
    """A literal's header starts at `IMMORTAL_REFCOUNT`, so it survives
    any amount of retain/release traffic — including the deliberately
    unbalanced release a literal stored in a class field receives when
    the instance is destroyed. Releasing one 200,000 times must neither
    free it nor change what it says."""
    source = (
        "class Tag {\n    name: String\n}\n"
        "var i = 0\n"
        "var seen = 0\n"
        "while i < 100000 {\n"
        "    let a = Tag { name: \"steady\" }\n"
        "    let b = Tag { name: \"steady\" }\n"
        "    if a.name == b.name {\n        seen = seen + 1\n    }\n"
        "    i = i + 1\n"
        "}\n"
        "println(seen)\n"
        "println(\"steady\")\n"
    )
    assert _compiled_source_output(source) == "100000\nsteady\n"
    assert _leaked_bytes(source) == 0


def test_string_literal_globals_carry_an_arc_header():
    """The literal is `{ %omni.Header, [N x i8] }`, and the value handed
    to the program is a pointer to field 1 — the characters — so every
    `strlen`/`strcmp`/`puts` in the backend keeps working on it
    unchanged. The global is no longer `constant`, because `release`
    writes to the count."""
    module = str(_module('println("hi")'))
    # M30 — the header is `{ i32 strong, i32 weak, destroy* }`; a literal is
    # born `{ IMMORTAL, 0, noop }`.
    assert '%"omni.Header" = type {i32, i32, void (i8*)*}' in module
    literal = [line for line in module.splitlines() if line.startswith('@".str.')]
    assert literal, module
    assert "constant" not in literal[0], literal[0]
    assert f"i32 {IMMORTAL_REFCOUNT}" in literal[0], literal[0]


def test_returning_out_of_a_for_loop_releases_the_iterable_on_both_paths():
    """The AST tree walk had the same early-`return` leak the IR path was
    fixed for, plus one of its own: iterating a `Map` snapshots the keys
    into a fresh Array that nothing released at all. Both are the loop
    owning its iterable in a scope of its own."""
    source = (
        "def counts() -> Map<String, Int> {\n"
        "    var m: Map<String, Int> = {}\n"
        "    m[\"a\"] = 1\n    m[\"b\"] = 2\n    m[\"c\"] = 3\n"
        "    return m\n"
        "}\n"
        "def has_key(target: String) -> Bool {\n"
        "    for k in counts() {\n"
        "        if k == target {\n            return true\n        }\n"
        "    }\n"
        "    return false\n"
        "}\n"
        "var found = 0\n"
        "var i = 0\n"
        "while i < 2000 {\n"
        "    if has_key(\"b\") {\n        found = found + 1\n    }\n"
        "    i = i + 1\n"
        "}\n"
        "println(found)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


# -- D2e: one cleanup stack ----------------------------------------------
#
# Every leak below is the same bug wearing a different shape: a value was
# released by whichever construct happened to own it, and the construct
# that unwound past it did not know to look. There is now one stack and
# one `_emit_cleanups(depth)`, and the verifier rejects any owned value
# that survives to a `ret` on some path — so these are pinned twice, once
# by `leaks` and once by the compiler refusing to emit them.

_EVENS = (
    "def evens(n: Int) -> Array<Int> {\n"
    "    var out: Array<Int> = []\n"
    "    var i = 0\n"
    "    while i < n {\n        push(out, i * 2)\n        i = i + 1\n    }\n"
    "    return out\n"
    "}\n"
)


def test_an_inner_return_releases_an_enclosing_statements_temporary():
    """`if target in evens(n) { return true }` leaked the array.

    The `if` statement's own temporary — from its *condition* — lived in
    a frame the `return` inside the body never looked at, because
    `return` drained only the innermost statement's temporaries and then
    the scopes. 4,000 arrays, 1.15 MB, from a program whose output was
    byte-identical to `omni run`.
    """
    source = _EVENS + (
        "def check(n: Int, target: Int) -> Bool {\n"
        "    if target in evens(n) {\n        return true\n    }\n"
        "    return false\n"
        "}\n"
        "var found = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n"
        "    if check(50, 10) {\n        found = found + 1\n    }\n"
        "    k = k + 1\n"
        "}\n"
        "println(found)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


def test_a_loop_condition_releases_its_temporaries_every_iteration():
    """A `while` condition re-executes per iteration while the statement
    containing it ends once, so `while len(evens(4)) > i` allocated an
    array per iteration and released exactly one of them."""
    source = _EVENS + (
        "var i = 0\n"
        "var total = 0\n"
        "while len(evens(400)) > i {\n"
        "    total = total + i\n"
        "    i = i + 1\n"
        "}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "79800\n"
    assert _leaked_bytes(source) == 0


def test_a_short_circuit_right_operand_may_allocate():
    """`a && (2 in evens(n))` did not compile at all before D2e.

    The right operand is evaluated conditionally, so its temporary exists
    on one path and not the other, and the `drop` waiting at the end of
    the statement sat in the join block — which the definition does not
    dominate. The verifier rejected it as malformed SSA. The right
    operand now closes its own cleanup scope before branching."""
    source = _EVENS + (
        "def sc(a: Bool, n: Int) -> Bool {\n"
        "    return a && (2 in evens(n))\n"
        "}\n"
        "var hits = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n"
        "    if sc(true, 6) {\n        hits = hits + 1\n    }\n"
        "    if sc(false, 6) {\n        hits = hits + 1\n    }\n"
        "    k = k + 1\n"
        "}\n"
        "println(hits)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


def test_break_releases_the_temporaries_of_the_statement_it_sits_in():
    source = _EVENS + (
        "def brk(n: Int) -> Int {\n"
        "    var seen = 0\n"
        "    var i = 0\n"
        "    while i < n {\n"
        "        if 4 in evens(n) {\n"
        "            seen = seen + 1\n            break\n"
        "        }\n"
        "        i = i + 1\n"
        "    }\n"
        "    return seen\n"
        "}\n"
        "var total = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n    total = total + brk(8)\n    k = k + 1\n}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "2000\n"
    assert _leaked_bytes(source) == 0


def test_returning_out_of_two_nested_loops_releases_both_iterables():
    source = _EVENS + (
        "def deep(n: Int) -> Int {\n"
        "    var i = 0\n"
        "    while i < n {\n"
        "        for v in evens(n) {\n"
        "            if v == 6 {\n                return v\n            }\n"
        "        }\n"
        "        i = i + 1\n"
        "    }\n"
        "    return 0\n"
        "}\n"
        "var total = 0\n"
        "var k = 0\n"
        "while k < 2000 {\n    total = total + deep(8)\n    k = k + 1\n}\n"
        "println(total)\n"
    )
    assert _compiled_source_output(source) == "12000\n"
    assert _leaked_bytes(source) == 0


# -- The portable leak gate ----------------------------------------------
#
# The sweep that would have caught every leak this project has shipped,
# on any platform, without `leaks` or a sanitizer. Deliberately over
# whole programs rather than snippets: every one of the eight bugs in
# this class needed a real program to reach the combination that exposed
# it, and none was reachable from a test written against a feature.

_LEAK_GATE_EXAMPLES = (
    "01_hello.om",
    "02_variables_and_arithmetic.om",
    "03_functions_and_control_flow.om",
    "04_collections.om",
    "05_classes_and_traits.om",
    "06_result_and_try.om",
    "07_compute_modifiers.om",
    "08_async_await.om",
    "11_enums_and_pattern_matching.om",
    "12_modules_export_import.om",
    "17_encapsulation.om",
)
# 14_exit_and_panic_model.om is absent on purpose: it calls `exit()`,
# which bypasses global teardown and the report by design.

_LEAK_GATE_BENCHMARKS = (
    "containers.om",
    "escape_locals.om",
    "matrix.om",
    "rc_churn.om",
    "sieve.om",
    "word_frequency.om",
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_STRESS = _REPO_ROOT / "interpreter" / "stress"


@pytest.mark.parametrize("name", _LEAK_GATE_EXAMPLES)
def test_no_example_leaves_a_managed_object_alive(name):
    path = _REPO_ROOT / "examples" / name
    assert _live_objects(path.read_text(), path=path) == 0


@pytest.mark.parametrize("name", _LEAK_GATE_BENCHMARKS)
def test_no_benchmark_leaves_a_managed_object_alive(name):
    source = (_REPO_ROOT / "interpreter" / "benchmarks" / "programs" / name).read_text()
    assert _live_objects(source) == 0


_STRESS_PROGRAMS = (
    "dsa.om",
    "dsa_graphs.om",
    "async_pipeline.om",
    "async_control.om",
    "async_arc.om",
    "nested_scan.om",
    "failure_model.om",
    "text_processing.om",
    "numerics.om",
)


@pytest.mark.parametrize("name", _STRESS_PROGRAMS)
def test_no_stress_program_leaves_a_managed_object_alive(name):
    assert _live_objects((_STRESS / name).read_text()) == 0


@pytest.mark.parametrize("name", _STRESS_PROGRAMS)
def test_every_stress_program_matches_omni_run(name):
    """The bar, on whole programs rather than snippets. Every bug the
    stress programs have found needed a real program to reach the
    combination that exposed it — nine now, across five programs."""
    import subprocess
    import sys as _sys

    source = (_STRESS / name).read_text()
    expected = subprocess.run(
        [_sys.executable, "-m", "omnilang.cli", "run", "--interpret", str(_STRESS / name)],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT / "interpreter"),
    )
    assert expected.returncode == 0, expected.stderr
    assert _compiled_source_output(source) == expected.stdout


def test_module_level_globals_are_torn_down_at_exit():
    """Without this, every program ends holding one live object per
    managed global. `leaks` does not report them — they are reachable
    from real roots — so the count looked like noise that a leak oracle
    would have to be given a per-program fudge factor to ignore. Released
    in reverse declaration order, the order C++ uses for statics, so a
    later global's destructor can still see an earlier one."""
    source = (
        "class Box {\n    items: Array<Int>\n}\n"
        "let first = [1, 2, 3]\n"
        "let second = Box { items: [4, 5] }\n"
        "var third: Map<String, Int> = {}\n"
        "third[\"k\"] = 1\n"
        "println(len(first) + len(second.items) + len(third))\n"
    )
    assert _compiled_source_output(source) == "6\n"
    assert _live_objects(source) == 0


# -- M31/M32: the failure model, and Option/Result inspection ------------


def _interpreted_streams(source: str, stdin: str = ""):
    """`omni run` on the same source: (stdout, stderr, returncode).

    The oracle for every panic path. A panic's whole observable
    behaviour is its stderr and its exit status, so a test that compared
    stdout alone would pass on a binary that panicked with the wrong
    message, or did not panic at all.
    """
    import subprocess
    import sys as _sys
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        program_path = f.name
    try:
        run = subprocess.run(
            [_sys.executable, "-m", "omnilang.cli", "run", "--interpret", program_path],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT / "interpreter"),
            # Always passed, for `_run_object_bytes`'s reason: without
            # it a program that reads input blocks on this process's
            # stdin instead of seeing end of input.
            input=stdin,
        )
        return run.stdout, run.stderr, run.returncode
    finally:
        Path(program_path).unlink(missing_ok=True)


def _assert_matches_omni_run(source: str) -> tuple[str, str, int]:
    native = _compiled_source_streams(source)
    interpreted = _interpreted_streams(source)
    assert native == interpreted, f"native {native!r} != omni run {interpreted!r}"
    return native


_PANICKING_PROGRAMS = {
    "a bare panic": 'println("before")\npanic("boom")\n',
    "an interpolated panic": 'panic("n=${40 + 2}")\n',
    # A non-String argument: `panic(true)` printed `True` under `omni run`
    # (a Python f-string leaking through) and `true` natively, until M31
    # routed both through one renderer. See values.stringify.
    "a panic on a Bool": "panic(1 == 1)\n",
    "a panic on a container": 'panic([1, 2, 3])\n',
    "a failing assert": 'assert(2 + 2 == 5, "arithmetic broke")\n',
    "a failing assert with an interpolated message": (
        "var n = 7\nassert(n < 5, \"n too big: ${n}\")\n"
    ),
    "unwrap on none": "let o: Int? = none\nprintln(unwrap(o))\n",
    "unwrap on Err": 'let r: Result<Int, String> = Err("disk on fire")\nprintln(unwrap(r))\n',
    "unwrap_err on Ok": "let r: Result<Int, String> = Ok(7)\nprintln(unwrap_err(r))\n",
}


@pytest.mark.parametrize("label", sorted(_PANICKING_PROGRAMS))
def test_every_failure_path_matches_omni_run_exactly(label):
    """stdout, stderr *and* exit status, byte for byte.

    Before M31 a compiled program could not fail deliberately at all:
    `panic` and `assert` were rejected outright, so the failure model
    existed in the interpreter and in the runtime's own bounds checks
    and nowhere in between. The wording is built in `ir/lower.py` out of
    `to_str`/`str_concat` — the same two instructions interpolation uses
    — precisely so there is one place it can drift from, not two.
    """
    stdout, stderr, returncode = _assert_matches_omni_run(_PANICKING_PROGRAMS[label])
    assert returncode == 1, label
    assert stderr.startswith("error: "), stderr


def test_a_passing_assert_never_builds_its_message():
    """The measurement behind ADR #42, not an assertion about the source.

    `assert(i >= 0, "bad ${i}")` runs 1000 times and every one of them
    passes. An `assert` lowered as an ordinary call would evaluate its
    arguments first and allocate a String per iteration — which is what
    makes assertions too expensive to leave in a release build, and the
    reason Rust's `assert!`, C's `assert` and Java's `assert` are all
    lazy in the message. Here the message lives in the failing block, so
    the program allocates **nothing at all**.
    """
    source = (
        "var i = 0\n"
        'while i < 1000 {\n    assert(i >= 0, "bad ${i}")\n    i += 1\n}\n'
        'println("ok")\n'
    )
    assert _compiled_source_output(source) == "ok\n"
    assert _allocations(source) == 0


def test_a_passing_assert_is_a_branch_and_not_a_call():
    """The second half of ADR #42: visible control flow.

    A `call` is opaque — no later pass can prove the condition redundant
    and delete it. A `cond_br` can be hoisted, folded, or removed by
    D9, and on the passing path it costs one compare and one branch that
    is never taken.
    """
    ir_text = str(_module(parse('assert(1 < 2, "unreachable")\nprintln("ok")\n')))

    assert "assert.fail" in ir_text and "assert.ok" in ir_text
    assert "@\"omni.assert\"" not in ir_text


def test_option_and_result_predicates_are_one_compare():
    """`is_some`/`is_none`/`is_ok`/`is_err` read the discriminant and
    compare it against a constant. No branch, no call, no allocation —
    which is only true because M29 made `Option` and `Result` ordinary
    enums rather than a second representation with its own accessors."""
    source = (
        "let o = Some(1)\n"
        "println(is_some(o))\n"
        "println(is_none(o))\n"
        "let r: Result<Int, String> = Ok(2)\n"
        "println(is_ok(r))\n"
        "println(is_err(r))\n"
    )
    assert _compiled_source_output(source) == "true\nfalse\ntrue\nfalse\n"
    ir_text = str(_module(parse(source)))
    assert "is_some.ok" not in ir_text, "a predicate must not branch"


def test_unwrap_on_a_managed_payload_does_not_leak():
    """The exact shape ADR #40 finding 2 was, moved to `unwrap`.

    `enum_payload` is borrowed, so the payload has to be retained and
    registered with the statement before it is handed out. `Option<Int>`
    hides the bug — an Int has no release to skip — so every case here
    carries a String, an Array or a class instance.
    """
    source = (
        "class Box {\n    items: Array<String>\n}\n"
        'let s: String? = Some("payload")\n'
        'let a: Array<String>? = Some(["x", "y"])\n'
        "let b: Result<Box, String> = Ok(Box { items: [\"z\"] })\n"
        "println(unwrap(s))\n"
        "println(len(unwrap(a)))\n"
        "println(len(unwrap(b).items))\n"
        # Unclaimed: nothing takes the payload, so the statement's end
        # has to drop it.
        "println(len(unwrap(a)) + len(unwrap(b).items))\n"
    )
    assert _compiled_source_output(source) == "payload\n2\n1\n3\n"
    assert _live_objects(source) == 0


def test_unwrap_is_one_lowering_over_both_option_and_result():
    """`unwrap` is polymorphic in spec/09 and in the interpreter, so it
    is one lowering dispatched on the argument's type here too — not two
    that happen to share a name and can drift apart."""
    source = (
        "let o: Int? = Some(3)\n"
        "let r: Result<Int, String> = Ok(4)\n"
        "println(unwrap(o) + unwrap(r))\n"
    )
    assert _compiled_source_output(source) == "7\n"
    with pytest.raises(OmniTypeError, match="'unwrap_err' expects a Result"):
        _module(parse("let o: Int? = Some(3)\nprintln(unwrap_err(o))\n"))


def test_a_panic_abandons_what_it_was_holding_and_says_so():
    """A panic does not unwind (spec/07), so the managed values the
    program was holding are abandoned rather than released. That is
    correct behaviour, and the leak oracle has to be able to say so:
    without the `panicked` flag a panicking program either reports a
    nonzero count that reads as a leak, or gets excluded from the gate —
    and an excluded program is where a real leak would hide.

    Both oracles agree here: `alloc - free` counts the abandoned objects
    and macOS `leaks` reports the same ones as leaked, which is exactly
    what a process that stopped without unwinding looks like.
    """
    source = (
        "class Node {\n    label: String\n}\n"
        'let held = Node { label: "kept" }\n'
        'let words = ["a", "b"]\n'
        'panic("stopping with ${len(words)} words")\n'
    )
    abandoned = _live_objects(source, expect_panic=True)
    assert abandoned > 0, "the program was holding objects when it panicked"

    # And the ordinary reading of the same counter is still available:
    # a program that panics but held nothing abandons nothing.
    assert _live_objects('panic("nothing held")\n', expect_panic=True) == 0


def test_the_leak_gate_refuses_to_read_a_panic_as_a_clean_exit():
    """The flag has to *fire*, not merely exist. A check that has never
    failed has not been tested."""
    with pytest.raises(AssertionError, match="abandons"):
        _live_objects('panic("unexpected")\n')


# -- M33: the String library ---------------------------------------------
#
# Every case here is checked against `omni run` rather than against a
# literal I typed, because the milestone's actual deliverable is that
# the two runtimes agree — a expected-string I wrote by hand would only
# prove the native backend matches my belief about it.

_STRING_CASES = {
    "split and join": (
        'let parts = split("a,,b,c", ",")\n'
        "println(to_string(parts))\n"
        'println(join(parts, "-"))\n'
        'println(to_string(split("", ",")))\n'
        'println(to_string(split("abc", "abc")))\n'
        'println(join([], "-") + "|")\n'
        'println(join(["solo"], "-"))\n'
    ),
    "trimming": (
        'println("[" + trim("  \\t hi \\n ") + "]")\n'
        'println("[" + trim_start("  hi  ") + "]")\n'
        'println("[" + trim_end("  hi  ") + "]")\n'
        # All-whitespace and empty: the two the short-circuit in
        # `_scan_while` exists for.
        'println("[" + trim("     ") + "]")\n'
        'println("[" + trim("") + "]")\n'
    ),
    "case mapping is ascii only": (
        'println(upper("aBc xYz 123 _!"))\n'
        'println(lower("aBc xYz 123 _!"))\n'
        'println(upper("naïve"))\n'
    ),
    "replace and repeat": (
        'println(replace("a-b-c", "-", "==>"))\n'
        'println(replace("aaa", "aa", "b"))\n'
        'println(replace("abc", "z", "y"))\n'
        'println(replace("aaa", "a", ""))\n'
        'println(repeat("ab", 3) + "|" + repeat("ab", 0) + "|" + repeat("", 5) + "|")\n'
    ),
    "find and affixes": (
        'println(to_string(find("hello world", "o")))\n'
        'println(to_string(find("hello", "zzz")))\n'
        'println(to_string(find("hello", "")))\n'
        'println(to_string(find("", "x")))\n'
        'println(to_string(starts_with("hello", "he")))\n'
        'println(to_string(starts_with("he", "hello")))\n'
        'println(to_string(ends_with("hello", "lo")))\n'
        'println(to_string(starts_with("", "")) + to_string(ends_with("x", "")))\n'
    ),
    "substring and chars": (
        'println("[" + substring("hello", 0, 5) + "]")\n'
        'println("[" + substring("hello", 1, 3) + "]")\n'
        'println("[" + substring("hello", 2, 2) + "]")\n'
        'println("[" + substring("hello", 5, 5) + "]")\n'
        'println(to_string(chars("abc")))\n'
        'println(to_string(len(chars(""))))\n'
    ),
    "parsing": (
        'println(to_string(to_int("42")) + to_string(to_int("-42")) + to_string(to_int("+7")))\n'
        'println(to_string(to_int("9223372036854775807")))\n'
        'println(to_string(to_int("-9223372036854775808")))\n'
        'println(to_string(to_int("9223372036854775808")))\n'
        'println(to_string(to_int("")) + to_string(to_int("-")) + to_string(to_int("1x")))\n'
        'println(to_string(to_float("1.5")) + to_string(to_float("-2")))\n'
        'println(to_string(to_float("1e3")) + to_string(to_float(".5")))\n'
        'println(to_string(to_float("inf")) + to_string(to_float("0x10")))\n'
    ),
    "to_string": (
        'println(to_string(42) + "|" + to_string(true) + "|" + to_string(1.5))\n'
        'println(to_string([1, 2]) + "|" + to_string("already"))\n'
        # A bare `none` synthesizes as `Option<Any>`, which has no
        # machine representation — the existing `Any` scope cut (M38),
        # not a `to_string` limitation. Annotated, it lowers.
        "let empty: Int? = none\n"
        'println(to_string(Some(3)) + "|" + to_string(empty))\n'
    ),
}


@pytest.mark.parametrize("label", sorted(_STRING_CASES))
def test_every_string_builtin_matches_omni_run(label):
    source = _STRING_CASES[label]
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0, label
    assert _compiled_source_output(source) == expected, label


_STRING_PANICS = {
    "split with an empty separator": 'println(to_string(split("abc", "")))\n',
    "replace with an empty target": 'println(replace("abc", "", "x"))\n',
    "a negative repeat count": 'println(repeat("ab", -1))\n',
    "substring past the end": 'println(substring("hello", 2, 99))\n',
    "substring from a negative start": 'println(substring("hello", -1, 2))\n',
    "substring with end before start": 'println(substring("hello", 4, 2))\n',
}


@pytest.mark.parametrize("label", sorted(_STRING_PANICS))
def test_every_string_builtin_panic_matches_omni_run(label):
    """The failure paths, held to stderr and exit status like M31's.

    `substring` is bounds-checked rather than clamping, which is the one
    place Python's own semantics would have been the easy answer and the
    wrong one: `"hello"[2:99]` is `"llo"`, and an out-of-range slice that
    quietly returns something shorter is how an off-by-one survives to
    production.
    """
    stdout, stderr, returncode = _assert_matches_omni_run(_STRING_PANICS[label])
    assert returncode == 1, label
    assert stderr.startswith("error: "), stderr


def test_strings_are_byte_indexed_in_both_runtimes():
    """`len("Ω")` is 2, and was 1 under `omni run` until M33.

    A String is a byte array (spec/09) — the native backend's is an
    `i8*` and `len` is `strlen` — but the interpreter carried a Python
    `str`, which counts code points. Nothing in the suite used a
    non-ASCII string, so `omni run` and `omni build` had disagreed since
    M3 about `len`, `s[i]`, `find` and now `substring`/`chars`, and the
    differential fuzzing this milestone was verified with is what found
    it. `values.as_bytes` is the fix.
    """
    source = (
        'println(len("Ω"))\n'
        'println(len("naïve"))\n'
        'println(to_string(find("naïve", "v")))\n'
        'println(to_string(len(chars("Ω"))))\n'
        'println("[" + substring("naïve", 0, 2) + "]")\n'
    )
    assert _compiled_source_output(source) == "2\n6\nSome(4)\n2\n[na]\n"
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "2\n6\nSome(4)\n2\n[na]\n"


def test_cutting_a_multi_byte_character_in_half_writes_the_same_bytes():
    """The tail of byte indexing, and the reason `as_bytes` uses
    `surrogateescape`.

    `chars("Ω")` is two length-1 Strings holding `0xCE` and `0xA9`, and
    neither is valid UTF-8 on its own. The native backend writes them
    because bytes are all it has; the interpreter has to carry them
    through a Python `str` and put the same bytes on stdout, or the two
    runtimes disagree on a program that is perfectly legal.
    """
    import subprocess
    import sys as _sys
    import tempfile
    from pathlib import Path

    source = 'for c in chars("Ω") {\n    println(c)\n}\n'
    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        program_path = f.name
    try:
        # Captured as *bytes*: the whole point is output that is not
        # decodable as text.
        interpreted = subprocess.run(
            [_sys.executable, "-m", "omnilang.cli", "run", "--interpret", program_path],
            capture_output=True,
            cwd=str(_REPO_ROOT / "interpreter"),
        )
    finally:
        Path(program_path).unlink(missing_ok=True)

    assert interpreted.returncode == 0, interpreted.stderr
    assert interpreted.stdout == b"\xce\n\xa9\n"


def test_string_results_are_managed_and_do_not_leak():
    """Every result is allocated through `runtime.string_alloc`, so it
    carries an ARC header and is counted.

    The alternative the milestone rejected was `strdup`/`strtok`: a
    libc-allocated buffer has no header, nothing can release it, and the
    leak counter cannot see it — precisely the shape M26b-2 closed. The
    loop is what makes this bite: each iteration builds and abandons
    several Strings and an Array of them.
    """
    source = (
        "var i = 0\n"
        'var seen = 0\n'
        "while i < 50 {\n"
        '    let text = "  alpha,beta,${i},gamma  "\n'
        '    let fields = split(trim(text), ",")\n'
        "    seen = seen + len(fields) + len(upper(text)) + len(chars(text))\n"
        '    seen = seen + len(replace(text, "a", "AA")) + len(repeat("x", 3))\n'
        '    seen = seen + len(join(fields, "|")) + len(substring(text, 2, 7))\n'
        "    i += 1\n"
        "}\n"
        "println(seen)\n"
    )
    assert _live_objects(source) == 0
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert _compiled_source_output(source) == expected


def test_a_string_helper_nothing_reads_is_dead_code():
    """`trim`, `upper` and friends carry no `effects`, so an unused
    result may simply be deleted — the property that makes them
    candidates for D3's elision and D4's stack allocation.

    Only the four that can **panic** are marked with effects, because
    deleting one of those would delete a diagnostic, and a diagnostic is
    observable behaviour. This is what that distinction buys, checked at
    the IR level where it is decided.
    """
    from omnilang.ir.opcodes import OPCODES

    pure = ("str_trim", "str_case", "str_join", "str_find", "str_chars")
    for op in pure:
        assert not OPCODES[op].effects, f"{op} should be deletable when unused"
    for op in ("str_split", "str_replace", "str_repeat", "str_substring"):
        assert OPCODES[op].effects, f"{op} can panic and must not be deleted"


# -- M34: numbers and Array ordering -------------------------------------

_NUMERIC_CASES = {
    "abs min max": (
        "println(abs(-5))\nprintln(abs(5))\nprintln(abs(-2.5))\n"
        "println(min(3, 7))\nprintln(max(3, 7))\n"
        # Mixed operands widen the way `+` does.
        "println(min(3, 7.5))\nprintln(max(2.5, 1))\n"
    ),
    "float functions": (
        "println(sqrt(16.0))\nprintln(sqrt(2.0))\n"
        "println(pow(2.0, 10.0))\nprintln(pow(2.0, 0.5))\nprintln(pow(-8.0, 2.0))\n"
    ),
    "narrowing": (
        "println(floor(3.7))\nprintln(ceil(3.2))\n"
        "println(floor(-3.7))\nprintln(ceil(-3.2))\n"
        # Ties away from zero, not Python's round-half-to-even.
        "println(round(2.5))\nprintln(round(-2.5))\n"
        "println(round(3.5))\nprintln(round(2.4))\nprintln(round(-2.4))\n"
    ),
    "nan and infinities": (
        "let nan = 0.0 / 0.0\nlet inf = 1.0 / 0.0\n"
        "println(nan)\nprintln(inf)\nprintln(-1.0 / 0.0)\n"
        "println(sqrt(-1.0))\n"
        "println(nan == nan)\n"
        # No comparison against nan is true, so `b` wins in `a < b ? a : b`.
        "println(min(nan, 1.0))\nprintln(min(1.0, nan))\n"
        "println(max(nan, 1.0))\nprintln(max(1.0, nan))\n"
    ),
    "sort and reverse": (
        "var xs = [5, 3, 9, 1, 3]\nsort(xs)\nprintln(xs)\nreverse(xs)\nprintln(xs)\n"
        'var ss = ["pear", "apple", "fig", "apple"]\nsort(ss)\nprintln(ss)\n'
        "var fs = [2.5, -1.0, 0.0, 10.25]\nsort(fs)\nprintln(fs)\n"
        "var empty: Array<Int> = []\nsort(empty)\nreverse(empty)\nprintln(empty)\n"
        "var one = [42]\nsort(one)\nreverse(one)\nprintln(one)\n"
    ),
}


@pytest.mark.parametrize("label", sorted(_NUMERIC_CASES))
def test_every_numeric_builtin_matches_omni_run(label):
    source = _NUMERIC_CASES[label]
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0, label
    assert _compiled_source_output(source) == expected, label


_NUMERIC_PANICS = {
    "abs of INT_MIN": "var m = -9223372036854775807 - 1\nprintln(abs(m))\n",
    "floor out of range": (
        "var big = 1.0\nvar i = 0\nwhile i < 30 { big = big * 10.0\n i += 1 }\n"
        "println(floor(big))\n"
    ),
    "round of nan": "let n = 0.0 / 0.0\nprintln(round(n))\n",
    "ceil of inf": "let i = 1.0 / 0.0\nprintln(ceil(i))\n",
    "int division by zero": "var z = 0\nprintln(10 / z)\n",
    "int modulo by zero": "var z = 0\nprintln(10 % z)\n",
    "INT_MIN over -1": (
        "var m = -9223372036854775807 - 1\nvar d = -1\nprintln(m / d)\n"
    ),
}


@pytest.mark.parametrize("label", sorted(_NUMERIC_PANICS))
def test_every_numeric_failure_matches_omni_run(label):
    """Three of these used to crash the compiled program with **SIGFPE**.

    `sdiv`/`srem` by zero and `INT_MIN / -1` are undefined behaviour in
    LLVM, and on x86 they raise a hardware exception — so a compiled
    Omni program died on signal 8 with no output where `omni run`
    printed `error: division by zero in '/'` and exited 1. The opcode
    table had said "`idiv`/`imod` carry effects because a zero divisor
    panics" since D2; the panic was never emitted. M34.
    """
    stdout, stderr, returncode = _assert_matches_omni_run(_NUMERIC_PANICS[label])
    assert returncode == 1, f"{label} exited {returncode}"
    assert stderr.startswith("error: "), stderr


def test_float_division_by_zero_follows_ieee_in_both_runtimes():
    """`1.0/0.0` is `inf`, not an error — and `omni run` used to disagree.

    The reference interpreter followed *Python*, which raises
    `ZeroDivisionError`, while compiled programs already followed IEEE
    754 like every other language with floating point. M34 made the
    interpreter follow the standard, which it had to: `sqrt(-1.0)` puts
    a `nan` in the language whether or not division does, and having `/`
    panic while `sqrt` returns `nan` would be incoherent.
    """
    source = (
        "println(1.0 / 0.0)\nprintln(-1.0 / 0.0)\nprintln(0.0 / 0.0)\n"
        "println(1.0 / -0.0)\nprintln(0.0 % 0.0)\n"
    )
    assert _compiled_source_output(source) == "inf\n-inf\nnan\n-inf\nnan\n"
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "inf\n-inf\nnan\n-inf\nnan\n"


def test_sort_orders_negative_zero_and_nan_deterministically():
    """`<` is not a total order on Float, so `sort` uses IEEE 754
    totalOrder instead — Rust's `f64::total_cmp`.

    Without it an array containing `nan` has no correct sorted form, and
    two implementations could disagree while both being right. With it
    the sorted array is a function of its input, so the interpreter's
    Timsort and the native introsort agree element for element — which
    is what makes the differential check test the *specification*.
    """
    source = (
        "let nan = 0.0 / 0.0\nlet inf = 1.0 / 0.0\n"
        "var xs = [1.0, nan, -0.0, inf, 0.0, -1.0, -inf]\n"
        "sort(xs)\n"
        "println(xs)\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert _compiled_source_output(source) == expected
    # -0.0 before 0.0, and nan last.
    assert expected == "[-inf, -1.0, -0.0, 0.0, 1.0, inf, nan]\n"


def test_a_nan_sorts_last_however_it_was_produced():
    """The one place `sort` departs from totalOrder, and why.

    totalOrder reads a `nan`'s sign bit, and IEEE 754 leaves the sign of
    a `nan` produced by an invalid operation **unspecified**. It really
    does vary: `0.0 / 0.0` written with literal operands is folded by
    LLVM into a *positive* `nan`, while the same expression over
    variables is computed by x86 at runtime into a *negative* one. So
    the same backend sorted the same array two ways depending on whether
    the expression got folded — found by `stress/numerics.om`. Every
    `nan` now maps to one key, above every number.
    """
    source = (
        "let folded = 0.0 / 0.0\n"
        "var z = 0.0\n"
        "let computed = z / z\n"
        "var a = [1.0, folded]\nsort(a)\nprintln(a)\n"
        "var b = [1.0, computed]\nsort(b)\nprintln(b)\n"
        "var c = [computed, folded, 1.0, -1.0]\nsort(c)\nprintln(c)\n"
    )
    assert _compiled_source_output(source) == (
        "[1.0, nan]\n[1.0, nan]\n[-1.0, 1.0, nan, nan]\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "[1.0, nan]\n[1.0, nan]\n[-1.0, 1.0, nan, nan]\n"


def test_sort_is_n_log_n_on_the_inputs_that_break_a_naive_quicksort():
    """Already-sorted, reverse-sorted, all-equal and organ-pipe inputs.

    Each is quicksort's O(n²) worst case under some common pivot choice,
    and a `sort` in a standard library with a reachable quadratic case is
    a denial-of-service surface — the same argument that makes M37's
    regex a Thompson NFA. Median-of-three handles the first three;
    introsort's heapsort fallback caps the rest.
    """
    size = 400
    shapes = {
        "sorted": list(range(size)),
        "reversed": list(range(size, 0, -1)),
        "equal": [7] * size,
        "organ_pipe": list(range(size // 2)) + list(range(size // 2, 0, -1)),
    }
    for name, values in shapes.items():
        literal = ", ".join(str(v) for v in values)
        source = (
            f"var xs: Array<Int> = [{literal}]\n"
            "sort(xs)\n"
            "var ok = true\n"
            "var i = 1\n"
            "while i < len(xs) {\n"
            "    if xs[i - 1] > xs[i] { ok = false }\n"
            "    i += 1\n"
            "}\n"
            "println(ok)\n"
            "println(len(xs))\n"
        )
        assert _compiled_source_output(source) == f"true\n{size}\n", name


def test_sorting_a_type_with_no_ordering_is_refused_by_both_runtimes():
    source = "var xs: Array<Bool> = [true, false]\nsort(xs)\n"
    with pytest.raises(OmniTypeError, match="no built-in ordering for Bool"):
        _module(parse(source))
    _, stderr, returncode = _interpreted_streams(source)
    assert returncode == 1
    assert "no built-in ordering for Bool" in stderr
    # And it says what would fix it. This used to point at a roadmap
    # milestone — "needs function values (see docs/roadmap.md M35)" —
    # because the fix did not exist yet. It does now, so the message
    # names the call instead of the plan.
    assert "sort_with" in stderr
    assert "M35" not in stderr, "an error should not cite a shipped milestone"


def test_sorting_and_reversing_managed_elements_does_not_leak():
    """`reverse` is a permutation, so no count changes; `sort` moves the
    same handles around a buffer it does not own. Neither should touch a
    refcount, and the counter is what says so."""
    source = (
        'var names = ["delta", "alpha", "charlie", "bravo", "alpha"]\n'
        "var i = 0\n"
        "while i < 40 {\n"
        '    push(names, "extra-${i}")\n'
        "    sort(names)\n"
        "    reverse(names)\n"
        "    i += 1\n"
        "}\n"
        "sort(names)\n"
        "println(len(names))\n"
        "println(names[0])\n"
    )
    assert _live_objects(source) == 0
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert _compiled_source_output(source) == expected


# -- M39: Int overflow, and the cross-language audit that found it -------
#
# Every case here was checked against a real C, Java, Go and Rust
# program on this machine before being written down — see
# docs/decisions.md ADR #45 for the full table. The point of that
# exercise was to stop using Python as the reference for what
# arithmetic *means*: Python is the only one of the six with unbounded
# integers, and Omni's interpreter had been inheriting that by accident.


_OVERFLOWING_PROGRAMS = {
    "addition": "let mx = 9223372036854775807\nlet one = 1\nprintln(mx + one)\n",
    "subtraction": (
        "let mn = -9223372036854775807 - 1\nlet one = 1\nprintln(mn - one)\n"
    ),
    "multiplication": "let mx = 9223372036854775807\nlet two = 2\nprintln(mx * two)\n",
    "negation": "let mn = -9223372036854775807 - 1\nprintln(-mn)\n",
    "compound assignment": (
        "var mx = 9223372036854775807\nmx += 1\nprintln(mx)\n"
    ),
}


@pytest.mark.parametrize("label", sorted(_OVERFLOWING_PROGRAMS))
def test_int_overflow_panics_identically_in_both_runtimes(label):
    """The M39 divergence, in the five shapes that can reach it.

    Before this, `9223372036854775807 + 1` was `9223372036854775808`
    under `omni run` — a value no Omni `Int` can hold, because a Python
    `int` has no range — and `-9223372036854775808` in a compiled
    binary. Two runtimes, two different wrong answers, and no test had
    ever noticed.

    Panicking rather than wrapping is not a new rule: Omni already
    refuses `INT_MIN / -1`, `abs(INT_MIN)`, and a `floor` result too
    large for an Int. Leaving `+`/`-`/`*` to wrap made the language
    disagree with itself — `abs(x)` panicked where `0 - x`, the same
    computation, quietly returned a negative "absolute value".
    """
    stdout, stderr, returncode = _assert_matches_omni_run(_OVERFLOWING_PROGRAMS[label])
    assert returncode == 1, label
    assert stderr.startswith("error: overflow in "), stderr
    assert "does not fit in an Int" in stderr, stderr
    assert stdout == "", stdout


def test_arithmetic_that_fits_is_untouched():
    """The check fires on the boundary and nowhere near it."""
    source = (
        "let mx = 9223372036854775807\n"
        "let mn = -9223372036854775807 - 1\n"
        "println(mx - 1 + 1)\n"
        "println(mn + 1 - 1)\n"
        "println(mx * 1)\n"
        "println(mn * 1)\n"
        "println(-(mn + 1))\n"
        "println(4611686018427387903 * 2 + 1)\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert _compiled_source_output(source) == expected
    assert expected.splitlines() == [
        "9223372036854775807",
        "-9223372036854775808",
        "9223372036854775807",
        "-9223372036854775808",
        "9223372036854775807",
        "9223372036854775807",
    ]


def test_an_int_literal_too_large_is_a_compile_time_error():
    """Rust says "literal out of range for `i64`" and Go says
    "overflows"; both refuse before the program runs, and so does Omni.

    Until M39 this was a *third* divergence of the same family: `omni
    run` printed the bignum and a compiled binary printed the wrapped
    negative, for a literal that was never a valid Int either way.
    """
    source = "println(9223372036854775808)\n"
    with pytest.raises(OmniTypeError, match="doesn't fit in an Int"):
        _module(parse(source))
    _, stderr, returncode = _interpreted_streams(source)
    assert returncode == 1
    assert "doesn't fit in an Int" in stderr


def test_the_smallest_int_can_still_be_written():
    """`-9223372036854775808` is the one literal that is legal only
    because a unary `-` is in front of it — the lexer never produces a
    negative literal directly, so the bound has to be one larger for a
    literal being negated. Every language with a 64-bit int has this
    exact wrinkle."""
    source = "println(-9223372036854775808)\n"
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "-9223372036854775808\n"
    assert _compiled_source_output(source) == expected


def test_checked_arithmetic_is_inlined_even_at_o0():
    """The check must be an instruction and a branch, not a call.

    The module pipeline runs at O0 on purpose (ADR #36), so nothing
    would inline `omni.int.add` by itself — and measured, a real call
    per `+` cost +63% on `sieve` and +51% on `matrix`. Marking the
    helpers `alwaysinline` fixes it because LLVM runs the AlwaysInliner
    even at O0, which is what this asserts rather than assumes. With it,
    the same A/B measures between -7.6% and +2.1% across the benchmark
    programs — noise, in both directions.
    """
    source = "var t = 0\nvar i = 0\nwhile i < 10 {\n    t = t + i * 2\n    i = i + 1\n}\nprintln(t)\n"
    module = _module(parse(source))
    assert 'call i64 @"omni.int.add"' in str(module)

    ref = llvm_binding.parse_assembly(str(module))
    ref.verify()
    llvm_binding.initialize_native_target()
    llvm_binding.initialize_native_asmprinter()
    target_machine = llvm_binding.Target.from_triple(
        llvm_binding.get_process_triple()
    ).create_target_machine(reloc="pic", codemodel="small")
    run_pass_pipeline(ref, target_machine)

    optimised = str(ref)
    assert "call i64 @omni.int.add" not in optimised, optimised
    assert "define internal i64 @omni.int.add" not in optimised, optimised
    # And what replaced it is the overflow flag the hardware already set.
    # Which mnemonic that is, is the target's business: x86 branches on
    # OF with `jo`, AArch64 branches on V with `b.vs` (or materialises it
    # with `cset ..., vs`). Asserting `jo` everywhere made this fail on
    # Apple silicon, where the inlining it is actually testing had worked.
    asm = target_machine.emit_assembly(ref)
    if llvm_binding.get_process_triple().startswith(("aarch64", "arm64")):
        branched_on_overflow = "\tb.vs\t" in asm or ", vs" in asm
    else:
        branched_on_overflow = "\tjo\t" in asm
    assert branched_on_overflow, asm


def test_int_min_modulo_minus_one_is_zero_not_a_panic():
    """`INT_MIN % -1` is 0, and 0 is an Int.

    Only the *quotient* overflows; the remainder is exact, since -1
    divides every integer. x86's `idiv` traps anyway because it computes
    both at once, and LLVM calls `srem` undefined for the same reason —
    but that is a fact about the instruction, not about the arithmetic.
    Java and Go both specify 0, and this returned an error until the
    cross-language audit asked why. `INT_MIN / -1` still panics, because
    that one genuinely has no answer.
    """
    source = (
        "let mn = -9223372036854775807 - 1\n"
        "let m1 = -1\n"
        "println(mn % m1)\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "0\n"
    assert _compiled_source_output(source) == expected

    divide = "let mn = -9223372036854775807 - 1\nlet m1 = -1\nprintln(mn / m1)\n"
    _, stderr, returncode = _assert_matches_omni_run(divide)
    assert returncode == 1
    assert "overflow in '/'" in stderr


def test_min_and_max_propagate_nan_symmetrically():
    """`min(nan, 1.0)` and `max(nan, 1.0)` both answered `1.0`.

    `min`/`max` lowered to `a < b ? a : b`, and every comparison against
    `nan` is false — so the *second* operand always won by default, which
    makes the result depend on argument order and says nothing about
    which value is smaller. No language ships that as its library `min`:
    C and Rust return the non-`nan` operand, Java and Go propagate.

    Omni propagates, which is IEEE 754-2019 `minimum`/`maximum` and
    matches Java and Go exactly (verified against both). It is also the
    rule the rest of the language already follows — `nan + 1.0` is
    `nan` — so `min` swallowing it would have been the exception.
    """
    source = (
        "let z = 0.0\n"
        "let nan = z / z\n"
        "let one = 1.0\n"
        "println(min(nan, one))\n"
        "println(min(one, nan))\n"
        "println(max(nan, one))\n"
        "println(max(one, nan))\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "nan\nnan\nnan\nnan\n"
    assert _compiled_source_output(source) == expected


def test_min_and_max_order_signed_zero_the_way_sort_does():
    """The second reason `a < b ? a : b` is not `min`: `-0.0 == 0.0` is
    true, so the comparison decides nothing and the answer falls out of
    whichever operand came second.

    This is why `llvm.minnum` — the cheaper intrinsic, and what C's
    `fmin` and Rust's `f64::min` use — could not be used: it leaves this
    case *unspecified*, and an unspecified answer is one the two runtimes
    are free to disagree about. `sort` already puts `-0.0` first
    (spec/09's total order); `min` now agrees with it.
    """
    source = (
        "println(min(-0.0, 0.0))\n"
        "println(min(0.0, -0.0))\n"
        "println(max(-0.0, 0.0))\n"
        "println(max(0.0, -0.0))\n"
    )
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert expected == "-0.0\n-0.0\n0.0\n0.0\n"
    assert _compiled_source_output(source) == expected


def test_arithmetic_boundaries_agree_across_both_runtimes():
    """Differential fuzzing over the values that break arithmetic.

    Fixed seed, so a failure is reproducible. Twenty-four cases here,
    because each one is two subprocesses and a compile. The full sweep
    over every (operand, operand, operator) triple is
    `stress/arithmetic_sweep.py`, which is where the wider run lives so
    this stays a regression gate rather than a five-minute one.
    """
    import random

    rng = random.Random(39)
    # Every value at or next to a boundary. A uniformly random 64-bit
    # pair essentially never overflows an addition, so it would test
    # nothing; 3037000499 is ceil(sqrt(INT_MAX)), where multiplication
    # starts to.
    interesting = [
        0, 1, -1, 2, -2, 3037000499, -3037000499, 4611686018427387904,
        9223372036854775807, -9223372036854775808, 1000000007, -1000000007,
    ]
    seen = set()
    while len(seen) < 24:
        seen.add(
            (rng.choice(interesting), rng.choice(interesting), rng.choice("+-*/%"))
        )

    for left, right, op in sorted(seen):
        # `-9223372036854775808` is only writable with a unary `-` in
        # front of a literal, so it is built rather than spelled.
        spell = lambda v: "mn" if v == -(2**63) else str(v)  # noqa: E731
        program = (
            "let mn = -9223372036854775807 - 1\n"
            f"let l = {spell(left)}\n"
            f"let r = {spell(right)}\n"
            f"println(l {op} r)\n"
        )
        native = _compiled_source_streams(program)
        interpreted = _interpreted_streams(program)
        assert native == interpreted, f"{left} {op} {right}: {native!r} != {interpreted!r}"


# -- The native-example gate ---------------------------------------------
#
# Every `examples/*.om` either fails to compile with a diagnostic — a
# declared scope cut, which is fine — or produces byte-identical output
# to the `.expected` file `omni run` is already held to. There is no
# third outcome, and the point of driving it off a glob rather than a
# list is that a new example cannot be quietly omitted.
#
# This existed piecemeal before: five individual tests naming particular
# examples, and a leak gate over eleven of them. Nothing checked the
# other seven, and `13_weak_and_unowned_references.om` was one of the
# seven — it compiled and printed the *opposite* of its own `.expected`,
# because `weak` was dropped at lowering and the field retained its
# target like any other. A wrong answer where every other gap in this
# backend is a refusal to compile. See ADR #40.

_EXAMPLES = sorted(p.name for p in (_REPO_ROOT / "examples").glob("*.om"))


@pytest.mark.parametrize("name", _EXAMPLES)
def test_every_example_either_is_a_declared_scope_cut_or_matches_expected(name):
    path = _REPO_ROOT / "examples" / name
    expected_path = _REPO_ROOT / "examples" / "expected" / name.replace(".om", ".expected")
    if not expected_path.exists():
        pytest.skip(f"{name} has no .expected file")

    from omnilang.cli import _parse

    try:
        # Through `_parse`, so a program using `from "./x.om" import ...`
        # resolves its imports relative to the real file.
        object_bytes = compile_to_object(_parse(path.read_text(), path)[0])
    except (LLVMCodegenError, OmniTypeError) as exc:
        # A scope cut has to *say* it is one, in words a developer can
        # act on. Silence is the failure mode this gate exists for.
        assert str(exc).strip(), f"{name} failed with an empty diagnostic"
        return

    assert _run_object_bytes(object_bytes) == expected_path.read_text(), name


# -- M30: weak and unowned references -------------------------------------
#
# The header carries two counts, `{ i32 strong, i32 weak, destroy* }`
# (Rust's `RcBox`). A `weak`/`unowned` field bumps `weak`, not `strong`,
# so it never keeps its target alive; the destructor runs at `strong == 0`
# and the storage is freed at `strong == 0 && weak == 0`. A weak read is
# `strong == 0 ? none : Some(retain(p))`; an unowned read panics where a
# weak read is `none`. See ADR #50.


def test_example_13_compiles_natively_and_matches_its_expected_output():
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / "13_weak_and_unowned_references.om").read_text()
    expected = (root / "examples" / "expected" / "13_weak_and_unowned_references.expected").read_text()
    assert _compiled_source_output(source) == expected


def test_a_weak_reference_nils_out_when_its_target_dies():
    source = (
        "ref class Node { name: String\n    weak buddy: Node? }\n"
        "var kept: Node? = none\n"
        "def build() {\n"
        "    let a = Node { name: \"a\", buddy: none }\n"
        "    let b = Node { name: \"b\", buddy: Some(a) }\n"
        "    kept = Some(b)\n"
        "    match b.buddy { case Some(x) => println(x.name)\n        case none => println(\"none\") }\n"
        "}\n"
        "build()\n"
        "match kept { case Some(b) => match b.buddy { case Some(x) => println(x.name)\n"
        "        case none => println(\"none\") }\n    case none => println(\"gone\") }\n"
    )
    # `a` dies when build() returns; `b.buddy` was weak, so the read after
    # is `none`, not `a`.
    assert _compiled_source_output(source) == "a\nnone\n"
    # Everything frees by exit — the weak reference kept `a`'s storage a
    # zombie only until `b` (and its weak field) died.
    assert _live_objects(source) == 0


def test_a_weak_broken_cycle_runs_every_destructor():
    source = (
        "ref class Parent { name: String }\n"
        "ref class Child { name: String\n    weak parent: Parent? }\n"
        "var kept: Child? = none\n"
        "def make() {\n"
        "    let p = Parent { name: \"P\" }\n"
        "    let c = Child { name: \"C\", parent: Some(p) }\n"
        "    kept = Some(c)\n"
        "}\n"
        "make()\n"
        "match kept { case Some(c) => match c.parent {\n"
        "        case Some(pp) => println(pp.name)\n        case none => println(\"none\") }\n"
        "    case none => println(\"gone\") }\n"
    )
    assert _compiled_source_output(source) == "none\n"
    assert _live_objects(source) == 0  # the weak edge lets the cycle be reclaimed


def test_an_unowned_read_after_the_target_dies_panics():
    source = (
        "ref class Owner { name: String }\n"
        "ref class Badge { label: String\n    unowned owner: Owner }\n"
        "var kept: Badge? = none\n"
        "def setup() {\n"
        "    let owner = Owner { name: \"Aria\" }\n"
        "    kept = Some(Badge { label: \"VIP\", owner: owner })\n"
        "}\n"
        "setup()\n"
        "match kept { case Some(badge) => println(badge.owner.name)\n"
        "    case none => println(\"no badge\") }\n"
    )
    # The owner is gone; `unowned` trusted it would not be, so reading it
    # panics rather than returning `none` the way a weak read would.
    _live_objects(source, expect_panic=True)


# -- M35: closures and function values ------------------------------------
#
# A function value is a managed heap box `{ i8* code, ...captures }`,
# reusing the ARC header, per-type destructor and leak oracle every other
# Omni aggregate has (ADR #47). These check the three things M35 unblocks
# — `map`/`filter`/`reduce`, `examples/09`, and closures with capture —
# compile natively and match `omni run` byte for byte, and that the boxes
# and their captures are reclaimed (`alloc == free`).


def test_example_09_compiles_natively_and_matches_its_expected_output():
    """The stdlib-breadth example: `map`/`filter`/`reduce` over top-level
    functions used as values, plus the container and Option builtins. It
    could not compile at all before M35 — `map` was rejected at lowering."""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / "09_stdlib_breadth.om").read_text()
    expected = (root / "examples" / "expected" / "09_stdlib_breadth.expected").read_text()
    assert _compiled_source_output(source) == expected


def test_a_closure_captures_an_enclosing_local_by_value():
    source = (
        "def make_adder(n: Int) -> (Int) -> Int {\n"
        "    return def (x: Int) -> Int { return x + n }\n"
        "}\n"
        "let add5 = make_adder(5)\n"
        "let add10 = make_adder(10)\n"
        "println(add5(1))\n"
        "println(add10(1))\n"
    )
    assert _compiled_source_output(source) == "6\n11\n"
    assert _live_objects(source) == 0


def test_closures_in_an_array_each_capture_a_distinct_value():
    """The loop-variable capture bug's native counterpart: each closure
    must see the `i` it was built with, not the loop's final value."""
    source = (
        "def adder(n: Int) -> (Int) -> Int { return def (x: Int) -> Int { return x + n } }\n"
        "var fns: Array<(Int) -> Int> = []\n"
        "for i in 0..3 { push(fns, adder(i * 100)) }\n"
        "for f in fns { println(f(7)) }\n"
    )
    assert _compiled_source_output(source) == "7\n107\n207\n"
    assert _live_objects(source) == 0


def test_map_filter_reduce_with_inline_closures_run_natively():
    source = (
        "println(map([1, 2, 3, 4], def (x: Int) -> Int { return x * x }))\n"
        "println(filter([1, 2, 3, 4, 5, 6], def (x: Int) -> Bool { return x % 2 == 0 }))\n"
        "println(reduce([1, 2, 3, 4, 5], def (a: Int, x: Int) -> Int { return a + x }, 0))\n"
    )
    assert _compiled_source_output(source) == "[1, 4, 9, 16]\n[2, 4, 6]\n15\n"
    assert _live_objects(source) == 0


def test_a_closure_capturing_a_managed_value_is_leak_free():
    """The capture is a String — the box's destructor has to release it,
    or the closure leaks its environment."""
    source = (
        "let prefix = \"item-\"\n"
        "let label = def (s: String) -> String { return prefix + s }\n"
        "println(label(\"42\"))\n"
    )
    assert _compiled_source_output(source) == "item-42\n"
    assert _live_objects(source) == 0


def test_reduce_building_a_string_neither_leaks_nor_uses_after_free():
    """A managed accumulator: each step releases the previous String
    before storing the next, so `alloc == free` and the output is right."""
    source = (
        "println(reduce([\"a\", \"b\", \"c\"], "
        "def (a: String, x: String) -> String { return a + x }, \"\"))\n"
    )
    assert _compiled_source_output(source) == "abc\n"
    assert _live_objects(source) == 0


def test_nested_closures_capture_through_three_levels_natively():
    source = (
        "def outer(a: Int) -> (Int) -> (Int) -> Int {\n"
        "    return def (b: Int) -> (Int) -> Int {\n"
        "        return def (c: Int) -> Int { return a + b + c }\n"
        "    }\n"
        "}\n"
        "println(outer(100)(20)(3))\n"
    )
    assert _compiled_source_output(source) == "123\n"
    assert _live_objects(source) == 0


def test_a_closure_parameter_and_return_type_can_be_inferred():
    """The bidirectional path: no annotations, both read off the expected
    function type."""
    source = (
        "let f: (Int) -> Int = def (x) { return x + 7 }\n"
        "println(f(35))\n"
    )
    assert _compiled_source_output(source) == "42\n"


# -- M36: generic functions and classes (monomorphization) ----------------
#
# A generic is a template with no single machine form, so the backend
# emits one specialization per distinct concrete instantiation (ADR #48),
# keyed on the substituted type tuple — `identity$Int`, `Box$String`. The
# interpreter erases; the native backend must not, or a generic call would
# pay a boxing cost and Omni would lose its own slogan.


def test_example_10_compiles_natively_and_matches_its_expected_output():
    """Generic functions, a generic class, a trait-bounded generic, and
    Option sugar — the last whole-declaration scope cut, closed by M36."""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / "10_generics_and_option_sugar.om").read_text()
    expected = (root / "examples" / "expected" / "10_generics_and_option_sugar.expected").read_text()
    assert _compiled_source_output(source) == expected


def test_a_generic_function_specializes_per_concrete_type():
    source = (
        "def identity<T>(x: T) -> T { return x }\n"
        "def pair<T>(a: T, b: T) -> Array<T> { return [a, b] }\n"
        "println(identity(5))\n"
        "println(identity(\"hi\"))\n"
        "println(pair(1, 2))\n"
        "println(pair(\"a\", \"b\"))\n"
    )
    assert _compiled_source_output(source) == "5\nhi\n[1, 2]\n[\"a\", \"b\"]\n"
    assert _live_objects(source) == 0


def test_a_generic_class_is_monomorphized_with_its_methods():
    source = (
        "class Box<T> {\n"
        "    value: T\n"
        "    def get() -> T { return self.value }\n"
        "}\n"
        "let a: Box<Int> = Box { value: 42 }\n"
        "let b: Box<String> = Box { value: \"hi\" }\n"
        "println(a.get())\n"
        "println(b.value)\n"
    )
    assert _compiled_source_output(source) == "42\nhi\n"
    assert _live_objects(source) == 0


def test_a_generic_calling_a_generic_instantiates_transitively():
    source = (
        "def wrap<T>(x: T) -> Array<T> { return [x] }\n"
        "def wrap_twice<T>(x: T) -> Array<Array<T>> { return [wrap(x), wrap(x)] }\n"
        "println(wrap_twice(7))\n"
        "println(wrap_twice(\"z\"))\n"
    )
    assert _compiled_source_output(source) == "[[7], [7]]\n[[\"z\"], [\"z\"]]\n"
    assert _live_objects(source) == 0


def test_a_generic_class_nested_in_a_generic_class_is_leak_free():
    source = (
        "class Box<T> { value: T\n    def get() -> T { return self.value } }\n"
        "let bb: Box<Box<Int>> = Box { value: Box { value: 5 } }\n"
        "println(bb.get().get())\n"
    )
    assert _compiled_source_output(source) == "5\n"
    assert _live_objects(source) == 0


def test_generics_compose_with_closures_and_map():
    source = (
        "def triple<T>(x: T) -> Array<T> { return [x, x, x] }\n"
        "println(map(triple(4), def (n: Int) -> Int { return n * 10 }))\n"
    )
    assert _compiled_source_output(source) == "[40, 40, 40]\n"
    assert _live_objects(source) == 0


def test_a_closure_inside_a_generic_references_the_enclosing_type_parameter():
    """A closure lowered off the worklist long after its specialization's
    substitution was restored: its body still resolves the enclosing `T`,
    because each pending closure carries the bindings active where it was
    written (M35 x M36)."""
    source = (
        "def repeater<T>(x: T) -> (Int) -> Array<T> {\n"
        "    return def (n: Int) -> Array<T> {\n"
        "        var out: Array<T> = []\n"
        "        var i = 0\n"
        "        while i < n { push(out, x)\n            i = i + 1 }\n"
        "        return out\n"
        "    }\n"
        "}\n"
        "println(repeater(7)(3))\n"
        "println(repeater(\"ab\")(2))\n"
    )
    assert _compiled_source_output(source) == "[7, 7, 7]\n[\"ab\", \"ab\"]\n"
    assert _live_objects(source) == 0


def test_a_generic_function_over_a_generic_class_type():
    """`make<T>(x) -> Box<T>` and `unbox<T>(b: Box<T>) -> T`: the `Box<T>`
    in each signature is itself monomorphized (`Box$String`), and the
    instantiation is recovered from a `Box<String>` argument while it
    still carries its type argument."""
    source = (
        "class Box<T> { value: T\n    def get() -> T { return self.value } }\n"
        "def make<T>(x: T) -> Box<T> { return Box { value: x } }\n"
        "def unbox<T>(b: Box<T>) -> T { return b.get() }\n"
        "println(make(42).get())\n"
        "println(unbox(make(\"hello\")))\n"
        "println(make([1, 2, 3]).get())\n"
    )
    assert _compiled_source_output(source) == "42\nhello\n[1, 2, 3]\n"
    assert _live_objects(source) == 0


# -- M40: sized integers, checked at their own width ----------------------
#
# Before M40 sized arithmetic was the one place Omni integer math still
# wrapped, and it wrapped *differently* from `omni run` (a Python `int`
# with no range): `Int8` 100 + 50 was -106 natively and 150 under the
# interpreter. M40 checks `+`/`-`/`*`/`/`/`%` at 8/16/32/64 bits, signed
# and unsigned, in both runtimes — closing the last known divergence —
# and prints unsigned values unsigned (ADR #49).


def test_example_15_compiles_natively_and_matches_its_expected_output():
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / "15_sized_integers.om").read_text()
    expected = (root / "examples" / "expected" / "15_sized_integers.expected").read_text()
    assert _compiled_source_output(source) == expected


def test_a_uint64_above_signed_range_prints_unsigned():
    # `%lld` would render this as a negative number; the value is positive.
    source = "let x: UInt64 = 18000000000000000000\nprintln(x)\n"
    assert _compiled_source_output(source) == "18000000000000000000\n"


def test_an_unsigned_sized_integer_compares_unsigned():
    # `UInt8` 200 is 200, not the -56 a signed compare would see.
    source = "let a: UInt8 = 200\nprintln(a > 100)\nprintln(a < 100)\n"
    assert _compiled_source_output(source) == "true\nfalse\n"


@pytest.mark.parametrize(
    "source",
    [
        "let a: Int8 = 100\nlet b: Int8 = 50\nprintln(a + b)\n",
        "let a: UInt8 = 200\nlet b: UInt8 = 100\nprintln(a + b)\n",
        "let a: Int16 = 30000\nlet b: Int16 = 30000\nprintln(a + b)\n",
        "let a: UInt8 = 0\nlet b: UInt8 = 1\nprintln(a - b)\n",
        "let a: Int32 = 2000000000\nlet b: Int32 = 2\nprintln(a * b)\n",
        "let a: Int8 = -128\nlet b: Int8 = -1\nprintln(a / b)\n",
    ],
)
def test_sized_overflow_panics_natively(source):
    # A panic abandons whatever it held (spec/07), so `_live_objects` is
    # read with expect_panic — the point is that it panics rather than
    # wrapping, which `expect_panic=True` asserts.
    _live_objects(source, expect_panic=True)


def test_a_sized_arithmetic_function_stays_at_its_width():
    source = (
        "def add8(a: Int8, b: Int8) -> Int8 { return a + b }\n"
        "def mul16(a: Int16, b: Int16) -> Int16 { return a * b }\n"
        "println(add8(100, 27))\n"
        "println(mul16(100, 200))\n"
    )
    assert _compiled_source_output(source) == "127\n20000\n"


def test_a_sized_integer_interpolates_with_its_signedness():
    source = (
        "let x: UInt8 = 200\n"
        "let y: Int8 = -50\n"
        "let big: UInt64 = 18000000000000000000\n"
        'println("x=${x} y=${y} big=${big}")\n'
    )
    assert _compiled_source_output(source) == "x=200 y=-50 big=18000000000000000000\n"


# -- M38: FFI, the dynamic box, file I/O, and `args` ----------------------
#
# The last four native scope cuts, and the milestone that closes the
# example gate: every example in the repository compiles now. Each of
# these is checked the same way everything since M19 has been — against
# a real compiled binary's stdout, not against the emitted IR's shape —
# because "the linker resolved it and the call returned the right
# number" is not something a text assertion can decide.


def test_an_extern_function_is_declared_and_called_for_real():
    """No wrapper, no marshalling: the same direct call an Omni function
    gets. The C ABI and Omni already agree about every type that is
    allowed to cross (ADR #51), which is what makes that possible."""
    source = (
        'extern def sqrt(x: Float) -> Float from "libm"\n'
        'extern def pow(base: Float, exponent: Float) -> Float from "libm"\n'
        'extern def labs(x: Int) -> Int from "libc"\n'
        "println(sqrt(16.0))\n"
        "println(pow(2.0, 10.0))\n"
        "println(labs(0 - 9000000000))\n"
    )
    program = parse(source)
    ir_text = str(_module(program))
    assert 'declare double @"sqrt"(double' in ir_text
    assert _run_object_bytes(
        _compile_to_object_bytes(program), link_flags(program)
    ) == "4.0\n1024.0\n9000000000\n"


def test_an_extern_signature_maps_int_to_int64_not_to_c_int():
    """`Int` is Omni's 64-bit integer. A C function declared `int` needs
    `Int32` on the Omni side, and the sized types exist so you can say
    so — getting this wrong is the classic FFI truncation bug, so the
    mapping is pinned here rather than left to a comment."""
    source = (
        'extern def labs(x: Int) -> Int from "libc"\n'
        'extern def abs(x: Int32) -> Int32 from "libc"\n'
        "println(labs(0 - 3000000000))\n"
        "println(abs(0 - 42))\n"
    )
    program = parse(source)
    ir_text = str(_module(program))
    assert 'declare i64 @"labs"(i64' in ir_text
    assert 'declare i32 @"abs"(i32' in ir_text
    assert _run_object_bytes(
        _compile_to_object_bytes(program), link_flags(program)
    ) == "3000000000\n42\n"


def test_a_dynamic_value_is_one_managed_box_that_prints_like_its_contents():
    source = (
        'let m: Map<String, Any> = {"name": "Aria", "age": 30, "active": true}\n'
        "println(m)\n"
        'let xs: Array<Any> = [1, "two", true, 1.5]\n'
        "println(xs)\n"
    )
    program = parse(source)
    ir_text = str(_module(program))
    assert '%"omni.Any" = type {i64, i64}' in ir_text
    assert _compiled_source_output(source) == (
        '{"name": "Aria", "age": 30, "active": true}\n[1, "two", true, 1.5]\n'
    )


def test_a_dynamic_box_releases_what_it_holds():
    """`Any` is on `is_managed`'s list, which is the single fact that
    makes a `Map<String, Any>` release its values — the container runtime
    asks that one predicate about its value type."""
    assert (
        _live_objects(
            'let m: Map<String, Any> = {"a": "one", "b": "two"}\nprintln(m)\n'
        )
        == 0
    )


def test_unboxing_an_any_checks_the_tag_and_panics_on_a_mismatch():
    """Omni has no `unsafe`, and `Any` is assignable in both directions
    (`assignable()` in types.py), so `let n: Int = m["name"]`
    type-checks with nothing static left to catch it. Both runtimes
    check the tag, and say the same words when it doesn't match."""
    source = (
        'let m: Map<String, Any> = {"name": "Aria", "age": 30}\n'
        "let n: Int = m[\"name\"]\n"
        "println(n)\n"
    )
    stdout, stderr, code = _compiled_source_streams(source)
    interpreted_out, interpreted_err, interpreted_code = _interpreted_streams(source)
    assert stderr == interpreted_err == "error: this Any holds a String, but Int was expected\n"
    assert (stdout, code) == (interpreted_out, interpreted_code) == ("", 1)


def test_unboxing_an_any_whose_tag_does_match_hands_back_the_value():
    source = (
        'let m: Map<String, Any> = {"name": "Aria", "age": 30}\n'
        'let who: String = m["name"]\n'
        'let age: Int = m["age"]\n'
        'println("${who} is ${age}")\n'
    )
    assert _compiled_source_output(source) == "Aria is 30\n"


def test_read_file_and_write_file_round_trip_natively(tmp_path):
    path = tmp_path / "round.txt"
    source = (
        f'let w = write_file("{path.as_posix()}", "hello from omni")\n'
        'if is_ok(w) { println("wrote it") }\n'
        f'match read_file("{path.as_posix()}") {{\n'
        '    case Ok(text) => println("read: ${text}")\n'
        '    case Err(e) => println("failed: ${e}")\n'
        "}\n"
    )
    assert _compiled_source_output(source) == "wrote it\nread: hello from omni\n"
    assert path.read_text() == "hello from omni"


def test_a_failed_read_reports_the_same_words_as_omni_run(tmp_path):
    """`strerror(errno)` in the compiled binary, `OSError.strerror` under
    `omni run` — the same string, which is why the interpreter stopped
    reporting Python's `[Errno 2] ...: 'path'` rendering (see
    builtins._os_error)."""
    missing = tmp_path / "not-here.txt"
    source = (
        f'match read_file("{missing.as_posix()}") {{\n'
        '    case Ok(text) => println("unexpected")\n'
        '    case Err(e) => println("error: ${e}")\n'
        "}\n"
    )
    assert _compiled_source_output(source) == "error: No such file or directory\n"
    assert _interpreted_streams(source)[0] == "error: No such file or directory\n"


def test_file_io_leaks_nothing(tmp_path):
    path = tmp_path / "leak.txt"
    assert (
        _live_objects(
            f'let w = write_file("{path.as_posix()}", "x")\n'
            f'match read_file("{path.as_posix()}") {{\n'
            "    case Ok(t) => println(t)\n"
            "    case Err(e) => println(e)\n"
            "}\n"
        )
        == 0
    )


def test_args_is_argv_without_the_program_name():
    """`main` gained C's `(argc, argv)` so there is something to read.
    OmniIR's `main` stays parameterless: the arguments are a property of
    the process, reached through the `args` opcode, which is how the
    interpreter's `args` global works too."""
    import subprocess
    import tempfile

    source = 'println(len(args))\nfor a in args { println("arg: ${a}") }\n'
    program = parse(source)
    ir_text = str(_module(program))
    assert 'define i32 @"main"(i32 %"argc", i8** %"argv")' in ir_text

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(_compile_to_object_bytes(program))
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, _runtime_libs())
        assert link.returncode == 0, link.stderr
        run = subprocess.run([binary_path, "alpha", "beta"], capture_output=True, text=True)
        assert run.stdout == "2\narg: alpha\narg: beta\n"
        # No arguments at all is the boundary that would underflow a
        # naive `argc - 1`.
        assert subprocess.run([binary_path], capture_output=True, text=True).stdout == "0\n"
    finally:
        pathlib.Path(object_path).unlink(missing_ok=True)
        pathlib.Path(binary_path).unlink(missing_ok=True)


@pytest.mark.parametrize(
    "name", ("16_ffi_extern_declarations.om", "18_container_literal_inference.om")
)
def test_the_last_two_gated_examples_compile_natively(name):
    """The example gate's final two cuts. With these, every example in
    the repository compiles natively — `16` needed real `extern` and `18`
    needed `Any` to have a machine representation, and neither was going
    to be closed by anything smaller than this milestone.

    `16` prints a live pid, so its expected output is compared against
    what `omni run` produces in the same process rather than against a
    recorded file: the assertion that matters is that the two runtimes
    agree, which is stronger than either matching a transcript."""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "examples" / name).read_text()
    program = parse(source)
    native = _run_object_bytes(_compile_to_object_bytes(program), link_flags(program))
    assert native == _interpreted_streams(source)[0]


# -- ADR #55: a String crosses the FFI boundary, one way ------------------


def test_a_string_argument_crosses_as_a_borrowed_c_string():
    """An Omni String *is* a NUL-terminated `i8*` with no interior NUL,
    so it is already a valid `const char*`: no copy, no conversion, no
    wrapper, and nothing transferred in either direction."""
    source = (
        'extern def strlen(s: String) -> Int from "libc"\n'
        'extern def atoi(s: String) -> Int32 from "libc"\n'
        'println(strlen("hello"))\n'
        # Bytes, not characters — consistently with `len`.
        'println(strlen("héllo"))\n'
        'println(atoi("  -42 trailing"))\n'
        'let built = "hello, " + "world"\n'
        "println(strlen(built))\n"
    )
    program = parse(source)
    assert _run_object_bytes(
        _compile_to_object_bytes(program), link_flags(program)
    ) == "5\n6\n-42\n12\n"


def test_declaring_a_symbol_the_runtime_already_uses_is_the_same_symbol():
    """`strlen` is declared by Omni's own runtime for its internals. A
    module has one of it, so a program declaring it gets that
    declaration rather than a duplicate — which used to crash the
    compiler while `omni run` succeeded."""
    source = (
        'extern def strlen(s: String) -> Int from "libc"\n'
        'let s = "abc" + "de"\n'
        # `+` uses the runtime's own `strlen`, and so does the call.
        "println(strlen(s) + len(s))\n"
    )
    program = parse(source)
    ir_text = str(_module(program))
    assert ir_text.count('declare i64 @"strlen"') == 1
    assert _run_object_bytes(
        _compile_to_object_bytes(program), link_flags(program)
    ) == "10\n"


def test_two_disagreeing_declarations_of_one_symbol_are_refused():
    """An ABI mismatch, and it would surface as corrupted arguments
    rather than as anything the linker complains about."""
    program = parse(
        # `Int32`, where the runtime uses `Int` — and the concatenation
        # below is what makes the runtime need its own `strlen` too, so
        # the two declarations actually meet.
        'extern def strlen(s: String) -> Int32 from "libc"\n'
        'let joined = "ab" + "c"\n'
        "println(strlen(joined))\n"
    )
    with pytest.raises(LLVMCodegenError, match="signatures have to agree"):
        _module(program)


def test_a_file_with_a_nul_byte_is_not_text(tmp_path):
    """An Omni String contains no NUL byte, because a compiled one is a
    bare NUL-terminated `i8*` and `len` is `strlen`. Before this,
    reading such a file made `omni run` answer 3 where a compiled binary
    answered 1 — on the same input."""
    path = tmp_path / "binary.bin"
    path.write_bytes(b"a\x00b")
    source = (
        f'match read_file("{path.as_posix()}") {{\n'
        '    case Ok(t) => println("len=${len(t)}")\n'
        '    case Err(e) => println("refused")\n'
        "}\n"
    )
    assert _compiled_source_output(source) == "refused\n"
    assert _interpreted_streams(source)[0] == "refused\n"


def test_reading_ordinary_text_still_works(tmp_path):
    path = tmp_path / "text.txt"
    path.write_text("héllo\nworld\n", newline="\n")
    source = (
        f'match read_file("{path.as_posix()}") {{\n'
        '    case Ok(t) => println(len(t))\n'
        '    case Err(e) => println(e)\n'
        "}\n"
    )
    # 13 bytes: "héllo\n" is 7 (é is two) and "world\n" is 6. The
    # assertion that matters is that the two runtimes agree about it.
    native = _compiled_source_output(source)
    assert native == _interpreted_streams(source)[0]
    assert native == "13\n"


# -- M42: an O(1) String length -------------------------------------------
#
# A String allocation carries one word in front of its ARC header:
#
#     [ i64 len_cache ][ header(16) ][ bytes... NUL ]
#                                     ^ the i8* Omni holds
#
# The header still sits immediately behind the characters, so retain,
# release's counting and every weak operation are untouched, and the
# pointer is still an ordinary `i8*` libc accepts. Only the *base* of
# the allocation moves, which matters in exactly one place: `free`.


def test_a_string_literal_carries_its_length_at_compile_time():
    """A literal's length is known while compiling it, so it is written
    into the global rather than left as the "not measured" sentinel:
    `len` on a literal never calls `strlen` at all."""
    ir_text = str(_module(parse('let s = "hello"\nprintln(len(s))\n')))
    # { i64 length, header, [6 x i8] } — 5 bytes plus the NUL.
    assert re.search(r'\{i64, %"omni\.Header", \[6 x i8\]\}', ir_text), ir_text
    assert "i64 5" in ir_text, ir_text


def test_the_length_is_measured_once_and_remembered():
    """The sentinel is negative; the first `len` measures with `strlen`
    and stores the answer. An Omni String is immutable, so the cache can
    never go stale."""
    ir_text = str(_module(parse('let s = "a" + "b"\nprintln(len(s))\n')))
    assert 'define internal i64 @"omni.string.len"' in ir_text, ir_text
    # The measuring branch exists, and it is a branch — not an
    # unconditional call.
    assert "len.measure" in ir_text and "len.done" in ir_text


def test_a_string_is_freed_at_the_base_its_prefix_starts_at():
    """The one place the shifted base matters. `release` recognises a
    String by its destructor pointer — already in a register there — and
    hands back `p - 24` rather than `p - 16`.

    Freeing the wrong pointer would be heap corruption rather than a
    leak, so this is checked by *running* a program that allocates and
    frees many strings, not by reading the IR."""
    source = (
        "var acc = 0\n"
        "var i = 0\n"
        "while i < 500 {\n"
        '    let s = "chunk-" + to_string(i)\n'
        "    acc = acc + len(s)\n"
        "    i = i + 1\n"
        "}\n"
        "println(acc)\n"
    )
    assert _live_objects(source) == 0
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_the_string_tag_and_the_string_layout_come_from_one_place():
    """The invariant this design could corrupt a heap by violating: a
    value tagged `omni.destroy.string` must have the 8-byte prefix, and
    one with the prefix must carry the tag. Both producers — the
    allocator and the literal emitter — are asserted here, because
    nothing else can check it."""
    ir_text = str(_module(parse('let s = "lit" + "eral"\nprintln(len(s))\n')))
    # Every string literal global is `{ i64 len, header, bytes }` with
    # the string destructor in its header — layout and tag written by
    # the same initializer, so they cannot drift apart.
    literals = [
        line for line in ir_text.splitlines() if line.startswith("@\".str.")
    ]
    assert literals, ir_text
    for line in literals:
        assert "omni.destroy.string" in line, line
        assert line.count("{i64,") or "{i64 " in line, line

    # An Array's own header does not carry the tag. (`omni.destroy.string`
    # still appears in the module: `release` compares against it to find
    # the allocation base, which is the whole mechanism.)
    other = str(_module(parse("let xs = [1, 2, 3]\nprintln(len(xs))\n")))
    assert "omni.array.destroy" in other, other


def test_len_is_no_longer_quadratic_over_a_long_string():
    """The shape M42 exists for. Before it, `while i < len(s)` rescanned
    the whole string every iteration *and* so did the bounds check on
    `s[i]` — two separate `strlen`s per character. This program takes
    ~7s that way and ~0.07s with the cache; the assertion here is only
    that it finishes promptly, since a wall-clock threshold in a test
    suite is a flake waiting to happen on a loaded machine."""
    import time

    source = (
        'let text = repeat("abcdefghix", 4000)\n'
        "var i = 0\n"
        "var hits = 0\n"
        "while i < len(text) {\n"
        '    if text[i] == "x" { hits = hits + 1 }\n'
        "    i = i + 1\n"
        "}\n"
        "println(hits)\n"
    )
    started = time.monotonic()
    assert _compiled_source_output(source) == "4000\n"
    # Generous by two orders of magnitude against the quadratic version,
    # which needs ~2s for this input even on a fast machine.
    assert time.monotonic() - started < 30


# -- D3: reference-count elision ----------------------------------------


# `ref class`, because D3's whole subject is reference-count elision and
# a value type has no count to elide: `dup` is a copy and `drop` is a
# destroy, so the pass declines them (see test_value_types.py). The
# value-type version of this program is `benchmarks/programs/rc_churn.om`
# itself, which now makes zero allocations.
_RC_CHURN_SOURCE = """ref class Node {
    value: Int
    tag: String
}

ref class Pair {
    left: Node
    right: Node
}

def makeNode(v: Int) -> Node {
    return Node { value: v, tag: "n" }
}

def round(seed: Int) -> Int {
    let a = makeNode(seed)
    let b = makeNode(seed + 1)
    let p = Pair { left: a, right: b }
    return p.left.value + p.right.value
}

var total = 0
var i = 0
while i < 100 {
    total = total + round(i)
    i = i + 1
}
println(total)
"""


def test_d3_removes_reference_count_traffic_from_a_real_binary():
    """The before-and-after ADR #30 requires, read off two binaries.

    `benchmarks/programs/rc_churn.om` is this program with a bigger
    `SCALE`; the numbers here are the same ratio at a size a test can
    run. Per iteration the lowering emits two `dup`s (one per `Node`
    handed to the `Pair`) and drops both locals at scope exit — four
    reference-count operations that cancel in pairs.
    """
    before = _stat_counters(_RC_CHURN_SOURCE, optimize=False)
    after = _stat_counters(_RC_CHURN_SOURCE, optimize=True)

    # The retains were *all* of this program's retains. Not a sampled
    # improvement: there is no `dup` left in it.
    assert before["retain"] == 200
    assert after["retain"] == 0
    # Two of the seven releases per iteration went with them.
    assert before["release"] == 700
    assert after["release"] == 500
    # Allocations also moved, but that is **D4**, not D3: the `Pair`'s
    # only uses are a borrowing field read and a `drop`, so it is
    # stack-promoted. One `optimize` flag runs both passes, so the
    # separable claim is per-counter rather than per-pass — D3 owns the
    # retains, D4 owns the allocations.
    assert before["alloc"] == 300
    assert after["alloc"] == 200
    assert after["alloc"] == after["free"]


def test_d3_does_not_change_what_the_program_prints():
    # The gate on every Phase D milestone: the optimisation is invisible
    # except in the counters. Checked against `omni run` as well as
    # against the unoptimised build, because two native builds agreeing
    # with each other proves only that the pass is deterministic.
    from omnilang.llvm_codegen import compile_to_object

    optimized = _run_object_bytes(compile_to_object(parse(_RC_CHURN_SOURCE)))
    unoptimized = _run_object_bytes(
        compile_to_object(parse(_RC_CHURN_SOURCE), optimize=False)
    )
    assert optimized == unoptimized
    _assert_matches_omni_run(_RC_CHURN_SOURCE)


def test_d3_leaves_a_weak_reference_alive_for_as_long_as_the_program_says():
    """The regression `examples/13` found.

    `weak_store` consumes its value by *releasing* the strong reference
    it carried, so forwarding `root`'s +1 into it would free `root`
    before the `match` reads the field back — printing `none` where the
    program prints `root`. Verified through a real binary rather than
    through the IR, because "the pass declined to fire" and "the program
    is still right" are different claims.
    """
    source = """ref class Node {
    name: String
    weak parent: Node?
}

def build() {
    let root = Node { name: "root", parent: none }
    let leaf = Node { name: "leaf", parent: Some(root) }
    match leaf.parent {
        case Some(p) => println(p.name)
        case none => println("none")
    }
}

build()
"""
    assert _compiled_source_output(source) == "root\n"
    _assert_matches_omni_run(source)
    assert _live_objects(source) == 0


# -- D4: escape analysis -------------------------------------------------


_ESCAPE_LOCALS_SOURCE = """ref class Point {
    x: Int
    y: Int
}

def magSq(p: Point) -> Int {
    return p.x * p.x + p.y * p.y
}

var total = 0
var i = 0
while i < 100 {
    let p = Point { x: i, y: i + 1 }
    total = total + magSq(p)
    i = i + 1
}
println(total)
"""


def test_d4_makes_a_non_escaping_object_cost_nothing():
    """spec/12's claim, as a number off a real binary.

    `benchmarks/programs/escape_locals.om` is this program with a bigger
    bound. The `Point` is built, read through a borrowing call, and
    dropped — it never leaves the iteration, so it becomes an entry-block
    `alloca`, and because nothing inside it is managed it keeps no
    reference count either.
    """
    before = _stat_counters(_ESCAPE_LOCALS_SOURCE, optimize=False)
    after = _stat_counters(_ESCAPE_LOCALS_SOURCE, optimize=True)

    assert before["alloc"] == 100
    assert before["release"] == 100
    # Zero. Not fewer — none.
    assert after["alloc"] == 0
    assert after["free"] == 0
    assert after["retain"] == 0
    assert after["release"] == 0


def test_d4_does_not_change_what_the_program_prints():
    from omnilang.llvm_codegen import compile_to_object

    optimized = _run_object_bytes(compile_to_object(parse(_ESCAPE_LOCALS_SOURCE)))
    unoptimized = _run_object_bytes(
        compile_to_object(parse(_ESCAPE_LOCALS_SOURCE), optimize=False)
    )
    assert optimized == unoptimized
    _assert_matches_omni_run(_ESCAPE_LOCALS_SOURCE)


def test_a_promoted_object_in_a_loop_is_one_stack_slot_not_a_growing_frame():
    """The reason the `alloca` is hoisted to the entry block.

    An `alloca` left where the `class_new` was would extend the frame
    once per iteration, so a loop that ran long enough would overflow
    the stack — the optimisation would turn a working program into a
    crashing one. A million iterations is far past where that would
    show, and the peak RSS staying flat is what says the slot is reused.
    """
    source = _ESCAPE_LOCALS_SOURCE.replace("while i < 100 {", "while i < 1000000 {")
    counters = _stat_counters(source)
    assert counters["alloc"] == 0
    assert _compiled_source_output(source).strip() != ""


def test_a_promoted_object_still_releases_the_fields_it_owns():
    """A `Pair` on the stack whose `Node`s are on the heap.

    The promoted object keeps its reference count precisely because its
    fields need releasing: the header is born `{ strong = 1, weak = 1 }`,
    so `release` runs the destructor at `strong == 0` and never reaches
    `free` — which is M30's existing zombie-allocation path, not a new
    one. If the destructor were skipped the `Node`s would leak, and
    `alloc != free` is what would say so.
    """
    source = """ref class Node {
    value: Int
    tag: String
}

ref class Pair {
    left: Node
    right: Node
}

def sumPair(p: Pair) -> Int {
    return p.left.value + p.right.value
}

def round(seed: Int) -> Int {
    let a = Node { value: seed, tag: "a" }
    let b = Node { value: seed + 1, tag: "b" }
    let p = Pair { left: a, right: b }
    return sumPair(p)
}

var total = 0
var i = 0
while i < 50 {
    total = total + round(i)
    i = i + 1
}
println(total)
"""
    counters = _stat_counters(source)
    # The two `Node`s per iteration are still heap; the `Pair` is not.
    assert counters["alloc"] == 100
    assert counters["alloc"] == counters["free"]
    assert _live_objects(source) == 0
    assert _leaked_bytes(source) == 0
    _assert_matches_omni_run(source)


def test_a_weak_reference_to_a_promoted_objects_target_still_reads_none():
    """The hazard that decides `weak_store`'s classification.

    `weak_release` is what finally frees a target whose strong count
    already reached zero, so a frame-allocated target would mean `free`
    on a stack pointer. The holder is promoted here and the target is
    not; the program still has to print what `omni run` prints, and
    `leaks` still has to report nothing — a wrong answer here would be a
    crash or a corrupted heap rather than a leak, so both oracles are
    worth having on it.
    """
    source = """ref class Node {
    name: String
    weak parent: Node?
}

var kept: Node? = none

def build() {
    let root = Node { name: "root", parent: none }
    let leaf = Node { name: "leaf", parent: Some(root) }
    match leaf.parent {
        case Some(p) => println("alive: ${p.name}")
        case none => println("alive: none")
    }
    kept = Some(leaf)
}

build()

match kept {
    case Some(leaf) => match leaf.parent {
        case Some(p) => println("after: ${p.name}")
        case none => println("after: none")
    }
    case none => println("no leaf")
}
"""
    assert _compiled_source_output(source) == "alive: root\nafter: none\n"
    _assert_matches_omni_run(source)
    assert _live_objects(source) == 0
    assert _leaked_bytes(source) == 0


def test_a_class_with_an_init_does_not_release_uninitialized_memory():
    """A real memory-safety bug, found by running ASan on `examples/17`.

    A class with `__init__` is constructed in two steps: an empty
    `class_new` followed by `call @C.__init__`. So the payload was
    whatever the allocator last left there, and `__init__`'s
    `field_store` releases the previous occupant of every slot it
    writes — decrementing a reference count at a garbage address.

    It survived every existing oracle. The output diff, `alloc - free`
    and `leaks --atExit` all pass on `examples/17`, because a fresh page
    reads as zero and `omni.release(null)` returns immediately. It is
    still a real crash: under `MallocNanoZone=0 MallocPreScribble=1` —
    macOS's own allocator filling fresh blocks, no sanitizer, no
    instrumentation — `examples/17` segfaulted.

    The fix zeroes the payload, which is Java's model and the one
    `examples/17`'s own comments say Omni's encapsulation follows. This
    test pins the emitted zeroing rather than the crash, because
    reproducing the crash needs an allocator this process does not
    control; `_run_under_scribbling_allocator` below drives the real
    thing.
    """
    source = (
        "class Holder {\n"
        "    private tag: String\n\n"
        "    def __init__(t: String) {\n        self.tag = t\n    }\n\n"
        "    def tag_() -> String { return self.tag }\n"
        "}\n\n"
        'let h = Holder("hello")\n'
        "println(h.tag_())\n"
    )
    text = str(_module(source))
    # The payload is zeroed before `__init__` can release a slot.
    assert "zeroinitializer" in text
    assert _compiled_source_output(source) == "hello\n"
    _assert_matches_omni_run(source)
    assert _live_objects(source) == 0


def _run_under_scribbling_allocator(source: str) -> "tuple[str, int]":
    """Runs a compiled binary with macOS's allocator filling every fresh
    and freed block, which is what turns a release of uninitialized
    memory from silently-harmless into the segfault it really is.

    Not a sanitizer: no instrumentation of the generated code at all, so
    it works on the same object file an ordinary `omni build` produces.
    That is what makes it a usable oracle here — llvmlite exposes no
    AddressSanitizer pass, so Omni's own code cannot be ASan-instrumented
    and only heap-API misuse would be caught by linking against it.
    """
    import os
    import subprocess
    import tempfile
    from pathlib import Path

    from omnilang.llvm_codegen import compile_to_object

    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(compile_to_object(parse(source)))
        object_path = f.name
    binary_path = executable_path(object_path.replace(".o", "_bin"))
    try:
        link = link_object(object_path, binary_path, _runtime_libs())
        assert link.returncode == 0, link.stderr
        run = subprocess.run(
            [binary_path],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "MallocNanoZone": "0",
                "MallocPreScribble": "1",
                "MallocScribble": "1",
            },
        )
        return run.stdout, run.returncode
    finally:
        Path(object_path).unlink(missing_ok=True)
        Path(binary_path).unlink(missing_ok=True)


@pytest.mark.parametrize(
    "label,source",
    [
        (
            "a constructor assigning a managed field",
            "class Holder {\n    private tag: String\n\n"
            "    def __init__(t: String) {\n        self.tag = t\n    }\n\n"
            "    def tag_() -> String { return self.tag }\n}\n\n"
            'let h = Holder("hello")\nprintln(h.tag_())\n',
        ),
        (
            "a constructor assigning the same field twice",
            "class Holder {\n    private tag: String\n\n"
            "    def __init__(t: String) {\n"
            '        self.tag = "first"\n        self.tag = t\n    }\n\n'
            "    def tag_() -> String { return self.tag }\n}\n\n"
            'let h = Holder("second")\nprintln(h.tag_())\n',
        ),
        (
            "a constructor after the allocator has recycled blocks",
            "class Other {\n    tag: String\n}\n\n"
            "class Holder {\n    private tag: String\n\n"
            "    def __init__(t: String) {\n        self.tag = t\n    }\n\n"
            "    def tag_() -> String { return self.tag }\n}\n\n"
            "def churn() {\n    var i = 0\n    while i < 200 {\n"
            '        let o = Other { tag: "a" + "b" }\n'
            "        println(len(o.tag))\n        i = i + 1\n    }\n}\n\n"
            'churn()\nlet h = Holder("hello")\nprintln(h.tag_())\n',
        ),
    ],
)
def test_construction_survives_an_allocator_that_fills_fresh_blocks(label, source):
    """The second case is why the fix zeroes rather than making
    `__init__`'s stores initializing: a constructor that assigns a field
    twice *must* release the first value, so only a zeroed slot makes
    both the first store and the second correct."""
    if not have_linker():  # pragma: no cover
        pytest.skip("needs a system linker")
    expected = _compiled_source_output(source)
    stdout, code = _run_under_scribbling_allocator(source)
    assert code == 0, f"{label}: exited {code} under a scribbling allocator"
    assert stdout == expected, label


# -- D4b: fixed-size arrays on the stack ---------------------------------


_ARRAY_LOCALS_SOURCE = """def sum3(xs: Array<Int>) -> Int {
    return xs[0] + xs[1] + xs[2]
}

var total = 0
var i = 0
while i < 100 {
    let row = [i, i + 1, i + 2]
    total = total + sum3(row)
    i = i + 1
}
println(total)
"""


def test_d4b_makes_a_fixed_size_array_literal_cost_nothing():
    """`benchmarks/programs/array_locals.om` at a size a test can run.

    An array is two allocations — the `%Array.Int` handle and a
    separately-`malloc`ed data buffer — and only the handle is counted
    by `alloc`, so the counter understates what this removes. Both go.
    """
    before = _stat_counters(_ARRAY_LOCALS_SOURCE, optimize=False)
    after = _stat_counters(_ARRAY_LOCALS_SOURCE, optimize=True)
    assert before["alloc"] == 100
    assert after["alloc"] == 0
    assert after["free"] == 0
    assert after["release"] == 0
    # The second allocation is invisible to the counter but not to
    # `leaks`, which sees every `malloc` including the data buffer.
    assert _leaked_bytes(_ARRAY_LOCALS_SOURCE) == 0


def test_d4b_does_not_change_what_the_program_prints():
    from omnilang.llvm_codegen import compile_to_object

    optimized = _run_object_bytes(compile_to_object(parse(_ARRAY_LOCALS_SOURCE)))
    unoptimized = _run_object_bytes(
        compile_to_object(parse(_ARRAY_LOCALS_SOURCE), optimize=False)
    )
    assert optimized == unoptimized
    _assert_matches_omni_run(_ARRAY_LOCALS_SOURCE)


def test_an_array_that_is_pushed_to_still_works_and_still_allocates():
    """The mirror case, and the one that matters most.

    `array_push` can `realloc`, and `realloc` of a frame pointer
    corrupts the heap — so an array that grows must stay on the heap.
    This drives it through a real binary at a size that forces several
    reallocations, because the failure mode is a corrupted allocator
    rather than a wrong answer.
    """
    source = """var xs: Array<Int> = []
var i = 0
while i < 500 {
    push(xs, i * 2)
    i = i + 1
}
println(len(xs) + xs[499])
"""
    counters = _stat_counters(source)
    assert counters["alloc"] >= 1, "a growable array must still be heap-allocated"
    assert counters["alloc"] == counters["free"]
    assert _compiled_source_output(source) == "1498\n"
    _assert_matches_omni_run(source)
    assert _leaked_bytes(source) == 0


def test_a_promoted_array_of_strings_still_releases_them():
    """`array_destroy`'s `free_data=False` variant, end to end.

    The elements are heap strings the array owns; the buffer holding
    them is in the frame. Release the elements, never free the buffer —
    get either half wrong and `alloc != free` or the allocator aborts.
    """
    source = """def joinTwo() -> Int {
    let names = ["a" + "b", "c" + "d"]
    return len(names[0]) + len(names[1])
}

var total = 0
var i = 0
while i < 50 {
    total = total + joinTwo()
    i = i + 1
}
println(total)
"""
    counters = _stat_counters(source)
    # The two concatenated strings per iteration are still heap.
    assert counters["alloc"] == 100
    assert counters["alloc"] == counters["free"]
    assert _compiled_source_output(source) == "200\n"
    _assert_matches_omni_run(source)
    assert _leaked_bytes(source) == 0
    assert _live_objects(source) == 0


def test_a_promoted_array_in_a_loop_is_one_stack_slot():
    # Same argument as the class case: the `alloca` is hoisted to the
    # entry block, so a long loop must not grow the frame.
    source = _ARRAY_LOCALS_SOURCE.replace("while i < 100 {", "while i < 1000000 {")
    counters = _stat_counters(source)
    assert counters["alloc"] == 0
    assert _compiled_source_output(source).strip() != ""


# -- the value-type divergence register (ADR #66) -------------------------
#
# Every case here is a place the two runtimes could *silently* disagree:
# the interpreter aliases by nature and the compiled backend copies bytes,
# so a site that forgets to copy in one of them produces a program whose
# output differs only if it reads the original back afterwards. That is
# the ADR #53 bug class, and it is why these are differential tests rather
# than assertions about emitted IR.
#
# `interpreter/stress/value_class.om` covers the same ground through all
# seven oracles. These exist as well, not instead: they run in seconds, so
# a divergence introduced mid-edit is caught before the oracle sweep.
#
# Six of the nine were found *by* these shapes rather than predicted:
# D2 (push), D5 (an enum payload), D6 (a reference type holding a value
# field), D7 (sret), D8 (consumed operands) and D9 (the dup/drop fusion).


_DIVERGENCE_CASES = {
    # D1 -- a second binding. `_make_inert_class` would have marked an
    # all-scalar value class inert, making `_as_owned` skip the `dup`,
    # which aliases compiled and copies interpreted.
    "d1_second_binding": """class P { x: Int }
var a = P { x: 1 }
var b = a
b.x = 99
println(a.x)
println(b.x)
""",
    # D2 -- `push`. `builtins._array_push` is a plain function with no
    # interpreter context, so it had no copy hook at all; this is the
    # site every benchmark exercises.
    "d2_push_then_mutate": """class P { x: Int }
var ps: Array<P> = []
var p = P { x: 1 }
push(ps, p)
p.x = 50
println(ps[0].x)
println(p.x)
""",
    # D3 -- `a[i].x = v`, which is correct only if reading an element
    # yields the element's *address* rather than a copy of it.
    "d3_write_through_an_element": """class P { x: Int }
var ps: Array<P> = [P { x: 1 }]
ps[0].x = 7
println(ps[0].x)
""",
    # D4 -- a nested value class, which has to be copied recursively.
    "d4_nested_copy": """class Inner { n: Int }
class Outer { inner: Inner, tag: String }
var a = Outer { inner: Inner { n: 1 }, tag: "a" }
var b = a
b.inner.n = 42
println(a.inner.n)
println(b.inner.n)
""",
    # D5 -- an enum payload is storage. Found by `stress/value_class.om`
    # on its first run: `At(a)` aliased interpreted and copied compiled.
    "d5_enum_payload": """class P { x: Int }
enum Holder { At(P), Nowhere }
var a = P { x: 1 }
let h = At(a)
a.x = 888
match h {
    case At(inner) => { println(inner.x) }
    case Nowhere => { println(-1) }
}
""",
    # D6 -- a *reference* type holding a value-class field. The field is
    # inline storage, so construction copies into it; nothing else does.
    "d6_ref_class_holding_a_value_field": """class P { x: Int }
ref class Box { p: P }
var q = P { x: 7 }
let b = Box { p: q }
q.x = 70
println(b.p.x)
""",
    # D7 -- a return. A value class is an address and a local's address
    # dies with the frame, so this needs the caller's storage. It passes
    # casually: `var r = make()` reads the dead frame in time and
    # `println(make().x)` does not.
    "d7_return_by_value": """class P { x: Int }
def make(n: Int) -> P { return P { x: n } }
var r = make(5)
r.x = 55
println(r.x)
println(make(5).x)
println(make(7).x)
""",
    # D8 -- a managed field through every storage kind at once. The
    # retain/release balance is what `alloc == free` checks; the output
    # is what this checks.
    "d8_managed_field_everywhere": """class T { label: String, n: Int }
var a = T { label: "alpha", n: 1 }
var b = a
b.n = 2
var ts: Array<T> = []
push(ts, a)
push(ts, b)
var m: Map<String, T> = {}
m["k"] = a
println(a.label)
println(b.label)
println(ts[0].label)
println(ts[1].n)
println(m["k"].n)
""",
    # D9 -- the shape whose dup/drop fusion segfaulted `std/regex.om`:
    # two locals copied into a constructor inside a loop.
    "d9_copies_into_a_constructor_in_a_loop": """class Node { value: Int, tag: String }
class Pair { left: Node, right: Node }
def make(v: Int) -> Node { return Node { value: v, tag: "n" } }
var total = 0
var i = 0
while i < 50 {
    let a = make(i)
    let b = make(i + 1)
    let p = Pair { left: a, right: b }
    total = total + p.left.value + p.right.value
    i = i + 1
}
println(total)
""",
}


@pytest.mark.parametrize("name", sorted(_DIVERGENCE_CASES))
def test_a_value_type_behaves_identically_in_both_runtimes(name: str):
    """Compiled output must equal `omni run`, byte for byte."""
    source = _DIVERGENCE_CASES[name]
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0, f"`omni run` itself failed on {name}"
    assert _compiled_source_output(source) == expected


def test_a_value_type_costs_no_allocations_in_a_loop():
    """The counter, not the clock, is the regression oracle for this
    milestone: a silent reversion to pointer storage produces identical
    output and identical timing-within-noise, and only the allocation
    count sees it.

    The reference-type version of the same program is measured beside it
    rather than against a fixed number, so the test states a *ratio* that
    stays meaningful if the loop bound or the runtime changes."""
    loop = """{} P {{ x: Int, y: Int }}
var total = 0
for i in 0..2000 {{
    var p = P {{ x: i, y: i }}
    var q = p
    total = total + q.x
}}
println(total)
"""
    value = _stat_counters(loop.format("class"), optimize=True)
    reference = _stat_counters(loop.format("ref class"), optimize=True)

    assert value["alloc"] == 0, "a value type must not reach the heap"
    assert value["retain"] == 0 and value["release"] == 0
    # The same program as a reference type allocates per iteration, which
    # is what makes the zero above a result rather than a tautology about
    # an empty loop.
    assert reference["alloc"] >= 2000


# -- the bounds check's shape, which is worth 5x on `matrix` -------------
#
# The check itself is a compare and a branch. Its *message* is four
# concatenations, two integer formatters, two mallocs and a
# strcpy/strcat pair -- about 123 instructions. Built inline, it made
# `omni.array.get` roughly that long, which is far past LLVM's inlining
# threshold, so **every array access stayed an opaque call**. That cost
# four things at once: the check could not be hoisted, `x[i]` could not
# be seen as loop-invariant, the loop could not vectorise, and every
# access paid call overhead.
#
# Moving the message into a `cold noreturn` helper took `matrix` from
# 147 ms to 27 ms, measured interleaved. These tests pin the *shape*
# rather than the time, because the failure mode is silent: inline the
# message again and every number here still passes while the benchmark
# quietly loses 5x.


def _array_helpers(source: str) -> dict:
    """Each `omni.*` helper in the emitted IR, by line count."""
    import re

    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(source), {}, source)
    text = str(compile_typed_program(typed, "m", optimize=False))
    found = {}
    for match in re.finditer(r'define[^\n]*@"(omni\.[^"]+)"\(.*?\n\}', text, re.S):
        found[match.group(1)] = len(match.group(0).splitlines())
    return found


_INDEXING = "let a = [1, 2, 3]\nvar t = 0\nfor i in 0..3 { t = t + a[i] }\nprintln(t)\n"


def test_the_array_accessor_stays_small_enough_to_inline():
    """The number that matters is small, not exact: LLVM's inlining
    threshold is a cost model, so this asserts an order of magnitude with
    room to spare rather than a brittle instruction count."""
    pytest.importorskip("llvmlite")
    helpers = _array_helpers(_INDEXING)
    getter = next(k for k in helpers if k.startswith("omni.array.get"))
    assert helpers[getter] < 40, (
        f"{getter} is {helpers[getter]} lines; it was ~140 when the panic "
        "message was built inline, and LLVM then refused to inline it at "
        "every array access in the program"
    )


def test_the_out_of_range_message_is_built_out_of_line():
    pytest.importorskip("llvmlite")
    helpers = _array_helpers(_INDEXING)
    assert "omni.array.oob" in helpers, "the message builder must be its own function"
    # And it is the big one -- that is the whole point of the split.
    assert helpers["omni.array.oob"] > 50


def test_the_out_of_range_helper_is_cold_and_noreturn():
    """`noreturn` is what lets a caller treat the branch as a dead end
    rather than a second loop exit; `cold` keeps it out of the hot
    path's cache lines."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_INDEXING), {}, _INDEXING)
    text = str(compile_typed_program(typed, "m", optimize=False))
    declaration = next(
        line for line in text.splitlines() if '@"omni.array.oob"' in line and "define" in line
    )
    assert "noreturn" in declaration, declaration
    assert "cold" in declaration, declaration


def test_every_bounds_check_still_runs():
    """**The safety claim.** Nothing here removes a check: the counter
    must be exactly the number of indexing operations executed. 3 reads
    in the loop, and `a[i]` is the only indexing in the program."""
    counters = _stat_counters(_INDEXING, optimize=True)
    assert counters["boundscheck"] == 3


def test_the_check_is_two_signed_compares_not_one_unsigned():
    """`index >=u length` rejects a negative index and an overlarge one
    in a single compare, and is **slower** -- measurably, on every
    benchmark. The two signed comparisons give LLVM `index >= 0` as a
    separate fact it uses for range analysis; fusing them hides it.
    Pinned because the single-compare form is the obvious micro-
    optimisation and it is the wrong one here."""
    pytest.importorskip("llvmlite")
    import re

    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_INDEXING), {}, _INDEXING)
    text = str(compile_typed_program(typed, "m", optimize=False))
    # The *definition*, not a call site -- `split` on the name finds the
    # call first, which is how this test failed when it was written.
    getter = re.search(
        r'define[^\n]*@"omni\.array\.get[^"]*"\(.*?\n\}', text, re.S
    )
    assert getter is not None, "no array accessor was emitted"
    body = getter.group(0)
    assert "icmp slt" in body, "the `index < 0` half"
    assert "icmp sge" in body, "the `index >= length` half"


# -- M42b: `s[i]` interns, and `+` stops being quadratic ----------------
#
# `word_frequency` spent 98.6 of its 108.1 ms inside `split`, and the
# counters said why: 756,000 allocations for 292,000 character
# iterations, about 2.6 per character. Two causes, both reached through
# `s[i]`:
#
# 1. `string_char_at` returned a freshly `malloc`ed length-1 String, and
#    `if s[i] == sep { } else { acc = acc + s[i] }` reads it twice per
#    character. Fixed by interning: 256 immortal one-byte Strings, the
#    same mechanism a string *literal* already uses. CPython caches the
#    latin-1 singletons and V8 keeps a single-character string cache for
#    exactly this reason; the languages that need no cache are the ones
#    whose index yields a scalar, which Omni's cannot.
# 2. `string_alloc` leaves the length unmeasured by design, so every
#    concatenation left its result unknown and the *next* one `strlen`ed
#    it -- the quadratic shape M42 removed from `len(s)`, one level up.
#    Fixed by recording the length the concatenation already computed,
#    and by `memcpy` at known offsets instead of `strcat`, which scans
#    the destination to find an end this code just chose.
#
# Measured interleaved: word_frequency 115.5 -> 56.3 ms, string_scan
# 93.9 -> 42.9 ms, allocations 764,000 -> 244,000. These tests pin the
# *mechanism*, because every failure mode here is silent -- revert
# either change and the output stays byte-identical while the benchmark
# quietly loses half its speed.

_CHAR_SCAN = """let s = "abcdefghij"
var n = 0
for i in 0..len(s) { if s[i] == "e" { n = n + 1 } }
println(n)
"""


def test_indexing_a_string_allocates_nothing():
    """**The headline, as a counter rather than a clock.** Ten indexing
    operations used to mean ten `malloc`s. The loop still allocates for
    its own reasons, so this asserts the count does not *grow with the
    number of indexes* -- which is the property that was broken."""
    counters = _stat_counters(_CHAR_SCAN, optimize=True)
    assert counters["alloc"] < 10, (
        f"{counters['alloc']} allocations for 10 string indexes; "
        "`s[i]` is supposed to return an interned byte, not a fresh String"
    )


def test_the_char_accessor_does_not_allocate():
    """The same claim at the IR level, where it is unambiguous: no
    `malloc` reachable from `omni.string.char_at` at all."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_CHAR_SCAN), {}, _CHAR_SCAN)
    text = str(compile_typed_program(typed, "m", optimize=False))
    accessor = re.search(r'define[^\n]*@"omni\.string\.char_at"\(.*?\n\}', text, re.S)
    assert accessor is not None, "no char accessor was emitted"
    assert '@"malloc"' not in accessor.group(0), accessor.group(0)
    assert '@"omni.str.bytes"' in accessor.group(0), "it must read the interned table"


def test_the_interned_table_holds_256_immortal_one_byte_strings():
    """One entry per possible byte value, so the lookup is an index and
    never a bounds-checked search. Each is laid out exactly like a
    literal -- `{ i64 len, header, bytes }` with a cached length of 1 --
    so every existing retain, release, `len`, compare and print path
    works on one without knowing it is interned."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program
    from omnilang.llvm_runtime import IMMORTAL_REFCOUNT

    typed = TypeChecker().check_program(parse(_CHAR_SCAN), {}, _CHAR_SCAN)
    text = str(compile_typed_program(typed, "m", optimize=False))
    llvm_binding.parse_assembly(text).verify()
    table = next(l for l in text.splitlines() if l.startswith('@"omni.str.bytes"'))
    assert "[256 x" in table, table
    # Immortal, which is what makes sharing one safe: release writes to
    # the count, and the count never reaches zero.
    assert str(IMMORTAL_REFCOUNT) in table, "entries must be born immortal"
    # **Not `constant`** -- for the same reason a literal is not. Release
    # writes to the count; immortal means that write is harmless, not
    # that it does not happen. Marking the table constant would make
    # every release of an interned byte undefined behaviour.
    assert " constant " not in table, table


def test_the_table_index_is_zero_extended_not_sign_extended():
    """A byte above 0x7F sign-extends to a *negative* index, which reads
    8 KiB before the table. Every multi-byte character in any UTF-8
    source has such a byte, so this is not a corner case -- it is every
    accented letter in the corpus. Pinned because `sext` is what the
    surrounding code uses for every other integer widening."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_CHAR_SCAN), {}, _CHAR_SCAN)
    text = str(compile_typed_program(typed, "m", optimize=False))
    accessor = re.search(r'define[^\n]*@"omni\.string\.char_at"\(.*?\n\}', text, re.S)
    body = accessor.group(0)
    assert "zext i8" in body, body
    assert "sext i8" not in body, "a byte over 0x7F would index before the table"


def test_a_multi_byte_character_indexes_the_right_interned_byte():
    """The `zext` claim, end to end and against the oracle: `é` is two
    bytes over 0x7F, so a sign-extended index would read 8 KiB *before*
    the table for both of them.

    The two bytes are rejoined before printing rather than printed one
    at a time. Each alone is not valid UTF-8 -- correctly so, since
    Omni's `s[i]` is a byte -- and a lone one makes the harness's own
    `text=True` decode fail, which is a fact about this test and not
    about the compiler."""
    source = """let s = "héllo"
println(len(s))
println(s[1] + s[2])
println(s[1] == s[2])
println(s[1] == "h")
"""
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_concatenation_records_its_result_length():
    """**The other half of the fix, and the one that is easy to lose.**
    `string_alloc` stores a sentinel so that a producer need know nothing
    about the length cache -- a deliberate choice, and the right default.
    But it makes `acc = acc + piece` in a loop quadratic: each
    concatenation leaves its result unmeasured, so the next one `strlen`s
    it.

    Concatenation is the one producer that must not take the default,
    and it is safe there for a specific reason: the stored length and the
    allocation size come from the same two cached lengths, so a mismatch
    cannot be silent -- it is an out-of-bounds write that the sanitizer
    and scribbling-allocator oracles both catch."""
    pytest.importorskip("llvmlite")
    from omnilang.llvm_runtime import RuntimeHelpers

    program = parse('let a = "ab"\nlet b = "cd"\nlet s = a + b\nprintln(s)\n')
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    main = re.search(r'define[^\n]*@"main"\(.*?\n\}', text, re.S).group(0)
    sentinel = f"store i64 {RuntimeHelpers.STRING_LEN_UNKNOWN},"
    assert sentinel not in main, (
        "the concatenation left its length unmeasured, so the next "
        "concatenation will `strlen` this result -- the quadratic shape "
        "M42 removed from `len(s)`"
    )


def test_repeated_concatenation_matches_the_interpreter():
    """The accumulate-in-a-loop shape itself, against the oracle. This is
    the program whose cost the two changes were made for, so its *output*
    is what must not have moved."""
    source = """var acc = ""
let s = "mississippi"
for i in 0..len(s) { if s[i] != "s" { acc = acc + s[i] } }
println(acc)
println(len(acc))
"""
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_the_string_index_message_is_built_out_of_line_too():
    """**`alwaysinline` ignores the cost model, so this one is not
    merely an optimisation.** Interning made `string_char_at` cheap
    enough to inline, and inlining it is most of the point -- but with
    the panic message still built inline, each of a program's `s[i]`
    sites would be forced to carry a hundred instructions for a path
    that ends in `exit`. ADR #67 moved the Array message out of line to
    *earn* inlining; here it is to keep inlining from backfiring."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_CHAR_SCAN), {}, _CHAR_SCAN)
    text = str(compile_typed_program(typed, "m", optimize=False))
    accessor = re.search(r'define[^\n]*@"omni\.string\.char_at"\(.*?\n\}', text, re.S)
    # 20 lines as measured; the message alone is 129, so the accessor was
    # ~147 with it inline. The bound is loose on purpose -- the claim is
    # the order of magnitude, not an instruction count that churns.
    assert len(accessor.group(0).splitlines()) < 30, accessor.group(0)
    helpers = _array_helpers('let s = "abc"\nprintln(s[1])\n')
    assert helpers["omni.string.oob"] > 50, "the message must be the big one"
    declaration = next(
        line for line in text.splitlines() if '@"omni.string.oob"' in line and "define" in line
    )
    assert "noreturn" in declaration, declaration
    assert "cold" in declaration, declaration


def test_the_two_out_of_range_helpers_keep_their_separate_wording():
    """They share one builder; the noun is the only difference, and it is
    the part a user reads. Pinned because a shared helper is exactly
    where a wording regression hides."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    source = 'let a = [1]\nlet s = "x"\nprintln(a[0])\nprintln(s[0])\n'
    typed = TypeChecker().check_program(parse(source), {}, source)
    text = str(compile_typed_program(typed, "m", optimize=False))
    llvm_binding.parse_assembly(text).verify()
    assert "out of range for Array of length " in text
    assert "out of range for String of length " in text


def test_checked_arithmetic_keeps_its_panic_message_out_of_line():
    """**`alwaysinline` ignores the cost model**, so an inline message
    here is not a missed optimisation -- it is ~130 instructions forced
    into every `+`, `-` and `*` in the program.

    It was, and `matrix` paid for it: `multiply` carried four copies of
    the message builder, and the register pressure left its innermost
    loop two bytes longer and straddling a fetch boundary. Perturbing
    that cold code by an unrelated change moved the benchmark 14%, which
    is how this was found. ADR #67 made the same move for the array
    bounds check; this is its sibling site, and the more common one."""
    pytest.importorskip("llvmlite")
    source = "var t = 0\nfor i in 0..3 { t = t + i * 2 }\nprintln(t)\n"
    helpers = _array_helpers(source)
    for verb in ("add", "multiply"):
        name = f"omni.int.{verb}"
        assert name in helpers, f"{name} was not emitted"
        assert helpers[name] < 20, (
            f"{name} is {helpers[name]} lines; it was ~140 with the overflow "
            "message inline, and it is `alwaysinline`, so every arithmetic "
            "operation in the program carried a copy"
        )
    # The message is its own function, and the big one.
    builders = [k for k in helpers if k.startswith("omni.overflow.")]
    assert builders, "the overflow message must be built out of line"
    assert max(helpers[k] for k in builders) > 50


def test_the_overflow_helpers_are_cold_and_noreturn():
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    source = "var t = 0\nfor i in 0..3 { t = t + i * 2 }\nprintln(t)\n"
    typed = TypeChecker().check_program(parse(source), {}, source)
    text = str(compile_typed_program(typed, "m", optimize=False))
    declarations = [
        line
        for line in text.splitlines()
        if "define" in line and '@"omni.overflow.' in line
    ]
    assert declarations, "no overflow helper was emitted"
    for declaration in declarations:
        assert "noreturn" in declaration, declaration
        assert "cold" in declaration, declaration


def test_every_overflow_check_still_runs():
    """**The safety claim.** Moving the message does not remove a check.
    The wording is pinned by the panic tests above; this pins that the
    arithmetic still goes through the checking intrinsic at all."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    source = "var t = 0\nfor i in 0..3 { t = t + i * 2 }\nprintln(t)\n"
    typed = TypeChecker().check_program(parse(source), {}, source)
    text = str(compile_typed_program(typed, "m", optimize=False))
    assert "llvm.sadd.with.overflow.i64" in text
    assert "llvm.smul.with.overflow.i64" in text


def test_indexing_retains_the_interned_byte_so_its_count_stays_balanced():
    """**The bug that interning nearly shipped.**

    `release` decrements unconditionally — there is no immortality check,
    because ADR #32 measured a branch in `retain`/`release` at +10.9% and
    rejected it. So an immortal count survives only while retains and
    releases pair up. A literal's do, because nothing hands one out per
    operation. An interned byte is handed out once per `s[i]` and the
    caller releases it, so without a retain each index is a net **-1** on
    that entry: the count walks down to zero, `release` runs the
    destructor, and then `free` is called on a `__DATA` address.

    Reachable, not theoretical: `IMMORTAL_REFCOUNT` is 2**30, and
    `string_scan` performs ~600,000 releases of interned bytes per run.
    Shrinking the constant so the drift arrives sooner turns a scan loop
    into a `SIGABRT` inside `free` — which is how this was found, and the
    only reason it was found before release.

    Pinned at the IR level because the real failure needs a billion
    iterations to show up: no test anyone would run can catch the
    regression, so the mechanism has to be asserted directly."""
    pytest.importorskip("llvmlite")
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program

    typed = TypeChecker().check_program(parse(_CHAR_SCAN), {}, _CHAR_SCAN)
    text = str(compile_typed_program(typed, "m", optimize=False))
    accessor = re.search(r'define[^\n]*@"omni\.string\.char_at"\(.*?\n\}', text, re.S)
    body = accessor.group(0)
    assert '@"omni.retain"' in body, (
        "`s[i]` returns +1, so it must retain the shared entry; without "
        "this every index is a net -1 on an immortal count that nothing "
        "ever increments"
    )


def test_a_long_string_scan_does_not_drive_an_interned_count_to_zero():
    """The same claim end to end, at a scale a test can afford: enough
    indexes that an unbalanced count would be visibly drifting, compared
    against `omni run`. It cannot reach 2**30, so it is a smoke test for
    the retain rather than proof -- the proof is the IR assertion above
    and the shrunken-constant run recorded in ADR #68."""
    source = """let s = "aaaaaaaaaa"
var n = 0
var i = 0
while i < 400 {
    var j = 0
    while j < len(s) {
        if s[j] == "a" { n = n + 1 }
        j = j + 1
    }
    i = i + 1
}
println(n)
"""
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]
    assert _compiled_source_output(source).strip() == "4000"


# -- `acc = acc + piece`: appending in place ------------------------------
#
# Building a string was O(n²): every `+` allocated a new buffer and
# copied the whole accumulator into it, so `n` bytes cost `n²/2` bytes
# copied. M42 and ADR #67/#68 took the *rescanning* out of that loop and
# left the copying, which is the larger half.
#
# `str_append` takes the accumulator's `+1` and lets the runtime write
# into that buffer when nothing else refers to it. The two ways that
# could be wrong — a second reference to the same String, and a String
# that is not on the heap at all — are the first two tests here, because
# they are what the uniqueness check exists for and a cheaper
# implementation would get them wrong silently.


def test_appending_to_a_shared_string_does_not_change_the_other_holder():
    """**The correctness crux.** `b = a` makes two references to one
    buffer; appending to `a` must not be visible through `b`.

    An implementation that appended whenever the *pattern* matched —
    without checking the reference count — would print `abc` twice here
    and pass every performance test."""
    source = 'var a = "ab"\nlet b = a\na = a + "c"\nprintln(a)\nprintln(b)\n'
    assert _compiled_source_output(source) == "abc\nab\n"
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_each_snapshot_pushed_into_an_array_keeps_its_own_value():
    """The same hazard in the shape it actually occurs in.

    `push(parts, current)` is what `split` does, and it leaves the array
    holding a reference — so the *next* append must copy rather than
    extend the buffer the array can see. Every earlier snapshot has to
    survive intact."""
    source = """var arr: Array<String> = []
var acc = ""
var i = 0
while i < 5 {
    acc = acc + "x"
    push(arr, acc)
    i = i + 1
}
var j = 0
while j < len(arr) { println(arr[j]) j = j + 1 }
"""
    assert _compiled_source_output(source) == "x\nxx\nxxx\nxxxx\nxxxxx\n"
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_appending_to_a_literal_does_not_write_into_static_storage():
    """A literal lives in a read-only global, not on the heap.

    It is excluded by the *same* check, with no second test: a literal
    is born at `IMMORTAL_REFCOUNT`, which is not 1. That is why the
    uniqueness test comes first and the capacity test — which reads the
    allocator's metadata, and would be meaningless for a global —
    second."""
    source = 'let lit = "start"\nvar g = lit\ng = g + "!"\nprintln(g)\nprintln(lit)\n'
    assert _compiled_source_output(source) == "start!\nstart\n"


def test_the_allocation_count_stops_scaling_with_the_number_of_appends():
    """The mechanism, as a number rather than as a time.

    Reverting the change leaves output byte-identical and only the
    counter moves, which is exactly the failure mode ADR #68's guard
    was written for. 200 appends built one character at a time: one
    allocation each before, and a handful now — the allocator's own
    slack plus doubling on each reallocation.
    """
    source = """def build(n: Int) -> Int {
    var acc = ""
    var i = 0
    while i < n { acc = acc + "x" i = i + 1 }
    return len(acc)
}
println(build(200))
"""
    allocations = _allocations(source)
    assert allocations < 40, f"{allocations} allocations for 200 appends"
    # Amortised O(1): doubling means the count grows with log of the
    # length, so twice the appends must cost far less than twice the
    # allocations.
    doubled = _allocations(source.replace("build(200)", "build(400)"))
    assert doubled <= allocations + 4, (allocations, doubled)


def test_appending_in_a_loop_still_frees_everything():
    source = """def build() -> Int {
    var acc = ""
    var i = 0
    while i < 50 { acc = acc + "ab" i = i + 1 }
    return len(acc)
}
println(build())
"""
    assert _live_objects(source) == 0


_APPEND_IN_A_FUNCTION = """def build() -> String {
    var s = "a"
    s = s + "b"
    return s
}
println(build())
"""


def test_the_accumulator_pattern_lowers_to_str_append():
    program = parse(_APPEND_IN_A_FUNCTION)
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    assert '@"omni.string.append"' in text


def test_a_top_level_accumulator_is_deliberately_left_alone():
    """**A top-level `var` is a global, and a global is not this
    function's to give away.**

    Handing over the `+1` in a local is safe because nothing else can
    name that local. A global can be read by any function in the
    program, including one running on another thread, and an in-place
    append would turn what is today a torn-pointer race into a
    corrupted-buffer one. The refcount check would catch anything that
    *holds* a reference, but not a borrowed read in flight.

    So globals keep the old `str_concat`. The loops that matter —
    `current = current + source[i]` inside a `split` — are locals, which
    is where the measured win came from (ADR #71)."""
    program = parse('var s = "a"\ns = s + "b"\nprintln(s)\n')
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    assert '@"omni.string.append"' not in text


@pytest.mark.parametrize(
    "source, why",
    [
        (
            "def f() -> String { let a = \"x\"\nlet b = \"y\"\nreturn a + b }\n"
            "println(f())\n",
            "not an assignment",
        ),
        (
            "def f() -> String { var a = \"x\"\nvar b = \"y\"\nb = a + \"z\"\nreturn b }\n"
            "println(f())\n",
            "a different variable: `a` keeps its reference",
        ),
        (
            "def f() -> String { var s = \"x\"\ns = \"y\" + s\nreturn s }\n"
            "println(f())\n",
            "the accumulator is on the right",
        ),
    ],
)
def test_the_pattern_is_narrow(source, why):
    """Only `s = s + piece` hands over an owned reference.

    `b = a + x` must not: `a` is still live afterwards, so its buffer is
    not the caller's to give away. The pattern match is what establishes
    that, and the refcount check is only the second line of defence.
    """
    program = parse(source)
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    assert '@"omni.string.append"' not in text, why


def test_an_assignment_inside_the_right_operand_declines_the_fast_path():
    """`s = s + f()` where `f` is itself an assignment would make "the
    value the variable holds" differ before and after the right operand
    runs, and then the `+1` handed over is not the one the ordinary path
    would have released. Declined rather than reasoned about."""
    source = (
        "def f() -> String {\n"
        '    var s = "a"\n'
        '    var t = "b"\n'
        '    s = s + (t = "c")\n'
        "    return s + t\n"
        "}\n"
        "println(f())\n"
    )
    program = parse(source)
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    assert '@"omni.string.append"' not in text
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_the_uniqueness_check_is_an_acquire_load_not_a_plain_one():
    """The count is atomic (ADR #62), so reading 1 has to mean every
    write another thread made to that buffer is visible here before this
    thread writes into it. This is `Arc::get_mut`'s ordering, and a
    plain load would be a data race that no test could reliably catch."""
    program = parse(_APPEND_IN_A_FUNCTION)
    text = str(_module(program))
    body = re.search(r'define[^\n]*@"omni.string.append"\(.*?\n\}', text, re.S)
    assert body is not None
    assert "load atomic" in body.group(0) and "acquire" in body.group(0)


def test_appending_matches_the_interpreter_over_a_real_split():
    """The program the change was made for, against the oracle."""
    source = """def split(source: String, sep: String) -> Array<String> {
    var parts: Array<String> = []
    var current = ""
    var i = 0
    while i < len(source) {
        if source[i] == sep {
            if len(current) > 0 { push(parts, current) current = "" }
        } else {
            current = current + source[i]
        }
        i = i + 1
    }
    if len(current) > 0 { push(parts, current) }
    return parts
}
let words = split("the quick brown fox", " ")
var k = 0
while k < len(words) { println(words[k]) k = k + 1 }
println(len(words))
"""
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_appending_a_string_to_itself_is_correct_at_every_length():
    """`s = s + s` reads the buffer it writes into.

    The destination starts `len(s)` bytes in and the source at zero, so
    the regions overlap by one byte — the original's NUL sits exactly
    where the copy's first byte goes. That is why the in-place path uses
    `memmove`; with `memcpy` it was undefined and *happened* to be right
    on this libc at this size.

    Swept across lengths because whether the in-place path is taken at
    all depends on the allocator's slack, so a single length tests only
    one of the two paths.
    """
    for length in range(1, 12):
        source = (
            "def double() -> String {\n"
            f'    var s = "{"ab" * length}"\n'
            "    s = s + s\n"
            "    return s\n"
            "}\n"
            "println(double())\n"
        )
        expected = "ab" * length * 2 + "\n"
        assert _compiled_source_output(source) == expected, length
        assert _compiled_source_output(source) == _interpreted_streams(source)[0]


def test_the_in_place_append_uses_memmove_and_the_fresh_path_memcpy():
    """Pinned, because reverting to `memcpy` leaves every test passing
    on this machine and the program undefined."""
    program = parse(_APPEND_IN_A_FUNCTION)
    text = str(_module(program))
    body = re.search(r'define[^\n]*@"omni.string.append"\(.*?\n\}', text, re.S)
    assert body is not None
    assert '@"memmove"' in body.group(0), "the in-place path overlaps"
    assert '@"memcpy"' in body.group(0), "the reallocating path does not"


# -- standard input ------------------------------------------------------
#
# `read_line`/`read_all`. The native reader buffers 64 KiB and scans it
# with `memchr`; the interpreter leans on Python's buffered reader. Two
# entirely different implementations of the same contract, which is why
# every case here is checked against the oracle rather than against a
# literal only.

_READ_LINE_LOOP = """var n = 0
var total = 0
while true {
    match read_line() {
        case Some(line) => { n = n + 1 total = total + len(line) }
        else => break
    }
}
println("lines=" + to_string(n) + " bytes=" + to_string(total))
"""


@pytest.mark.parametrize(
    "name, data",
    [
        ("empty input", ""),
        ("one line", "alpha\n"),
        ("no trailing newline", "alpha\nbeta"),
        ("crlf", "a\r\nbb\r\nccc\r\n"),
        ("mixed line endings", "a\nb\r\nc\n"),
        ("blank lines", "\n\n\nx\n\n"),
        ("a single newline", "\n"),
        # The buffer is 64 KiB, so these three are the boundary: one
        # refill exactly, one byte short, and a line that spans several.
        ("a line one byte short of the buffer", "y" * 65535 + "\n"),
        ("a full buffer with no newline", "z" * 65536),
        ("a line spanning three refills", "x" * 200000 + "\ntail\n"),
    ],
)
def test_read_line_matches_the_interpreter(name, data):
    assert _compiled_source_output(_READ_LINE_LOOP, stdin=data) == _interpreted_streams(
        _READ_LINE_LOOP, stdin=data
    )[0], name


def test_the_line_terminator_is_not_part_of_the_line():
    """Stripped, and `\\r\\n` as well as `\\n`.

    Python and Rust hand the newline back and every caller trims it;
    Go's `bufio.Scanner` strips it and nobody asks for it back. A
    terminator that survives into a comparison is the bug this prevents
    — and a CRLF file read on a Unix host would otherwise leave a
    carriage return that makes every `==` fail for an invisible reason.
    """
    source = """match read_line() {
    case Some(line) => println("[" + line + "]")
    else => println("none")
}
"""
    assert _compiled_source_output(source, stdin="abc\n") == "[abc]\n"
    assert _compiled_source_output(source, stdin="abc\r\n") == "[abc]\n"
    assert _compiled_source_output(source, stdin="abc") == "[abc]\n"
    assert _compiled_source_output(source, stdin="") == "none\n"


def test_a_last_line_without_a_terminator_is_still_a_line():
    """`none` means end of input, never "the file was malformed"."""
    source = _READ_LINE_LOOP
    assert _compiled_source_output(source, stdin="a\nb") == "lines=2 bytes=2\n"


def test_read_all_takes_what_is_left_after_read_line():
    """The two share one buffer, so a mixed program must not lose or
    repeat the bytes sitting in it when the first call returns."""
    source = """match read_line() {
    case Some(first) => println("first=" + first)
    else => println("no first")
}
println("rest=" + to_string(len(read_all())))
println("again=" + to_string(len(read_all())))
"""
    data = "a\nbbb\ncc\n"
    assert _compiled_source_output(source, stdin=data) == "first=a\nrest=7\nagain=0\n"
    assert _compiled_source_output(source, stdin=data) == _interpreted_streams(
        source, stdin=data
    )[0]


def test_reading_input_leaks_nothing():
    """Every line is a fresh String and every one is released.

    The long case matters most: it is the only one that takes
    `_append_bytes`'s reallocating path, which releases the accumulator
    it grew out of.
    """
    assert _live_objects(_READ_LINE_LOOP, stdin="a\nbb\nccc\n") == 0
    assert _live_objects(_READ_LINE_LOOP, stdin="x" * 200000 + "\n") == 0


def test_reading_a_line_is_one_syscall_per_buffer_not_per_byte():
    """A line reader that calls `read(2)` per byte is correct and
    unusably slow. Asserted as the absence of a per-byte read in the
    emitted code, plus the presence of `memchr`, which is what makes the
    scan vectorised rather than a byte loop."""
    program = parse(_READ_LINE_LOOP)
    text = str(_module(program))
    llvm_binding.parse_assembly(text).verify()
    assert '@"memchr"' in text
    body = re.search(r'define[^\n]*@"omni.stdin.refill"\(.*?\n\}', text, re.S)
    assert body is not None
    from omnilang.llvm_runtime import RuntimeHelpers

    assert f"i64 {RuntimeHelpers.STDIN_BUFFER_BYTES}" in body.group(0)


def test_the_two_runtimes_agree_on_the_buffer_size_constant():
    """The interpreter does not need a buffer — Python has one — but the
    documented size must not be two different numbers."""
    from omnilang.builtins import STDIN_BUFFER_BYTES
    from omnilang.llvm_runtime import RuntimeHelpers

    assert STDIN_BUFFER_BYTES == RuntimeHelpers.STDIN_BUFFER_BYTES


# -- sorting with a comparator -------------------------------------------
#
# `sort` is introsort over a built-in ordering, unstable, and untouched
# by this. `sort_with` is a **stable** merge sort driven by a closure,
# which is the split Rust ships (`sort` vs `sort_unstable`) and for the
# reason spelled out in `llvm_runtime.array_sort_with`: with a
# comparator, two elements can compare equal while differing, so the
# order of those becomes observable and the two runtimes have to agree
# about it.

_PEOPLE = """class P { name: String  age: Int }
var people: Array<P> = [
    P { name: "ann", age: 30 },
    P { name: "bob", age: 25 },
    P { name: "cid", age: 30 },
    P { name: "dee", age: 25 },
    P { name: "eve", age: 41 }
]
sort_with(people, def (a: P, b: P) -> Bool { return a.age > b.age })
var out = ""
var i = 0
while i < len(people) { out = out + people[i].name i = i + 1 }
println(out)
"""


#: Both element kinds in one program, so "the comparator signature does
#: not depend on the element" is a comparison rather than a claim.
_TWO_ELEMENT_KINDS = """class P { name: String  age: Int }
var people: Array<P> = [P { name: "ann", age: 30 }, P { name: "bob", age: 25 }]
sort_with(people, def (a: P, b: P) -> Bool { return a.age > b.age })
var ns = [3, 1, 2]
sort_with(ns, def (a: Int, b: Int) -> Bool { return a < b })
println(people[0].name + to_string(ns[0]))
"""


def test_sorting_with_a_comparator_is_stable():
    """**The property the whole design turns on.**

    Five people, two pairs tied on age. A stable sort keeps `ann` before
    `cid` and `bob` before `dee` because that is the order they were
    written in. An unstable sort is free to swap either pair — and would
    then disagree with the interpreter, which is why this is a stable
    merge sort and not the introsort next door.
    """
    assert _compiled_source_output(_PEOPLE) == "eveanncidbobdee\n"
    assert _compiled_source_output(_PEOPLE) == _interpreted_streams(_PEOPLE)[0]


def test_an_inconsistent_comparator_cannot_corrupt_memory():
    """A comparator that always answers "less" is not a strict weak
    ordering. In C++ that runs `std::sort` off the end of the array; the
    guarantee here is Rust's — a wrong *order*, and nothing else.

    Every bound in the merge is index arithmetic computed before any
    comparison, which is what makes that structural. Checked for the
    array still being intact afterwards; `verify.py` runs the same shape
    under AddressSanitizer.
    """
    source = """var xs = [5, 1, 4, 2, 3, 9, 7, 8, 6, 0]
sort_with(xs, def (a: Int, b: Int) -> Bool { return true })
println("survived len=" + to_string(len(xs)))
var total = 0
var i = 0
while i < len(xs) { total = total + xs[i] i = i + 1 }
println("sum=" + to_string(total))
"""
    # Every element is still there exactly once, so the sum is unchanged.
    assert _compiled_source_output(source) == "survived len=10\nsum=45\n"
    assert _compiled_source_output(source) == _interpreted_streams(source)[0]


@pytest.mark.parametrize(
    "name, source, expected",
    [
        (
            "Int, descending",
            "var xs = [5, 3, 9, 1, 3]\n"
            "sort_with(xs, def (a: Int, b: Int) -> Bool { return a > b })\n"
            'println(join(map(xs, def (n: Int) -> String { return to_string(n) }), ","))\n',
            "9,5,3,3,1\n",
        ),
        (
            "String, by length",
            'var ss = ["bb", "a", "ccc", "a"]\n'
            "sort_with(ss, def (a: String, b: String) -> Bool { return len(a) < len(b) })\n"
            'println(join(ss, ","))\n',
            "a,a,bb,ccc\n",
        ),
        (
            "Float, descending",
            "var fs = [2.5, 0.5, 1.5, 0.5]\n"
            "sort_with(fs, def (a: Float, b: Float) -> Bool { return a > b })\n"
            'println(to_string(fs[0]) + "," + to_string(fs[3]))\n',
            "2.5,0.5\n",
        ),
        (
            "ref class, by field",
            "ref class Node { tag: String  w: Int }\n"
            "var ns: Array<Node> = [\n"
            '    Node { tag: "a", w: 3 }, Node { tag: "b", w: 1 },\n'
            '    Node { tag: "c", w: 3 }, Node { tag: "d", w: 2 }\n'
            "]\n"
            "sort_with(ns, def (x: Node, y: Node) -> Bool { return x.w < y.w })\n"
            "var out = \"\"\n"
            "var i = 0\n"
            "while i < len(ns) { out = out + ns[i].tag i = i + 1 }\n"
            "println(out)\n",
            "bdac\n",
        ),
        (
            "empty and single",
            "var e: Array<Int> = []\n"
            "sort_with(e, def (a: Int, b: Int) -> Bool { return a < b })\n"
            "var one = [42]\n"
            "sort_with(one, def (a: Int, b: Int) -> Bool { return a < b })\n"
            'println(to_string(len(e)) + "," + to_string(one[0]))\n',
            "0,42\n",
        ),
        (
            "a closure over a local",
            "let flip = true\n"
            "var ys = [3, 1, 2]\n"
            "sort_with(ys, def (a: Int, b: Int) -> Bool { if flip { return a > b } return a < b })\n"
            'println(join(map(ys, def (n: Int) -> String { return to_string(n) }), ","))\n',
            "3,2,1\n",
        ),
    ],
)
def test_sort_with_over_every_element_kind(name, source, expected):
    """Int, String, Float, a value class, a `ref` class, and the empty
    case. The element only has to be something the comparator accepts —
    unlike `sort`, which needs one of three orderings it knows how to
    emit inline."""
    assert _compiled_source_output(source) == expected, name
    assert _compiled_source_output(source) == _interpreted_streams(source)[0], name


def test_the_sort_runtime_does_not_know_how_an_element_is_passed():
    """**The structural fix, asserted as a property of the IR.**

    A value class is an *address* everywhere it is passed and a bare
    struct only where it is stored (docs/value-types.md). The first
    version of this sort built the comparator's signature inside
    `llvm_runtime` from the element's storage type, so it passed a
    struct where the comparator had declared a pointer. A bitcast
    between function-pointer types is always legal, so LLVM's verifier
    accepted it, every type-level test passed, and it segfaulted on the
    first run.

    The fix was not a better rule in that spot — it was removing the
    second copy of the rule. The sort's comparator parameter is now
    three opaque pointers, **the same type whatever the element is**, so
    this file cannot be wrong about a convention it does not implement;
    a generated thunk built from the comparator's own OmniIR parameter
    types does the unpacking. That is what this test pins: if someone
    reintroduces an element-shaped comparator signature here, the two
    strings below stop matching.
    """
    text = str(_module(parse(_TWO_ELEMENT_KINDS)))
    llvm_binding.parse_assembly(text).verify()
    # The whole `define` line: a nested function-pointer type contains
    # parentheses, so anything that stops at the first `)` truncates.
    signatures = re.findall(
        r'define[^\n]*@"omni\.array\.sort_with\.([^"]+)"\(([^\n]*)', text
    )
    # One sort per element kind: a value class and an `Int`, whose
    # storage types could not be less alike.
    assert {name for name, _ in signatures} == {"Class_P", "i64"}, signatures
    crossings = {
        re.search(r"i1 \(([^)]*)\)\*", params).group(1) for _, params in signatures
    }
    assert crossings == {"i8*, i8*, i8*"}, crossings

    # And the thunk is the one place that does know, with the element's
    # real passing shape taken from the OmniIR type.
    thunk = re.search(
        r'define[^\n]*@"omni\.sort\.thunk\.Class_P".*?\n\}', text, re.S
    )
    assert thunk is not None
    assert '%"Class.P"*' in thunk.group(0), thunk.group(0)


def test_the_thunk_refuses_a_crossing_shape_it_was_not_taught():
    """The guard that replaces the guess.

    `unpack` accepts exactly two shapes — the element, or a pointer to
    it — and asserts on anything else. If `_llvm_type` grows a third
    way for a value to cross a call, this fails loudly at build time
    instead of emitting a call built on an assumption.
    """
    import inspect

    from omnilang.llvm_from_ir import IRToLLVM

    source = inspect.getsource(IRToLLVM._comparator_thunk)
    assert "assert wanted == element.as_pointer()" in source
    assert "rather than letting the call be built on a guess" in source


def test_a_comparator_sort_costs_what_the_inlined_one_does():
    """The thunk is not a layer you pay for.

    300,000 `Int`s: the stable merge sort driven through an indirect
    call measured 24.2 ms against introsort's 24.3 ms with the
    comparison inlined — LLVM inlines the thunk, and the merge's extra
    memory traffic is offset by introsort's branchier partitioning.
    Asserted here as the much weaker claim that the thunk is `internal`,
    which is what lets the inliner see it at all; the timing itself is
    recorded in ADR #74 rather than pinned, because a wall-clock
    assertion in a unit test is a flaky test.
    """
    text = str(_module(parse(_TWO_ELEMENT_KINDS)))
    thunk = re.search(r'define[^\n]*@"omni\.sort\.thunk\.i64"', text)
    assert thunk is not None
    assert "internal" in thunk.group(0), thunk.group(0)


def test_sorting_many_elements_takes_every_merge_pass():
    """1000 elements is ten passes, so the buffers alternate an odd
    number of times and the result has to be copied back out of the
    scratch. A version that forgot the copy-back would pass on any input
    whose pass count happened to be even."""
    source = """var big: Array<Int> = []
var i = 0
while i < 1000 { push(big, (i * 7919) % 1000) i = i + 1 }
sort_with(big, def (a: Int, b: Int) -> Bool { return a < b })
var ordered = true
var j = 1
while j < len(big) { if big[j] < big[j-1] { ordered = false } j = j + 1 }
println(to_string(ordered) + " " + to_string(big[0]) + " " + to_string(big[999]))
"""
    assert _compiled_source_output(source) == "true 0 999\n"


def test_sorting_with_a_comparator_leaks_nothing():
    """The scratch buffer is freed, and a permutation changes no
    element's refcount — including for a `ref class` array, where every
    element is ARC-managed."""
    source = (
        "ref class Node { tag: String  w: Int }\n"
        "var ns: Array<Node> = [\n"
        '    Node { tag: "a", w: 3 }, Node { tag: "b", w: 1 }, Node { tag: "c", w: 2 }\n'
        "]\n"
        "sort_with(ns, def (x: Node, y: Node) -> Bool { return x.w < y.w })\n"
        "println(ns[0].tag)\n"
    )
    assert _live_objects(source) == 0


def test_the_unstable_introsort_is_still_what_sort_uses():
    """`sort` must not have been quietly turned into the merge sort: it
    is the fast path, monomorphized per ordering with the comparison
    inline, and it is what every benchmark in this repository measures."""
    program = parse("var xs = [3, 1, 2]\nsort(xs)\nprintln(to_string(xs[0]))\n")
    text = str(_module(program))
    assert '@"omni.array.sort.int"' in text
    assert "omni.array.sort_with" not in text


def test_sort_without_a_built_in_ordering_names_the_alternative():
    """`sort(people)` cannot work — there is no ordering on a class — and
    the error now points at the thing that does.

    Raised by the type checker, which is the copy a user actually sees;
    the lowering carries the same wording for the path that reaches it
    with the check skipped.
    """
    source = (
        "class P { age: Int }\n"
        "var ps: Array<P> = [P { age: 2 }, P { age: 1 }]\n"
        "sort(ps)\n"
    )
    with pytest.raises(OmniTypeError, match="sort_with"):
        _module(parse(source))


def test_a_generic_class_literal_with_empty_fields_agrees_across_runtimes():
    """`Bag { items: [] }` on a *generic* class compiled to `Bag$Any`
    where `Bag$Int` was annotated, so the native backend refused a
    program `omni run` executed — `cannot use a Bag$Any value where
    Bag$Int is expected`. The two runtimes are each other's oracle
    (ADR #1), so this is the shape of test that matters for it: the
    checker tests in test_types.py say it type-checks, this says both
    runtimes produce the same answer. See ADR #76."""
    source = """class Bag<T> { items: Array<T> }
class Table<K, V> { rows: Map<K, V> }
let b: Bag<Int> = Bag { items: [] }
push(b.items, 7)
push(b.items, 8)
let t: Table<String, Int> = Table { rows: {} }
t.rows["k"] = 3
let nested: Bag<Array<Int>> = Bag { items: [] }
push(nested.items, [1, 2])
println(to_string(b.items[0]) + "," + to_string(b.items[1]))
println(to_string(t.rows["k"]))
println(to_string(len(nested.items[0])))
"""
    expected, _, returncode = _interpreted_streams(source)
    assert returncode == 0
    assert _compiled_source_output(source) == expected
    assert expected.splitlines() == ["7,8", "3", "2"]
