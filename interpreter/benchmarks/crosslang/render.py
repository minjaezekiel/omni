#!/usr/bin/env python3
"""Generate README.md from results.json.

The tables are generated rather than typed. Transcribing forty-nine
measurements into prose by hand is exactly the kind of thing that goes
wrong silently, and a benchmark document whose numbers disagree with its
own data is worse than no document. Every figure in the prose that is
derived from a measurement is computed here too.

    python3 run.py --runs 25 --json results.json && python3 render.py
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGETS = ["omni", "omni-O0", "rust-O0", "cpp-O0", "go", "rust-O3", "cpp-O2"]
RESULTS = json.loads((HERE / "results.json").read_text())
B = RESULTS["benchmarks"]
ORDER = [n for n in B if "error" not in B[n]]


def ms(name: str, target: str) -> "float | None":
    entry = B.get(name, {}).get(target)
    if not entry or entry.get("min") is None:
        return None
    return entry["min"] * 1000


def rss(name: str, target: str) -> "float | None":
    kb = B.get(name, {}).get(target, {}).get("peak_rss_kb")
    return kb / 1024 if kb else None


def table(getter, names, targets, *, bold_best=True, fmt="{:.1f}", label=None) -> str:
    head = "| benchmark | " + " | ".join(targets) + " |"
    rule = "|" + "---|" * (len(targets) + 1)
    lines = [head, rule]
    for name in names:
        values = [getter(name, t) for t in targets]
        present = [v for v in values if v is not None]
        best = min(present) if present and bold_best else None
        cells = []
        for v in values:
            if v is None:
                cells.append("–")
            else:
                text = fmt.format(v)
                cells.append(f"**{text}**" if best is not None and v == best else text)
        suffix = label(name) if label else ""
        lines.append(f"| {name}{suffix} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def ratios(names, targets) -> str:
    head = "| benchmark | " + " | ".join(targets) + " |"
    rule = "|" + "---|" * (len(targets) + 1)
    lines = [head, rule]
    for name in names:
        base = ms(name, "omni")
        if not base:
            continue
        cells = []
        for t in targets:
            v = ms(name, t)
            cells.append("–" if v is None else f"{v / base:.2f}x")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def noise() -> "tuple[float, float]":
    spreads = sorted(
        (e["max"] - e["min"]) / e["median"]
        for res in B.values()
        for e in res.values()
        if isinstance(e, dict) and e.get("median")
    )
    return spreads[len(spreads) // 2] * 100, spreads[-1] * 100


def r(name: str, a: str, b: str) -> str:
    """`a` divided by `b`, as a ratio string."""
    return f"{ms(name, a) / ms(name, b):.1f}x"


def cross(num_name: str, num_target: str, den_name: str, den_target: str) -> str:
    return f"{ms(num_name, num_target) / ms(den_name, den_target):.1f}x"


def native_range(names) -> str:
    """Omni against the better of `rust-O3` and `cpp-O2`, as a range.

    Reported against the faster of the two rather than an average: the
    question "how far is Omni from optimised native code" is answered by
    the best optimised native result, not by a blend of two.
    """
    ratios = []
    for name in names:
        base = ms(name, "omni")
        best = min(
            v for v in (ms(name, "rust-O3"), ms(name, "cpp-O2")) if v is not None
        )
        ratios.append(base / best)
    low, high = min(ratios), max(ratios)
    if low < 1.0:
        return f"{1 / low:.1f}x faster to {high:.1f}x slower"
    return f"{low:.1f}x to {high:.1f}x slower"


if __name__ == "__main__":
    body = (HERE / "README.template.md").read_text()
    m = RESULTS["machine"]
    median_noise, worst_noise = noise()
    timed = [n for n in ORDER]
    workloads = [n for n in ORDER if n not in ("startup",)]

    substitutions = {
        "{{MAIN_TABLE}}": table(
            ms, timed, TARGETS,
            label=lambda n: " §" if n == "owned" else "",
        ),
        "{{RATIO_TABLE}}": ratios(
            [n for n in workloads if n != "owned"],
            [t for t in TARGETS if t != "omni"],
        ),
        "{{RSS_TABLE}}": table(rss, timed, ["omni", "go", "rust-O3", "cpp-O2"]),
        "{{NOISE_MEDIAN}}": f"{median_noise:.0f}",
        "{{NOISE_WORST}}": f"{worst_noise:.0f}",
        "{{RUNS}}": str(RESULTS["runs"]),
        "{{CPU}}": m["cpu"],
        "{{OS}}": m["os"],
        "{{RUSTC}}": m["rustc"],
        "{{GO}}": m["go"],
        "{{CLANG}}": m["clang"],
        # Figures quoted in the prose, so they cannot drift from the tables.
        # `owned` against `rc_escape` is the value/reference split in one
        # number, and it is now the same program in both columns -- they
        # differ by the word `ref`. See programs/owned.om.
        "{{OWNED_VS_OMNI}}": cross("rc_escape", "omni", "owned", "rust-O3"),
        "{{OWNED_RSS_RATIO}}": f"{rss('rc_escape', 'omni') / rss('owned', 'rust-O3'):.1f}x",
        "{{OMNI_OWNED}}": f"{ms('owned', 'omni'):.1f}",
        "{{OMNI_RSS_OWNED}}": f"{rss('owned', 'omni'):.1f}",
        "{{OWNED_VS_RUST}}": r("owned", "omni", "rust-O3"),
        "{{OWNED_VS_CPP}}": r("owned", "omni", "cpp-O2"),
        "{{OWNED_VS_GO}}": r("owned", "omni", "go"),
        "{{OWNED_VS_GO_INV}}": r("owned", "go", "omni"),
        # The cost of `ref` in Omni's own terms: same program, one keyword.
        "{{REF_COSTS}}": cross("rc_escape", "omni", "owned", "omni"),
        "{{REF_COSTS_RSS}}": f"{rss('rc_escape', 'omni') / rss('owned', 'omni'):.1f}x",
        "{{RC_ESCAPE_VS_RUST}}": r("rc_escape", "omni", "rust-O3"),
        "{{RC_ESCAPE_VS_CPP}}": r("rc_escape", "omni", "cpp-O2"),
        "{{MATRIX_VS_GO}}": r("matrix", "omni", "go"),
        "{{RC_CHURN_RUST_RATIO}}": r("rc_churn", "rust-O3", "omni"),
        "{{SIEVE_GAIN}}": r("sieve", "omni-O0", "omni"),
        "{{SIEVE_NOW}}": f"{ms('sieve', 'omni'):.1f}",
        "{{SIEVE_WAS}}": f"{ms('sieve', 'omni-O0'):.1f}",
        "{{SIEVE_VS_CPP}}": r("sieve", "omni", "cpp-O2"),
        "{{SIEVE_VS_GO}}": r("sieve", "omni", "go"),
        "{{WORDFREQ_GAIN}}": r("word_frequency", "omni-O0", "omni"),
        "{{MATRIX_VS_CPP}}": r("matrix", "omni", "cpp-O2"),
        "{{GO_RC_CHURN}}": f"{ms('rc_churn', 'go'):.1f} ms against Omni's {ms('rc_churn', 'omni'):.0f} ms",
        "{{GO_RC_CHURN_RATIO}}": r("rc_churn", "omni", "go"),
        "{{RC_CHURN_CPP_RATIO}}": r("rc_churn", "cpp-O2", "omni"),
        "{{WORDFREQ_GO_RATIO}}": r("word_frequency", "omni", "go"),
        "{{FIB_GO_RATIO}}": r("fib", "omni", "go"),
        "{{STARTUP_OMNI}}": f"{ms('startup', 'omni'):.1f}",
        "{{STARTUP_GO}}": f"{ms('startup', 'go'):.1f}",
        "{{FIB_OMNI}}": f"{ms('fib', 'omni'):.0f}",
        "{{OWNED_MS}}": f"{ms('owned', 'rust-O3'):.1f}",
        "{{OMNI_RC_ESCAPE}}": f"{ms('rc_escape', 'omni'):.1f}",
        "{{RUST_RC_ESCAPE}}": f"{ms('rc_escape', 'rust-O3'):.1f}",
        "{{CPP_OWNED}}": f"{ms('owned', 'cpp-O2'):.1f}",
        "{{GO_OWNED}}": f"{ms('owned', 'go'):.1f}",
        "{{OMNI_RSS_ESCAPE}}": f"{rss('rc_escape', 'omni'):.1f}",
        "{{RUST_RSS_ESCAPE}}": f"{rss('rc_escape', 'rust-O3'):.1f}",
        "{{RUST_RSS_OWNED}}": f"{rss('owned', 'rust-O3'):.1f}",
        "{{CPP_RSS_OWNED}}": f"{rss('owned', 'cpp-O2'):.1f}",
        "{{GO_RSS_OWNED}}": f"{rss('owned', 'go'):.1f}",
        "{{NWORKLOADS}}": str(len(workloads)),
        # The spread of Omni against the *better* of rust-O3 and cpp-O2,
        # over the workloads both can run. Computed, because quoting a
        # range by hand is how a document starts disagreeing with itself.
        "{{VS_NATIVE_RANGE}}": native_range(workloads),
    }
    for name in ORDER:
        for target in TARGETS:
            value = ms(name, target)
            substitutions[f"{{{{T:{name}:{target}}}}}"] = (
                "–" if value is None else f"{value:.1f}"
            )

    missing = [k for k in substitutions if k not in body]
    for key, value in substitutions.items():
        body = body.replace(key, value)
    leftover = [w for w in body.split() if w.startswith("{{")]
    (HERE / "README.md").write_text(body)
    print(f"wrote README.md from results.json ({RESULTS['runs']} runs)")
    if leftover:
        print("UNSUBSTITUTED PLACEHOLDERS:", sorted(set(leftover)))
        raise SystemExit(1)
