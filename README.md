# Omni

A general-purpose, compiled programming language: easier than Rust
(ARC instead of a borrow checker), more readable than Python (with real
static typing), composition over inheritance, and plain-English compiler
errors.

**Phase A (v0.1) is complete**, plus user-defined generics (M6b) and,
from the Phase A2 language-completeness pass (see
[docs/roadmap.md](./docs/roadmap.md)), enums/pattern matching (M13),
`export`/`from...import` modules (M14), `weak`/`unowned` reference fields
(M15), and a locked-in panic model plus `exit(code)` (M16): a
Python-hosted tree-walking reference interpreter covering
the whole language design — static types with inference, user-defined
generics (`def f<T>(...)`, `class Box<T>`, `<T: Trait>` bounds),
classes/traits (composition, no inheritance), user-defined `enum`s with a
compiler-enforced-exhaustive `match` statement, `export`ed declarations
selectively importable via `from "./file.om" import name`, non-owning
`weak`/`unowned` class fields for breaking reference cycles on purpose,
`Result<T,E>`/`Option<T>` (plus `T?`/`.?`/`??` sugar and `match` support),
ARC memory management with cycle detection (always tracked as of M15, not
just under `--trace-arc`), `compute(gpu|pure|unsafe)` intent modifiers,
structured `async`/`await`/`spawn` concurrency, and a standard library
breadth pass (`Array`/`Map` operations, string interpolation,
`assert`/`panic`). See:

- [docs/decisions.md](./docs/decisions.md) — locked design decisions
- [docs/roadmap.md](./docs/roadmap.md) — milestone-by-milestone plan
- [spec/](./spec/) — language specification, grown per milestone
- [interpreter/](./interpreter/) — the `omnilang` reference interpreter (`omni` CLI)
- [compiler/](./compiler/) — `omnic`, the self-hosted compiler (Phase B, in progress)
- [examples/](./examples/) — `.om` example programs, paired with expected output

**Phase B (self-hosting) is underway**: `omnic` (written in Omni itself)
starts with a complete lexer, verified against the Python reference
lexer — see [spec/10-self-hosting.md](./spec/10-self-hosting.md), which
also documents several real interpreter/language gaps this surfaced and
fixed. Phase C (LLVM native backend) is outlined in the roadmap but not
yet started.

## Quickstart

```
cd interpreter
pip install -e .
omni run ../examples/01_hello.om
omni run ../examples/10_generics_and_option_sugar.om
omni run ../examples/11_enums_and_pattern_matching.om
omni run ../examples/12_modules_export_import.om
omni run ../examples/13_weak_and_unowned_references.om
omni run ../examples/14_exit_and_panic_model.om
```

Also available: `omni check file.om` (type-check without running),
`omni tokens file.om` / `omni ast file.om` (debug dumps), and
`omni run --trace-arc file.om` (print simulated retain/release events).
