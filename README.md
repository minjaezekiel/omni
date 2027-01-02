# Omni

A general-purpose, compiled programming language: easier than Rust
(ARC instead of a borrow checker), more readable than Python (with real
static typing), composition over inheritance, and plain-English compiler
errors.

Omni programs run two ways, and both are held to the same output.
`omni run` and `omni build` compile through **OmniIR** to native
machine code via LLVM; `omni run --interpret` walks the AST in a
Python-hosted reference interpreter. Every example and every stress
program in this repository is diffed byte-for-byte between them.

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
| **C** | LLVM native backend — `omni build` produces a real binary | **complete — the language is feature-complete (M0–M49)** |
| **D** | Efficiency, memory safety, concurrency safety | D1–D2e, D3a, D4a and D4b complete; the rest designed |
| **Separate compilation** | per-module `.o` files and a rebuild cache | in progress — the `.omi` interface artifact, the linkage split, per-module lowering and the linker driver have landed and pass an end-to-end multi-object link test; per-module *type checking* and the rebuild cache have not, and `omni build` still emits one object (ADR #84) |
| **E** | `omnic` gains the native backend; Python leaves the shipping toolchain | after Phase D |

**Every example in this repository compiles to a native binary and
matches the reference interpreter byte for byte.** Static types with
inference, functions and recursion, closures and `map`/`filter`/`reduce`,
generics by monomorphization, classes/traits/methods with real
encapsulation,
`enum`s with exhaustive `match`, `Option`/`Result` with `?`/`.?`/`??`,
`Array`/`Map`/`String` as real values, `weak`/`unowned` references,
`for`/`while`/`break`/`continue`, modules, `async`/`spawn`/`await` on
LLVM coroutines, `exit`, the panic and `assert` failure model, sized
integers with checked arithmetic at every width, bitwise operations, a
dynamic `Any` with a checked unbox, `extern` FFI that links and calls
for real, file I/O and `args`, the String library, the numeric builtins
with `sort`/`reverse`, regular expressions, and a standard library of
Omni-source modules — `std/regex.om`, `std/json.om`, `std/time.om`,
`std/crypto.om` and `std/os.om` with its `std/os/path.om` submodule.

The rule that got it there is still in force: **a gap is a refusal to
compile**, never a wrong answer at runtime, and a refusal names the
milestone that covers it. Two named scope cuts remain, both the same
missing fact — rendering a *sized* integer or a container *inside*
another container needs an element type threaded through the container
renderer. `omni run` handles both, so each is a compile-time refusal.

Phase D is underway — optimization behind unchanged semantics, with
**atomic refcounts as the gate before anything concurrent** — and then
Phase E, self-hosting. Two optimisations have landed, and neither
changes a byte of any program's output:

- **D3a** deletes a reference count and its matching release where the
  two provably cancel. `rc_churn`: reference-count operations −44%, and
  every retain in the program gone.
- **D4a/D4b** put an object that provably never leaves its frame on the
  stack — class instances, and arrays whose size the compiler knows and
  which nothing grows — and drop the reference count entirely when
  nothing inside is managed. **`escape_locals` and `array_locals` — each
  building, reading and discarding hundreds of thousands of objects in a
  loop — now cost nothing at all: zero allocations, zero reference-count
  operations.** `escape_locals` is 69% faster; `rc_churn` has a third
  fewer allocations and is 32% faster.

See [docs/decisions.md](./docs/decisions.md) ADR #57–#59 — including the
bug D3a caused, the opcode-table fields that fixed it, why stack
promotion needed no new runtime machinery, and **the memory-safety bug
in shipped code that looking for arrays turned up**: every class with
`__init__` had been releasing uninitialized memory since M22, invisible
to all three of this project's oracles, and a real segfault under an
allocator that fills fresh blocks. Two oracles joined the bar as a
result.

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

Five independent oracles run against every example and stress program,
and they catch disjoint classes of bug — which is the point, not
redundancy. The first three are about leaks:

- the **IR verifier** refuses to compile a function where a `+1`
  reference is not consumed on *every* path out of its definition;
- a runtime **`alloc - free` counter**, which needs no external tool and
  so works on every platform;
- macOS **`leaks --atExit`**, which also sees allocations Omni's own
  runtime makes below the IR.

The last two are about the opposite failure — memory freed or read too
early, which a leak oracle is blind to by construction:

- **AddressSanitizer**, linked, which interposes the heap API and so
  catches an invalid free, a double free, or a release of a fill
  pattern;
- **a scribbling allocator** — `MallocNanoZone=0 MallocPreScribble=1
  MallocScribble=1` — which needs no instrumentation at all and so runs
  against the same object file an ordinary `omni build` produces.

Every example and stress program reports `alloc == free`, zero leaks,
and identical output under all five.

Those last two were added because they immediately found something the
first three had passed for months: every class with an `__init__`
constructor was releasing uninitialized memory, which is a segfault on
an allocator that fills fresh blocks and silent heap corruption on one
that recycles them. See ADR #59.

## Modules

Using a library costs you nothing but the names you asked for.

```
import json
import toml                       // both declare `parse`

println(json.parse(text))
println(toml.parse(text))
```

Four forms, differing only in what they put in *this* file's scope:
`import "./x.om"` takes everything the file declares,
`from "./x.om" import a, b` takes exactly those, and
`import "./x.om" as g` or `import pkg` binds one name — the module —
reached as `g.thing`. A name is visible in a file because that file
imported it, and for no other reason.

A module is a static path, not a value, so `let m = json` is an error
that tells you to write `json.name`. Declarations are qualified with the
module's place in the dependency graph, and the entry file is
unprefixed — so a program that imports nothing compiles to exactly the
symbols it always did, which is checked by diffing the generated IR for
every program in the corpus.

Across a package boundary `export` is a real boundary: a library's
private helpers are unreachable, not merely un-askable-for. Details in
[spec/14-modules-and-packages.md](./spec/14-modules-and-packages.md).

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

**Rust's model: one download, no prerequisites.** Two ways in, for two
different people.

On macOS, a **standalone installer** — download
`Omni-<version>-<arch>.pkg` from the release page and double-click it.
Installer.app, the licence, one administrator password; `omni` and `opm`
land in `/usr/local/bin`. This is python.org's shape, and it assumes
nothing about having a terminal open (ADR #70).

Or the shell one-liner, on macOS and Linux:

```
curl -LsSf https://raw.githubusercontent.com/minjaezekiel/omni/main/packaging/install.sh | sh
```

That unpacks a self-contained toolchain into `~/.omni/toolchain` and
puts `omni` and `opm` in `~/.omni/bin` — `rustup`'s layout, one entry to
add to PATH. It carries a frozen CPython **and LLVM 22**, so it needs no
Python, no pip, no virtualenv and no LLVM on the machine that runs it;
`rustup` downloads a prebuilt toolchain and nobody compiles `rustc` to
use Rust. A 50 MB download, 149 MB unpacked.

**On Windows, use the installer** instead: download
`omni-<version>-windows-x86_64.exe` from the
[releases page](https://github.com/minjaezekiel/omni/releases) and run
it. It needs no administrator rights, adds `omni` to PATH, and carries
its own linker, so `omni build` works with nothing else installed.

A *directory* rather than a single file, and that is a measured
decision: a one-file bundle re-extracts its whole archive on every
invocation, which with LLVM inside is **8.4 seconds per run against
187 ms unpacked**. "One download, no prerequisites" is the property
that matters. See [packaging/](./packaging/).

**No release is cut yet**, so until the first `v*` tag, build the bundle
yourself (`packaging/README.md`) or work from source:

```
cd interpreter
pip install -e ".[native]"   # omitting [native] makes `omni run` interpret

omni run ../examples/01_hello.om     # compile natively and run — one command
omni build ../examples/01_hello.om   # ...or keep the binary: ./01_hello
omni run --interpret ../examples/01_hello.om   # ...or tree-walk it (the oracle)
```

**`omni run` is the one-command path**, `go run`'s shape: compile to a
native binary, run it, forward its arguments and its exit status, keep
nothing. `omni build` keeps the binary and names it after the source
(`rustc file.rs` producing `./file`), so `-o` is optional.

`omni run --interpret` is the **reference interpreter**: a permanent
differential oracle (ADR #1), and the other half of every check here.
It used to be what plain `omni run` meant, which made the obvious verb
the slow one — `examples/21_regex.om` takes 10.8 seconds interpreted
against 2.9 compiled-and-run from cold, with no cache. That is a
performance choice a programmer cannot see and has no way to make
correctly, so the default now compiles and the oracle asks for the
tree-walker by name. `omni exec` was the old compiling verb and is a
deprecated alias.

Without the `native` extra there is nothing to compile with, so `omni
run` says so in one line and interprets instead. A program the native
backend *cannot* compile is a different thing — that fails loudly, and
`--interpret` is the way past it — because falling back quietly there
would hide a codegen regression behind nothing but a slower run.

**The interpreter is pure Python and installs anywhere Python does.**
LLVM is the `native` extra rather than a hard dependency, because
upstream ships no macOS x86_64 wheel — and requiring it there took the
interpreter, the type checker and the linter down with it, none of which
need LLVM. `omni build` without the extra says so in one line and names
the fix.

**What it needs from your machine.** Python 3.11+ for the source
install (the bundle needs none), and **a C compiler on `PATH` for
`omni build`**, which links with `cc` (on Windows the installer brings
its own linker). Rust needs a system linker on
most targets too, so that is a prerequisite shared with Rust rather than
a gap against it. Everything except `omni build` works without one.

**llvmlite is pinned to 0.48.x, deliberately.** It bundles LLVM 22.1.8,
the version every measurement in
[docs/decisions.md](./docs/decisions.md) was taken against — and this
backend is written against *observed* LLVM 22 behaviour, not a
specification (ADR #37: `llvm.coro.end` returns `void` there where the
documentation shows `i1`). For a compiler an unpinned toolchain is a
correctness risk, not just an install risk, so a bump is a deliberate
act and `tests/test_toolchain.py` fails if the installed LLVM is not the
pinned one.

**Where it is verified.** [CI](./.github/workflows/ci.yml) runs every
oracle on macOS *and* Linux: all 46 examples and stress programs clean
on every oracle on both — output against the reference interpreter,
`alloc == free`, a leak detector, AddressSanitizer, and a scribbling
allocator — plus the regex engine against Python's `re`, the benchmarks,
a clean install, and the standard library linting clean.

The numbers this README quotes come from a local run, not from a CI
badge: **3225 tests, 46 of 46 programs passing every oracle, and
`omnic` reaching its Stage 0/1/2 byte-identical fixed point.** CI's two
`tests` jobs are red on `main` and its last run there predates this
work, so treat the CI link as what is *checked*, not as a claim that it
is currently green.

Linux was *untested* until it was run, and running it found three real
bugs: the native backend did not link at all (`undefined reference to
'fabs'` — libm is inside libSystem on macOS and separate on glibc),
`nan` printed as `-nan` (glibc honours the sign bit that x86 sets), and
the test harness had its own link line that had drifted. See
[docs/decisions.md](./docs/decisions.md) ADR #63.

**Windows was verified by hand on Windows 11 x86_64**: all 40 example
and stress programs compiled natively and matched `omni run`, with
`alloc == free`, and the installer was installed, used, reinstalled and
uninstalled. Leak detection, AddressSanitizer and the scribbling
allocator do not run there. What broke first, and why, is ADR #81.

That run predates M44–M49 (stdin, the filesystem, JSON, time, the
process, SHA-256). Those landed afterwards and name POSIX functions
Windows' C runtime does not export, so the merge carries five shims and
a corrected `struct dirent` offset that **have not been run on
Windows** — written from documented ABIs, checked on every platform for
valid IR and for naming no missing symbol, and nothing more. ADR #81
says which.

Twenty-three example programs live in [examples/](./examples/), each
paired with its expected output in `examples/expected/`. A good tour:

```
omni run ../examples/05_classes_and_traits.om
omni run ../examples/06_result_and_try.om
omni run ../examples/08_async_await.om
omni run ../examples/11_enums_and_pattern_matching.om
omni run ../examples/19_string_library.om
```

A project with dependencies uses **`opm`**, the package manager — a
separate command, the way `cargo` is separate from `rustc`, in the same
toolchain:

```
opm init                                    # writes omni.toml
opm add geo --path ../geo                   # path, git or url sources
opm add json --git https://github.com/you/json.om --rev v1.2.0
opm install                                 # fetch and verify
omni run main.om                            # `import json` now resolves
```

`omni.lock` pins every dependency to one exact source — a git commit id,
or the SHA-256 of an archive, verified on every fetch — so two checkouts
compile the same code. **No build scripts**: nothing in a package is
ever executed by installing it, and the compiler has no code path that
can fetch at all, which is why this is `opm add` and not `omni add`
(ADR #69).

## Tests, formatting, and the editor

Three verbs that exist because a language nobody can read, check or
format consistently is a language people write once.

```
omni test .          # run every `test` block under this directory
omni fmt .           # format in place; --check fails instead of writing
omni lsp             # the language server, over stdin/stdout
```

A **test** is a named block, not a function anyone has to call or
register:

```
test "split keeps empty fields" {
    assert(len(split("a,,b", ",")) == 3, "an empty field is a field")
}
```

`omni test` finds them, runs each one **in its own process**, and
reports PASS/FAIL per test with a count at the end. The isolation is
not a style choice: a failed `assert` ends the process in *both*
runtimes, so tests sharing one would stop at the first failure and
report nothing about the rest. `omni run` never executes a test block,
so they cost a shipping program nothing (ADR #83).

The **formatter** is an AST pretty-printer, which is the only design
that cannot emit something that parses differently from what it read.
Three properties are tested over every `.om` file in the repository,
not sampled: the AST is unchanged, a second pass changes nothing, and
no comment is lost. What the AST does *not* carry — whether you wrote
`0xFF` or `255`, `x += 1` or `x = x + 1`, `T?` or `Option<T>`, your
parentheses, your trailing commas, your blank lines and where your
comments sit — is kept in parser side tables, so formatting a file is
not an argument about how you spell things. That took the repository's
formatting churn from 2552 changed lines to 116.

The **language server** speaks JSON-RPC over stdin/stdout and answers
diagnostics, document symbols, formatting, hover and go-to-definition.
Every answer comes from the same module the CLI uses — `omni analyze`,
`omni symbols`, `omni fmt` — so an editor cannot disagree with CI about
whether a file is valid. Positions are converted to UTF-16 code units
in both directions, because that is what the protocol counts and not
what Python does; a file with an emoji in it used to underline the
wrong token.

Also available: `omni check file.om` (type-check without running),
`omni lint file.om` (warnings for legal-but-probably-wrong code — unused
bindings, unreachable code, shadowing; a leading underscore silences
one), `omni analyze file.om` / `omni symbols file.om` (LSP-shaped JSON,
what an editor runs), `omni flatten file.om` (the whole program as one
source file, imports resolved away), `omni tokens file.om` /
`omni ast file.om` (debug dumps), and
`omni run --trace-arc file.om` (print simulated retain/release events).
`omni exec` is a deprecated alias for `omni run` and says so.

## In your editor

[editors/vscode/](./editors/vscode/) is a VS Code extension: syntax
highlighting, every error and warning shown as you type, an outline,
go-to-symbol, format-on-save, and snippets. It installs by symlinking one folder — **no
`npm install` and no build step**, because a toolchain you have to
maintain in order to read your own code is the kind of friction this
project exists to avoid.

```
cd interpreter && pip install -e .
ln -s "$PWD/../editors/vscode" ~/.vscode/extensions/omni-lang
```

**The compiler is the single source of truth.** The squiggles come from
`omni analyze`, the outline from `omni symbols`, and format-on-save from
`omni fmt` — all from the real parser and type checker, so the editor
cannot disagree with the compiler about what the language is. Any editor
that speaks LSP gets the same answers from `omni lsp` without an
extension at all. Syntax highlighting is the
one unavoidable exception, since a TextMate grammar colours text before
anything has run; a test therefore checks the grammar against the
lexer's own keyword table, and the grammar was validated by tokenising
every example through VS Code's own TextMate engine rather than by
looking at it.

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

- [docs/decisions.md](./docs/decisions.md) — 84 architecture decision
  records: what was chosen, what was rejected, and what it cost
- [docs/roadmap.md](./docs/roadmap.md) — milestone-by-milestone plan
- [spec/](./spec/) — the language specification, grown per milestone
- [interpreter/](./interpreter/) — the `omnilang` reference interpreter,
  the OmniIR pipeline, and the LLVM backend (`omni` CLI)
- [editors/vscode/](./editors/vscode/) — the VS Code extension:
  highlighting, diagnostics, outline, snippets. No dependencies, no
  build step
- [packaging/](./packaging/) — the self-contained `omni` bundle and its
  installer, Rust's model: one download, no prerequisites
- [.github/workflows/](./.github/workflows/) — CI, which runs every
  oracle below on macOS and Linux
- [compiler/](./compiler/) — `omnic`, the self-hosted compiler
- [std/](./std/) — the standard library's Omni-source modules
- [examples/](./examples/) — example programs with expected output
