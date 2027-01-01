"""Omni benchmark runner (Phase D, D1).

Correctness in this project is verified rigorously — byte-identical
output against `omni run`, AddressSanitizer, `leaks`. Performance, until
now, was not measured at all, which made "as fast as Rust" an
unfalsifiable claim. This runner exists so every later optimisation
milestone (see docs/roadmap.md's Phase D) has a number to move rather
than an assertion to repeat.

What it records per program:

- **wall time** — median of several runs of the native binary
- **peak RSS** — high-water resident set, via `/usr/bin/time`
- **allocations** — dynamic count of `omni.alloc` calls
- **retains / releases** — dynamic reference-count traffic
- **rc_per_alloc** — the headline number for D3 (reference-count
  elision). Perceus and Lobster both exist to drive this toward zero.
- **bounds checks executed** — the headline number for D9 (ABCD)
- **static call sites** — how many retain/release/alloc sites the
  compiler *emitted*, as opposed to how many ran. Elision moves the
  static number; better code layout moves only the dynamic one.

The dynamic counters come from `compile_to_object(..., instrument=True)`,
which is off for every ordinary build. The instrumented binary reports
on stderr, so its stdout still diffs byte-for-byte against `omni run` —
and the runner checks exactly that, so a benchmark can never silently
drift away from being a correct program.

Usage:

    cd interpreter && python3 benchmarks/run.py            # run + print
    cd interpreter && python3 benchmarks/run.py --check    # also diff vs `omni run`
    cd interpreter && python3 benchmarks/run.py --save     # also rewrite baseline.json
    cd interpreter && python3 benchmarks/run.py --compare  # diff against baseline.json
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from omnilang.ffi import runtime_link_flags  # noqa: E402
from omnilang.infer import TypeChecker  # noqa: E402
from omnilang.linker import link  # noqa: E402
from omnilang.llvm_codegen import compile_to_object  # noqa: E402
from omnilang.llvm_from_ir import compile_typed_program  # noqa: E402
from omnilang.parser import parse  # noqa: E402

BENCHMARKS_DIR = Path(__file__).resolve().parent
PROGRAMS_DIR = BENCHMARKS_DIR / "programs"
BASELINE_PATH = BENCHMARKS_DIR / "baseline.json"

RUNS = 5
STAT_PATTERN = re.compile(r"\[omni-stats\](.*)")


def _link(object_bytes: bytes, out_path: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".o", delete=False) as f:
        f.write(object_bytes)
        object_path = Path(f.name)
    try:
        result = link(str(object_path), str(out_path), runtime_link_flags())
        if result.returncode != 0:
            raise RuntimeError(f"link failed: {result.stderr}")
    finally:
        object_path.unlink(missing_ok=True)


def _static_counts(source: str) -> dict[str, int]:
    """How many retain/release/alloc *call sites* the compiler emitted.

    Distinct from the dynamic counts: eliding a retain removes a call
    site, whereas hoisting one out of a loop only reduces how often it
    runs. Tracking both tells you which kind of win a change actually
    was.
    """
    # Through OmniIR — the path `compile_to_object` takes, so the static
    # counts describe the same binary the dynamic counts were measured
    # on. Until D2d's cleanup this read the AST tree walk, a backend that
    # had already stopped shipping, so the two halves of this table were
    # measuring two different compilers.
    typed = TypeChecker().check_program(parse(source), {}, "")
    ir_text = str(compile_typed_program(typed))
    return {
        "static_retain_sites": ir_text.count('call void @"omni.retain"'),
        "static_release_sites": ir_text.count('call void @"omni.release"'),
        "static_alloc_sites": ir_text.count('call i8* @"omni.alloc"'),
    }


_RSS_PATTERN = re.compile(r"(\d+)\s+maximum resident set size|Maximum resident set size[^:]*:\s*(\d+)")


def _run_once(binary: Path) -> tuple[str, str, float, int]:
    """Runs the binary once, returning (stdout, stderr, seconds, peak RSS
    in bytes).

    Peak RSS comes from `/usr/bin/time`, not `resource.getrusage`:
    `ru_maxrss` for RUSAGE_CHILDREN is a high-water mark across *every*
    child this process has ever spawned, so it only ever rises and a
    per-run delta reads as zero once the first run has set it.
    """
    command = [str(binary)]
    time_flag = "-l" if sys.platform == "darwin" else "-v"
    if Path("/usr/bin/time").exists():
        command = ["/usr/bin/time", time_flag, str(binary)]

    start = time.perf_counter()
    result = subprocess.run(command, capture_output=True, text=True)
    elapsed = time.perf_counter() - start
    if result.returncode != 0:
        raise RuntimeError(f"{binary.name} exited {result.returncode}: {result.stderr[:400]}")

    peak_bytes = 0
    match = _RSS_PATTERN.search(result.stderr)
    if match is not None:
        # macOS reports bytes, GNU time reports kilobytes.
        peak_bytes = int(match.group(1)) if match.group(1) else int(match.group(2)) * 1024
    return result.stdout, result.stderr, elapsed, peak_bytes


def _parse_stats(stderr: str) -> dict[str, int]:
    match = STAT_PATTERN.search(stderr)
    if match is None:
        raise RuntimeError(f"instrumented binary printed no stats line; stderr was: {stderr[:400]}")
    stats: dict[str, int] = {}
    for field in match.group(1).split():
        name, _, value = field.partition("=")
        stats[name] = int(value)
    return stats


SCALE_PATTERN = re.compile(r"^let SCALE = \d+$", re.MULTILINE)
CHECK_SCALE = 3


def _scaled_down(source: str) -> str:
    """The same program with its workload shrunk to `CHECK_SCALE`.

    Every benchmark derives its loop bounds from one top-level
    `let SCALE = N` line, so the correctness cross-check can run the
    *identical logic* at a size the reference interpreter can actually
    finish. Without this the check is theoretically sound and
    practically never run: the interpreter needs many minutes for
    workloads the native binary finishes in milliseconds, and a check
    nobody runs verifies nothing.
    """
    scaled, count = SCALE_PATTERN.subn(f"let SCALE = {CHECK_SCALE}", source, count=1)
    if count != 1:
        raise RuntimeError("benchmark has no `let SCALE = N` line to scale down")
    return scaled


def _interpreter_output(source: str) -> str:
    with tempfile.NamedTemporaryFile(suffix=".om", mode="w", delete=False) as f:
        f.write(source)
        source_path = Path(f.name)
    try:
        result = subprocess.run(
            # `--interpret`: this function's whole job is the
            # tree-walker's answer, to check the compiled benchmark
            # against. Plain `omni run` compiles now, which would make
            # this compare the native backend with itself.
            [sys.executable, "-m", "omnilang.cli", "run", "--interpret", str(source_path)],
            capture_output=True,
            text=True,
            cwd=str(BENCHMARKS_DIR.parent),
            timeout=600,
        )
        if result.returncode != 0:
            raise RuntimeError(f"`omni run` failed: {result.stderr[:400]}")
        return result.stdout
    finally:
        source_path.unlink(missing_ok=True)


def measure(path: Path, check_against_interpreter: bool) -> dict:
    source = path.read_text()

    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / f"{path.stem}"
        instrumented = Path(tmp) / f"{path.stem}.instrumented"
        _link(compile_to_object(parse(source), module_name=path.stem), plain)
        _link(
            compile_to_object(parse(source), module_name=path.stem, instrument=True),
            instrumented,
        )

        stdout, _, _, _ = _run_once(plain)
        instrumented_stdout, instrumented_stderr, _, _ = _run_once(instrumented)

        # Instrumentation reports on stderr precisely so this holds.
        if instrumented_stdout != stdout:
            raise RuntimeError(f"{path.name}: instrumentation changed stdout")

        if check_against_interpreter and not SCALE_PATTERN.search(source):
            # **`string_scan.om` has no `SCALE` line on purpose** — its
            # *size* is the point, and the README records that it was
            # verified by scaling its input down by hand instead. Raising
            # here aborted the whole run, so `--check` never finished on
            # this suite and the one command the README tells you to run
            # when adding a benchmark had never completed. Say so and
            # carry on: a check that cannot run on one program is not a
            # reason to skip it on the other seven.
            print(f"  {path.name}: skipping --check (no `let SCALE = N`; see README)")
        elif check_against_interpreter:
            # Compared at reduced scale, and *both* sides are built from
            # the reduced source — so this compares backends, not loop
            # counts.
            reduced = _scaled_down(source)
            reduced_binary = Path(tmp) / f"{path.stem}.reduced"
            _link(compile_to_object(parse(reduced), module_name=path.stem), reduced_binary)
            native_reduced, _, _, _ = _run_once(reduced_binary)
            expected = _interpreter_output(reduced)
            if native_reduced != expected:
                raise RuntimeError(
                    f"{path.name}: native output differs from `omni run` at "
                    f"SCALE={CHECK_SCALE} — the benchmark is not a correct program.\n"
                    f"  native: {native_reduced!r}\n  omni run: {expected!r}"
                )

        timings: list[float] = []
        peaks: list[int] = []
        for _ in range(RUNS):
            _, _, elapsed, peak = _run_once(plain)
            timings.append(elapsed)
            peaks.append(peak)

    stats = _parse_stats(instrumented_stderr)
    allocations = stats.get("alloc", 0)
    rc_ops = stats.get("retain", 0) + stats.get("release", 0)

    return {
        "name": path.stem,
        "seconds": round(statistics.median(timings), 6),
        "peak_rss_kb": max(peaks) // 1024,
        "allocations": allocations,
        "retains": stats.get("retain", 0),
        "releases": stats.get("release", 0),
        "rc_ops": rc_ops,
        "rc_per_alloc": round(rc_ops / allocations, 3) if allocations else 0.0,
        "bounds_checks": stats.get("boundscheck", 0),
        **_static_counts(source),
    }


def _format_table(rows: list[dict]) -> str:
    headers = [
        ("name", "benchmark", 16),
        ("seconds", "sec", 9),
        ("peak_rss_kb", "rss KB", 8),
        ("allocations", "allocs", 10),
        ("rc_ops", "rc ops", 11),
        ("rc_per_alloc", "rc/alloc", 9),
        ("bounds_checks", "bounds", 11),
        ("static_retain_sites", "ret sites", 10),
    ]
    lines = ["  ".join(title.rjust(width) if key != "name" else title.ljust(width)
                       for key, title, width in headers)]
    lines.append("  ".join("-" * width for _, _, width in headers))
    for row in rows:
        cells = []
        for key, _, width in headers:
            value = row[key]
            text = f"{value:,}" if isinstance(value, int) else str(value)
            cells.append(text.ljust(width) if key == "name" else text.rjust(width))
        lines.append("  ".join(cells))
    return "\n".join(lines)


def _compare(rows: list[dict], baseline: dict) -> int:
    previous = {row["name"]: row for row in baseline["benchmarks"]}
    regressions = 0
    print()
    print("change vs baseline (negative is better):")
    for row in rows:
        before = previous.get(row["name"])
        if before is None:
            print(f"  {row['name']:<16} new benchmark, no baseline")
            continue
        for key in ("seconds", "rc_ops", "allocations", "bounds_checks", "peak_rss_kb"):
            old, new = before[key], row[key]
            if not old:
                continue
            delta = (new - old) / old * 100
            if abs(delta) < 3:
                continue
            marker = ""
            # Wall time and RSS are noisy; counters are exact, so a rise
            # in one of those is a real regression rather than jitter.
            if delta > 0 and key in ("rc_ops", "allocations", "bounds_checks"):
                marker = "  REGRESSION"
                regressions += 1
            print(f"  {row['name']:<16} {key:<14} {old:>12,} -> {new:>12,}  {delta:+6.1f}%{marker}")
    return regressions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="rewrite baseline.json")
    parser.add_argument("--compare", action="store_true", help="diff against baseline.json")
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "cross-check every benchmark against `omni run` at reduced "
            "scale (see `_scaled_down`). Run it whenever a benchmark "
            "program is added or edited."
        ),
    )
    args = parser.parse_args()

    rows = []
    for path in sorted(PROGRAMS_DIR.glob("*.om")):
        print(f"running {path.stem} ...", file=sys.stderr)
        rows.append(measure(path, check_against_interpreter=args.check))

    print()
    print(_format_table(rows))

    exit_code = 0
    if args.compare and BASELINE_PATH.exists():
        regressions = _compare(rows, json.loads(BASELINE_PATH.read_text()))
        if regressions:
            print(f"\n{regressions} counter regression(s).")
            exit_code = 1

    if args.save:
        BASELINE_PATH.write_text(
            json.dumps({"runs": RUNS, "benchmarks": rows}, indent=2) + "\n"
        )
        print(f"\nwrote {BASELINE_PATH.relative_to(BENCHMARKS_DIR.parent)}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
