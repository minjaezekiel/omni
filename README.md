# Omni

A general-purpose, compiled programming language: easier than Rust
(ARC instead of a borrow checker), more readable than Python (with real
static typing), composition over inheritance, and plain-English compiler
errors.

## The principle

Rust's bargain is *prove it, or be rejected*. Python's is *never prove
anything*. Omni's is neither:

> **The compiler does the proving. Where the proof succeeds, Omni
> optimizes to Rust-class code. Where it fails, Omni falls back to a
> safe dynamic mechanism and keeps compiling — it never hands the
> obligation to the programmer.**

Optimization, not obligation. Ownership, lifetimes, and — in the design
for concurrency — region isolation are all *inferred*; annotations exist
only as an opt-in way to turn a runtime check into a compile-time
guarantee, exactly as type annotations already work here. The corollary
is a rule that settles design arguments before they start: **no design
may make a program's correctness depend on the programmer having written
an annotation.**

See [spec/12-performance-and-concurrency-model.md](./spec/12-performance-and-concurrency-model.md)
for how this is being carried out, and
[docs/decisions.md](./docs/decisions.md) ADR #30 for why.

**Phase A (v0.1) is complete**, plus user-defined generics (M6b) and the
full **Phase A2 language-completeness pass** (see
[docs/roadmap.md](./docs/roadmap.md)) — enums/pattern matching (M13),
`export`/`from...import` modules (M14), `weak`/`unowned` reference fields
(M15), a locked-in panic model plus `exit(code)` (M16), sized integer
types (M17), and `extern` FFI declarations (M18): a Python-hosted
tree-walking reference interpreter covering the whole language design —
static types with inference, user-defined generics (`def f<T>(...)`,
`class Box<T>`, `<T: Trait>` bounds), classes/traits (composition, no
inheritance), user-defined `enum`s with a compiler-enforced-exhaustive
`match` statement, `export`ed declarations selectively importable via
`from "./file.om" import name`, non-owning `weak`/`unowned` class fields
for breaking reference cycles on purpose, `Int8`–`UInt64` sized integer
types, `extern def ... from "lib"` foreign function declarations
(parse/validate only — no linking until Phase C), `Result<T,E>`/
`Option<T>` (plus `T?`/`.?`/`??` sugar and `match` support), ARC memory
management with cycle detection (always tracked as of M15, not just
under `--trace-arc`), `compute(gpu|pure|unsafe)` intent modifiers,
structured `async`/`await`/`spawn` concurrency, and a standard library
breadth pass (`Array`/`Map` operations, string interpolation,
`assert`/`panic`/`exit`). See:

- [docs/decisions.md](./docs/decisions.md) — locked design decisions
- [docs/roadmap.md](./docs/roadmap.md) — milestone-by-milestone plan
- [spec/](./spec/) — language specification, grown per milestone
- [interpreter/](./interpreter/) — the `omnilang` reference interpreter (`omni` CLI)
- [compiler/](./compiler/) — `omnic`, the self-hosted compiler (Phase B, in progress)
- [examples/](./examples/) — `.om` example programs, paired with expected output

**Phase B (self-hosting) has resumed**: `omnic` (written in Omni itself)
has a complete lexer and parser, verified against the Python reference —
see [spec/10-self-hosting.md](./spec/10-self-hosting.md), which also
documents several real interpreter/language gaps this surfaced and
fixed. It was deliberately paused there through Phase A2 so the
self-hosted type checker (`types.om`, next) gets written once against
the language's now-settled grammar, not early and retrofitted six
milestones later. Phase C (LLVM native backend) is outlined in the
roadmap but not yet started.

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
omni run ../examples/15_sized_integers.om
omni run ../examples/16_ffi_extern_declarations.om
```

Also available: `omni check file.om` (type-check without running),
`omni tokens file.om` / `omni ast file.om` (debug dumps), and
`omni run --trace-arc file.om` (print simulated retain/release events).
