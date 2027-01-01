#!/usr/bin/env python3
"""Cross-language benchmarks: Omni against Rust, Go and C++.

**Correctness is the gate.** Every implementation must print exactly the
same bytes before anything is timed. A benchmark whose implementations
compute different things measures nothing, and the easiest way to win a
language benchmark is to accidentally do less work.

**Optimisation levels are reported, not chosen.** Omni's native backend
runs LLVM's pipeline at `speed_level=0` (`llvm_codegen._PIPELINE_SPEED_LEVEL`
— deliberate, ADR #36: the pipeline exists so `async` coroutines get
split, and is a near-no-op otherwise). So `omni build` emits
unoptimised code today. Timing that against `rustc -O` would be
comparing -O0 to -O2 and calling it a language difference. Both ends are
measured for every language that has them, so the comparison is between
like and like and the gap that is Omni's *optimiser* is visible
separately from the gap that is Omni's *code generation*.

Usage:
    python3 run.py                 # build, verify, measure, print
    python3 run.py --runs 15       # more samples
    python3 run.py --only sieve    # one program
    python3 run.py --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROGRAMS = HERE / "programs"
BUILD = HERE / "build"
INTERPRETER = HERE.parents[1]

#: Each target is (label, language, how to build, how to run).
#: `opt` says whether the toolchain was asked to optimise, so the table
#: can be read without knowing each compiler's defaults.
TARGETS = [
    # `omni` is the shipped default, whatever that is — no override. The
    # default is LLVM's level 2 as of ADR #65; it was 0 for most of the
    # project's life, because raising it miscompiled working programs
    # until the module started declaring a target data layout.
    ("omni", "Omni", True),
    ("omni-O0", "Omni", False),
    ("rust-O0", "Rust", False),
    ("cpp-O0", "C++", False),
    ("go", "Go", True),
    ("rust-O3", "Rust", True),
    ("cpp-O2", "C++", True),
]

#: `startup` is first and is not a workload: it prints a constant, so it
#: measures process startup alone. Every other number includes it, and a
#: language's runtime initialisation is a real cost a user pays — but
#: reading a 40 ms result without knowing 8 ms of it was startup would
#: overstate how close the languages are.
#: `owned` stores the same 500,000 objects as `rc_escape` but as *owned
#: values* in one buffer rather than as separately-allocated
#: reference-counted objects. It had no `.om` counterpart until ADR #66
#: made a plain `class` a value type; `owned.om` is now `rc_escape.om`
#: with the word `ref` deleted, and the gap between the two is the cost
#: of reference semantics measured against the otherwise identical
#: program.
#:
#: Which is also why `rc_escape.om` and `rc_churn.om` say `ref class`
#: and not `class`. They were written before the split, so ADR #66
#: silently turned both into value-type benchmarks — `rc_escape` went
#: from 500,001 allocations to 1 and `rc_churn` from 6,000,000 to 0,
#: with no change to either program's output. See README section 5.
BENCHMARKS = [
    "startup", "fib", "sieve", "matrix", "rc_churn", "rc_escape",
    "word_frequency", "owned",
]


def _run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


#: The source extension each target compiles.
_EXTENSION = {"omni": ".om", "rust": ".rs", "cpp": ".cpp", "go": ".go"}


def build(name: str, target: str) -> "Path | None":
    """Compile one program for one target.

    None when the toolchain is absent, or when this benchmark has no
    implementation in that language.
    """
    language = target.split("-")[0]
    if not (PROGRAMS / f"{name}{_EXTENSION[language]}").exists():
        return None
    BUILD.mkdir(exist_ok=True)
    out = BUILD / f"{name}.{target}"
    if target.startswith("omni"):
        source = PROGRAMS / f"{name}.om"
        env = dict(os.environ)
        # `omni` inherits the shipped default so the headline row is what
        # a user actually gets; `omni-O0` pins level 0 so the before/after
        # of enabling the optimiser stays visible in the same run.
        env.pop("OMNI_PIPELINE_SPEED_LEVEL", None)
        if target == "omni-O0":
            env["OMNI_PIPELINE_SPEED_LEVEL"] = "0"
        result = _run(
            [sys.executable, "-m", "omnilang.cli", "build", str(source), "-o", str(out)],
            cwd=str(INTERPRETER),
            env=env,
        )
    elif target.startswith("rust"):
        if not shutil.which("rustc"):
            return None
        level = "0" if target.endswith("O0") else "3"
        result = _run(
            ["rustc", "-C", f"opt-level={level}", "-C", "debuginfo=0",
             str(PROGRAMS / f"{name}.rs"), "-o", str(out)]
        )
    elif target.startswith("cpp"):
        level = "-O0" if target.endswith("O0") else "-O2"
        result = _run(
            ["clang++", "-std=c++17", level, str(PROGRAMS / f"{name}.cpp"), "-o", str(out)]
        )
    elif target == "go":
        if not shutil.which("go"):
            return None
        env = dict(os.environ, GOCACHE=str(BUILD / "gocache"), GOFLAGS="")
        result = _run(
            ["go", "build", "-o", str(out), str(PROGRAMS / f"{name}.go")], env=env
        )
    else:  # pragma: no cover - the table above is the whole set
        raise SystemExit(f"unknown target {target}")
    if result.returncode != 0:
        print(f"  build FAILED {name}/{target}:\n{result.stderr[:900]}", file=sys.stderr)
        return None
    return out


def measure(binary: Path, runs: int) -> dict:
    """Wall time of the whole process, `runs` times.

    Process time, not in-program instrumentation: it is the number a user
    experiences, it needs no cooperation from the language, and it is the
    only thing all four can report identically. Startup is part of it,
    which is why `--baseline` exists and why the workloads are sized so
    that startup is a small fraction of each.
    """
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        completed = subprocess.run([str(binary)], capture_output=True, text=True)
        samples.append(time.perf_counter() - start)
        if completed.returncode != 0:
            return {"error": completed.stderr[:300] or f"exit {completed.returncode}"}
    return {
        "median": statistics.median(samples),
        "min": min(samples),
        "max": max(samples),
        "stdev": statistics.stdev(samples) if len(samples) > 1 else 0.0,
        "peak_rss_kb": peak_rss_kb(binary),
        "output": completed.stdout,
    }


def peak_rss_kb(binary: Path) -> "int | None":
    """High-water resident set, from `/usr/bin/time`.

    Half of what a systems language is judged on. A garbage collector
    trades memory for time and a reference count does not, so a timing
    table alone would flatter whichever strategy happens to suit the
    benchmark.
    """
    result = _run(["/usr/bin/time", "-l", str(binary)])
    for line in result.stderr.splitlines():
        if "maximum resident set size" in line:
            return int(line.split()[0]) // 1024  # macOS reports bytes
    for line in result.stderr.splitlines():  # GNU time -v, for Linux
        if "Maximum resident set size" in line:
            return int(line.split()[-1])
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--only", action="append", help="benchmark name; repeatable")
    parser.add_argument("--json", help="also write the raw numbers here")
    args = parser.parse_args()

    names = args.only or BENCHMARKS
    report: dict = {"machine": platform_note(), "runs": args.runs, "benchmarks": {}}

    for name in names:
        print(f"\n== {name} ==")
        binaries = {}
        for target, _language, _opt in TARGETS:
            built = build(name, target)
            if built is not None:
                binaries[target] = built

        # -- the gate: identical output, or no numbers at all --
        outputs = {}
        for target, binary in binaries.items():
            completed = _run([str(binary)])
            outputs[target] = completed.stdout
        distinct = set(outputs.values())
        if not binaries:
            print("  no implementations built — skipped")
            continue
        if len(distinct) != 1:
            print("  OUTPUT MISMATCH — not timing this benchmark:")
            for target, text in sorted(outputs.items()):
                print(f"    {target:10} {text!r}")
            report["benchmarks"][name] = {"error": "output mismatch", "outputs": outputs}
            continue
        print(f"  all {len(binaries)} implementations print {next(iter(distinct)).strip()!r}")

        results = {}
        for target, binary in binaries.items():
            results[target] = measure(binary, args.runs)
            seconds = results[target].get("median")
            if seconds is not None:
                print(f"  {target:10} {seconds * 1000:9.2f} ms")
        report["benchmarks"][name] = results

    print_table(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nwrote {args.json}")
    return 0


def _grid(report: dict, targets, value, fmt: str) -> None:
    header = f"{'benchmark':16}" + "".join(f"{t:>12}" for t in targets)
    print(header)
    print("-" * len(header))
    for name, results in report["benchmarks"].items():
        if "error" in results:
            print(f"{name:16}{'(mismatch)':>12}")
            continue
        row = f"{name:16}"
        for target in targets:
            entry = results.get(target)
            if entry is None or "median" not in entry:
                row += f"{'-':>12}"
            else:
                row += fmt.format(value(entry))
        print(row)


def platform_note() -> dict:
    def ask(cmd):
        result = _run(cmd)
        return result.stdout.strip() if result.returncode == 0 else "?"

    return {
        "cpu": ask(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "os": ask(["sw_vers", "-productVersion"]),
        "rustc": ask(["rustc", "--version"]),
        "go": ask(["go", "version"]),
        "clang": _run(["clang++", "--version"]).stdout.splitlines()[0]
        if shutil.which("clang++")
        else "?",
    }


def print_table(report: dict) -> None:
    targets = [t for t, _l, _o in TARGETS]
    # **Minimum, not mean or median.** These are CPU-bound, deterministic
    # programs: every run computes the same thing, so the differences
    # between runs are interference from the rest of the machine and can
    # only ever make a run slower. The fastest observed run is therefore
    # the closest estimate of what the program actually costs. The median
    # is printed too, and the spread between them is the honest measure
    # of how noisy this machine was.
    header = f"{'benchmark':16}" + "".join(f"{t:>12}" for t in targets)
    print("\n\n== fastest run, ms (the headline: least machine interference) ==\n")
    _grid(report, targets, lambda e: e["min"] * 1000, "{:>12.2f}")
    print("\n== median run, ms ==\n")
    _grid(report, targets, lambda e: e["median"] * 1000, "{:>12.2f}")

    print("\n== peak resident set, MB ==\n")
    print(header)
    print("-" * len(header))
    for name, results in report["benchmarks"].items():
        if "error" in results:
            continue
        row = f"{name:16}"
        for target in targets:
            entry = results.get(target)
            kb = entry.get("peak_rss_kb") if entry else None
            row += f"{'-':>12}" if not kb else f"{kb / 1024:>12.1f}"
        print(row)

    print("\n== relative to Omni, on fastest runs (lower means faster) ==\n")
    print(header)
    print("-" * len(header))
    for name, results in report["benchmarks"].items():
        if "error" in results or "omni" not in results:
            continue
        base = results["omni"].get("min")
        if not base:
            continue
        row = f"{name:16}"
        for target in targets:
            entry = results.get(target)
            if entry is None or "min" not in entry:
                row += f"{'-':>12}"
            else:
                row += f"{entry['min'] / base:>11.2f}x"
        print(row)


if __name__ == "__main__":
    raise SystemExit(main())
