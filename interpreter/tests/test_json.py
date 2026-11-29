"""`std/json.om` — JSON, which is written in Omni.

Driven the way `test_regex.py` drives the regex engine: compile a small
Omni program that imports the module and prints what it found, through
**both** runtimes. That is not redundant for a module written in Omni —
the tree-walker and the compiled binary execute the same source, so a
difference between them is a bug in the *language*.

**The semantic reference is Python's own `json`.** Where a document is
valid, Omni's parse-then-render has to agree with Python's
loads-then-canonical-dumps; where it is invalid, both have to refuse.
That is a real external oracle rather than a table of answers this
module wrote for itself — the same relationship `std/regex.om` has with
`re`.

The document is a **recursive enum**, not a `Map<String, Any>`: an
`Any` deliberately cannot hold a container (spec/03, ADR #52), so the
obvious shape cannot represent `{"a":{"b":1}}` at all. ADR #75 has the
reasoning.
"""

from __future__ import annotations

import json as python_json
import pathlib
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _run(body: str, *, native: bool) -> str:
    """Run `body` with `std/json.om` imported as `json`, one runtime."""
    source = 'import "std/json.om" as json\n\n' + body
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "driver.om"
        path.write_text(source)
        from omnilang.cli import main as omni_main

        if native:
            binary = pathlib.Path(tmp) / "driver"
            assert omni_main(["build", str(path), "-o", str(binary)]) == 0
            done = subprocess.run([str(binary)], capture_output=True, text=True)
        else:
            done = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                    "run",
                    str(path),
                ],
                capture_output=True,
                text=True,
                cwd=str(ROOT / "interpreter"),
            )
        assert done.returncode == 0, done.stderr
        return done.stdout


RUNTIMES = pytest.mark.parametrize(
    "native", (False, True), ids=("interpreted", "native")
)


def _omni_literal(text: str) -> str:
    """A Python string as an Omni string literal.

    Omni's escape set is only `\\n \\t \\r \\" \\\\ \\$` (there is no
    `\\u`), so anything outside it has to be written as the bytes it is —
    which is what `from_byte` exists for and what these tests therefore
    avoid needing by keeping the *source* of each case printable.
    """
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "$":
            out.append("\\$")
        else:
            assert 32 <= ord(ch) < 127, f"case source must be printable: {ch!r}"
            out.append(ch)
    return '"' + "".join(out) + '"'


def _roundtrip(document: str, *, native: bool) -> str:
    body = f"""match json.parse({_omni_literal(document)}) {{
    case Ok(doc) => println(json.render(doc))
    case Err(message) => println("ERR " + message)
}}
"""
    return _run(body, native=native).rstrip("\n")


def _python_canonical(document: str) -> str:
    """Python's answer, rendered the way `std/json.om` renders.

    Sorted keys, no spaces, and a whole number without its `.0` — the
    three choices `render` documents. Anything left over is a real
    disagreement rather than a formatting difference.
    """
    value = python_json.loads(document)

    def render(node) -> str:
        if node is None:
            return "null"
        if node is True:
            return "true"
        if node is False:
            return "false"
        if isinstance(node, str):
            # `ensure_ascii=False`: Omni emits UTF-8 bytes, Python
            # escapes non-ASCII by default. Both are valid JSON and the
            # difference is a policy, so the oracle is told which policy
            # to compare against. Control bytes are still escaped either
            # way — JSON forbids a raw one inside a string.
            return python_json.dumps(node, ensure_ascii=False)
        if isinstance(node, int):
            return str(node)
        if isinstance(node, float):
            return str(int(node)) if node.is_integer() else repr(node)
        if isinstance(node, list):
            return "[" + ",".join(render(item) for item in node) + "]"
        return (
            "{"
            + ",".join(
                python_json.dumps(key, ensure_ascii=False)
                + ":"
                + render(node[key])
                for key in sorted(node)
            )
            + "}"
        )

    return render(value)


#: Documents Python's `json` accepts. Each one's rendering has to match
#: Python's, canonicalised the same way.
VALID = [
    "1",
    "0",
    "-0.5",
    "2.5",
    "1000",
    "1e3",
    "-2.5e-2",
    "true",
    "false",
    "null",
    '"hi"',
    '""',
    "[]",
    "{}",
    "[1,2,3]",
    '["a","b"]',
    "[1,[2,[3,[4]]]]",
    '{"a":1}',
    '{"z":1,"m":2,"a":3}',
    '{"a":{"b":{"c":[1,2,3]}}}',
    '{"records":[{"id":1,"tags":["x"]},{"id":2,"tags":[]}],"count":2}',
    '  {  "k" : [ 1 , 2 ]  }  ',
    '[0,-0.5,1000,2.5]',
    '{"nested":{"empty_obj":{},"empty_arr":[]}}',
    '"\\u0041\\u00e9\\u20ac"',
    '"\\ud83d\\ude00"',
    '"\\t\\n\\r\\"\\\\\\/"',
    '"a\\u0001b"',
    '{"true":1,"null":2,"false":3}',
    '[true,false,null]',
]

#: Documents Python's `json` refuses. Omni has to refuse them too — a
#: parser that is more permissive than every other one lets a producer
#: ship a document nothing else will read.
INVALID = [
    "",
    "   ",
    "01",
    "00",
    "1.",
    ".5",
    "+1",
    "tru",
    "nul",
    "[1,]",
    "{,}",
    '{"a"}',
    '{"a":}',
    '{a:1}',
    "[1 2]",
    '"unterminated',
    '"\\q"',
    '{"a":1} junk',
    "[",
    "}",
    "'single'",
]


@RUNTIMES
@pytest.mark.parametrize("document", VALID, ids=range(len(VALID)))
def test_a_valid_document_renders_the_way_python_renders_it(document, native):
    assert _roundtrip(document, native=native) == _python_canonical(document)


@RUNTIMES
@pytest.mark.parametrize("document", INVALID, ids=range(len(INVALID)))
def test_an_invalid_document_is_refused_by_both(document, native):
    with pytest.raises(ValueError):
        python_json.loads(document)
    answer = _roundtrip(document, native=native)
    assert answer.startswith("ERR "), f"{document!r} was accepted as {answer!r}"


@RUNTIMES
def test_a_lone_surrogate_is_refused_where_python_accepts_one(native):
    """**The one place this parser is deliberately stricter than
    Python's**, and the reason is the String type rather than taste.

    `json.loads('"\\ud800"')` succeeds in Python and hands back a `str`
    holding an unpaired surrogate, because a Python `str` is a sequence
    of code points and can hold one. An Omni String is a sequence of
    **bytes**, and a lone surrogate has no UTF-8 encoding at all — there
    is nothing for `encode_utf8` to produce. Accepting it would mean
    inventing bytes (what Python's `surrogateescape` does) and then
    those bytes would not survive a round trip.

    RFC 8259 is on this side: a string "SHOULD" be valid Unicode. Noted
    as a documented difference rather than a silent one, because Python
    is the oracle for everything else here.
    """
    assert python_json.loads('"\ud800"') == "\ud800"
    for document in ('"\\ud800"', '"\\udfff"', '"\\ud83d"', '"\\ud83dx"'):
        answer = _roundtrip(document, native=native)
        assert answer.startswith("ERR "), f"{document!r} gave {answer!r}"
        assert "surrogate" in answer


@RUNTIMES
def test_rendering_is_a_fixed_point(native):
    """`render(parse(render(parse(x))))` is `render(parse(x))`.

    Which is only true because object keys come out sorted: a `Map`'s
    iteration order is not part of its meaning, so without that the same
    value could render two ways and neither would be wrong.
    """
    body = """def rendered(text: String) -> String {
    match json.parse(text) {
        case Ok(doc) => return json.render(doc)
        case Err(e) => return "ERR " + e
    }
}
let once = rendered("{\\"b\\":[1,{\\"c\\":2}],\\"a\\":null}")
println(once)
println(to_string(once == rendered(once)))
"""
    assert _run(body, native=native) == '{"a":null,"b":[1,{"c":2}]}\ntrue\n'


@RUNTIMES
def test_nesting_deeper_than_the_limit_is_refused_rather_than_crashing(native):
    """**A denial-of-service surface, not a curiosity.**

    Recursive descent on `[[[[...]]]]` recurses once per bracket, and
    enough brackets is a stack overflow an attacker chooses. serde_json
    caps at 128; this caps at `MAX_DEPTH` and says so. Same argument
    that makes M37's regex a Thompson NFA rather than a backtracker.
    """
    body = """var deep = ""
var i = 0
while i < 400 { deep = deep + "[" i = i + 1 }
match json.parse(deep) {
    case Ok(doc) => println("accepted")
    case Err(message) => println(message)
}
"""
    assert "nested deeper than" in _run(body, native=native)


@RUNTIMES
def test_an_accessor_on_the_wrong_shape_answers_none(native):
    """Reading somebody else's document: a missing key is the ordinary
    case, so every accessor returns `Option` and none of them panic."""
    body = """match json.parse("[1,2]") {
    case Ok(arr) => {
        println(to_string(is_none(json.get(arr, "k"))))
        println(to_string(is_none(json.at(arr, 9))))
        println(to_string(is_none(json.at(arr, 0 - 1))))
        println(to_string(is_none(json.as_string(arr))))
        println(to_string(is_none(json.as_bool(arr))))
        println(to_string(json.is_null(arr)))
    }
    case Err(e) => println("unexpected " + e)
}
"""
    assert _run(body, native=native) == "true\ntrue\ntrue\ntrue\ntrue\nfalse\n"


@RUNTIMES
def test_as_int_is_about_the_value_not_the_document(native):
    """JSON has one number type, so "is this an integer" is a question
    about the value. `2.5` is not one; `2.0` is.

    This is the bug the stress program found: `as_int` went through
    `to_int(to_string(n))`, and `to_string(200.0)` is `"200.0"`, which
    strict `to_int` refuses — so every whole number answered `none`.
    """
    body = """def int_of(text: String) -> String {
    match json.parse(text) {
        case Ok(doc) => {
            match json.as_int(doc) {
                case Some(n) => return to_string(n)
                else => return "none"
            }
        }
        case Err(e) => return "ERR"
    }
}
println(int_of("200"))
println(int_of("200.0"))
println(int_of("-7"))
println(int_of("0"))
println(int_of("2.5"))
println(int_of("1e30"))
println(int_of("\\"5\\""))
"""
    assert _run(body, native=native) == "200\n200\n-7\n0\nnone\nnone\nnone\n"
