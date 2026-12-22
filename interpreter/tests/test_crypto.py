"""M48 — SHA-256, HMAC-SHA256, encodings, and randomness.

**The oracle is CPython's `hashlib`, `hmac`, `base64` and `binascii`,
not a table of test vectors.** A copied vector proves one input; an
independent implementation proves every input this file can generate,
and these run several hundred.

The lengths matter more than the values. SHA-256 pads a message with a
`0x80`, then zeros, then the length in **bits** as a 64-bit big-endian
integer — and the padding has to spill into an extra block when the
message leaves fewer than 9 bytes in the last one. So the sweep covers
55, 56, 57, 63, 64, 65, 119, 120 and 121 explicitly: an implementation
that gets the common case right and the spill wrong is correct for
almost every input and wrong for `"a" * 56`.

`random_bytes` cannot be checked for its *values*, so it is checked for
its properties, and one of them is load-bearing: `getentropy(2)` refuses
more than 256 bytes at a time, measured, so a request for 1000 exercises
a chunking loop that a single call would fail outright.
"""

from __future__ import annotations

import base64 as py_base64
import hashlib
import hmac as py_hmac
import pathlib
import random

import pytest

import two_runtimes

ROOT = pathlib.Path(__file__).resolve().parents[2]

PRELUDE = 'import "std/crypto.om" as crypto\n\n'

RUNTIMES = two_runtimes.RUNTIMES


def _run(body: str, *, native: bool) -> str:
    return two_runtimes.output(body, native=native, prelude=PRELUDE)


def _lines(body: str) -> list[str]:
    return two_runtimes.lines(body, prelude=PRELUDE)


#: Omni's escape set is only `\n \t \r \" \\ \$`, and a String cannot
#: hold a NUL, so test inputs stay inside printable ASCII minus the two
#: characters that need escaping.
SAFE = "".join(
    chr(c) for c in range(32, 127) if chr(c) not in ('"', "\\", "$")
)


def _lit(text: str) -> str:
    return '"' + text + '"'


def _omni_array(values) -> str:
    return "[" + ", ".join(str(v) for v in values) + "]"


#: The padding boundaries, plus a spread either side.
LENGTHS = [0, 1, 2, 3, 54, 55, 56, 57, 63, 64, 65, 111, 112, 119, 120, 121, 200]


def _sample(n: int, seed: int) -> str:
    rng = random.Random(seed)
    return "".join(rng.choice(SAFE) for _ in range(n))


# -- SHA-256 -------------------------------------------------------------


def test_sha256_matches_hashlib_on_the_fips_vectors():
    cases = ["", "abc", "The quick brown fox jumps over the lazy dog"]
    body = "".join(f"println(crypto.sha256({_lit(c)}))\n" for c in cases)
    got = _lines(body)
    assert got == [hashlib.sha256(c.encode()).hexdigest() for c in cases]


def test_sha256_matches_hashlib_across_the_padding_boundaries():
    """The sweep that matters. `"a" * 55` fits its padding in one block,
    `"a" * 56` does not and must spill into a second — the single most
    common SHA-256 implementation bug."""
    cases = ["a" * n for n in LENGTHS]
    body = "".join(f"println(crypto.sha256({_lit(c)}))\n" for c in cases)
    got = _lines(body)
    expected = [hashlib.sha256(c.encode()).hexdigest() for c in cases]
    assert got == expected, "\n".join(
        f"len {len(c)}: hashlib={w} omni={g}"
        for c, w, g in zip(cases, expected, got)
        if w != g
    )


def test_sha256_matches_hashlib_on_random_inputs():
    cases = [_sample(n, seed) for seed, n in enumerate(LENGTHS)]
    cases += [_sample(random.Random(900 + i).randrange(0, 300), 900 + i) for i in range(25)]
    body = "".join(f"println(crypto.sha256({_lit(c)}))\n" for c in cases)
    got = _lines(body)
    expected = [hashlib.sha256(c.encode()).hexdigest() for c in cases]
    assert got == expected, "\n".join(
        f"len {len(c)}: hashlib={w} omni={g}"
        for c, w, g in zip(cases, expected, got)
        if w != g
    )


def test_sha256_bytes_hashes_binary_including_zero_bytes():
    """An Omni String cannot hold a `0x00`, so binary data goes through
    `sha256_bytes` as an `Array<Int>`. That path has to agree with
    hashing the same bytes anywhere else."""
    payloads = [
        [0],
        [0, 0, 0],
        [255, 0, 128, 1],
        list(range(256)),
        [0] * 64,
        [0] * 56,
    ]
    body = "".join(
        f"println(crypto.hex_encode(crypto.sha256_bytes({_omni_array(p)})))\n"
        for p in payloads
    )
    got = _lines(body)
    assert got == [hashlib.sha256(bytes(p)).hexdigest() for p in payloads]


def test_sha256_of_a_long_message_spanning_many_blocks():
    body = """var text = ""
var i = 0
while i < 500 {
    text = text + "0123456789"
    i = i + 1
}
println(to_string(len(text)))
println(crypto.sha256(text))
"""
    got = _lines(body)
    assert got[0] == "5000"
    assert got[1] == hashlib.sha256(b"0123456789" * 500).hexdigest()


# -- HMAC ----------------------------------------------------------------

HMAC_CASES = [
    ("key", "The quick brown fox jumps over the lazy dog"),
    ("", ""),
    ("", "message"),
    ("k", ""),
    ("a" * 63, "payload"),
    ("a" * 64, "payload"),      # exactly the block size
    ("a" * 65, "payload"),      # longer: the key is hashed first
    ("a" * 200, "payload"),
    ("secret", "a" * 200),
]


def test_hmac_sha256_matches_the_hmac_module():
    """The key-handling rules are where HMAC implementations go wrong:
    a key shorter than the 64-byte block is zero-padded, one longer is
    **hashed** first, and exactly 64 is neither."""
    body = "".join(
        f"println(crypto.hmac_sha256({_lit(k)}, {_lit(m)}))\n" for k, m in HMAC_CASES
    )
    got = _lines(body)
    expected = [
        py_hmac.new(k.encode(), m.encode(), hashlib.sha256).hexdigest()
        for k, m in HMAC_CASES
    ]
    assert got == expected, "\n".join(
        f"key len {len(k)}, msg len {len(m)}: hmac={w} omni={g}"
        for (k, m), w, g in zip(HMAC_CASES, expected, got)
        if w != g
    )


def test_hmac_is_not_a_bare_hash_of_key_and_message():
    """`sha256(key + message)` is vulnerable to length extension and is
    not a MAC. Pinned as a difference, so an "optimisation" that
    replaced the nested construction would fail here rather than
    silently weaken every signature."""
    body = """println(crypto.hmac_sha256("k", "m"))
println(crypto.sha256("km"))
"""
    got = _lines(body)
    assert got[0] != got[1]
    assert got[0] == py_hmac.new(b"k", b"m", hashlib.sha256).hexdigest()


# -- hex -----------------------------------------------------------------


def test_hex_encode_matches_bytes_hex():
    payloads = [[], [0], [255], [0, 1, 15, 16, 127, 128, 255], list(range(256))]
    body = "".join(
        f"println(crypto.hex_encode({_omni_array(p)}))\n" for p in payloads
    )
    assert _lines(body) == [bytes(p).hex() for p in payloads]


def test_hex_decode_round_trips_and_accepts_either_case():
    body = """match crypto.hex_decode("00010f10ff") {
    case Ok(b) => println(crypto.hex_encode(b))
    case Err(e) => println("err " + e)
}
match crypto.hex_decode("00010F10FF") {
    case Ok(b) => println(crypto.hex_encode(b))
    case Err(e) => println("err " + e)
}
match crypto.hex_decode("") {
    case Ok(b) => println("empty " + to_string(len(b)))
    case Err(e) => println("err " + e)
}
"""
    assert _lines(body) == ["00010f10ff", "00010f10ff", "empty 0"]


@pytest.mark.parametrize(
    "text, because",
    [
        ("abc", "odd length"),
        ("zz", "not hex digits"),
        ("0g", "g is not a hex digit"),
        ("00 11", "a space is not a hex digit"),
    ],
)
def test_hex_decode_refuses(text, because):
    body = f"""match crypto.hex_decode({_lit(text)}) {{
    case Ok(_b) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _lines(body) == ["refused"], because


# -- base64 --------------------------------------------------------------


def test_base64_encode_matches_the_base64_module():
    """All three padding cases, which is what the length mod 3 decides."""
    payloads = [[], [77], [77, 97], [77, 97, 110], list(range(256))]
    payloads += [list(range(n)) for n in range(1, 30)]
    body = "".join(
        f"println(crypto.base64_encode({_omni_array(p)}))\n" for p in payloads
    )
    got = _lines(body)
    expected = [py_base64.b64encode(bytes(p)).decode() for p in payloads]
    assert got == expected, "\n".join(
        f"len {len(p)}: base64={w} omni={g}"
        for p, w, g in zip(payloads, expected, got)
        if w != g
    )


def test_base64_round_trips():
    payloads = [[], [0], [0, 0], [0, 0, 0], list(range(256))]
    body = "".join(
        f"""match crypto.base64_decode(crypto.base64_encode({_omni_array(p)})) {{
    case Ok(b) => println(crypto.hex_encode(b))
    case Err(e) => println("err " + e)
}}
"""
        for p in payloads
    )
    assert _lines(body) == [bytes(p).hex() for p in payloads]


def test_base64_decode_matches_the_module_on_its_own_output():
    strings = [py_base64.b64encode(bytes(range(n))).decode() for n in range(0, 40)]
    body = "".join(
        f"""match crypto.base64_decode({_lit(s)}) {{
    case Ok(b) => println(crypto.hex_encode(b))
    case Err(e) => println("err " + e)
}}
"""
        for s in strings
    )
    got = _lines(body)
    assert got == [bytes(range(n)).hex() for n in range(0, 40)]


@pytest.mark.parametrize(
    "text, because",
    [
        ("TQ", "length not a multiple of 4"),
        ("TQ=", "still not a multiple of 4"),
        ("T Q==", "a space is not in the alphabet"),
        ("TQ=x", "padding before the end"),
        ("T=Qx", "padding in the middle"),
        ("TWFu!A==", "! is not in the alphabet"),
        ("TWFu-A==", "- is base64url, not standard base64"),
    ],
)
def test_base64_decode_is_strict(text, because):
    """A lenient decoder makes two different inputs decode to the same
    bytes, which is one of the ways a signature check gets bypassed."""
    body = f"""match crypto.base64_decode({_lit(text)}) {{
    case Ok(_b) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _lines(body) == ["refused"], because


# -- constant-time comparison -------------------------------------------


def test_constant_time_equal_answers_correctly():
    body = """println(to_string(crypto.constant_time_equal("", "")))
println(to_string(crypto.constant_time_equal("abc", "abc")))
println(to_string(crypto.constant_time_equal("abc", "abd")))
println(to_string(crypto.constant_time_equal("abc", "ab")))
println(to_string(crypto.constant_time_equal("abc", "")))
println(to_string(crypto.constant_time_equal("Abc", "abc")))
"""
    assert _lines(body) == [
        "true",   # "" == ""
        "true",   # "abc" == "abc"
        "false",  # differs in the last byte
        "false",  # shorter
        "false",  # empty against non-empty
        "false",  # case differs
    ]


def test_constant_time_equal_reads_every_byte():
    """`==` returns at the first difference, which leaks how many
    leading bytes an attacker guessed right — enough to forge a
    signature one byte at a time. This must not short-circuit, which is
    asserted structurally: the loop has no early exit."""
    source = (ROOT / "std" / "crypto.om").read_text()
    body = source[source.index("export def constant_time_equal") :]
    body = body[: body.index("\n}\n")]
    assert "return false" in body  # the length check only
    loop = body[body.index("while i < len(a)") :]
    loop = loop[: loop.index("\n    }")]
    assert "break" not in loop, "the comparison short-circuits"
    assert "return" not in loop, "the comparison short-circuits"
    assert "difference | " in loop, "every byte must fold into the accumulator"


# -- randomness ----------------------------------------------------------


@RUNTIMES
def test_random_bytes_has_the_right_length_and_range(native):
    body = """for n in [0, 1, 16, 32, 255, 256, 257, 1000] {
    match random_bytes(n) {
        case Ok(b) => {
            var bad = 0
            for v in b { if v < 0 || v > 255 { bad = bad + 1 } }
            println(to_string(len(b)) + " " + to_string(bad))
        }
        case Err(e) => println("err " + e)
    }
}
"""
    assert _run(body, native=native).splitlines() == [
        "0 0", "1 0", "16 0", "32 0", "255 0", "256 0", "257 0", "1000 0",
    ]


@RUNTIMES
def test_a_request_larger_than_the_getentropy_limit_is_served_whole(native):
    """`getentropy(2)` answers `EINVAL` above 256 bytes — measured, 257
    fails — so this is not a short read to tolerate but a call that
    must be looped. 1000 bytes is four chunks, and the last one is
    partial."""
    body = """match random_bytes(1000) {
    case Ok(b) => {
        println(to_string(len(b)))
        // All-zero would be the signature of a buffer that was
        // allocated but never filled past the first chunk.
        var zeros = 0
        var i = 256
        while i < 1000 {
            if b[i] == 0 { zeros = zeros + 1 }
            i = i + 1
        }
        println(to_string(zeros < 100))
    }
    case Err(e) => println("err " + e)
}
"""
    assert _run(body, native=native).splitlines() == ["1000", "true"]


@RUNTIMES
def test_two_draws_differ(native):
    body = """match random_bytes(32) {
    case Ok(a) => match random_bytes(32) {
        case Ok(b) => println(to_string(a != b))
        case Err(e) => println("err " + e)
    }
    case Err(e) => println("err " + e)
}
"""
    assert _run(body, native=native).splitlines() == ["true"]


@RUNTIMES
def test_random_bytes_refuses_a_negative_count(native):
    body = """match random_bytes(-1) {
    case Ok(_b) => println("ACCEPTED")
    case Err(_e) => println("refused")
}
"""
    assert _run(body, native=native).splitlines() == ["refused"]


@RUNTIMES
def test_random_hex_and_token_have_the_right_shape(native):
    body = """match crypto.random_hex(16) {
    case Ok(h) => println(to_string(len(h)))
    case Err(e) => println("err " + e)
}
match crypto.random_token(24) {
    case Ok(t) => println(to_string(len(t)))
    case Err(e) => println("err " + e)
}
"""
    # 16 bytes is 32 hex characters; 24 bytes is 32 base64 characters
    # with no padding, since 24 is a multiple of 3.
    assert _run(body, native=native).splitlines() == ["32", "32"]


# -- mechanism -----------------------------------------------------------


def test_the_getentropy_chunk_limit_is_written_down():
    """256 is the POSIX-documented maximum a `getentropy` implementation
    must support, and both targets enforce exactly it. Written in one
    place, because a larger chunk does not read short — it fails."""
    source = (ROOT / "interpreter" / "omnilang" / "llvm_runtime.py").read_text()
    block = source[source.index("def random_bytes(self)") :]
    block = block[: block.index("omni.random.bytes")]
    assert "chunk = 256" in block
    assert "getentropy" in block


def test_there_is_only_one_source_of_randomness():
    """No seeded PRNG anywhere near this module. A fallback would be a
    branch nothing tests that silently produces predictable bytes."""
    # Comment lines are stripped first: the module's own docstring
    # explains *why* a seeded PRNG is unacceptable, and a grep that
    # cannot tell prose from code fails on its own documentation.
    crypto_source = "\n".join(
        line
        for line in (ROOT / "std" / "crypto.om").read_text().splitlines()
        if not line.lstrip().startswith("//")
    ).lower()
    for forbidden in ("srand", "rand()", "mt19937", "xorshift", "seed"):
        assert forbidden not in crypto_source, forbidden
    runtime = (ROOT / "interpreter" / "omnilang" / "llvm_runtime.py").read_text()
    block = runtime[runtime.index("def random_bytes(self)") :]
    block = block[: block.index("# -- M47")]
    assert "arc4random" not in block
    assert '"rand"' not in block


def test_no_password_hashing_function_is_offered():
    """SHA-256 on a password is a vulnerability, not a shortcut: a
    password needs a deliberately slow, memory-hard function. The
    function that would invite the mistake is absent rather than
    documented with a warning."""
    source = (ROOT / "std" / "crypto.om").read_text()
    for name in ("hash_password", "password_hash", "check_password"):
        assert f"def {name}" not in source
    assert "password" in source.lower(), "the reason should still be written down"


def test_hashing_does_not_leak():
    """SHA-256 allocates an Array per message, per block schedule and
    per digest, and `hex_encode` builds a String per call."""
    from test_llvm_codegen import _live_objects

    source = PRELUDE + """var total = 0
var i = 0
while i < 40 {
    let digest = crypto.sha256("message number " + to_string(i))
    total = total + len(digest)
    match crypto.hex_decode(digest) {
        case Ok(b) => total = total + len(b)
        case Err(_e) => {}
    }
    let mac = crypto.hmac_sha256("key-" + to_string(i), "payload")
    total = total + len(mac)
    i = i + 1
}
println(to_string(total))
"""
    driver = ROOT / "interpreter" / "_crypto_leak_driver.om"
    driver.write_text(source)
    try:
        assert _live_objects(source, driver) == 0
    finally:
        driver.unlink(missing_ok=True)
