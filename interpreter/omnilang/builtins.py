"""Pure-Python stdlib builtins that need no interpreter callback — Array/
Map operations, assert/panic, and Option constructors/accessors. `map`/
`filter`/`reduce` need to invoke an Omni-level callback function and so
live in interpreter.py's _install_builtins instead, alongside `print`/
`Ok`/`Err`.

Registered as (arity, fn) pairs in BUILTINS; see spec/09-standard-library.md.
"""

from __future__ import annotations

import math
import struct
from typing import Any, Callable

from .errors import OmniRuntimeError
from .values import (
    ErrValue,
    NoneValue,
    OkValue,
    SomeValue,
    as_bytes,
    equals,
    from_bytes,
    stringify,
)


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, int):
        return "Int"
    if isinstance(value, float):
        return "Float"
    if isinstance(value, str):
        return "String"
    if isinstance(value, list):
        return "Array"
    if isinstance(value, dict):
        return "Map"
    if isinstance(value, (SomeValue, NoneValue)):
        return "Option"
    if value is None:
        return "None"
    return type(value).__name__


def _array_push(arr: Any, value: Any) -> None:
    if not isinstance(arr, list):
        raise OmniRuntimeError(f"'push' expects an Array, got {_type_name(arr)}")
    arr.append(value)
    return None


def _array_pop(arr: Any) -> Any:
    if not isinstance(arr, list):
        raise OmniRuntimeError(f"'pop' expects an Array, got {_type_name(arr)}")
    if not arr:
        raise OmniRuntimeError("'pop' called on an empty Array")
    return arr.pop()


def _len(value: Any) -> int:
    # A String's length is its length in **bytes** (spec/09), which is
    # what the native backend's `strlen` has always returned. A Python
    # `str` counts code points, so `len("Ω")` answered 1 here and 2 in a
    # compiled binary until M33 measured it. See `values.as_bytes`.
    if isinstance(value, str):
        return len(as_bytes(value))
    if isinstance(value, (list, dict)):
        return len(value)
    raise OmniRuntimeError(f"'len' expects an Array, Map, or String, got {_type_name(value)}")


def _map_keys(m: Any) -> list[Any]:
    if not isinstance(m, dict):
        raise OmniRuntimeError(f"'keys' expects a Map, got {_type_name(m)}")
    return list(m.keys())


def _map_values(m: Any) -> list[Any]:
    if not isinstance(m, dict):
        raise OmniRuntimeError(f"'values' expects a Map, got {_type_name(m)}")
    return list(m.values())


def _map_has(m: Any, key: Any) -> bool:
    """Structural membership via `equals`, not raw `key in m` — a plain
    dict lookup uses Python's own `__eq__`/hash on the key, which would
    treat two structurally-equal-but-distinct values (e.g. two separate
    ClassInstances with the same fields, or `True`/`1`) inconsistently
    with how `==` and Array membership already work everywhere else in
    Omni (fixes a previously flagged, long-open gap)."""
    if not isinstance(m, dict):
        raise OmniRuntimeError(f"'has' expects a Map, got {_type_name(m)}")
    return any(equals(key, k) for k in m)


def _map_remove(m: Any, key: Any) -> None:
    if not isinstance(m, dict):
        raise OmniRuntimeError(f"'remove' expects a Map, got {_type_name(m)}")
    for k in list(m):
        if equals(key, k):
            del m[k]
            break
    return None


#: `Int` is 64 bits wide, which the reference interpreter has to be told:
#: a Python `int` has no range of its own.
_INT_MIN = -(2**63)
_INT_MAX = 2**63 - 1


# -- M34: numbers and Array ordering -------------------------------------
#
# Every one of these is defined by what spec/09 says, not by the Python
# function with the same name — and here that matters more than it did
# for the String library, because Python's numeric tower disagrees with
# every compiled language at three separate points: `round` breaks ties
# to even, `math.sqrt(-1)` raises where IEEE says `nan`, and `math.floor`
# has no range at all where an `Int` has 64 bits.


def _check_number(name: str, value: Any, what: str = "a number") -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OmniRuntimeError(f"'{name}' expects {what}, got {_type_name(value)}")
    return value


def _check_float(name: str, value: Any) -> float:
    return float(_check_number(name, value, "an Int or Float"))


def _abs(x: Any) -> Any:
    _check_number("abs", x, "an Int or Float")
    if isinstance(x, float):
        return abs(x)
    if x == _INT_MIN:
        # No positive counterpart in 64 bits. C's `llabs` calls this
        # undefined and Rust's `i64::abs` panics; a wrapped negative
        # result would be the one answer that is silently wrong.
        raise OmniRuntimeError("'abs' overflows: there is no positive Int for -9223372036854775808")
    return abs(x)


def _min(a: Any, b: Any) -> Any:
    _check_number("min", a, "Int or Float arguments")
    _check_number("min", b, "Int or Float arguments")
    return _widen(a, b, _extremum(a, b, smaller=True))


def _max(a: Any, b: Any) -> Any:
    _check_number("max", a, "Int or Float arguments")
    _check_number("max", b, "Int or Float arguments")
    return _widen(a, b, _extremum(a, b, smaller=False))


def _extremum(a: Any, b: Any, *, smaller: bool) -> Any:
    """IEEE 754-2019 `minimum`/`maximum`, matching the backend's
    `llvm.minimum`/`llvm.maximum` — see docs/decisions.md ADR #45.

    Two cases make this more than `a < b ? a : b`, and both are cases
    where that form gives an answer no language agrees with:

    - **`nan` propagates.** The naive form is asymmetric — it answers
      `min(nan, 1.0) == 1.0` but `min(1.0, nan) == nan`, and worse, it
      answers `min(nan, 1.0) == max(nan, 1.0)`. Every comparison against
      `nan` is false, so the *second* operand always wins by default and
      the choice says nothing about which is smaller.
    - **`-0.0` sorts below `0.0`.** They compare equal, so the naive form
      returns whichever operand the comparison happened to fall through
      to. This is the rule `sort` already uses (spec/09's total order).
    """
    if isinstance(a, float) or isinstance(b, float):
        fa, fb = float(a), float(b)
        if fa != fa:
            return fa
        if fb != fb:
            return fb
        if fa == 0.0 and fb == 0.0:
            # Both zero, possibly with different signs. `copysign` reads
            # the sign bit without branching on a value that `==` cannot
            # tell apart.
            negative = math.copysign(1.0, fa) < 0
            return fa if negative == smaller else fb
    return a if ((a < b) if smaller else (a > b)) else b


def _widen(a: Any, b: Any, chosen: Any) -> Any:
    """`min`/`max` mix Int and Float the way `+` does: the Int widens and
    the result is a Float, whichever operand was selected."""
    if isinstance(a, float) or isinstance(b, float):
        return float(chosen)
    return chosen


def _sqrt(x: Any) -> float:
    value = _check_float("sqrt", x)
    # `nan`, not an exception: IEEE 754 says so, the native backend's
    # `llvm.sqrt` does so, and `math.sqrt(-1)` raising is Python's own
    # departure from the standard.
    if value < 0.0:
        return float("nan")
    return math.sqrt(value)


def _odd_integer(y: float) -> bool:
    return math.isfinite(y) and y == int(y) and int(y) % 2 != 0


def _pow(base: Any, exponent: Any) -> float:
    """`pow`, with C99's answers in the three places Python raises.

    The native backend calls `llvm.pow.f64`, which is libm's `pow` and
    follows C99 — it returns a value for every input. Python's
    `math.pow` raises for `pow(0, negative)`, for a negative base with a
    non-integer exponent, and on overflow. Those three are translated
    back here rather than allowed to become a runtime error `omni build`
    would never produce.
    """
    x = _check_float("pow", base)
    y = _check_float("pow", exponent)
    try:
        return math.pow(x, y)
    except ValueError:
        if x == 0.0:
            # pow(±0, y<0) is ±inf when y is an odd integer, else +inf.
            return math.copysign(math.inf, x) if _odd_integer(y) else math.inf
        # A negative base raised to a non-integer power has no real
        # answer, and C99 says `nan`.
        return math.nan
    except OverflowError:
        # The magnitude overflowed; the sign is negative only for a
        # negative base with an odd integer exponent.
        return -math.inf if (x < 0.0 and _odd_integer(y)) else math.inf


def float_remainder(left: float, right: float) -> float:
    """`%` on Floats, with C99's answers throughout.

    LLVM's `frem` is C's `fmod`: it truncates, so the remainder takes
    the sign of the *dividend*, and it returns a value for every input.
    Python's `math.fmod` raises for a non-finite dividend and for a zero
    divisor, and Python's own `%` operator floors instead of truncating
    — `-7.0 % 2.0` is `1.0` there and `-1.0` here. Both differences are
    resolved in this one function so the two runtimes cannot drift.
    """
    if math.isnan(left) or math.isnan(right) or math.isinf(left) or right == 0.0:
        return math.nan
    if math.isinf(right):
        return left
    return math.fmod(left, right)


#: The largest and smallest Float that `fptosi` can turn into an Int.
#: `2**63` itself is representable as a Float and is one past the top.
_INT_MAX_AS_FLOAT = 9223372036854775808.0


def _to_int_checked(name: str, value: float) -> int:
    """A Float that has already been rounded, narrowed to an Int.

    Out of range panics rather than producing the poison LLVM's `fptosi`
    would — including `nan` and the infinities, which no comparison
    admits and which therefore fall through the range test on their own.

    `value` stays a **Float** all the way to the message. Python's
    `math.floor` hands back an arbitrary-precision `int`, and rendering
    that would report `999999999999999879147136483328` where the native
    backend — which only ever had the double — reports `1e+30`.
    """
    if not (-_INT_MAX_AS_FLOAT <= value < _INT_MAX_AS_FLOAT):
        raise OmniRuntimeError(f"'{name}' result {stringify(value)} does not fit in an Int")
    return int(value)


def _rounded(name: str, x: Any, to_integer) -> int:
    value = _check_float(name, x)
    if not math.isfinite(value):
        return _to_int_checked(name, value)
    return _to_int_checked(name, float(to_integer(value)))


def _floor(x: Any) -> int:
    return _rounded("floor", x, math.floor)


def _ceil(x: Any) -> int:
    return _rounded("ceil", x, math.ceil)


def _round(x: Any) -> int:
    # Ties **away from zero**, matching C's `round`, Rust's `f64::round`
    # and `llvm.round`. Python's built-in `round` breaks ties to even —
    # `round(2.5)` is 2 there — so it cannot be used.
    return _rounded(
        "round", x, lambda v: math.floor(v + 0.5) if v >= 0 else math.ceil(v - 0.5)
    )


def _float_total_order_key(value: float) -> int:
    """IEEE 754 totalOrder, as a signed key — with every `nan` folded to
    one maximal value.

    `<` is not a total order on Float: it says nothing about `nan` and
    calls `-0.0` and `0.0` equal. An array containing either therefore
    has no single correct sorted form under `<`, and two implementations
    could disagree while both being right. totalOrder settles both, and
    agrees with `<` everywhere `<` has an answer. The transform is
    Rust's `f64::total_cmp`: reinterpret the bits, then flip the sign bit
    for positives and every other bit for negatives, turning
    sign-magnitude into two's complement.

    **The `nan` case is deliberately *not* totalOrder's.** totalOrder
    reads a `nan`'s sign bit, and IEEE 754 leaves the sign of a `nan`
    produced by an invalid operation **unspecified**: `0.0 / 0.0` is a
    *negative* `nan` when x86 computes it and a *positive* one when
    LLVM's constant folder does, so the same backend sorted the same
    array two ways depending on whether the expression was folded. That
    was found by `stress/numerics.om`. Every `nan` therefore gets one
    key, above every number including `inf`, so all of them compare
    equal to each other and sort last.
    """
    if math.isnan(value):
        return _INT_MAX
    bits = int.from_bytes(struct.pack(">d", value), "big", signed=True)
    return bits ^ ((bits >> 63) & 0x7FFFFFFFFFFFFFFF)


def _sort_key(values: list[Any], name: str):
    """The ordering `sort` uses for this Array's element type."""
    if not values:
        return lambda v: v
    first = values[0]
    if isinstance(first, bool):
        raise OmniRuntimeError(f"'{name}' has no built-in ordering for Bool values")
    if isinstance(first, float):
        return _float_total_order_key
    if isinstance(first, int):
        return lambda v: v
    if isinstance(first, str):
        # Byte order, because an Omni String is a byte array. UTF-8 is
        # designed so that byte order and code-point order agree, so this
        # only differs from Python's own `str` comparison for the
        # not-valid-UTF-8 slices `chars` can produce.
        return as_bytes
    raise OmniRuntimeError(
        f"'{name}' has no built-in ordering for {_type_name(first)} values — "
        f"sorting by a comparator needs function values (see docs/roadmap.md M35)"
    )


def _sort(arr: Any) -> None:
    if not isinstance(arr, list):
        raise OmniRuntimeError(f"'sort' expects an Array, got {_type_name(arr)}")
    key = _sort_key(arr, "sort")
    for value in arr:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise OmniRuntimeError(
                f"'sort' has no built-in ordering for {_type_name(value)} values — "
                f"sorting by a comparator needs function values (see docs/roadmap.md M35)"
            )
    # The order is *total* (see `_float_total_order_key`), so the sorted
    # array is a function of its input and any correct sort agrees with
    # the native introsort element for element. That is what makes the
    # differential test a check on the specification rather than on two
    # copies of one algorithm staying in step.
    arr.sort(key=key)
    return None


def _reverse(arr: Any) -> None:
    if not isinstance(arr, list):
        raise OmniRuntimeError(f"'reverse' expects an Array, got {_type_name(arr)}")
    arr.reverse()
    return None


# -- M33: the String library ---------------------------------------------
#
# Every function here is pure and returns a fresh String. The native
# backend implements each as an LLVM-level runtime helper rather than a
# libc call that allocates (`strtok`/`strdup`), because a buffer without
# an Omni header is exactly the leak M26b-2 closed — see
# `llvm_runtime.py`'s `string_*` helpers and ADR #43.
#
# The semantics that both runtimes have to agree on are written out in
# spec/09, not inferred from Python's own string methods. Three places
# Python would have silently disagreed: `.strip()` strips Unicode
# whitespace, `.upper()` is Unicode-aware, and `int()` accepts
# underscores, surrounding whitespace and arbitrary precision. Each is
# spelled out below instead of delegated.

#: ASCII whitespace, fixed so the two runtimes cannot drift. Deliberately
#: not `str.isspace()`, which is true for U+00A0 and a dozen others.
_WHITESPACE = " \t\n\r\v\f"


def _check_string(name: str, value: Any, what: str = "a String") -> str:
    if not isinstance(value, str):
        raise OmniRuntimeError(f"'{name}' expects {what}, got {_type_name(value)}")
    return value


def _split(s: Any, sep: Any) -> list[str]:
    text = _check_string("split", s)
    separator = _check_string("split", sep, "a String separator")
    if separator == "":
        raise OmniRuntimeError("'split' needs a non-empty separator")
    return text.split(separator)


def _join(parts: Any, sep: Any) -> str:
    if not isinstance(parts, list):
        raise OmniRuntimeError(f"'join' expects an Array of Strings, got {_type_name(parts)}")
    separator = _check_string("join", sep, "a String separator")
    for part in parts:
        _check_string("join", part, "an Array of Strings")
    return separator.join(parts)


def _trim(s: Any) -> str:
    return _check_string("trim", s).strip(_WHITESPACE)


def _trim_start(s: Any) -> str:
    return _check_string("trim_start", s).lstrip(_WHITESPACE)


def _trim_end(s: Any) -> str:
    return _check_string("trim_end", s).rstrip(_WHITESPACE)


#: ASCII-only case mapping, as a translation table. `str.upper()` would
#: map `ß` to `SS` and `ı` per locale — a table this milestone
#: deliberately does not ship (spec/09).
_TO_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_TO_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _upper(s: Any) -> str:
    return _check_string("upper", s).translate(_TO_UPPER)


def _lower(s: Any) -> str:
    return _check_string("lower", s).translate(_TO_LOWER)


def _replace(s: Any, old: Any, new: Any) -> str:
    text = _check_string("replace", s)
    target = _check_string("replace", old, "String arguments")
    replacement = _check_string("replace", new, "String arguments")
    if target == "":
        raise OmniRuntimeError("'replace' needs a non-empty string to replace")
    return text.replace(target, replacement)


def _repeat(s: Any, count: Any) -> str:
    text = _check_string("repeat", s)
    if not isinstance(count, int) or isinstance(count, bool):
        raise OmniRuntimeError(f"'repeat' expects an Int count, got {_type_name(count)}")
    if count < 0:
        raise OmniRuntimeError(f"'repeat' expects a non-negative count, got {count}")
    return text * count


def _find(s: Any, needle: Any) -> Any:
    text = _check_string("find", s)
    target = _check_string("find", needle, "a String needle")
    # A **byte** offset, so the answer is one `substring` can act on.
    index = as_bytes(text).find(as_bytes(target))
    # An Option, never -1: a sentinel that indexes the string when it is
    # not checked is the wrong answer in a language with Option.
    return NoneValue() if index < 0 else SomeValue(index)


def _starts_with(s: Any, prefix: Any) -> bool:
    return _check_string("starts_with", s).startswith(
        _check_string("starts_with", prefix, "a String prefix")
    )


def _ends_with(s: Any, suffix: Any) -> bool:
    return _check_string("ends_with", s).endswith(
        _check_string("ends_with", suffix, "a String suffix")
    )


def _substring(s: Any, start: Any, end: Any) -> str:
    text = _check_string("substring", s)
    for name, value in (("start", start), ("end", end)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise OmniRuntimeError(
                f"'substring' expects an Int {name}, got {_type_name(value)}"
            )
    # Half-open and bounds-checked, exactly like `arr[i]`: a substring
    # request that is out of range is a bug, not a value to clamp.
    # Python would silently clamp and hand back a shorter string.
    raw = as_bytes(text)
    if start < 0 or end < start or end > len(raw):
        raise OmniRuntimeError(
            f"substring {start}..{end} out of range for String of length {len(raw)}"
        )
    return from_bytes(raw[start:end])


def _chars(s: Any) -> list[str]:
    # One length-1 String per **byte**, so a multi-byte character comes
    # back as its individual bytes — what the native backend does, and
    # what spec/09 documents.
    raw = as_bytes(_check_string("chars", s))
    return [from_bytes(raw[i : i + 1]) for i in range(len(raw))]


def _to_int(s: Any) -> Any:
    text = _check_string("to_int", s)
    digits = text[1:] if text[:1] in ("+", "-") else text
    if not digits or not all("0" <= c <= "9" for c in digits):
        return NoneValue()
    value = int(text)
    # Out of range is `none`, not a wrapped value — Python's ints are
    # arbitrary precision, so this is the only place the check can live.
    if value < _INT_MIN or value > _INT_MAX:
        return NoneValue()
    return SomeValue(value)


def _is_float_literal(text: str) -> bool:
    """The grammar spec/09 documents: sign, digits, at most one `.`, and
    an optional exponent. Written out rather than delegated to `float()`
    or `strtod`, both of which also accept `inf`, `nan` and hex floats —
    text the two runtimes would then have to agree about by accident."""
    body = text[1:] if text[:1] in ("+", "-") else text
    mantissa, exponent = body, ""
    for marker in ("e", "E"):
        if marker in body:
            mantissa, _, exponent = body.partition(marker)
            break
    whole, dot, fraction = mantissa.partition(".")
    if not (whole + fraction) or not all("0" <= c <= "9" for c in whole + fraction):
        return False
    if dot and not mantissa.count(".") == 1:
        return False
    if "e" in body or "E" in body:
        digits = exponent[1:] if exponent[:1] in ("+", "-") else exponent
        if not digits or not all("0" <= c <= "9" for c in digits):
            return False
    return True


def _to_float(s: Any) -> Any:
    text = _check_string("to_float", s)
    if not _is_float_literal(text):
        return NoneValue()
    return SomeValue(float(text))


def _to_string(value: Any) -> str:
    return stringify(value)


def _assert(cond: Any, msg: Any) -> None:
    # Reached only when `assert` is called as a value (it never is
    # today). The path a program takes is `Interpreter._eval_assert`,
    # which evaluates `msg` only when the assertion fails — see its
    # docstring and ADR #42. Kept here, with matching wording, so the
    # builtin is still a complete function rather than a stub that lies
    # about what `assert` does.
    if not isinstance(cond, bool):
        raise OmniRuntimeError(f"'assert' expects a Bool condition, got {_type_name(cond)}")
    if not cond:
        raise OmniRuntimeError(f"assertion failed: {stringify(msg)}")
    return None


def _panic(msg: Any) -> None:
    # `stringify`, not an f-string: the native backend renders the same
    # message with `to_str`, and a Python f-string prints `True` where
    # both of those print `true`. M31 requires the two to agree byte for
    # byte, and the only way to guarantee that is one renderer.
    raise OmniRuntimeError(f"panic: {stringify(msg)}")


def _is_some(opt: Any) -> bool:
    return isinstance(opt, SomeValue)


def _is_none(opt: Any) -> bool:
    return isinstance(opt, NoneValue)


def _unwrap(v: Any) -> Any:
    # Works on both Option and Result — same as Rust, where .unwrap() is
    # the shared convention for "give me the success payload or panic,"
    # not two differently-named functions. `?` is still the primary way
    # to handle a Result, but it only works inside a function whose own
    # return type is Result-shaped (or unannotated); code that wants to
    # unwrap-or-panic instead (e.g. a driver that already reported the
    # error and knows the value is Ok) had no way to get the payload out
    # at all before this — added as a Phase B discovery, see
    # spec/10-self-hosting.md.
    if isinstance(v, SomeValue):
        return v.value
    if isinstance(v, NoneValue):
        raise OmniRuntimeError("called 'unwrap' on a 'none' value")
    if isinstance(v, OkValue):
        return v.value
    if isinstance(v, ErrValue):
        raise OmniRuntimeError(f"called 'unwrap' on an Err value: {_stringify_err(v.error)}")
    raise OmniRuntimeError(f"'unwrap' expects an Option or Result value, got {_type_name(v)}")


def _stringify_err(e: Any) -> str:
    return stringify(e)


def _is_ok(r: Any) -> bool:
    return isinstance(r, OkValue)


def _is_err(r: Any) -> bool:
    return isinstance(r, ErrValue)


def _unwrap_err(r: Any) -> Any:
    # Symmetric with unwrap/is_some/is_none for Option — Result previously
    # had no direct inspection at all, only `?`-propagation, which isn't
    # usable by a caller that wants to report an error instead of
    # propagating it further (e.g. a CLI driver). Added as a Phase B
    # prerequisite (a self-hosted compiler's main() needs this).
    if isinstance(r, ErrValue):
        return r.error
    if isinstance(r, OkValue):
        raise OmniRuntimeError("called 'unwrap_err' on an 'Ok' value")
    raise OmniRuntimeError(f"'unwrap_err' expects a Result value, got {_type_name(r)}")


def _os_error(exc: OSError) -> str:
    """The message an I/O failure reports, in both runtimes.

    `strerror(errno)` and nothing else. M38 gave the native backend real
    `read_file`/`write_file`, and `str(OSError)` — "[Errno 2] No such
    file or directory: 'x'" — is a Python rendering a C program has no
    way to reproduce. `OSError.strerror` *is* `strerror(errno)`, so
    reporting that leaves both runtimes saying the same words, and the
    path is already something the calling program knows."""
    return exc.strerror or str(exc)


def _read_file(path: Any) -> Any:
    # Not part of decisions.md's original v1 stdlib scope (which
    # explicitly deferred file I/O) — added as prerequisite
    # infrastructure for Phase B: a self-hosted compiler running as an
    # ordinary Omni program has no other way to read the source file
    # it's compiling. See spec/09-standard-library.md.
    if not isinstance(path, str):
        raise OmniRuntimeError(f"'read_file' expects a String path, got {_type_name(path)}")
    # **Binary mode, because an Omni String is a byte array** (spec/09,
    # and `values.as_bytes`). A compiled binary's `read_file` is a
    # `read(2)` into an `i8*` and so reads any file at all; the text
    # layer here refused a file that is not valid UTF-8, with an
    # uncaught `UnicodeDecodeError` rather than an `Err`. Same bug class
    # as `len("Ω")` (ADR #43): the interpreter carrying a String as a
    # Python `str` is an implementation detail that must not change what
    # a program can do. `from_bytes` uses `surrogateescape`, so the
    # round trip is total.
    try:
        with open(path, "rb") as f:
            text = from_bytes(f.read())
    except OSError as e:
        return ErrValue(_os_error(e))
    # **An Omni String contains no NUL byte** (spec/09). A compiled
    # binary holds one as a NUL-terminated `i8*` with no length beside
    # it, so `len(s)` is `strlen` — and a file with an embedded NUL made
    # `omni run` answer 3 where a compiled program answered 1, on the
    # same input. `read_file` reads *text*; a NUL byte means it is not
    # text, and saying so is both the honest answer and the one that
    # keeps the two runtimes agreeing. It is also what makes a String a
    # safe `const char*` at the FFI boundary — see ADR #55.
    if "\0" in text:
        return ErrValue(
            f"{path} contains a NUL byte, so it is not text — an Omni String is "
            f"NUL-terminated and cannot hold one"
        )
    return OkValue(text)


def _io_path(who: str, path: Any) -> str:
    if not isinstance(path, str):
        raise OmniRuntimeError(f"'{who}' expects a String path, got {_type_name(path)}")
    return path


def _exists(path: Any) -> Any:
    """`exists(path) -> Bool`.

    A plain `Bool`, not a `Result`: "it is not there" *is* the answer to
    this question, and wrapping it would make every caller unwrap an
    `Err` that only ever means the same thing the `false` means.
    """
    import os

    return os.path.exists(_io_path("exists", path))


def _is_dir(path: Any) -> Any:
    """`is_dir(path) -> Bool` — false for a file, and false for nothing."""
    import os

    return os.path.isdir(_io_path("is_dir", path))


def _file_size(path: Any) -> Any:
    """`file_size(path) -> Result<Int, String>` — bytes, or why not."""
    import os

    target = _io_path("file_size", path)
    try:
        return OkValue(os.path.getsize(target))
    except OSError as e:
        return ErrValue(_os_error(e))


def _mkdir(path: Any) -> Any:
    """`mkdir(path) -> Result<Bool, String>` — parents too, idempotent.

    `mkdir -p`'s behaviour rather than `mkdir`'s, and an existing
    directory is success. Both choices are "what the caller wanted
    anyway": creating one level at a time is a loop every caller would
    write, and treating an existing directory as failure means every
    caller writes `if !exists(p) { mkdir(p) }`, which is a race as well
    as noise.
    """
    import os

    target = _io_path("mkdir", path)
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _append_file(path: Any, contents: Any) -> Any:
    """`append_file(path, contents) -> Result<Bool, String>`.

    Creates the file if it is not there. Binary mode for `write_file`'s
    reason: an Omni String is a byte array, and the text layer refuses
    bytes that a compiled binary's `write(2)` accepts.
    """
    target = _io_path("append_file", path)
    if not isinstance(contents, str):
        raise OmniRuntimeError(
            f"'append_file' expects String contents, got {_type_name(contents)}"
        )
    try:
        with open(target, "ab") as handle:
            handle.write(as_bytes(contents))
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _list_dir(path: Any) -> Any:
    """`list_dir(path) -> Result<Array<String>, String>` — names, sorted.

    **Sorted, and that is not a convenience.** `readdir(3)` returns
    entries in whatever order the filesystem keeps them and
    `os.listdir` returns whatever order it got; those are not the same
    order, so an unsorted answer would make the two runtimes print
    different things for the same directory. Sorting makes the result a
    function of the directory's contents.

    Names only, not paths: joining is the caller's business and it
    already knows the directory it asked about.

    `.` and `..` are not included, matching `os.listdir` and every
    high-level API; a caller walking a tree does not want them and
    forgetting to skip them is how a walk becomes infinite.
    """
    import os

    target = _io_path("list_dir", path)
    try:
        names = sorted(os.listdir(target))
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(names)


def _byte_at(s: Any, index: Any) -> Any:
    r"""`byte_at(s, i)` — the value of the byte at `i`, 1..255.

    **The gap this closes.** An Omni String is a byte array (spec/09),
    and until now there was no conversion between a byte and a number in
    *either* direction: `s[i]` gives a length-1 String and `to_int`
    only parses digits. So UTF-8 encoding, hex, base64 and any hash
    could not be written in Omni at all — which is how a JSON parser
    discovered it, needing `\uXXXX` to become bytes.

    Bounds-checked with `s[i]`'s own wording, because it is the same
    question asked for a number instead of a String.
    """
    text = _check_string("byte_at", s)
    if not isinstance(index, int) or isinstance(index, bool):
        raise OmniRuntimeError(
            f"'byte_at' expects an Int index, got {_type_name(index)}"
        )
    raw = as_bytes(text)
    if index < 0 or index >= len(raw):
        raise OmniRuntimeError(
            f"index {index} out of range for String of length {len(raw)}"
        )
    return raw[index]


def _from_byte(value: Any) -> Any:
    """`from_byte(v)` — a length-1 String holding byte `v`.

    **Rejects 0**, and that is not an arbitrary restriction: an Omni
    String is NUL-terminated and cannot hold a NUL (spec/09, ADR #43).
    A `from_byte(0)` that returned a String would be a String whose
    `len` disagreed between the two runtimes.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise OmniRuntimeError(
            f"'from_byte' expects an Int, got {_type_name(value)}"
        )
    if value == 0:
        raise OmniRuntimeError(
            "'from_byte' cannot make a String from byte 0 — an Omni String is "
            "NUL-terminated and cannot hold one"
        )
    if value < 0 or value > 255:
        raise OmniRuntimeError(
            f"'from_byte' expects a byte value from 1 to 255, got {value}"
        )
    return from_bytes(bytes([value]))


#: How many bytes a single `read(2)` on stdin asks for. The native
#: reader keeps a buffer this size; the interpreter leans on Python's
#: own buffered reader and so needs no equivalent. 64 KiB because a
#: syscall per line is what makes a naive line reader slow, and this is
#: the size every stdio implementation settled on.
STDIN_BUFFER_BYTES = 65536


def _stdin_text(raw: bytes, who: str) -> str:
    """Bytes off stdin as an Omni String, or a panic saying why not.

    **An Omni String contains no NUL byte** (spec/09): a compiled binary
    holds one as a NUL-terminated `i8*`, so `len(s)` is `strlen` and an
    embedded NUL would make the two runtimes answer differently about
    the same input — the bug ADR #43 recorded for `read_file`.

    `read_file` can report that as an `Err` because it already returns a
    `Result`. `read_line` returns `Option<String>`, where `none` means
    end of input and must not also mean "unreadable", so this is a
    panic. The wording matches `read_file`'s so the cause reads the same
    whichever one hit it.
    """
    text = from_bytes(raw)
    if "\0" in text:
        raise OmniRuntimeError(
            f"'{who}' read a NUL byte from stdin, so the input is not text — an "
            f"Omni String is NUL-terminated and cannot hold one"
        )
    return text


def _strip_eol(text: str) -> str:
    """Drop one trailing line terminator, `\r\n` or `\n`.

    **Stripped rather than kept, deliberately.** Python and Rust both
    hand back the newline and every caller then trims it; Go's
    `bufio.Scanner` strips it and nobody asks for it back. The common
    case is "read a line and use it", and a terminator that survives
    into a comparison is the mistake this prevents. `read_all` keeps
    every byte, so nothing is unreachable.
    """
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _read_line() -> Any:
    """`read_line() -> Option<String>` — `none` at end of input."""
    import sys

    raw = sys.stdin.buffer.readline()
    if raw == b"":
        return NoneValue()
    return SomeValue(_strip_eol(_stdin_text(raw, "read_line")))


def _read_all() -> Any:
    """`read_all() -> String` — every remaining byte of stdin.

    The empty String at end of input rather than an `Option`: "nothing
    left" and "an empty input" are the same thing to a caller that is
    about to parse the whole of it, and a `Result` would be a second
    error convention for the same failure `read_line` panics on.
    """
    import sys

    return _stdin_text(sys.stdin.buffer.read(), "read_all")


def _write_file(path: Any, contents: Any) -> Any:
    if not isinstance(path, str):
        raise OmniRuntimeError(f"'write_file' expects a String path, got {_type_name(path)}")
    if not isinstance(contents, str):
        raise OmniRuntimeError(f"'write_file' expects String contents, got {_type_name(contents)}")
    # Binary mode, for the reason `read_file` above uses it — and this
    # half was load-bearing: **`compiler/bootstrap.sh`, Phase B's
    # self-hosting fixed-point proof, could not run at all.** `omnic`
    # reads its own source, slices it bytewise (`s[i]` indexes bytes),
    # and writes the result; a slice that cut a multi-byte character in
    # half holds surrogate escapes, and Python's text layer refuses to
    # encode those — `UnicodeEncodeError`, uncaught, mid-proof. The
    # native `write_file` is a `write(2)` of the String's bytes and has
    # never had the problem.
    #
    # `print` already does exactly this, catching the same error and
    # writing raw bytes (interpreter.py's `_print`) so that both
    # runtimes put the same bytes on stdout. This is that fix applied to
    # the other place a String leaves the process.
    try:
        with open(path, "wb") as f:
            f.write(as_bytes(contents))
        return OkValue(None)
    except OSError as e:
        return ErrValue(_os_error(e))


def _wrapping(op: str) -> Callable[..., Any]:
    """M41 — `wrapping_add`/`wrapping_sub`/`wrapping_mul`.

    Omni's ordinary `+`/`-`/`*` panic on overflow (ADR #45/#49), which is
    right for arithmetic and wrong for the one place modular arithmetic
    *is* the intent: hashes, PRNGs, checksums. FNV-1a is not a
    computation that overflowed — multiplying mod 2^64 is its
    definition.

    Spelled as named functions rather than Swift's `&+`/`&*` operators
    on purpose. Wrapping is rare and load-bearing; a reader should not
    have to know that one glyph differs from another to see that this
    multiply is modular. Omni's pitch is readability, and `wrapping_mul`
    reads.

    The width comes from the call's static type, applied by the
    interpreter (`_eval_CallExpr`) — these return the unbounded Python
    answer and are truncated there, exactly as the operators are.
    """

    def apply(left: Any, right: Any) -> Any:
        for value in (left, right):
            if not isinstance(value, int) or isinstance(value, bool):
                raise OmniRuntimeError(
                    f"'wrapping_{op}' expects integers, got {_type_name(value)}"
                )
        if op == "add":
            return left + right
        if op == "sub":
            return left - right
        return left * right

    return apply


# -- M48: randomness ---------------------------------------------------
#
# **One builtin, and it has to be one.** A cryptographically secure
# random number generator cannot be written in Omni: it needs the
# operating system's entropy pool, and anything else — a seeded PRNG, a
# hash of the clock — is predictable and therefore not random for any
# purpose that matters. So this is the primitive, and `std/crypto.om`
# builds everything else on it.
#
# **`Array<Int>`, not `String`.** Random bytes include `0x00`, and an
# Omni String is NUL-terminated *and* carries a cached length, so a
# String holding a zero byte would have a length that disagrees with its
# bytes. That is the same invariant that makes `from_byte(0)` a refusal
# (ADR #74). An array of byte values has no such constraint, and
# `crypto.hex_encode` turns it into text when text is what is wanted.


def _random_bytes(count: Any) -> Any:
    """`random_bytes(n) -> Result<Array<Int>, String>` — `n` CSPRNG bytes.

    `os.urandom` here; `getentropy(2)` in the native backend. Both draw
    from the same kernel pool, so neither is a fallback for the other
    and there is no seeding to get wrong.

    A `Result` rather than a panic because the draw genuinely can fail:
    on a system with no entropy source `getentropy` returns `ENOSYS`,
    and a program that needs a key is better told than killed.
    """
    import os

    if isinstance(count, bool) or not isinstance(count, int):
        return ErrValue(
            f"'random_bytes' expects an Int, got {_type_name(count)}"
        )
    if count < 0:
        return ErrValue(f"'random_bytes' cannot draw {count} bytes")
    try:
        return OkValue([byte for byte in os.urandom(count)])
    except OSError as e:
        return ErrValue(_os_error(e))


# -- M47: the process and its environment -----------------------------
#
# The environment, the working directory, and the three filesystem
# mutations M44 left out (`remove_file`, `rename`, `rmdir`).
#
# **`getenv` is an `Option`, not a `String`.** An absent variable and
# one set to the empty string are different states, and every caller
# that cares has to be able to tell them apart — `PAGER=""` means "no
# pager", not "no preference". Returning `""` for both would make that
# distinction unavailable with no way to get it back.
#
# **Mutating the environment returns a `Result`** because `setenv` can
# fail: an empty name, or a name containing `=`, is `EINVAL`. The
# obvious signature of `setenv(k, v)` returning nothing would discard
# a real error.


def _getenv(name: Any) -> Any:
    """`getenv(name) -> Option<String>` — absent is `none`."""
    import os

    key = _io_path("getenv", name)
    value = os.environ.get(key)
    return NoneValue() if value is None else SomeValue(value)


def _setenv(name: Any, value: Any) -> Any:
    """`setenv(name, value) -> Result<Bool, String>`.

    Refuses an empty name and a name containing `=`, which is what
    `setenv(3)` does with `EINVAL` — checked here rather than left to
    the OS so that both runtimes refuse identically, since CPython's
    `os.environ` raises a `ValueError` for its own reasons at its own
    times.
    """
    import os

    key = _io_path("setenv", name)
    text = _io_path("setenv", value)
    if key == "" or "=" in key or "\0" in key:
        return ErrValue(
            f"'{key}' is not a usable environment variable name"
        )
    try:
        os.environ[key] = text
    except (OSError, ValueError) as e:
        return ErrValue(str(e))
    return OkValue(True)


def _unsetenv(name: Any) -> Any:
    """`unsetenv(name) -> Result<Bool, String>`.

    Removing a name that is not there is **success**, matching
    `unsetenv(3)` and the reasoning behind `mkdir -p`: the caller wanted
    the name gone and it is gone.
    """
    import os

    key = _io_path("unsetenv", name)
    if key == "" or "=" in key:
        return ErrValue(f"'{key}' is not a usable environment variable name")
    os.environ.pop(key, None)
    return OkValue(True)


def _environ() -> Any:
    """`environ() -> Map<String, String>` — a snapshot, not a view.

    A copy, so iterating it while calling `setenv` is well defined. A
    live view would need the Map to be a different kind of object than
    every other Map in the language.
    """
    import os

    return dict(os.environ)


def _cwd() -> Any:
    """`cwd() -> Result<String, String>`.

    A `Result` because it genuinely fails: the directory can be deleted
    while the process is in it, and then `getcwd(3)` returns `ENOENT`.
    """
    import os

    try:
        return OkValue(os.getcwd())
    except OSError as e:
        return ErrValue(_os_error(e))


def _chdir(path: Any) -> Any:
    """`chdir(path) -> Result<Bool, String>`."""
    import os

    target = _io_path("chdir", path)
    try:
        os.chdir(target)
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _remove_file(path: Any) -> Any:
    """`remove_file(path) -> Result<Bool, String>` — `unlink(2)`.

    Named `remove_file` rather than `remove` because `remove` is already
    the Map builtin, and rather than `unlink` because that name explains
    the implementation instead of the intent. It refuses a directory,
    which `unlink` does for us: `rmdir` is the one for those.
    """
    import os

    target = _io_path("remove_file", path)
    try:
        os.unlink(target)
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _rmdir(path: Any) -> Any:
    """`rmdir(path) -> Result<Bool, String>` — one empty directory.

    **Not recursive, deliberately.** `rm -rf` as a one-call builtin is
    an unbounded delete behind a short name, and the usual mistake —
    a path that is empty or `/` — destroys everything reachable.
    A caller that wants a tree can walk it with `list_dir` and see the
    recursion in its own code.
    """
    import os

    target = _io_path("rmdir", path)
    try:
        os.rmdir(target)
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _rename(source: Any, destination: Any) -> Any:
    """`rename(from, to) -> Result<Bool, String>` — `rename(2)`.

    Atomic within one filesystem, which is what makes it the way to
    publish a file written under a temporary name. Across filesystems it
    fails with `EXDEV` rather than silently copying, and the error says
    so.
    """
    import os

    src = _io_path("rename", source)
    dst = _io_path("rename", destination)
    try:
        os.rename(src, dst)
    except OSError as e:
        return ErrValue(_os_error(e))
    return OkValue(True)


def _pid() -> Any:
    """`pid() -> Int` — this process's id. Cannot fail."""
    import os

    return os.getpid()


# -- M46: time --------------------------------------------------------
#
# **Nanoseconds as an `Int`, not seconds as a `Float`.** A Float carries
# 53 bits of mantissa; epoch nanoseconds today need 61, so a Float
# `now()` silently loses a few hundred nanoseconds and loses more every
# year. CPython split `time.time()` from `time.time_ns()` for exactly
# this reason (PEP 564). The primitive is therefore exact and
# `std/time.om` offers the Float form on top, where the caller can see
# the precision being given away.
#
# **Two clocks, because neither can do the other's job.** `now_ns` is
# the wall clock: it is what a timestamp means, and it can jump
# backwards when NTP corrects it. `monotonic_ns` only ever moves
# forward, so it is what a *duration* must be measured with, and its
# origin is arbitrary — comparing two monotonic readings from different
# processes is meaningless.


def _now_ns() -> Any:
    """`now_ns() -> Int` — nanoseconds since the Unix epoch (UTC).

    Not for measuring elapsed time: this clock is adjustable, so a
    duration computed from two readings can be negative. `monotonic_ns`
    is the one for that.
    """
    import time

    return time.time_ns()


def _monotonic_ns() -> Any:
    """`monotonic_ns() -> Int` — nanoseconds from an arbitrary origin.

    Only the *difference* between two readings means anything. The
    native backend reads `CLOCK_UPTIME_RAW` on Darwin and
    `CLOCK_MONOTONIC` on Linux, which is what CPython's
    `time.monotonic_ns()` reads on each — measured, not assumed, because
    Darwin's `CLOCK_MONOTONIC` is a *different* clock that also counts
    time the machine spent asleep. See `RuntimeHelpers._clock_id`.
    """
    import time

    return time.monotonic_ns()


def _sleep_ns(nanoseconds: Any) -> Any:
    """`sleep_ns(n)` — suspend for at least `n` nanoseconds.

    **A non-positive `n` does not sleep**, rather than failing. A
    duration is usually computed — `deadline - monotonic_ns()` — and
    goes negative exactly when the deadline has already passed, so every
    caller would otherwise wrap this in `if left > 0`. The same
    reasoning that makes `mkdir` idempotent. CPython's `time.sleep`
    raises on a negative argument and `nanosleep(2)` returns `EINVAL`;
    both are the wrong answer for a caller doing arithmetic.
    """
    import time

    if isinstance(nanoseconds, bool) or not isinstance(nanoseconds, int):
        raise OmniRuntimeError(
            f"'sleep_ns' expects an Int, got {_type_name(nanoseconds)}"
        )
    if nanoseconds > 0:
        time.sleep(nanoseconds / 1_000_000_000)
    return None


BUILTINS: dict[str, tuple[int, Callable[..., Any]]] = {
    "push": (2, _array_push),
    "pop": (1, _array_pop),
    "len": (1, _len),
    "keys": (1, _map_keys),
    "values": (1, _map_values),
    "has": (2, _map_has),
    "remove": (2, _map_remove),
    "assert": (2, _assert),
    "panic": (1, _panic),
    "Some": (1, lambda v: SomeValue(v)),
    "is_some": (1, _is_some),
    "is_none": (1, _is_none),
    "unwrap": (1, _unwrap),
    "is_ok": (1, _is_ok),
    "is_err": (1, _is_err),
    "unwrap_err": (1, _unwrap_err),
    "exists": (1, _exists),
    "is_dir": (1, _is_dir),
    "file_size": (1, _file_size),
    "mkdir": (1, _mkdir),
    "append_file": (2, _append_file),
    "list_dir": (1, _list_dir),
    "byte_at": (2, _byte_at),
    "from_byte": (1, _from_byte),
    "read_file": (1, _read_file),
    "read_line": (0, _read_line),
    "read_all": (0, _read_all),
    # M46 — time.
    "now_ns": (0, _now_ns),
    "monotonic_ns": (0, _monotonic_ns),
    "sleep_ns": (1, _sleep_ns),
    # M47 — the process and its environment.
    "getenv": (1, _getenv),
    "setenv": (2, _setenv),
    "unsetenv": (1, _unsetenv),
    "environ": (0, _environ),
    "cwd": (0, _cwd),
    "chdir": (1, _chdir),
    "remove_file": (1, _remove_file),
    "rmdir": (1, _rmdir),
    "rename": (2, _rename),
    "pid": (0, _pid),
    # M48 — randomness.
    "random_bytes": (1, _random_bytes),
    "write_file": (2, _write_file),
    # M33 — the String library.
    "split": (2, _split),
    "join": (2, _join),
    "trim": (1, _trim),
    "trim_start": (1, _trim_start),
    "trim_end": (1, _trim_end),
    "upper": (1, _upper),
    "lower": (1, _lower),
    "replace": (3, _replace),
    "repeat": (2, _repeat),
    "find": (2, _find),
    "starts_with": (2, _starts_with),
    "ends_with": (2, _ends_with),
    "substring": (3, _substring),
    "chars": (1, _chars),
    "to_int": (1, _to_int),
    "to_float": (1, _to_float),
    "to_string": (1, _to_string),
    # M34 — numbers and Array ordering.
    "abs": (1, _abs),
    "min": (2, _min),
    "max": (2, _max),
    "sqrt": (1, _sqrt),
    "pow": (2, _pow),
    "floor": (1, _floor),
    "ceil": (1, _ceil),
    "round": (1, _round),
    "sort": (1, _sort),
    "reverse": (1, _reverse),
    # M41 — modular arithmetic, for the code that means it.
    "wrapping_add": (2, _wrapping("add")),
    "wrapping_sub": (2, _wrapping("sub")),
    "wrapping_mul": (2, _wrapping("mul")),
}
