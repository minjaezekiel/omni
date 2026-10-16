# Omni Language — Overview

Omni is a general-purpose, compiled programming language. Goals:

- **Easier than Rust** — no borrow checker; ARC handles memory by default.
- **More readable than Python** — but with real static type checking, not
  duck typing.
- **General purpose and systems-capable** — same language for scripts,
  applications, and performance-critical systems code.
- **Composition over inheritance** — traits + classes, no class hierarchies.
- **Adoptable by anyone** — plain-English compiler errors, familiar
  brace-based syntax, minimal ceremony for common cases.

This directory is the spec, grown incrementally alongside the reference
interpreter in `../interpreter/`. Each file below corresponds to a language
subsystem and is filled in as its implementing milestone (see
[../docs/roadmap.md](../docs/roadmap.md)) lands.

| File | Subsystem | Milestone |
|---|---|---|
| [01-lexical-grammar.md](./01-lexical-grammar.md) | Tokens, literals, comments | M1 |
| [02-syntax-grammar.md](./02-syntax-grammar.md) | Full EBNF grammar | M1–M18 |
| [03-types-and-inference.md](./03-types-and-inference.md) | Type system, inference, generics, enums, modules, sized ints | M6, M6b, M13, M14, M17 |
| [04-memory-model-arc.md](./04-memory-model-arc.md) | ARC retain/release rules, weak/unowned | M8, M15 |
| [05-traits-and-classes.md](./05-traits-and-classes.md) | Composition model | M5 |
| [06-concurrency.md](./06-concurrency.md) | Structured async/await | M10 |
| [07-error-handling.md](./07-error-handling.md) | `Result`, `?` operator, panics, `exit` | M7, M16 |
| [08-compute-modifiers.md](./08-compute-modifiers.md) | `compute(...)` intents | M9 |
| [09-standard-library.md](./09-standard-library.md) | Builtins | M11, M16 |
| [10-self-hosting.md](./10-self-hosting.md) | The `omnic` self-hosted compiler | Phase B |
| [11-ffi.md](./11-ffi.md) | `extern` declarations (parse + validate only) | M18 |
| [12-performance-and-concurrency-model.md](./12-performance-and-concurrency-model.md) | Memory model, region capabilities, RC elision, measurement — **design, not yet built** | future |
| [13-memory-model.md](./13-memory-model.md) | Atomic orderings, publication safety, what is not atomic | D6 |
| [14-modules-and-packages.md](./14-modules-and-packages.md) | Modules, imports, packages, symbol mangling, resolution | M43 |
