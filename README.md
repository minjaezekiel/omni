# Omni

A general-purpose, compiled programming language: easier than Rust
(ARC instead of a borrow checker), more readable than Python (with real
static typing), composition over inheritance, and plain-English compiler
errors.

Omni programs run two ways, and both are held to the same output:
`omni run` walks the AST in a Python-hosted reference interpreter, and
`omni build` compiles through **OmniIR** to native machine code via
LLVM. Every example and every stress program in this repository is
diffed byte-for-byte between them.

```
def greet(name: String) -> String {
    return "hello, ${trim(lower(name))}"
}

for line in split("  Aria , Kofi ,Zuri  ", ",") {
    println(greet(line))
}
```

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

## Where the project is

| Phase | What it is | Status |
|---|---|---|
| **A / A2** | Python-hosted reference interpreter, covering the whole language design | complete |
| **B** | `omnic`, an Omni compiler written in Omni, transpiling to Python | complete |
| **C** | LLVM native backend — `omni build` produces a real binary | **complete — the language is feature-complete (M0–M41)** |
| **D** | Efficiency, memory safety, concurrency safety | D1–D2e complete; D3–D11 designed |
| **E** | `omnic` gains the native backend; Python leaves the shipping toolchain | after Phase D |

**Every example in this repository compiles to a native binary and
matches `omni run` byte for byte.** Static types with inference,
functions and recursion, closures and `map`/`filter`/`reduce`, generics
by monomorphization, classes/traits/methods with real encapsulation,
`enum`s with exhaustive `match`, `Option`/`Result` with `?`/`.?`/`??`,
`Array`/`Map`/`String` as real values, `weak`/`unowned` references,
`for`/`while`/`break`/`continue`, modules, `async`/`spawn`/`await` on
LLVM coroutines, `exit`, the panic and `assert` failure model, sized
integers with checked arithmetic at every width, bitwise operations, a
dynamic `Any` with a checked unbox, `extern` FFI that links and calls
for real, file I/O and `args`, the String library, the numeric builtins
with `sort`/`reverse`, and regular expressions.

The rule that got it there is still in force: **a gap is a refusal to
compile**, never a wrong answer at runtime, and a refusal names the
milestone that covers it. Two named scope cuts remain, both the same
missing fact — rendering a *sized* integer or a container *inside*
another container needs an element type threaded through the container
renderer. `omni run` handles both, so each is a compile-time refusal.

Next is [Phase D](./docs/roadmap.md) — optimization behind unchanged
semantics, with **atomic refcounts as the gate before anything
concurrent** — and Phase E, self-hosting.

## Arithmetic

An `Int` is 64 bits, and arithmetic that leaves that range **stops the
program** rather than wrapping to a number that is not the answer. C,
Go, Java and release-mode Rust all wrap; wrapping is the only outcome
that is silently wrong. Where wrapping genuinely *is* the intent — a
hash, a PRNG, a checksum — it is spelled `wrapping_mul`, so the one
modular multiply in a file is the one that looks different.

The bitwise operators are the exception that proves the rule: `&`, `|`,
`^` and `~` are the only integer operations here with **no** runtime
check, because every bit pattern of a given width is a value of that
width and none of them can produce one that doesn't fit. Their
precedence follows Python and Rust rather than C, so `flags & MASK != 0`
means what it looks like — and a shift at or past the width is
*defined* (every bit moves out) rather than undefined, which removes a
well-known family of C bugs outright.

Every rule here was checked against a real C, Java, Go and Rust program
rather than recalled — Omni's two runtimes agreeing with each other
cannot catch a case where both are wrong, and the reference interpreter
runs on Python, whose integers are unbounded and whose `round`, `%` and
`sorted()` are each the outlier. `sort` on `Float` gives byte-identical
output to Java's `Arrays.sort` and Rust's `total_cmp`; Go misorders
`-0.0`, and Python's `sorted()` returns an unsorted array when a `nan`
is present. See [docs/decisions.md](./docs/decisions.md) ADR #45 for the
full table.

## Memory

ARC, inferred — no borrow checker and no `Rc<RefCell<T>>` in user code.
Ownership is explicit in **OmniIR** as `dup`/`drop` instructions rather
than buried in the backend, which is what lets a verifier check it and
what makes reference-count elision (D3) a pass rather than a rewrite.

Three independent leak oracles run in CI, and they catch disjoint
classes of bug:

- the **IR verifier** refuses to compile a function where a `+1`
  reference is not consumed on *every* path out of its definition;
- a runtime **`alloc - free` counter**, which needs no external tool and
  so works on every platform;
- macOS **`leaks --atExit`**, which also sees allocations Omni's own
  runtime makes below the IR.

Every example and stress program reports `alloc == free` and zero leaks.

## Regular expressions, written in Omni

`std/regex.om` is the standard library's first module, and it is Omni
source — so `omni run` and a compiled binary execute the same engine,
and there is no second implementation free to disagree with the first.

```
import "std/regex.om"

match regex("\\d+\\.?\\d*") {
    case Ok(number) => println(regex_find_all(number, "12 crates at 3.50"))
    case Err(message) => println(message)
}
```

A Thompson NFA simulated by a Pike VM — **it cannot backtrack**. The
work is proportional to `len(pattern) × len(input)` on every input,
including the ones that make a Perl-style engine take exponential time:
`(a+)+b` against 2000 characters returns immediately here, where
Python's own `re` needs roughly a third of a second for 22. ReDoS is a
security bug rather than a performance quirk, which is why Go's `regexp`
and Rust's `regex` refuse backtracking too — and why Omni has no
backreferences and no lookaround, neither being expressible in a finite
automaton.

Two Omni runtimes running the same engine agreeing with each other
proves nothing about whether the engine is right, so it is checked
against an independent one: 4836 (pattern, subject) cases compared
against Python's `re`, through both runtimes, zero disagreements.

## Quickstart

```
cd interpreter
pip install -e .

omni run ../examples/01_hello.om          # type-check, then interpret
omni build ../examples/01_hello.om -o hi  # type-check, then compile
./hi
```

Nineteen example programs live in [examples/](./examples/), each paired
with its expected output in `examples/expected/`. A good tour:

```
omni run ../examples/05_classes_and_traits.om
omni run ../examples/06_result_and_try.om
omni run ../examples/08_async_await.om
omni run ../examples/11_enums_and_pattern_matching.om
omni run ../examples/19_string_library.om
```

Also available: `omni check file.om` (type-check without running),
`omni tokens file.om` / `omni ast file.om` (debug dumps), and
`omni run --trace-arc file.om` (print simulated retain/release events).

## How this repository is built

Every milestone lands with tests, a spec change, and a written-down
decision. Nothing ships on the strength of an argument alone:

- **Differential testing is the method.** The interpreter is a permanent
  oracle, not a bootstrap stage to retire (ADR #1). It has found nearly
  every real bug here, including all eight leaks and the fact that
  `len("Ω")` had answered differently in the two runtimes since M3.
- **Stress programs and fuzzing, not just unit tests.** Whole programs
  in [interpreter/stress/](./interpreter/stress/), written the
  way someone would actually write them, because a real program reaches
  combinations a focused test never does — twelve bugs so far, all in
  code that had already shipped and passed everything. Differential
  fuzzing across a new surface, and mutation fuzzing over the example
  corpus, have each found more.
- **Benchmarks with committed baselines** —
  [interpreter/benchmarks/](./interpreter/benchmarks/) records wall
  time, peak RSS, allocations, RC operations *per allocation*, bounds
  checks executed, and emitted call sites, so "this is faster" is a
  measurement rather than a claim. It also says when a measurement
  cannot be trusted: the suite's noise floor at 20-140ms is wider than
  most effects, which is why `string_scan.om` is two orders of
  magnitude larger than the rest — a complexity change has to be
  measured where the complexity shows.

## Layout

- [docs/decisions.md](./docs/decisions.md) — 56 architecture decision
  records: what was chosen, what was rejected, and what it cost
- [docs/roadmap.md](./docs/roadmap.md) — milestone-by-milestone plan
- [spec/](./spec/) — the language specification, grown per milestone
- [interpreter/](./interpreter/) — the `omnilang` reference interpreter,
  the OmniIR pipeline, and the LLVM backend (`omni` CLI)
- [compiler/](./compiler/) — `omnic`, the self-hosted compiler
- [std/](./std/) — the standard library's Omni-source modules
- [examples/](./examples/) — example programs with expected output
