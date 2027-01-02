"""M38 — the FFI boundary, for the reference interpreter.

The native backend reaches a C function by declaring it and letting the
linker resolve it; `omni run` reaches the *same* function through
`ctypes`, which is the stdlib's own implementation of the same C ABI.
Both runtimes therefore call the real library, which is the only way the
byte-for-byte "native stdout == interpreter stdout" bar can survive FFI
existing at all.

Everything crossing the boundary is a scalar passed in a register
(`TypeChecker._check_ffi_type` refuses the rest, at declaration time).
No Omni memory is handed to foreign code and no foreign pointer enters
the ARC graph — that restriction *is* Omni's FFI safety story, in place
of the `unsafe` block the language deliberately doesn't have. ADR #51.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys
from typing import Any, Callable, Iterable

from . import ast_nodes as ast
from .errors import OmniRuntimeError

#: Omni type name -> ctypes type. The widths are the ones spec/11 pins:
#: `Int` is Omni's 64-bit default integer, so it maps to `int64_t`, not
#: to C's `int`. Calling a C function declared `int` therefore needs
#: `Int32` on the Omni side, and saying so is the point.
_CTYPE = {
    "Int": ctypes.c_int64,
    "Float": ctypes.c_double,
    "Bool": ctypes.c_bool,
    "Int8": ctypes.c_int8,
    "Int16": ctypes.c_int16,
    "Int32": ctypes.c_int32,
    "Int64": ctypes.c_int64,
    "UInt8": ctypes.c_uint8,
    "UInt16": ctypes.c_uint16,
    "UInt32": ctypes.c_uint32,
    "UInt64": ctypes.c_uint64,
    # M41 — a borrowed `const char*`. `c_char_p` takes `bytes`, and
    # `FFI_ARG_CHECK` below encodes the Omni String to UTF-8 to produce
    # them: an Omni String *is* UTF-8, so the bytes a compiled binary
    # passes and the bytes ctypes passes are the same bytes.
    "String": ctypes.c_char_p,
}

#: Libraries that are part of Windows' C runtime rather than files of
#: their own. A linked program always has it, so neither needs a `-l`.
_WINDOWS_CRT_STEMS = frozenset({"c", "m"})

_BOUNDS = {
    name: ((-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1))
    for name, bits, signed in (
        ("Int", 64, True),
        ("Int8", 8, True),
        ("Int16", 16, True),
        ("Int32", 32, True),
        ("Int64", 64, True),
        ("UInt8", 8, False),
        ("UInt16", 16, False),
        ("UInt32", 32, False),
        ("UInt64", 64, False),
    )
}


def _int_arg(type_name: str) -> Callable[[Any, str], Any]:
    low, high = _BOUNDS[type_name]

    def convert(value: Any, fn_name: str) -> Any:
        if not low <= value <= high:
            raise OmniRuntimeError(
                f"argument {value} to extern function '{fn_name}' doesn't fit in "
                f"{type_name} — a value silently truncated at the C boundary is a "
                f"wrong answer, so it's refused"
            )
        return value

    return convert


def _passthrough(value: Any, fn_name: str) -> Any:
    return value


#: Per-declared-type argument check, applied before the call. Keyed by
#: the *annotation's* name, which the checker has already validated.
def _string_arg(value: Any, fn_name: str) -> Any:
    """An Omni String as the `const char*` a C function receives.

    Omni Strings are NUL-terminated and contain no interior NUL
    (spec/09), so the compiled backend hands over its `i8*` untouched
    and this hands over the same bytes. The check is still here because
    `ctypes` would silently truncate at an embedded NUL, and a silently
    truncated argument is the kind of wrong answer the whole FFI design
    exists to refuse."""
    encoded = value.encode("utf-8")
    if b"\x00" in encoded:
        raise OmniRuntimeError(
            f"the String passed to extern function '{fn_name}' contains a NUL byte — "
            f"a C function would see only the bytes before it"
        )
    return encoded


FFI_ARG_CHECK: dict[str, Callable[[Any, str], Any]] = {
    **{name: _int_arg(name) for name in _BOUNDS},
    "Float": _passthrough,
    "Bool": _passthrough,
    "String": _string_arg,
}


def _library_path(stem: str) -> str | None:
    """`ctypes.util.find_library`, plus the two names it cannot answer
    on Windows. There is no `libc` or `libm` there: both are the
    Universal C Runtime, which is also what a compiled binary links."""
    if sys.platform == "win32" and stem in _WINDOWS_CRT_STEMS:
        return "ucrtbase"
    return ctypes.util.find_library(stem)


def _load(lib: str, decl_name: str) -> ctypes.CDLL:
    # `"libm"` is what the source writes and `-lm` is what the linker is
    # given; `find_library` takes the linker's spelling, so the `lib`
    # prefix comes off here and nowhere else.
    path = _library_path(library_stem(lib)) or lib
    try:
        return ctypes.CDLL(path)
    except OSError as exc:
        raise OmniRuntimeError(
            f"extern function '{decl_name}': couldn't load library \"{lib}\" — {exc}"
        ) from exc


_FFLUSH: "Callable[..., Any] | None" = None


def _sync_output() -> None:
    """Drain both stdout buffers around a foreign call.

    A compiled Omni program and the C function it calls share one
    stdout, so their output interleaves in the order it was written.
    `omni run` has *two* buffers — Python's, which `println` writes to,
    and libc's, which a called `puts` writes to — and they flush at
    different times, so the same program printed the same bytes in a
    different order. That is a hole in the byte-for-byte bar, not a
    cosmetic difference.

    Flushing Python's side before the call and libc's after it makes the
    interleaving match. Both are cheap when there is nothing buffered,
    and they are paid only by programs that actually call out.
    """
    global _FFLUSH
    sys.stdout.flush()
    if _FFLUSH is None:
        libc = ctypes.CDLL(_library_path("c"))
        _FFLUSH = libc.fflush
        _FFLUSH.argtypes = [ctypes.c_void_p]
        _FFLUSH.restype = ctypes.c_int
    _FFLUSH(None)


def bind(decl: ast.ExternFunctionDecl) -> Callable[..., Any]:
    """Resolve `decl` to a real, callable C function."""
    # `decl.symbol`, not `decl.name`: the Omni binding may be
    # module-qualified, but the thing to look up in the library is the C
    # symbol. Both runtimes have to agree on this or `omni run` resolves
    # one name and `omni build` links another.
    symbol = decl.symbol
    dll = _load(decl.lib, symbol)
    # Windows' C runtime exports the POSIX names with an underscore
    # (`_getpid`), and mingw-w64's import library supplies the plain
    # spelling. ctypes sees only the exports, so it is done here too.
    if (
        sys.platform == "win32"
        and library_stem(decl.lib) in _WINDOWS_CRT_STEMS
        and not hasattr(dll, symbol)
        and hasattr(dll, f"_{symbol}")
    ):
        symbol = f"_{symbol}"
    try:
        fn = getattr(dll, symbol)
    except AttributeError as exc:
        raise OmniRuntimeError(
            f"extern function '{symbol}' was not found in \"{decl.lib}\" — the same "
            f"symbol a compiled binary would fail to link"
        ) from exc
    fn.argtypes = [_CTYPE[p.type_annotation.name] for p in decl.params]
    fn.restype = _CTYPE[decl.return_type.name] if decl.return_type is not None else None
    return fn


def library_stem(lib: str) -> str:
    """`"libm"` -> `"m"` — the source spelling reduced to the one both
    `-l` and `ctypes.util.find_library` take."""
    return lib[3:] if lib.startswith("lib") else lib


#: Libraries **Omni's own runtime** needs, regardless of what the
#: program declares.
#:
#: `libm`, because the float builtins call `fabs`, `pow`, `floor`,
#: `ceil`, `round` and `fmod`. On macOS that linked by accident: libm is
#: part of libSystem, so `cc` resolves those symbols with no flag at
#: all. On glibc it is a separate library and the link fails with
#: `undefined reference to 'fabs'` — which is what six of the
#: twenty-two examples did the first time they were built on Linux.
#:
#: **This is a runtime dependency, not an FFI-declared one.** It belongs
#: here rather than being inferred from an `extern def`, because a
#: program that never mentions `libm` still reaches it through
#: `sqrt(x)` or `round(x)` — `examples/20` declares no externs at all.
#: Passing `-lm` on macOS is a no-op (libm.dylib is a stub for
#: libSystem), so one list serves both platforms and there is no
#: platform switch to get wrong.
_RUNTIME_LIBRARIES = ("m",)


def _link_flags(stems: "Iterable[str]") -> list[str]:
    implied = _WINDOWS_CRT_STEMS if sys.platform == "win32" else ()
    return [f"-l{stem}" for stem in stems if stem not in implied]


def runtime_link_flags() -> list[str]:
    """The `-l` flags Omni's runtime needs for *any* program.

    Exported so that nothing has to hard-code them. The test harness
    linked with no libraries at all, which was a third place the link
    line was decided and the one that drifted: it worked on macOS, where
    libm is inside libSystem, and failed on Linux with `undefined
    reference to 'fabs'` across 35 tests. One function, three callers.
    """
    return _link_flags(_RUNTIME_LIBRARIES)


def link_flags(program: ast.Program) -> list[str]:
    """The `-l` flags a compiled `program` needs: Omni's own runtime
    dependencies, plus one per library named by an `extern def`.

    Shared by `omni build`, `omni exec` and the tests, so none of them
    can disagree about what a program links against.
    """
    declared = {
        library_stem(s.lib)
        for s in program.statements
        if isinstance(s, ast.ExternFunctionDecl)
    }
    return _link_flags(sorted(declared | set(_RUNTIME_LIBRARIES)))


def link_flags_for_libraries(libraries: "Iterable[str]") -> list[str]:
    """The same flags, from library names rather than from an AST.

    Separate compilation cannot use `link_flags` above: it walks
    `program.statements`, which works today only because `parse_program`
    splices every import into the entry file. Split across objects,
    `std/regex.om`'s `extern def` lives in `regex.omi` and the entry
    module never mentions it -- so the driver unions the names over the
    whole transitive closure of interfaces and passes them here.

    Getting it wrong usually fails loudly with an undefined symbol, but
    not always: if another dependency already links the same library the
    build succeeds and the link line is accidentally correct, until the
    day that dependency stops needing it (ADR #84).
    """
    return _link_flags(
        sorted({library_stem(name) for name in libraries} | set(_RUNTIME_LIBRARIES))
    )
