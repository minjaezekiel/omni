# 11 — FFI (Foreign Function Interface)

Implemented in `../interpreter/omnilang/{ast_nodes,parser,infer,ffi,
interpreter}.py` and `{ir/lower,llvm_from_ir}.py`. The grammar and the
type check landed in **M18**; **M38** made `extern` link and call the
real function, in *both* runtimes. See
[../docs/decisions.md](../docs/decisions.md) ADR #51.

## Syntax

```
extern def sqrt(x: Float) -> Float from "libm"
extern def llabs(x: Int) -> Int from "libc"
extern def getpid() -> Int32 from "libc"
```

`extern def NAME(params) -> ReturnType from "libname"` — a **signature
only**, no body. `ExternFunctionDecl` in `ast_nodes.py`; parsed by
`Parser._extern_decl()`. Not combinable with `async`/`compute(...)` —
an extern declaration has no Omni body for either to apply to.

Omitting `-> T` declares a `void` C function.

## What may cross the boundary

**Only scalars passed in a register:**

| Omni | C |
|---|---|
| `Int` | `int64_t` |
| `Int8` / `Int16` / `Int32` / `Int64` | `int8_t` … `int64_t` |
| `UInt8` / `UInt16` / `UInt32` / `UInt64` | `uint8_t` … `uint64_t` |
| `Float` | `double` |
| `Bool` | `_Bool` (passed `zeroext i1`) |
| `String` (**parameter only**) | `const char*`, borrowed |
| `None` (return only) | `void` |

Everything else — `Array`, `Map`, classes, enums, `Option`, `Result`,
function values — is **refused at the declaration**, by
`TypeChecker._check_ffi_type`, with a message naming the type:

```
error: parameter 'xs' of extern function 'sum' has type 'Array<Int>',
which can't cross the FFI boundary — an extern signature may only use
Int, Int8-Int64, UInt8-UInt64, Float, Bool, String. Omni has no
'unsafe', so types whose layout or ownership a C function could violate
are refused rather than trusted (see spec/11-ffi.md)
```

**This restriction is Omni's FFI safety story.** Every other systems
language reaches its FFI through an escape hatch — Rust's `unsafe
extern`, C#'s `unsafe`, Zig's pointer casts — because their boundary
admits types the callee can misuse. Omni has no `unsafe` and does not
want one, so it admits only types where there is nothing to misuse: no
Omni memory reaches foreign code, and no foreign pointer enters the ARC
graph.

What that costs is real: no arrays, structs, callbacks or opaque
handles. The way in is a *specific* widening with its own design, earned
one type at a time — not a general escape. `String` is the one that has
been earned so far; see below.

### `String` crosses as a borrowed `const char*` — one way

An Omni String **is** a NUL-terminated UTF-8 byte sequence containing no
NUL byte (spec/09), so at the boundary it already is a valid C string.
It is passed borrowed — alive for the duration of the call, no copy, no
conversion, no ownership moving in either direction:

```
extern def strlen(s: String) -> Int from "libc"
extern def atoi(s: String) -> Int32 from "libc"

println(strlen("hello"))                // 5
println(strlen("héllo"))                // 6 — bytes, as `len` also counts
```

**A String *return* is refused**, and that line is the whole design:

```
error: the return type of extern function 'getenv' is 'String', which
can't be returned across the FFI boundary — a returned 'char*' carries
no ownership: 'strdup' expects the caller to free it and 'getenv'
crashes if you do, and the C signature does not say which.
```

Ownership of a returned pointer is simply not expressible in a C
signature, and there is no rule Omni could apply that is right for both
`strdup` and `getenv`. Guessing would either leak or put a foreign
pointer into the ARC graph. So the boundary stays symmetric: nothing
transfers, in either direction. See ADR #55.

### `Int` is `int64_t`, not C's `int`

This is the mapping most likely to be got wrong, so it is stated twice.
A C function declared `int` takes 32 bits; declaring it with Omni's
`Int` would pass 64 and read back garbage. Use `Int32`:

```
extern def abs(x: Int32) -> Int32 from "libc"     // int abs(int)
extern def llabs(x: Int) -> Int from "libc"       // long long llabs(long long)
```

C's `long` has no portable Omni spelling: it is 64 bits on macOS and
Linux and **32 on Windows**, so `labs` declared with `Int` gives wrong
answers there. Prefer the `long long` function.

The sized integer types (spec/03) exist partly for this. An argument
that does not fit its declared width is **refused at the call**, in both
runtimes, rather than truncated — a silently truncated argument is a
wrong answer, and it is the single most common FFI bug in any language.

## Type checking

Hoisted into global scope exactly like an ordinary top-level function
(`TypeChecker._extern_function_type`, through the same
`_define_global_once` collision check every other global name uses). A
call to an extern function type-checks through the **exact same**
`CallExpr`/`FunctionType` path an ordinary call does: arity and argument
types validated with zero special-casing.

## Linking and calling

**Compiled** (`omni build`): `IRToLLVM._declare_externs` emits one LLVM
declaration per signature, and the call site is byte-identical to the
one emitted for an Omni function — no wrapper, no marshalling, no
trampoline, because the types already agree. `cmd_build` passes one
`-l<name>` per library named by an `extern def`, with the `lib` prefix
removed (`"libm"` → `-lm`), derived by `ffi.link_flags`.

Both stdout buffers are drained around every foreign call under
`omni run`. A compiled program and the C function it calls share one
stdout; the interpreter has Python's buffer and libc's, and without the
flush a program mixing `println` with a C `puts` printed the same bytes
in a different order.

**Interpreted** (`omni run`): `omnilang/ffi.py` resolves the symbol
through `ctypes` and `ctypes.util.find_library` — the stdlib's own C ABI
and the same platform library search the linker performs, so `"libm"`
resolves here exactly as `-lm` resolves there. The interpreter calls the
**real** function; it does not simulate one. That is what keeps the
byte-for-byte "native stdout == interpreter stdout" bar meaningful with
an FFI in the language.

Resolution is **eager**, at the declaration rather than on first call:

```
error: extern function 'nope' was not found in "libc" — the same symbol
a compiled binary would fail to link
```

A compiled binary fails at link time, before printing anything. Lazy
resolution would let `omni run` produce output `omni build` never gets
far enough to reach.

## Declaring a symbol Omni's own runtime uses

`strlen`, `strcmp`, `malloc`, `write` and a few others are declared by
Omni's runtime for its internals. A program may declare one of them
itself — it is the same function, and a module has only one of it, so
the declaration is shared. Two *disagreeing* signatures for one symbol
are refused: that is an ABI mismatch, and it would surface as corrupted
arguments rather than as anything the linker complains about.

## What's still not here

- Anything but the types in the table above.
- Returning a `String`, for the ownership reason given above.
- `extern` on anything other than a free function: no extern class
  methods, no extern trait methods, no extern fields or constants.
- Callbacks (passing an Omni function to C), varargs, and structs by
  value.
- Loading a library by absolute path, or `dlopen` at runtime. The
  library is named at the declaration and resolved by the platform.
