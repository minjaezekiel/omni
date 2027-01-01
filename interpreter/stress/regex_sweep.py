"""M37 — differential testing for the regex engine, against Python's `re`.

The engine is written in Omni (`std/regex.om`), so the reference it has
to agree with is not the other Omni runtime — both run the same source —
but an independent, mature implementation of the same semantics. Python's
`re` is leftmost-first with greedy quantifiers, which is exactly what
`std/regex.om` implements, so for the subset Omni supports the two must
produce identical answers on every input.

Run:  python3 stress/regex_sweep.py [--native]

`--native` compiles the driver and runs the binary instead of `omni run`,
which checks the same engine through the other runtime.
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "interpreter"))

#: Patterns restricted to what Omni's engine supports: no backreferences,
#: no lookaround, no non-greedy quantifiers, no capture-group extraction.
PATTERNS = [
    "a", "ab", "a*", "a+", "a?", "a*b", "a+b?c", ".", ".*", ".+",
    "a|b", "a|ab", "ab|a", "(a|b)*c", "(ab)+", "(a?)*b",
    "[abc]", "[^abc]", "[a-z]+", "[A-Za-z0-9_]+", "[0-9]+", "[^ ]+",
    "[-a]", "[a-]", "[]]", "[^]]",
    r"\d", r"\d+", r"\w+", r"\s+", r"\D+", r"\W", r"\S+",
    r"\.", r"\*", r"\\", r"\d+\.\d+",
    "^a", "a$", "^a$", "^$", "^.*$", "^[a-z]+$",
    "colou?r", "(a+)+b", "(a|a)*b", "a{", "}",
    "x[0-9]*y", "foo.*bar", "(ab|cd)+ef", "[a-c][x-z]",
]

SUBJECTS = [
    "", "a", "b", "ab", "ba", "aab", "abab", "ababab", "aaaaab", "aaaaac",
    "abc", "xyz", "a1b2c3", "3.14159", "  spaced  out ", "\ttab\there",
    "color and colour", "foo123bar", "FooBarBaz", "_under_score_",
    "one two three", "]bracket[", "-dash-", "x999y", "foobazbar",
    "cdef", "abef", "abcdef", "a.b*c", "back\\slash",
    "The quick brown fox jumps over the lazy dog",
]

# Newlines are deliberately not in `SUBJECTS`: the driver reports one
# record per line, and a newline inside a *result* would split a record
# in two. `.` versus a newline is checked directly in the test suite
# instead, where the comparison is not line-based.

DRIVER = r'''
import "std/regex.om"

// Records are keyed by the *indices* of the pattern and subject, never
// by their text: a subject containing a tab would otherwise split its
// own record.
def report(pi: Int, si: Int, pattern: String, subject: String) -> Int {
    match regex(pattern) {
        case Ok(re) => {
            println("M\t${pi}\t${si}\t${regex_match(re, subject)}")
            println("A\t${pi}\t${si}\t${regex_find_all(re, subject)}")
            println("R\t${pi}\t${si}\t${regex_replace(re, subject, "<>")}")
        }
        case Err(e) => println("E\t${pi}\t${si}\tinvalid")
    }
    return 0
}
'''


def _escape(text: str) -> str:
    out = text.replace("\\", "\\\\").replace('"', '\\"')
    return out.replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


def _omni_repr(pieces: list[str]) -> str:
    """How Omni prints an `Array<String>` — the form the driver emits.

    Quoted but *not* escaped: `repr_value` in both Omni runtimes writes
    the characters through, so a tab inside an element is a real tab in
    the output. Records are keyed by index and split with a maxsplit, so
    that is harmless here — and reproducing Python's `repr` escaping
    instead would be comparing this harness against itself."""
    return "[" + ", ".join('"' + p + '"' for p in pieces) + "]"


def build_driver() -> str:
    lines = [DRIVER]
    slot = 0
    for pi, pattern in enumerate(PATTERNS):
        for si, subject in enumerate(SUBJECTS):
            lines.append(
                f'let r{slot} = report({pi}, {si}, '
                f'"{_escape(pattern)}", "{_escape(subject)}")'
            )
            slot += 1
    return "\n".join(lines) + "\n"


def expected() -> list[str]:
    rows = []
    for pi, pattern in enumerate(PATTERNS):
        try:
            compiled = re.compile(pattern)
        except re.error:
            compiled = None
        for si, subject in enumerate(SUBJECTS):
            if compiled is None:
                rows.append(f"E\t{pi}\t{si}\tinvalid")
                continue
            found = compiled.search(subject)
            rows.append(f"M\t{pi}\t{si}\t{'true' if found else 'false'}")
            spans = [m.group(0) for m in compiled.finditer(subject)]
            rows.append(f"A\t{pi}\t{si}\t{_omni_repr(spans)}")
            rows.append(f"R\t{pi}\t{si}\t{compiled.sub('<>', subject)}")
    return rows


def run(native: bool) -> list[str]:
    source = build_driver()
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "sweep.om"
        path.write_text(source)
        from omnilang.cli import main as omni_main

        if native:
            binary = pathlib.Path(tmp) / "sweep"
            assert omni_main(["build", str(path), "-o", str(binary)]) == 0
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            return result.stdout.splitlines()
        out = subprocess.run(
            [sys.executable, "-c",
             "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
             # `--interpret`: the branch above is the native one, so
             # this has to be the tree-walker or the sweep runs the
             # same backend twice and agrees with itself.
             "run", "--interpret", str(path)],
            capture_output=True, text=True, cwd=str(ROOT / "interpreter"),
        )
        assert out.returncode == 0, out.stderr
        return out.stdout.splitlines()


def main() -> int:
    native = "--native" in sys.argv
    want = expected()
    got = run(native)
    # The driver prints one line per (pattern, subject) for valid
    # patterns and one for invalid ones, so the two lists line up only
    # when every case agreed about validity too.
    mismatches = []
    if len(want) != len(got):
        # Line up by the (kind, pattern, subject) key instead, so a
        # length difference reports *which* cases differ.
        index = {tuple(line.split("\t")[:3]): line for line in got}
        for line in want:
            key = tuple(line.split("\t")[:3])
            if index.get(key) != line:
                mismatches.append((line, index.get(key)))
    else:
        for a, b in zip(want, got):
            if a != b:
                mismatches.append((a, b))

    runtime = "native" if native else "omni run"
    print(f"{len(want)} cases, {runtime}")
    for want_line, got_line in mismatches[:40]:
        kind, pi, si = want_line.split("\t")[:3]
        print(f"  {kind} /{PATTERNS[int(pi)]}/ on {SUBJECTS[int(si)]!r}")
        print(f"    python: {want_line.split(chr(9), 3)[3]!r}")
        print(f"    omni:   {None if got_line is None else got_line.split(chr(9), 3)[3]!r}")
    if mismatches:
        print(f"{len(mismatches)} disagreement(s)")
        return 1
    print("zero disagreements")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
