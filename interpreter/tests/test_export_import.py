"""M49 — `export import`, and `None` as a type and a value.

Two limitations, fixed without changing the meaning of any existing
program.

**`os.path.join` could not be written.** spec/14 fixed a qualified
reference at two segments, and its reason was sound: a general namespace
tree makes `a.b.c()` work or not depending on whether something *else*
imported `a.b`, so the same source compiles or not for reasons nowhere
in the file. `export import "..." as path` answers that directly — the
middle name is a member of the module being imported, declared by it, so
no other import can change whether it resolves. Three segments, no
partial-import state.

**`None` could not be named.** It was already the type the checker
*gave* a valueless expression, and already appeared in signatures the
compiler printed back (`write_file` answers `Result<None, String>`) —
it just could not be written down, so a function forwarding that result
had to unwrap and rebuild it. Accepting the name the checker already
prints costs nothing.

The type alone was half of it: declaring `Result<None, String>` was
possible, *building* one was not, because `Ok(None)` was an undefined
variable. So `None` is a value as well — and writing it exposed two
divergences where the native backend had been reading the unit value's
`i1` representation as a `Bool`.

Everything here is driven through **both** runtimes, and the
`export import` cases also through `omni flatten`, because flattening a
three-segment reference has to erase a five-token span rather than a
three-token one — and ADR #71's guard turns getting that wrong into a
loud failure rather than a broken output file.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import textwrap

import pytest

import two_runtimes

ROOT = pathlib.Path(__file__).resolve().parents[2]
INTERPRETER = ROOT / "interpreter"


def _tree(tmp_path, files: dict[str, str]) -> pathlib.Path:
    """Write a little module tree and return its directory."""
    for name, body in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(body).lstrip())
    return tmp_path


def _omni(args: list[str], cwd: pathlib.Path | None = None):
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
            *args,
        ],
        capture_output=True,
        text=True,
        input="",
        cwd=str(cwd or INTERPRETER),
    )


def _run_file(path: pathlib.Path) -> str:
    done = _omni(["run", str(path)])
    assert done.returncode == 0, done.stderr
    return done.stdout


def _build_and_run(path: pathlib.Path, out: pathlib.Path) -> str:
    built = _omni(["build", str(path), "-o", str(out)])
    assert built.returncode == 0, built.stderr
    done = subprocess.run([str(out)], capture_output=True, text=True, input="")
    assert done.returncode == 0, done.stderr
    return done.stdout


def _refuse(path: pathlib.Path) -> str:
    done = _omni(["run", str(path)])
    assert done.returncode != 0, f"expected a refusal, got:\n{done.stdout}"
    return done.stderr


# -- `export import`, on a tree built for the test -----------------------

ONE_LEVEL = {
    "inner.om": """
        export def doubled(n: Int) -> Int { return n * 2 }
        export let LABEL = "inner"
    """,
    "outer.om": """
        export import "./inner.om" as inner
        export def tripled(n: Int) -> Int { return n * 3 }
    """,
    "main.om": """
        import "./outer.om" as outer
        println(to_string(outer.tripled(2)))
        println(to_string(outer.inner.doubled(2)))
        println(outer.inner.LABEL)
    """,
}


def test_a_re_exported_module_is_reachable_through_its_parent(tmp_path):
    """The whole point: `outer.inner.doubled` — three segments."""
    tree = _tree(tmp_path, ONE_LEVEL)
    assert _run_file(tree / "main.om").splitlines() == ["6", "4", "inner"]


def test_the_three_segment_reference_compiles_too(tmp_path):
    tree = _tree(tmp_path, ONE_LEVEL)
    out = _build_and_run(tree / "main.om", tmp_path / "main")
    assert out.splitlines() == ["6", "4", "inner"]


def test_the_importing_file_need_not_import_the_submodule(tmp_path):
    """**The safety property.** `main.om` imports only `outer.om`, and
    `outer.inner` resolves anyway — because `outer` declares it. That is
    what distinguishes this from the namespace tree spec/14 ruled out,
    where whether `a.b.c()` worked depended on what else had been
    imported."""
    tree = _tree(tmp_path, ONE_LEVEL)
    assert 'import "./inner.om"' not in (tree / "main.om").read_text()
    assert _run_file(tree / "main.om").splitlines()[1] == "4"


def test_a_plain_import_does_not_propagate(tmp_path):
    """Without `export`, the alias stays private to the file that wrote
    it — which is the previous behaviour, unchanged."""
    tree = _tree(
        tmp_path,
        {
            **ONE_LEVEL,
            "outer.om": """
                import "./inner.om" as inner
                export def tripled(n: Int) -> Int { return n * 3 }
            """,
        },
    )
    message = _refuse(tree / "main.om")
    assert "'inner' is not declared in './outer.om'" in message
    assert "tripled" in message, "the error should say what is there"


def test_a_second_level_of_re_export_is_refused(tmp_path):
    """`a.b.c.d` has no spelling, so declaring it would promise a
    reference the language cannot express."""
    tree = _tree(
        tmp_path,
        {
            "c.om": "export def deepest() -> Int { return 3 }",
            "b.om": """
                export import "./c.om" as c
                export def middle() -> Int { return 2 }
            """,
            "a.om": """
                export import "./b.om" as b
                export def top() -> Int { return 1 }
            """,
            "main.om": """
                import "./a.om" as a
                println(to_string(a.top()))
            """,
        },
    )
    message = _refuse(tree / "main.om")
    assert "re-exports a module" in message
    assert "at most two names past the alias" in message


def test_export_import_without_an_alias_is_refused(tmp_path):
    tree = _tree(
        tmp_path,
        {
            "inner.om": "export def f() -> Int { return 1 }",
            "main.om": """
                export import "./inner.om"
                println(to_string(f()))
            """,
        },
    )
    message = _refuse(tree / "main.om")
    assert "needs a name to export it under" in message


def test_a_re_exported_module_is_still_not_a_value(tmp_path):
    tree = _tree(
        tmp_path,
        {
            **ONE_LEVEL,
            "main.om": """
                import "./outer.om" as outer
                let m = outer.inner
                println("bound")
            """,
        },
    )
    message = _refuse(tree / "main.om")
    assert "is a module, not a value" in message
    assert "outer.inner.name" in message, "the error should say what to write"


def test_an_unknown_member_of_a_re_exported_module_names_it(tmp_path):
    tree = _tree(
        tmp_path,
        {
            **ONE_LEVEL,
            "main.om": """
                import "./outer.om" as outer
                println(to_string(outer.inner.missing(1)))
            """,
        },
    )
    message = _refuse(tree / "main.om")
    assert "'missing' is not declared in './inner.om'" in message
    assert "reached as 'outer.inner'" in message
    assert "doubled" in message


def test_flatten_erases_a_three_segment_reference(tmp_path):
    """Five tokens, not three. ADR #71's guard makes a wrong span a loud
    failure — "flattening produced a program that does not compile" —
    rather than a broken output file, which is how this was caught."""
    tree = _tree(
        tmp_path,
        {
            **ONE_LEVEL,
            "main.om": """
                import "./outer.om" as outer
                let a = outer.inner.doubled(2)
                let b = outer.inner . doubled(3)
                let c = outer.tripled(4)
                println(to_string(a) + " " + to_string(b) + " " + to_string(c))
            """,
        },
    )
    done = _omni(["flatten", str(tree / "main.om")])
    assert done.returncode == 0, done.stderr
    flat = tree / "flat.om"
    flat.write_text(done.stdout)

    # The prefixes are gone, and so is every import.
    assert "outer.inner" not in done.stdout
    assert "outer.tripled" not in done.stdout
    assert "doubled(2)" in done.stdout
    assert not any(
        line.startswith(("import ", "export import "))
        for line in done.stdout.splitlines()
    )
    # And it still means the same thing, through both runtimes.
    assert _run_file(flat).strip() == "4 6 12"
    assert _build_and_run(flat, tree / "flat").strip() == "4 6 12"


def test_whitespace_between_the_segments_is_one_edit(tmp_path):
    """`outer.inner . doubled` across a line break is the same span as
    `outer.inner.doubled`, because the rewrite walks the token stream
    rather than matching text."""
    tree = _tree(
        tmp_path,
        {
            **ONE_LEVEL,
            "main.om": """
                import "./outer.om" as outer
                let a = outer
                    .inner
                    .doubled(5)
                println(to_string(a))
            """,
        },
    )
    assert _run_file(tree / "main.om").strip() == "10"
    done = _omni(["flatten", str(tree / "main.om")])
    assert done.returncode == 0, done.stderr
    assert "outer" not in done.stdout.split("doubled")[0].split("let a =")[-1]


# -- std/os.om, the real caller ------------------------------------------


def test_os_path_is_reachable_through_os():
    assert two_runtimes.lines(
        """println(os.path.join("etc", "hosts"))
println(os.path.basename("/var/log/x.log"))
println(os.path.normalize("a//b/./c/../d"))
println(to_string(os.path.is_absolute("/x")))
""",
        prelude='import "std/os.om" as os\n\n',
    ) == ["etc/hosts", "x.log", "a/b/d", "true"]


def test_importing_path_directly_still_works():
    """The two-segment form is unchanged — and is how to reach `path`
    without pulling in `os`."""
    assert two_runtimes.lines(
        'println(path.join("a", "b"))\n',
        prelude='import "std/os/path.om" as path\n\n',
    ) == ["a/b"]


def test_the_join_builtin_and_path_join_coexist():
    """`std/os/path.om` exports `join`, which is also a builtin. Under
    `os.path.join` there is no shadowing at all, so both are reachable
    in one file."""
    assert two_runtimes.lines(
        """let parts: Array<String> = ["x", "y"]
println(join(parts, "-"))
println(os.path.join("x", "y"))
""",
        prelude='import "std/os.om" as os\n\n',
    ) == ["x-y", "x/y"]


# -- `None` as a type ----------------------------------------------------


def test_a_function_can_forward_write_files_own_result(tmp_path):
    """The wart this fixes. `write_file` answers `Result<None, String>`,
    which no Omni function could *declare* — so forwarding it meant
    unwrapping and rebuilding, as `std/os.om` had to before M49."""
    target = (tmp_path / "fwd.txt").as_posix()
    assert two_runtimes.lines(
        f"""def save(p: String, body: String) -> Result<None, String> {{
    return write_file(p, body)
}}
match save("{target}", "payload") {{
    case Ok(_written) => println("saved")
    case Err(e) => println("err " + e)
}}
match remove_file("{target}") {{
    case Ok(_x) => println("cleaned")
    case Err(e) => println("rm " + e)
}}
"""
    ) == ["saved", "cleaned"]


def test_an_explicit_void_return_type_means_what_no_annotation_means():
    """`-> None` and no annotation have to lower to the same thing. They
    did not: unannotated gave `void` while `-> None` gave the `i1` that
    `NoneType` uses as an enum payload, so a bare `return` compiled in
    one spelling and was refused in the other."""
    assert two_runtimes.lines(
        """def shout(text: String) -> None {
    println(text)
}
def guard(n: Int) -> None {
    if n < 0 { return }
    println("non-negative " + to_string(n))
}
shout("hello")
guard(1)
guard(-1)
println("done")
"""
    ) == ["hello", "non-negative 1", "done"]


def test_none_still_means_a_unit_payload_inside_a_type(tmp_path):
    """Only the *return* position collapses to void. Inside
    `Result<None, String>` it stays the one-bit unit, because an enum
    variant's arity cannot differ between the checker and the layout."""
    target = (tmp_path / "unit.txt").as_posix()
    assert two_runtimes.lines(
        f"""let r: Result<None, String> = write_file("{target}", "x")
println(to_string(is_ok(r)))
match remove_file("{target}") {{
    case Ok(_x) => println("cleaned")
    case Err(_e) => println("left behind")
}}
"""
    ) == ["true", "cleaned"]


@pytest.mark.parametrize("native", (False, True), ids=("interpreted", "native"))
def test_binding_nothing_is_refused_in_both_runtimes(native):
    """A binding needs a value, and `None` is the type of *no value*.

    `let x: None = f()` asks to store something that does not exist.
    Refused in the **checker**, so both runtimes agree rather than only
    the compiler objecting.
    """
    body = (
        'def f() -> None { println("side") }\n'
        "let x: None = f()\n"
        'println("bound")\n'
    )
    message = two_runtimes.output(body, native=native, expect_failure=True)
    assert "cannot be bound" in message, message


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known divergence, older than M49 and wider than it: the checker "
        "types an *unannotated* function's return as Any while the native "
        "backend treats it as void. So `def f() { return 5 }` then "
        "`let x = f()` yields 5 under `omni run` and 'cannot use a Int "
        "value where void is expected' from the compiler. Closing it means "
        "either inferring the return type from the `return` statements or "
        "requiring an annotation when a function returns a value -- a "
        "language decision, not a repair, and a strictness change for "
        "programs that only ever ran interpreted. Recorded as xfail so "
        "that fixing it reports here instead of being forgotten."
    ),
)
def test_an_unannotated_return_means_the_same_in_both_runtimes():
    """The property is that the two runtimes *agree*, so it is asserted
    as one comparison rather than parametrised — the interpreted half
    alone passes, which is exactly the divergence."""
    body = (
        "def f() { return 5 }\n"
        "let x = f()\n"
        "println(to_string(x))\n"
    )
    assert two_runtimes.lines(body) == ["5"]


def test_none_is_accepted_wherever_a_type_is_expected():
    """Not special-cased into the return position: it resolves like any
    other type name, so a container of it is legal if useless."""
    assert two_runtimes.lines(
        """let a: Array<None> = []
println(to_string(len(a)))
let o: Option<None> = none
println(to_string(is_none(o)))
"""
    ) == ["0", "true"]


# -- `None` as a value ---------------------------------------------------
#
# Spelling the type alone made it only *forwardable*: a function could
# declare `Result<None, String>` if it returned somebody else's, and not
# otherwise, because `Ok(None)` was "undefined variable 'None'". That is
# half a feature, so `None` is a value too -- the unit value of the unit
# type, as a builtin binding rather than a keyword, exactly like `none`
# and `args`.
#
# Making it writable turned two latent divergences into reachable ones,
# both of the same shape: the unit value's representation is an `i1`, so
# anything in the native backend that dispatched on the *LLVM* type saw
# a Bool. Each is tested here against the interpreter rather than
# against an expectation written by hand.


def test_a_unit_result_can_be_constructed_and_not_only_forwarded():
    """`Ok(None)`. Before this, `Result<None, String>` was reachable only
    by returning a result some builtin had already built."""
    assert two_runtimes.lines(
        """def check(n: Int) -> Result<None, String> {
    if n < 0 { return Err("negative") }
    return Ok(None)
}
match check(1) {
    case Ok(_x) => println("fine")
    case Err(e) => println("err " + e)
}
match check(-1) {
    case Ok(_x) => println("fine")
    case Err(e) => println("err " + e)
}
"""
    ) == ["fine", "err negative"]


def test_the_unit_value_prints_as_None_in_both_runtimes():
    """A divergence this made reachable: `println(None)` printed `nil`
    interpreted and `false` native.

    `false` because the unit value *is* an `i1`, so the backend's
    print path -- which dispatches on the LLVM type -- could not tell it
    from a Bool. `nil` because `values.repr_value` had its own word for
    it, which appeared nowhere else in the language. Both say `None`
    now: what the type prints, and what the `Any` box's `to_string`
    already emitted for its `None` tag.
    """
    assert two_runtimes.lines(
        """println(None)
println(to_string(None))
println("v=${None}")
let a: Any = None
println(a)
"""
    ) == ["None", "None", "v=None", "None"]


def test_the_unit_value_compares_equal_to_itself_in_both_runtimes():
    """The other divergence: `None == None` was `true` interpreted and
    *a compile error* native -- "'==' only supports Int operands so far"
    -- because `_is_int` says no to an `i1`.

    The same hole M45 closed for `Bool`, in the same place, missed
    because the type had no spelling to be compared with. It matters
    beyond the literal: comparing two `Result<None, String>`s
    structurally has to compare their payloads.
    """
    assert two_runtimes.lines(
        """println(to_string(None == None))
println(to_string(None != None))
"""
    ) == ["true", "false"]


@pytest.mark.parametrize("native", (False, True), ids=("interpreted", "native"))
def test_binding_the_unit_value_is_refused_without_an_annotation_too(native):
    """`let x: None = f()` was already refused. `let x = None` asks for
    the same impossible thing with the type inferred, so it is refused
    the same way -- otherwise the annotation would be the only thing
    standing between a program and a binding that holds nothing."""
    message = two_runtimes.output(
        'let x = None\nprintln("bound")\n',
        native=native,
        expect_failure=True,
    )
    assert "cannot be bound" in message, message


def test_the_unit_value_is_a_binding_and_so_can_be_shadowed():
    """A builtin binding, not a keyword -- resolved after the program's
    own names, like `args`. So a program that wants the name for
    something else gets it, in both runtimes, by the ordinary scoping
    rule rather than by a special case."""
    assert two_runtimes.lines(
        """let None = 5
println(to_string(None + 1))
"""
    ) == ["6"]


def test_the_unit_value_is_not_options_empty_variant():
    """`None` is the unit value; `none` is `Option`'s empty case. Two
    different types, distinguished by case, and the pair is tested
    together so that a future merge of the two names has to come here
    and say so."""
    assert two_runtimes.lines(
        """let o: Option<Int> = none
println(to_string(is_none(o)))
println(to_string(None == None))
match o {
    case Some(v) => println("some " + to_string(v))
    case none => println("empty")
}
"""
    ) == ["true", "true", "empty"]
