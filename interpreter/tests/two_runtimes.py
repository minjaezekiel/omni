"""One runner for every test that drives both of Omni's runtimes.

The two runtimes are each other's oracle (ADR #1), so a great many
tests want the same thing: compile a small driver, run it both ways, and
compare. That had been written out five times — once per module test
file — and the copies had **already drifted**: the file-I/O one passed
`input=""` to the subprocess and the JSON one did not, so the latter's
children inherited the test runner's stdin. That is the same defect that
made `_live_objects` hang on a stdin program, sitting latent in one copy
because it was fixed in another.

Five copies of a rule is five chances for one to be wrong, and the one
that is wrong is the one nobody looked at. Hence one copy.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
INTERPRETER = ROOT / "interpreter"

#: Parametrise a test over both runtimes.
RUNTIMES = pytest.mark.parametrize(
    "native", (False, True), ids=("interpreted", "native")
)


def output(
    source: str,
    *,
    native: bool,
    stdin: str = "",
    prelude: str = "",
    expect_failure: bool = False,
) -> str:
    """`source`'s stdout, through one runtime.

    `stdin` is **always** passed, even when empty: without it the child
    inherits the test runner's stdin and a program that reads blocks
    forever, which is a hang rather than a failure and so is invisible
    until a suite times out.
    """
    program = f"{prelude}{source}" if prelude else source
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "driver.om"
        path.write_text(program)
        from omnilang.cli import main as omni_main

        if native:
            binary = pathlib.Path(tmp) / "driver"
            if expect_failure:
                # Out of process, so the diagnostic can be *read*. The
                # in-process build writes to the test runner's own
                # stderr, which made `expect_failure` return an empty
                # string and every assertion about the message vacuous
                # -- a test that could not fail.
                built = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import sys; from omnilang.cli import main; "
                        "sys.exit(main(sys.argv[1:]))",
                        "build",
                        str(path),
                        "-o",
                        str(binary),
                    ],
                    capture_output=True,
                    text=True,
                    input="",
                    cwd=str(INTERPRETER),
                )
                assert built.returncode != 0, (
                    f"expected a compile failure:\n{program}"
                )
                return built.stderr
            code = omni_main(["build", str(path), "-o", str(binary)])
            assert code == 0, program
            done = subprocess.run(
                [str(binary)], capture_output=True, text=True, input=stdin
            )
        else:
            # `--interpret` is load-bearing: `omni run` compiles now, so
            # without it `both()` below would run the native backend on
            # both sides and assert it agrees with itself. See
            # `cli.run_backend`, and the assertion under it.
            interpreted_argv = [
                sys.executable,
                "-c",
                "import sys; from omnilang.cli import main; "
                "sys.exit(main(sys.argv[1:]))",
                "run",
                "--interpret",
                str(path),
            ]
            from omnilang.cli import run_backend

            assert "--interpret" in interpreted_argv
            assert run_backend(True, False, False) == "interpreter"
            done = subprocess.run(
                interpreted_argv,
                capture_output=True,
                text=True,
                input=stdin,
                cwd=str(INTERPRETER),
            )
        if expect_failure:
            assert done.returncode != 0, f"expected a failure:\n{program}"
            return done.stderr
        assert done.returncode == 0, done.stderr
        return done.stdout


def both(source: str, *, stdin: str = "", prelude: str = "") -> str:
    """`source`'s stdout, asserted identical in both runtimes.

    Returning one string rather than taking a `native` parameter is the
    point: a difference *between* the runtimes is a language bug, so
    comparing them is the assertion rather than a parametrised
    repetition of the same assertion twice.
    """
    interpreted = output(source, native=False, stdin=stdin, prelude=prelude)
    native = output(source, native=True, stdin=stdin, prelude=prelude)
    assert interpreted == native, (
        "the runtimes disagree:\n"
        f"  omni run: {interpreted!r}\n"
        f"  native:   {native!r}"
    )
    return interpreted


def lines(source: str, *, stdin: str = "", prelude: str = "") -> list[str]:
    """`both(...)` split into lines, which is what most callers want."""
    return both(source, stdin=stdin, prelude=prelude).splitlines()
