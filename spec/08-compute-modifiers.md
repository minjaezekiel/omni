# 08 — `compute(...)` Intent Modifiers

Implemented in `../interpreter/omnilang/parser.py` (parsing) and
`../interpreter/omnilang/infer.py` (the `pure` enforcement), M9.

## Syntax

A modifier written directly before `def`, on a top-level function or a
class method:

```
compute(pure) def square(n: Int) -> Int {
    return n * n
}

class Calc {
    compute(pure) def double(n: Int) -> Int { return n * 2 }
}
```

`compute` is a reserved word — it can't be used as an identifier (a
function, variable, or field named `compute` is a parse error). Only one
modifier is allowed per function; there's no syntax for stacking more than
one yet. An unrecognized name inside `compute(...)` is a parse error listing
the valid options:

```
compute(wat) def f() { }
```
```
error: unknown compute intent 'wat' — expected one of: gpu, pure, unsafe
```

## `compute(gpu)` and `compute(unsafe)` — recorded, not yet acted on

Both are parsed and stored on the `FunctionDecl` AST node
(`FunctionDecl.compute: "gpu" | "pure" | "unsafe" | None`), and that is
still all they do — **in both runtimes**, the native backend included: a
function carrying either one compiles and runs exactly like an unmarked
one. `examples/07_compute_modifiers.om` demonstrates this, and it
compiles natively.

That they are recorded but inert is deliberate rather than unfinished.
The grammar exists so the eventual implementation is not retrofitting
syntax onto a compiler that already generates code, and an intent the
backend ignores is honest in a way a half-implementation would not be.

- `compute(gpu)`: intended to target GPU codegen. A separate backend,
  not a lowering decision, and tracked in `../docs/roadmap.md`'s Phase D
  section rather than here.
- `compute(unsafe)`: intended to unlock manual/arena memory control,
  bypassing ARC. The memory model it would bypass exists now, but
  bypassing it needs an answer to what "unsafe" means in a language
  whose whole pitch is that the compiler does the proving — and that
  answer is not written yet. Until it is, the modifier records an intent
  and changes nothing.

## `compute(pure)` — enforced

This is the one modifier with real teeth in Phase A, per the milestone's
own recommendation: it's cheap to check and validates that the language
design holds together before investing further. `TypeChecker` tracks "the
purity boundary" (the `TypeEnv` of the function/method currently being
checked, when it's `compute(pure)`) and rejects two things inside it:

1. **I/O.** Calling `print`/`println` directly. (There's no other I/O
   yet — this list grows as the standard library does.)
2. **Mutating captured state.** Assigning to a variable whose defining
   scope is *outside* the pure function's own body — i.e. a closure
   variable, not a local `let`/`var` or parameter.

```
var total = 0
compute(pure) def add(n: Int) -> Int {
    total = total + n   // error: captured from an outer scope
    return total
}
```

Both checks fire during `omni check`/`omni run` (before anything executes),
with a plain-English message and the offending line — see
`examples/errors/impure_function.om`.

### Deliberately out of scope

- **Mutating fields, including `self`'s own fields.** A `compute(pure)`
  method can still do `self.field = ...`. Whether that should count as
  "impure" is a real question (mutating the receiver is external state by
  most functional-purity definitions), but it needs its own design pass —
  this milestone's job was the two checks above, not full purity analysis.
- **Transitive purity.** Only *direct* I/O calls and *direct* captured-
  variable mutation are checked. A `compute(pure)` function calling a
  different, non-pure function that itself does I/O or mutates outer state
  isn't caught — that requires analyzing the whole call graph, not just one
  function body.
- **Array/Map mutation.** Mutating a captured array or map in place (e.g.
  `captured_array[0] = 1`) isn't checked, since it goes through
  `IndexExpr`/`AssignExpr` rather than the `Identifier` assignment path
  this milestone covers. The same gap extends to M11's `push`/`pop`/
  `remove` builtins — `push(captured_array, x)` inside a `compute(pure)`
  function isn't flagged either, since the purity check in
  `_synth_CallExpr` only special-cases `print`/`println` by name, not
  every builtin capable of an in-place mutation.

These are documented gaps, not bugs — a future milestone can tighten
`compute(pure)` incrementally without changing its syntax or its basic
shape.
