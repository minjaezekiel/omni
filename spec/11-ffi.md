# 11 — FFI (Foreign Function Interface)

Implemented in `../interpreter/omnilang/{ast_nodes,parser,infer,interpreter}.py`
(M18, the final milestone of the Phase A2 language-completeness pass —
see [../docs/roadmap.md](../docs/roadmap.md)). **Parse and statically
validate only** — the same scope cut `compute(gpu)` used in M9: real
native linking has no meaning until Phase C's LLVM backend exists to
produce a linkable binary against. Don't read this milestone as "FFI
works" — read it as "the syntax and type-checking exist now, so Phase C
isn't retrofitting grammar onto a compiler that's already generating
code."

## Syntax

```
extern def sqrt(x: Float) -> Float from "libm"
extern def getpid() -> Int from "libc"
```

`extern def NAME(params) -> ReturnType from "libname"` — a **signature
only**, no body (there's nothing to type-check the way an ordinary
`FunctionDecl`'s body is, and nothing to *run* either — see below).
`ExternFunctionDecl` in `ast_nodes.py`; parsed by `Parser._extern_decl()`.
Not combinable with `async`/`compute(...)` in v1 — an extern declaration
has no Omni body for either of those to apply to.

## Type checking

Hoisted into global scope exactly like an ordinary top-level function
(`TypeChecker._extern_function_type`, registered via the same
`_define_global_once` collision-checked helper M13's enum variants and
M14's functions already share one namespace through). A call to an
extern function — `sqrt(4.0)` — type-checks through the **exact same**
`CallExpr`/`FunctionType` path an ordinary function call does: arity and
argument types are validated with zero special-casing, the same as
calling any other declared function. There is deliberately no new
checker logic for "this is extern" beyond registering the signature —
the whole point of routing it through the ordinary `FunctionType`
machinery is that `omni check` catches a wrong-typed or wrong-arity FFI
call exactly as confidently as it catches one for a plain Omni function,
well before Phase C ever has to.

## Runtime: calling one is a deliberate error, not a silent no-op

This is the one place M18's scope cut is *not* just "quietly do nothing,"
unlike `compute(gpu)` (M9), which still executes as ordinary Omni code
in Phase A/B — a GPU intent is just a hint the interpreter currently
ignores, but there's a real function body underneath it to run either
way. An `extern` declaration has **no body at all** — there is nothing
for the interpreter to fall back to executing. `Interpreter._exec_ExternFunctionDecl`
registers the name as a `NativeFunction` whose implementation
unconditionally raises:

```
error: 'sqrt' is an extern function (from "libm") — FFI calls aren't
linkable yet; Phase A/B have no native codegen to link against (see Phase C)
```

This is deliberate: a silent no-op or a made-up return value would be
far more confusing than a clear, immediate "this doesn't work yet, and
here's why" — consistent with the project's plain-English-diagnostics
pitch applying to *runtime* errors too, not just type errors. The
statement declaring the `extern` function, and any code before the call,
still run normally — only the call itself fails.

## What's not here

- Real linking (dlopen/dlsym or static linking against the named
  library) — Phase C.
- Calling conventions, struct layout, or any ABI concerns — meaningless
  before Phase C has a native calling convention to target at all.
- `extern` on anything other than a free function (no extern class
  methods, no extern trait methods, no extern fields/constants).
