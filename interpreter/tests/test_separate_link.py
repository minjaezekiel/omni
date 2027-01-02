"""The acceptance gate for per-module compilation. ADR #84.

IR assertions prove the emitter *intended* the right contract. Only a
linker proves two object files agree about symbol names, linkage and
visibility -- so this builds a four-module program as four objects,
links them, runs the result, and requires it to print exactly what the
whole-program build and the reference interpreter print.

That it is an end-to-end test rather than four unit tests is the point.
Every bug this found was invisible to the IR:

* a module initializer released the globals it had just stored, because
  at module level those cleanups are `main`'s program-teardown drops --
  the array was built, stored, freed, and read back as length 0;
* a top-level `var` in a module whose entry function is not named
  `main` was lowered as a *local*, so the global was never stored at
  all and the program segfaulted;
* two importers instantiating the *same* generic both emitted
  `counter::bump$Int` with default linkage, and the link failed with a
  duplicate symbol. Instantiating at two different types would have
  passed over that.

Each of those linked cleanly or looked right in the IR. The program
running is what caught them.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from omnilang.ffi import link_flags_for_libraries
from omnilang.infer import TypeChecker
from omnilang.lexer import tokenize
from omnilang.linker import have_linker, link
from omnilang.parser import Parser
from omnilang.units import (
    compile_separately,
    link_line_libraries,
    partition,
    scope_to,
)

needs_linker = pytest.mark.skipif(
    not have_linker(), reason="no system linker, so nothing can be linked"
)

#: Holds all four sharp edges of separate compilation at once, because
#: they interact: the generic that mutates shared state is also the
#: thing whose instantiations must dedupe, and the module that allocates
#: in its initializer is the same one whose `extern` has to reach the
#: link line.
COUNTER = """\
export var tally: Int = 0
export var table: Array<Int> = [10, 20, 30]
extern def llabs(x: Int) -> Int from "libc"
export def bump<T>(item: T) -> Int {
    tally = tally + 1
    return tally
}
export def table_sum() -> Int {
    var total = 0
    for value in table {
        total = total + value
    }
    return total
}
export def magnitude(n: Int) -> Int {
    return llabs(n)
}
"""

ALPHA = """\
import "./counter.om"
export def alpha_touch() -> Int {
    return bump(1) + bump(2)
}
export def alpha_tally() -> Int { return tally }
export def alpha_table_sum() -> Int { return table_sum() }
export def alpha_magnitude(n: Int) -> Int { return magnitude(n) }
"""

BETA = """\
import "./counter.om"
export def beta_touch() -> Int {
    return bump("x") + bump(9)
}
"""

ENTRY = """\
import "./alpha.om"
import "./beta.om"
let a = alpha_touch()
let b = beta_touch()
println("tally ${alpha_tally()}")
println("table_sum ${alpha_table_sum()}")
println("magnitude ${alpha_magnitude(0 - 7)}")
println("args ${len(args)}")
"""

#: `tally 4` is the discriminator the whole gate turns on: two importers
#: call `bump` twice each against *one* shared global. Duplicated state
#: prints 2 and links perfectly.
EXPECTED = "tally 4\ntable_sum 60\nmagnitude 7\nargs 0\n"


def _write(tmp_path: Path) -> Path:
    (tmp_path / "counter.om").write_text(COUNTER)
    (tmp_path / "alpha.om").write_text(ALPHA)
    (tmp_path / "beta.om").write_text(BETA)
    entry = tmp_path / "gate.om"
    entry.write_text(ENTRY)
    return entry


def _check(entry: Path):
    source = entry.read_text()
    parser = Parser(tokenize(source), source, file_path=entry)
    program = parser.parse_program()
    typed = TypeChecker().check_program(program, parser.positions, source)
    return parser, program, typed


def _build_split(entry: Path, out: Path) -> tuple[str, ...]:
    """Compile every module to its own object and link them.

    Returns the library names the driver unioned, so a caller can assert
    on the link line as well as on the program.
    """
    parser, _, typed = _check(entry)
    compiled = compile_separately(typed, parser, optimize=False)
    paths = []
    for unit in compiled:
        handle = tempfile.NamedTemporaryFile(suffix=".o", delete=False)
        handle.write(unit.object_bytes)
        handle.close()
        paths.append(handle.name)
    libraries = link_line_libraries(compiled)
    result = link(paths, str(out), link_flags_for_libraries(libraries))
    for path in paths:
        Path(path).unlink(missing_ok=True)
    assert result.returncode == 0, f"linking the modules failed:\n{result.stderr}"
    return libraries


def _run(binary: Path) -> str:
    done = subprocess.run(
        [str(binary)], capture_output=True, text=True, input="", timeout=120
    )
    assert done.returncode == 0, f"the program exited {done.returncode}:\n{done.stderr}"
    return done.stdout


# -- the gate ---------------------------------------------------------------


@needs_linker
def test_four_modules_compiled_separately_link_and_run(tmp_path):
    """The gate. Four objects, one program, and the output has to be
    what the program means -- not merely a clean link."""
    entry = _write(tmp_path)
    binary = tmp_path / "gate_split"
    libraries = _build_split(entry, binary)

    assert _run(binary) == EXPECTED

    # The `extern` is declared only in `counter.om`, which the entry
    # module does not import -- it reaches it through `alpha.om`. So the
    # flag can only be here if libraries were unioned over the whole
    # transitive closure rather than the direct imports.
    assert "libc" in libraries
    assert "-lc" in link_flags_for_libraries(libraries)


@needs_linker
def test_the_split_build_agrees_with_the_whole_program_build(tmp_path):
    """Byte-for-byte, against both of the other two ways to run it.

    The differential oracle (ADR #1) holds the interpreter and the
    native backend in agreement; this adds the third form the same
    program can now take.
    """
    from omnilang.cli import main as omni_main

    entry = _write(tmp_path)
    split = tmp_path / "gate_split"
    _build_split(entry, split)

    whole = tmp_path / "gate_whole"
    assert omni_main(["build", str(entry), "-o", str(whole)]) == 0

    interpreted = subprocess.run(
        ["python3", "-m", "omnilang.cli", "run", str(entry)],
        capture_output=True,
        text=True,
        input="",
        cwd=str(Path(__file__).resolve().parents[1]),
        timeout=180,
    )
    assert interpreted.returncode == 0, interpreted.stderr

    assert _run(split) == _run(whole) == interpreted.stdout == EXPECTED


# -- what the objects have to contain for that to work ----------------------


def test_an_importers_object_declares_what_it_does_not_own(tmp_path):
    """`counter`'s globals are declared, never defined, by its
    importers -- state has one home."""
    entry = _write(tmp_path)
    parser, program, typed = _check(entry)
    units = partition(program, parser)
    by_name = {unit.describe(): unit for unit in units}

    assert list(by_name) == ["counter.om", "alpha.om", "beta.om", "<root>"], (
        "dependencies first, entry last"
    )

    from omnilang.interface import interface_from_typed_program
    from omnilang.ir.lower import lower_program

    interfaces = []
    owners = {}
    for unit in units:
        scoped = scope_to(typed, unit)
        module = lower_program(
            scoped,
            unit.prefix or "entry",
            imports=tuple(interfaces),
            init_symbol=None if unit.is_entry else unit.init_symbol,
        )
        owners[unit.describe()] = module
        interfaces.append(
            interface_from_typed_program(scoped, unit.prefix, positions=parser.positions)
        )

    counter = owners["counter.om"].globals
    assert not counter["counter::tally"].is_declaration, "counter owns its own state"
    for importer in ("alpha.om", "beta.om"):
        tally = owners[importer].globals["counter::tally"]
        assert tally.is_declaration, f"{importer} must not define counter's state"
        assert tally.initializer is None, "a declaration carries no initializer"


def test_a_shared_instantiation_is_linkonce_odr_in_every_importer(tmp_path):
    """Both importers instantiate `bump<Int>`, so both emit
    `counter::bump$Int`.

    The name is keyed to the module that *declares* the template, not to
    the one instantiating it, which is what makes folding them sound
    rather than lucky: same template, same body, same symbol. Their own
    functions keep default linkage, because no other object can emit
    those.
    """
    entry = _write(tmp_path)
    parser, program, typed = _check(entry)

    from omnilang.interface import interface_from_typed_program
    from omnilang.llvm_from_ir import compile_typed_program

    interfaces = []
    emitted = {}
    for unit in partition(program, parser):
        scoped = scope_to(typed, unit)
        emitted[unit.describe()] = str(
            compile_typed_program(
                scoped,
                unit.prefix or "entry",
                optimize=False,
                unit_role=unit.role,
                imports=tuple(interfaces),
                init_symbol=None if unit.is_entry else unit.init_symbol,
                unit_prefix=unit.prefix,
            )
        )
        interfaces.append(
            interface_from_typed_program(scoped, unit.prefix, positions=parser.positions)
        )

    for importer in ("alpha.om", "beta.om"):
        assert (
            'define linkonce_odr i64 @"counter::bump$Int"' in emitted[importer]
        ), f"{importer} would collide with the other importer"

    assert 'define i64 @"alpha::alpha_touch"' in emitted["alpha.om"], (
        "a module's own function is owned by it alone and keeps default linkage"
    )


def test_main_calls_every_initializer_in_dependency_order(tmp_path):
    """After the `argc`/`argv` stores and before the entry module's own
    statements.

    Explicit calls rather than `llvm.global_ctors`, whose order across
    translation units is undefined -- and that order is the only thing
    this needs. A module initializer can also allocate, so it runs
    ARC-managed code rather than filling a constant.
    """
    entry = _write(tmp_path)
    parser, program, typed = _check(entry)
    units = partition(program, parser)
    inits = [unit.init_symbol for unit in units if not unit.is_entry]
    assert inits == ["counter::__init", "alpha::__init", "beta::__init"]

    from omnilang.interface import interface_from_typed_program
    from omnilang.llvm_from_ir import compile_typed_program

    interfaces = []
    text = ""
    for unit in units:
        scoped = scope_to(typed, unit)
        module = compile_typed_program(
            scoped,
            unit.prefix or "entry",
            optimize=False,
            unit_role=unit.role,
            imports=tuple(interfaces),
            init_symbol=None if unit.is_entry else unit.init_symbol,
            init_calls=tuple(inits) if unit.is_entry else (),
            unit_prefix=unit.prefix,
        )
        if unit.is_entry:
            text = str(module)
        interfaces.append(
            interface_from_typed_program(scoped, unit.prefix, positions=parser.positions)
        )

    body = text.split('define i32 @"main"', 1)[1]
    order = [
        line.strip()
        for line in body.splitlines()
        if "store i32 %" in line or "__init" in line and "call" in line
    ]
    assert order[:4] == [
        'store i32 %"argc", i32* @"omni.argc"',
        'call void @"counter::__init"()',
        'call void @"alpha::__init"()',
        'call void @"beta::__init"()',
    ], order[:4]


def test_an_imported_module_gets_no_main(tmp_path):
    """`main` belongs to exactly one object. A second one would be a
    duplicate symbol, and a `main` in a library module would be wrong
    even if it linked."""
    entry = _write(tmp_path)
    parser, program, typed = _check(entry)

    from omnilang.interface import interface_from_typed_program
    from omnilang.ir.lower import lower_program

    interfaces = []
    for unit in partition(program, parser):
        scoped = scope_to(typed, unit)
        module = lower_program(
            scoped,
            unit.prefix or "entry",
            imports=tuple(interfaces),
            init_symbol=None if unit.is_entry else unit.init_symbol,
        )
        if unit.is_entry:
            assert "main" in module.functions
            assert unit.init_symbol not in module.functions
        else:
            assert "main" not in module.functions, f"{unit.describe()} emitted a main"
            assert unit.init_symbol in module.functions
        interfaces.append(
            interface_from_typed_program(scoped, unit.prefix, positions=parser.positions)
        )
