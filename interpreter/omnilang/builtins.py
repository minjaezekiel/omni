"""Pure-Python stdlib builtins that need no interpreter callback — Array/
Map operations, assert/panic, and Option constructors/accessors. `map`/
`filter`/`reduce` need to invoke an Omni-level callback function and so
live in interpreter.py's _install_builtins instead, alongside `print`/
`Ok`/`Err`.

Registered as (arity, fn) pairs in BUILTINS; see spec/09-standard-library.md.
"""

from __future__ import annotations

from typing import Any, Callable

from .errors import OmniRuntimeError
from .values import ErrValue, NoneValue, OkValue, SomeValue, equals, stringify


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
        return "nil"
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
    if isinstance(value, (list, dict, str)):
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


def _read_file(path: Any) -> Any:
    # Not part of decisions.md's original v1 stdlib scope (which
    # explicitly deferred file I/O) — added as prerequisite
    # infrastructure for Phase B: a self-hosted compiler running as an
    # ordinary Omni program has no other way to read the source file
    # it's compiling. See spec/09-standard-library.md.
    if not isinstance(path, str):
        raise OmniRuntimeError(f"'read_file' expects a String path, got {_type_name(path)}")
    try:
        with open(path, "r") as f:
            return OkValue(f.read())
    except OSError as e:
        return ErrValue(str(e))


def _write_file(path: Any, contents: Any) -> Any:
    if not isinstance(path, str):
        raise OmniRuntimeError(f"'write_file' expects a String path, got {_type_name(path)}")
    if not isinstance(contents, str):
        raise OmniRuntimeError(f"'write_file' expects String contents, got {_type_name(contents)}")
    try:
        with open(path, "w") as f:
            f.write(contents)
        return OkValue(None)
    except OSError as e:
        return ErrValue(str(e))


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
    "read_file": (1, _read_file),
    "write_file": (2, _write_file),
}
