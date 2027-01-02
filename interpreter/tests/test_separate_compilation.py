"""The mode-gated linkage split — ADR #84.

One Omni program becomes one object file today, so every symbol it does
not export is `private` or `internal`. That is not habit: it is what
lets LLVM internalize and inline them, so splitting a program across
objects must not take it away from builds that stay whole.

Hence three unit roles. `"whole"` is today's compiler, unchanged.
`"entry"` and `"import"` split one program across objects and differ
only in who *owns* process-wide runtime state.

The reason these tests exist at all is that the interesting failure is
silent. Duplicating pure code costs bytes. Duplicating state links
cleanly, runs, and misbehaves: two stdin buffers over one file
descriptor means one module reads a 64 KiB block, returns its first
line, and the next module's read takes the block *after* it -- input
vanishes with nothing to report it. There is no link error to catch
that, so it has to be caught here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from llvmlite import ir

from omnilang.infer import TypeChecker
from omnilang.lexer import tokenize
from omnilang.llvm_codegen import LLVMCodegenError
from omnilang.llvm_from_ir import compile_typed_program
from omnilang.parser import Parser

#: Touches every category the split cares about: module globals
#: (`counter`, `seen`), standard input, the task scheduler, a sort
#: thunk, and -- with `instrument=True` -- the statistics counters.
PROGRAM = """
async def work(n: Int) -> Int { return n * 2 }
async def driver() -> Int {
    let t = spawn work(3)
    return await t
}
def less(a: Int, b: Int) -> Bool { return a < b }
var counter: Int = 0
var seen: Int = 0
let line = read_line()
var xs = [3, 1, 2]
sort_with(xs, less)
counter = counter + 1
seen = seen + 1
print(seen)
"""

#: A global whose name starts with one of these is process-wide runtime
#: state: there is one per *process*, not one per object file. Listed
#: so a new one is covered by `test_no_runtime_state_escapes_the_gate`
#: the moment it appears.
STATE_PREFIXES = ("omni.stdin.", "omni.sched.", "omni.stat.", "omni.argc", "omni.argv")

#: Immortal data: written only by a refcount bump that is harmless once
#: per copy, so duplicating it across objects is correct and costs a few
#: bytes. These legitimately stay `private`/`internal` when split.
IMMORTAL = (".str.", "omni.str.bytes", "omni.utf8.")

def _globals(module) -> dict[str, ir.GlobalVariable]:
    """Every global variable in the emitted module, by name.

    Read off the `ir.Module` rather than scraped from its text. The
    first version of this did parse the text, on the reasoning that the
    text is what the assembler sees -- and then read `external global
    [65536 x i8]` as a definition, because it looked for a space after
    the type and an array type has one. `initializer is None` is the
    same question asked where it cannot be misread.
    """
    return {
        name: value
        for name, value in module.globals.items()
        if isinstance(value, ir.GlobalVariable)
    }


def _declares(variable: ir.GlobalVariable) -> bool:
    """`external global i64` declares; `external global i64 0` defines.

    The initializer is the whole distinction between an object that owns
    a symbol and one that merely refers to somebody else's.
    """
    return variable.initializer is None


def _emit(role: str, *, instrument: bool = True, source: str = PROGRAM):
    path = Path("probe.om")
    parser = Parser(tokenize(source), source, file_path=path)
    program = parser.parse_program()
    typed = TypeChecker().check_program(program, parser.positions, source)
    return compile_typed_program(
        typed, optimize=False, instrument=instrument, unit_role=role
    )


def _state_globals(module) -> dict[str, ir.GlobalVariable]:
    return {
        name: value
        for name, value in _globals(module).items()
        if name.startswith(STATE_PREFIXES)
    }


# -- the split itself ------------------------------------------------------


def test_an_imported_object_declares_process_wide_state_and_never_defines_it():
    """The test this ADR was asked for, and the one that matters.

    `omni.stdin.*`, `omni.sched.*` and `omni.stat.*` are single-instance
    runtime state. An imported module's object must *refer* to the entry
    object's copy, never carry its own -- and since a second copy links
    without complaint, the absence of the initializer is the only thing
    standing between this and a program that silently drops input.
    """
    state = _state_globals(_emit("import"))
    assert state, "the probe program should reach stdin, the scheduler and the counters"
    for family in ("omni.stdin.", "omni.sched.", "omni.stat."):
        assert any(name.startswith(family) for name in state), family

    for name, variable in sorted(state.items()):
        assert variable.linkage == "external", f"{name} is not a declaration: {variable.linkage}"
        assert _declares(variable), f"{name} carries an initializer, so it defines it"


def test_the_entry_object_defines_each_piece_of_process_wide_state_exactly_once():
    """The other half: somebody has to own them.

    Promoting without defining would be an undefined symbol at link
    time, which is at least loud -- but it would also mean the split was
    only half applied, so it is pinned from both sides.
    """
    module = _emit("entry")
    state = _state_globals(module)
    assert state

    text = str(module)
    for name, variable in sorted(state.items()):
        # The *empty* linkage, not "external". LLVM's default for a
        # global already is external, and the `external` keyword means
        # "declared here, defined elsewhere" -- so it may not carry an
        # initializer, and `external global i64 0` does not parse. A
        # definition other objects can see omits the keyword; declaring
        # is the other test.
        assert variable.linkage == "", f"{name} was not promoted: {variable.linkage}"
        assert not _declares(variable), f"{name} only declares, nobody defines it"
        assert text.count(f'@"{name}" = ') == 1, f"{name} is emitted more than once"


def test_no_runtime_state_escapes_the_gate():
    """The guard for the fifteenth site.

    This ADR first recorded three `private`/`internal` sites, from
    grepping one file; there are fourteen, and the runtime held the
    dangerous ones. The next one to be added will not be found by
    remembering to look. So: in a split build, no global may keep
    module-local linkage unless it is immortal data.
    """
    offenders = {
        name
        for name, variable in _globals(_emit("import")).items()
        if variable.linkage in ("private", "internal")
        and not name.startswith(IMMORTAL)
    }
    assert not offenders, (
        "these globals kept module-local linkage in a split build; if one is "
        "process-wide state route it through `runtime_state_global`, and if it "
        "is immortal data add it to IMMORTAL with a note saying why: "
        f"{sorted(offenders)}"
    )


def test_a_modules_own_globals_are_promoted_but_still_defined():
    """`.global.*` is state, so it is promoted -- but a module's own
    `let`/`var` is owned by *that* module, not by the entry one, so it
    keeps its initializer in both split roles. Which module owns which
    is already in the name (`.global.lib::counter` against the entry
    module's unprefixed `.global.counter`); acting on that is the
    driver's job, since only it knows which module it is emitting.
    """
    for role in ("entry", "import"):
        variable = _globals(_emit(role))[".global.counter"]
        assert variable.linkage == "", (role, variable.linkage)
        assert not _declares(variable), role


def test_pure_helpers_are_linkonce_odr_when_the_program_is_split():
    """Emitted on demand, so every object that needs one has a copy.
    `linkonce_odr` lets the linker keep one and drop the rest.

    Sound rather than lucky: these are generated from one template and
    named for the module that defines it, so the copies really are the
    same function -- which is exactly what ODR requires.
    """
    text = str(_emit("import"))
    assert 'define linkonce_odr i8* @"omni.alloc"' in text
    assert re.search(r'define linkonce_odr .*@"omni\.sort\.thunk\.', text), (
        "the sort thunk is pure code keyed by element type and should dedupe"
    )
    assert 'define internal ' not in text, "a split build should have no internal code"


# -- and the half that must not change --------------------------------------


def test_whole_program_linkage_is_exactly_what_it_was():
    """The mode gate earns its keep only if it is invisible by default.

    `private` for a module's globals and `internal` for the runtime's
    are *both* correct in a whole program, and the difference between
    them is deliberate -- `private` is absent from the symbol table
    entirely. So the gate preserves each rather than flattening them
    onto one linkage that happens to work.
    """
    globals_ = _globals(_emit("whole"))
    assert globals_[".global.counter"].linkage == "private"
    for name, variable in _state_globals(_emit("whole")).items():
        assert variable.linkage == "internal", f"{name}: {variable.linkage}"
    assert 'define linkonce_odr ' not in str(_emit("whole"))


def test_an_unknown_unit_role_is_refused():
    """A typo'd role must not quietly fall through to whole-program
    linkage, which would emit `internal` runtime state into an object
    that is about to be linked beside another copy of it.
    """
    with pytest.raises(LLVMCodegenError, match="unknown unit role"):
        _emit("seperate")


def test_every_role_emits_ir_that_llvm_will_actually_parse():
    """The guard this file was missing.

    Every assertion above reads linkage off the object model, and that
    is not enough: the first split build emitted `external global i64 0`
    for a promoted *definition*, which every test here passed and LLVM
    rejected outright -- `external` means "defined elsewhere", so it
    cannot carry an initializer. A definition other objects can see
    omits the keyword instead.

    So each role's output goes through the real parser and verifier,
    which is the only thing that can say the IR is IR.
    """
    from llvmlite import binding as llvm_binding

    llvm_binding.initialize_native_target()
    llvm_binding.initialize_native_asmprinter()

    for role in ("whole", "entry", "import"):
        module = llvm_binding.parse_assembly(str(_emit(role)))
        module.verify()
