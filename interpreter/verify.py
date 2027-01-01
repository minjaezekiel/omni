#!/usr/bin/env python3
"""Every oracle this project holds a change to, over every program.

Run it:

    python3 verify.py                 # examples + stress programs
    python3 verify.py --quick         # skip the sanitizer passes
    python3 verify.py path/to/one.om  # just these

**This file exists because the oracles were real and were not run.** The
README has named them since Phase C, and in one sitting running them
found four defects that a green test suite had passed for months: every
class with `__init__` released uninitialized memory (a segfault under a
scribbling allocator), `compiler/bootstrap.sh` could not complete,
`benchmarks/run.py --check` aborted on its first program, and
`pip install -e .` failed outright. All four were documented, believed
in, and not executed. A documented oracle nothing runs is weaker than an
undocumented one that does, because it also buys false confidence.

So CI calls this, and so does a developer — the same entry point, so
"it passes on my machine" and "it passes in CI" mean the same thing.

The seven checks, and why each is not redundant with the others:

1. **Output against `omni run`.** stdout, stderr *and* exit status. The
   reference interpreter is a permanent oracle (ADR #1), not a bootstrap
   stage; it has found nearly every real bug here.
2. **Output with the optimiser off.** Phase D's invariant is that its
   passes are invisible except in the counters, so a difference between
   `optimize=True` and `optimize=False` localises a miscompile to a pass
   in one command.
3. **`alloc == free`**, from the program's own instrumented counter.
   Needs no external tool, so it works on every platform.
4. **Instrumented stdout == plain stdout.** The measurement must not
   change the thing measured.
5. **A leak detector**: `leaks --atExit` on macOS, LeakSanitizer on
   Linux. Sees allocations below the IR that the counter cannot.
6. **AddressSanitizer.** Catches the *opposite* failure from 3 and 5 —
   memory freed or read too early, which a leak oracle is blind to by
   construction. This is what found the `__init__` bug.
7. **A scribbling allocator.** Fills fresh and freed blocks, with no
   instrumentation of the program at all, so it runs against the same
   object file an ordinary `omni build` produces. It is what turned
   "ASan says something" into "this program segfaults".

**6 and 7 are both here on purpose.** llvmlite exposes no
AddressSanitizer pass, so Omni's generated code cannot be
ASan-*instrumented* — linking only interposes the heap API. That catches
an invalid free or a release of a fill pattern and *not*
`detect_stack_use_after_return`, so ASan is not the oracle for a
stack-promotion escape bug. The scribbling allocator needs no
instrumentation and so is not limited that way.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

IS_MACOS = platform.system() == "Darwin"
#: No LeakSanitizer and no scribbling allocator there, and the bundled
#: linker carries no AddressSanitizer. Reported as not run, never as ok.
IS_WINDOWS = platform.system() == "Windows"

#: macOS: fill fresh blocks (`MallocPreScribble`) and freed ones
#: (`MallocScribble`). **`MallocNanoZone=0` is load-bearing** — the nano
#: zone serves small allocations and ignores both flags, so without it
#: the `__init__` bug did not reproduce.
SCRIBBLE_MACOS = {
    "MallocNanoZone": "0",
    "MallocPreScribble": "1",
    "MallocScribble": "1",
}
#: glibc's exact analogue, from `mallopt(3)`: allocated memory is
#: initialised to the complement of this byte and freed memory is set to
#: it. 165 (0xA5) is arbitrary but non-zero, which is the whole point —
#: a zero fill is what let the `__init__` bug hide.
SCRIBBLE_LINUX = {"MALLOC_PERTURB_": "165"}


def scribble_env() -> dict:
    return dict(SCRIBBLE_MACOS if IS_MACOS else SCRIBBLE_LINUX)


class Failure(Exception):
    pass


def _compile(path: Path, *, instrument: bool = False, optimize: bool = True) -> bytes:
    from omnilang.cli import _parse, _read_source
    from omnilang.llvm_codegen import compile_to_object

    source = _read_source(str(path))
    program = _parse(source, path)[0]
    return compile_to_object(
        program, module_name=path.stem, instrument=instrument, optimize=optimize
    )


def _link(path: Path, obj: bytes, *, asan: bool = False) -> str:
    from omnilang.cli import _parse, _read_source
    from omnilang.ffi import link_flags
    from omnilang.linker import executable_path, link

    program = _parse(_read_source(str(path)), path)[0]
    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(obj)
        object_path = f.name
    binary = executable_path(object_path.replace(".o", "_bin"))
    flags = ["-fsanitize=address", "-g"] if asan else []
    result = link(object_path, binary, [*flags, *link_flags(program)])
    os.unlink(object_path)
    if result.returncode != 0:
        raise Failure(f"link failed: {result.stderr[:400]}")
    return binary


def _run(binary: str, env: dict | None = None):
    environment = dict(os.environ)
    environment.update(env or {})
    # Omni's own programs are small; a hang is a bug, not a slow test.
    return subprocess.run(
        [binary], capture_output=True, encoding="utf-8", env=environment, timeout=300
    )


def _streams(result) -> tuple:
    return (result.stdout, result.stderr, result.returncode)


def _stats(stderr: str) -> dict:
    for line in stderr.splitlines():
        if line.startswith("[omni-stats]"):
            return {
                key: int(value)
                for key, _, value in (
                    entry.partition("=")
                    for entry in line.removeprefix("[omni-stats] ").split()
                )
            }
    return {}


def check(path: Path, quick: bool = False) -> dict[str, str]:
    results: dict[str, str] = {}
    binaries: list[str] = []
    try:
        # -- 1 and 2: output, three ways ---------------------------------
        native = _link(path, _compile(path))
        binaries.append(native)
        got = _run(native)

        unoptimised = _link(path, _compile(path, optimize=False))
        binaries.append(unoptimised)
        results["opt == no-opt"] = (
            "ok" if _streams(got) == _streams(_run(unoptimised)) else "DIFFER"
        )

        # `--interpret`, explicitly and not by default: plain `omni run`
        # compiles now, so without this flag both sides of this
        # comparison would be the native backend, every program would
        # agree with itself, and the oracle would report "ok" forever
        # while checking nothing. `cli.run_backend` is unit-tested for
        # the same reason.
        interpreted = subprocess.run(
            [sys.executable, "-m", "omnilang.cli", "run", "--interpret", str(path)],
            capture_output=True,
            encoding="utf-8",
            cwd=str(HERE),
            timeout=1800,
        )
        results["vs omni run"] = (
            "ok"
            if _streams(got) == _streams(interpreted)
            else f"DIFFER native={got.stdout[-60:]!r}/{got.returncode} "
            f"interp={interpreted.stdout[-60:]!r}/{interpreted.returncode}"
        )

        # -- 3 and 4: the program counts itself --------------------------
        instrumented = _link(path, _compile(path, instrument=True))
        binaries.append(instrumented)
        measured = _run(instrumented)
        results["instrumented stdout"] = (
            "ok" if measured.stdout == got.stdout else "DIFFER"
        )
        stats = _stats(measured.stderr)
        if not stats:
            # `exit()` bypasses the report, which is fine and is why this
            # is a note rather than a failure.
            results["alloc == free"] = "n/a (exits before reporting)"
        elif stats.get("panicked"):
            abandoned = stats["alloc"] - stats["free"]
            results["alloc == free"] = f"n/a (panicked, abandoned {abandoned})"
        else:
            live = stats["alloc"] - stats["free"]
            results["alloc == free"] = "ok" if live == 0 else f"{live} STILL LIVE"

        # -- 7: the allocator, made hostile ------------------------------
        if IS_WINDOWS:
            results["scribble, leaks, asan"] = "n/a (not available on Windows)"
            return results
        scribbled = _run(native, scribble_env())
        results["scribbling allocator"] = (
            "ok"
            if _streams(scribbled) == _streams(got)
            else f"DIFFER rc={scribbled.returncode} (was {got.returncode})"
        )

        if quick:
            return results

        # -- 5: a leak detector ------------------------------------------
        if IS_MACOS:
            report = subprocess.run(
                ["leaks", "--atExit", "--", native], capture_output=True, text=True
            )
            match = re.search(r"(\d+) leaks for (\d+) total leaked bytes", report.stdout)
            results["leaks"] = (
                "ok" if match and match.group(2) == "0" else f"LEAKED {match.group(2) if match else '?'}"
            )

        # -- 6: AddressSanitizer (and LSan, on Linux) --------------------
        sanitised = _link(path, _compile(path), asan=True)
        binaries.append(sanitised)
        # Apple's bundled ASan runtime refuses `detect_leaks=1` on
        # x86_64 macOS, which is why `leaks` is the macOS leak oracle and
        # LSan runs here instead (docs/references.md §6.4, and the
        # roadmap's D11 item asking for exactly this).
        options = "detect_leaks=1" if not IS_MACOS else "detect_leaks=0"
        sanitised_run = _run(sanitised, {"ASAN_OPTIONS": f"{options}:abort_on_error=0"})
        complaints = [
            line
            for line in sanitised_run.stderr.splitlines()
            if "AddressSanitizer" in line or "LeakSanitizer" in line
        ]
        if complaints:
            results["asan"] = f"ASAN: {complaints[0][:120]}"
        elif sanitised_run.stdout != got.stdout:
            results["asan"] = "stdout DIFFER under asan"
        else:
            results["asan"] = "ok"
        return results
    finally:
        for binary in binaries:
            try:
                os.unlink(binary)
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", help="programs to check (default: the corpus)")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="skip the sanitizer passes — for a fast local loop, not for CI",
    )
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    args = parser.parse_args()

    if args.paths:
        paths = [Path(p).resolve() for p in args.paths]
    else:
        paths = sorted(
            list((REPO / "examples").glob("*.om")) + list((HERE / "stress").glob("*.om")),
            key=lambda p: p.name,
        )

    print(f"verifying {len(paths)} programs on {platform.system()}", flush=True)
    failures = 0
    notes = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(check, path, args.quick): path for path in paths}
        for future in concurrent.futures.as_completed(futures):
            path = futures[future]
            try:
                results = future.result()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {path.name}: {type(exc).__name__}: {exc}", flush=True)
                continue
            bad = {k: v for k, v in results.items() if not v.startswith(("ok", "n/a"))}
            aside = {k: v for k, v in results.items() if v.startswith("n/a")}
            if bad:
                failures += 1
                print(f"  FAIL {path.name}", flush=True)
                for key, value in bad.items():
                    print(f"       {key}: {value}", flush=True)
            else:
                notes += len(aside)
                suffix = f"   [{'; '.join(f'{k}: {v}' for k, v in aside.items())}]" if aside else ""
                print(f"  ok   {path.name}{suffix}", flush=True)

    print()
    if failures:
        print(f"{failures} of {len(paths)} programs FAILED")
        return 1
    print(f"all {len(paths)} programs pass every oracle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
