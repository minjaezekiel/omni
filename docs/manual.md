# The Omni Programming Language — Manual

This is the readable, prose reference for Omni: what the language is, how
to write it, and how the implementation is put together. It is meant to be
read start to finish by someone who has never seen Omni before, and used
as a lookup reference afterward.

Two other documents cover different ground and are cross-referenced
throughout instead of duplicated here:

- **[spec/](../spec/)** — the terse, ADR/grammar-style specification,
  grown one file per subsystem as each milestone lands. This is the
  precise, load-bearing reference; the manual explains the *why* and
  shows worked examples, spec/ pins down the exact grammar/typing rules.
- **[decisions.md](./decisions.md)** — the locked design decisions
  (ADR log) with the reasoning behind each one, including every keyword
  choice. If you're wondering "why `.?` and not `?.`" or "why `case`
  reuses `else` instead of `_`," that's where the reasoning lives.

Sections describing features that haven't landed yet are marked
**PLANNED** and link to the roadmap milestone that will implement them —
this manual is written truthfully against what exists today, the same
incremental-truth policy the `spec/` files already follow.

---

## 1. Introduction & philosophy

Omni is a general-purpose, compiled programming language with one pitch:
**easier than Rust, more readable than Python, and general-purpose enough
to be adopted by any major** — scripts, applications, and
performance-critical systems code, all in the same language.

Four decisions do most of the work to get there:

- **Automatic reference counting (ARC), not a borrow checker.** Rust's
  memory safety is airtight but has a real learning-curve cost — the
  borrow checker is the single most-cited reason people bounce off Rust.
  Omni uses ARC (Swift's model) instead: retain/release bookkeeping the
  compiler inserts for you, with cycle detection, and `weak`/`unowned`
  annotations for the rare case where you need to break a cycle
  yourself. You get predictable, GC-pause-free memory management without
  ever writing a lifetime annotation. See [§3.8](#38-memory-model--arc).
- **Real static types, but rarely written down.** Python's dynamic typing
  makes small scripts fast to write and large programs fragile. Omni
  infers types almost everywhere (bidirectional inference) so code reads
  as cleanly as Python, but every program is fully type-checked before it
  runs — type errors are compile-time, not a `NoneType has no attribute`
  three functions deep in production.
- **Composition, not inheritance.** Classes hold data and methods; traits
  supply default method implementations classes opt into. There is no
  `extends`, no superclass, no `super` — no class hierarchy to design
  around, no diamond-inheritance problem to avoid. See [§3.4](#34-classes--traits).
- **Plain-English errors, everywhere.** Every diagnostic — lexer, parser,
  type checker, runtime — is written to be read by a beginner, not decoded
  by a compiler engineer. This is a running discipline (audited explicitly
  at the M12 release checkpoint), not a one-time feature.

Omni's implementation is staged the same way a language's *user* should
be able to trust it. **Phase A** is a Python-hosted reference
interpreter — `omni run file.om`. **Phase C** is an LLVM native backend
that produces real compiled binaries — `omni build file.om -o prog`.
Both are shipping, and **the bar every feature is held to is that a
compiled binary's output matches `omni run` byte for byte**, with the
compiled program's allocations and frees balancing to zero. The
reference interpreter is kept permanently as a differential-testing
oracle rather than retired once the backend is trusted; several of the
bugs listed in `docs/decisions.md` exist as entries only because the two
were compared.

**Phase D** is optimization behind unchanged semantics, and **Phase E**
is self-hosting — rewriting the compiler in Omni. The standard library's
regex engine ([§3.15](#315-regular-expressions)) is written in Omni
already, which is the first real evidence the language carries that
kind of work.

**The language is feature-complete.** Every milestone on the
language-completeness list has shipped, every example in `examples/`
compiles natively and matches `omni run`, and the two runtimes have no
known disagreement left.

## 2. Getting started

```
cd interpreter
pip install -e .
omni run ../examples/01_hello.om
```

The `omni` CLI (implemented in `interpreter/omnilang/cli.py`):

| Command | What it does |
|---|---|
| `omni run file.om` | Type-check, compile, and run — one command |
| `omni run --interpret file.om` | Run on the reference tree-walker instead (the differential oracle) |
| `omni exec file.om` | Deprecated alias for `omni run` |
| `omni build file.om [-o prog]` | Compile and link; `-o` defaults to the source's name |
| `omni test file.om` | Run every `test` block in a file or directory |
| `omni lsp` | The language server, on stdin/stdout — what an editor starts |
| `omni check file.om` | Type-check only, no execution |
| `omni lint file.om` | Report legal-but-probably-wrong code (exit 1 if any) |
| `omni analyze file.om` | Every error and warning as LSP JSON (what an editor runs) |
| `omni symbols file.om` | The file's declarations as JSON, for an outline |
| `omni tokens file.om` | Dump the lexer's token stream (debugging) |
| `omni ast file.om` | Dump the parsed AST (debugging) |
| `omni run --trace-arc file.om` | Execute, printing every retain/release event |

`omni build` needs a system linker (`cc`) on PATH. A program that
declares `extern` functions ([§3.12](#312-ffi)) is linked against the
libraries it names automatically.

`file.om -- arg1 arg2` passes `arg1`/`arg2` through to the program as
`args: Array<String>` (see [§4](#4-standard-library)).

Your first program (`examples/01_hello.om`):

```
println("hello, omni")
```

## 3. Language tour

### 3.1 Variables, functions, control flow

```
let name = "world"        // immutable binding, type inferred as String
var count = 0              // mutable binding
count = count + 1

def greet(who: String) -> String {
    return "hello, " + who
}

if count > 0 {
    println(greet(name))
} else {
    println("nobody yet")
}

while count < 3 {
    count = count + 1
}

for x in [1, 2, 3] {
    if x == 2 { continue }
    print(x)
}
```

`let` is immutable, `var` is mutable — the same distinction Rust and
Swift both make, spelled with Python/JS-familiar keywords instead of
`const`/`mut`. Type annotations (`let count: Int = 0`) are always legal
but almost never required — the checker infers them.

### 3.2 Collections

```
let nums: Array<Int> = [1, 2, 3]
push(nums, 4)
println(len(nums))
println(map(nums, fn(x: Int) -> Int { return x * 2 }))

let ages: Map<String, Int> = { "amy": 30, "bo": 25 }
println(has(ages, "amy"))
println(keys(ages))
```

Stdlib functions are all **free functions**, never dot-methods —
`push(arr, x)`, not `arr.push(x)`. Dot-method syntax (`receiver.method()`)
is reserved exclusively for methods on your own `class`/`trait`
declarations (below), so there's never ambiguity about whether a
dot-call is a builtin or user code. Full list in [§4](#4-standard-library).

### 3.3 Generics

```
def identity<T>(x: T) -> T {
    return x
}

class Box<T> {
    value: T

    def get() -> T {
        return self.value
    }
}

def show<T: Displayable>(x: T) {
    println(x.describe())
}

let b: Box<Int> = Box { value: 42 }
```

Generics are **inference-only** — `identity(5)` infers `T = Int` from the
argument, and there's no `identity<Int>(5)` call-site syntax. Explicit
type arguments only ever appear in annotation positions (`Box<Int>`),
which were already unambiguous (same as `Array<Int>`) before generics
existed. Bounds are single-trait only (`<T: Trait>`, no `<T: A + B>`).
Type erasure means none of this costs anything at runtime — the
interpreter is dynamically typed underneath, so a generic function/class
needs no runtime representation at all.

### 3.4 Classes & traits

```
trait PlayerActions {
    def move() { print("shuffles forward") }
    def jump() { print("hops up") }
}

class Player: PlayerActions {
    name: String
    health: Int

    def move() {              // overrides the trait default
        print(self.name)
        print("sprints forward")
    }
    // jump() is not overridden — falls back to the trait's default body.
}

let hero = Player { name: "Aria", health: 100 }
hero.move()
hero.jump()
```

**A class is a value type**: assigning one binding to another *copies*
it, so a change through one is not visible through the other. It costs no
heap allocation and no reference counting at all — a 100,000-iteration
loop that allocated 100,000 objects before now allocates **none**.

```
class Point {
    x: Int
    y: Int
}

var a = Point { x: 1, y: 2 }
var b = a          // a copy, not a second name for the same object
b.x = 99
println(a.x)       // 1
```

`ref class` is the other kind, for types that need **identity**:

```
ref class Node {
    value: Int
    next: Node?
}

var head = Node { value: 1, next: none }
let alias = head
alias.value = 99
println(head.value)   // 99 — the same object
```

Reach for `ref class` when a type is a cursor every caller advances, a
node in a graph, something that contains itself, or something holding a
`weak`/`unowned` reference. The compiler says so when you need it: the
error names the rule and suggests `ref class` by name.

There is deliberately no inheritance: `class` carries none of the
`extends`/subclassing baggage the keyword usually implies elsewhere. A
class declares which traits it conforms to (`Player: PlayerActions`) and
either provides its own method body or inherits the trait's default.

A method that writes `self` on a value type says so with `mutating`, and
reaching one needs a `var` rather than a `let`. On a `ref class` the
keyword is accepted and does nothing.

**One thing to know about copies**: the copy is shallow, so a `String`,
`Array` or `Map` field is shared between copies — containers stay
reference types. If each copy needs its own container, build one; if the
sharing is intended, `ref class` says so at the declaration.
`omni lint --audit-shared-containers` lists every place it happens.

`examples/23_value_types.om` walks through all of this, including the
loop at the end that builds 200,000 values and allocates nothing.

**And one change that applies to every program**: a `for` loop's variable
is immutable, so `for i in 0..n { i = 9 }` is an error. Reading it,
declaring a `var` inside the body, and shadowing the name afterwards all
work as before.

### 3.5 Enums & pattern matching

```
enum Shape {
    Circle(Float),
    Square(Float),
}

def area(s: Shape) -> Float {
    match s {
        case Circle(r) => return 3.14159 * r * r
        case Square(side) => return side * side
    }
}
```

`enum` gives user-defined sum types with positional, payload-carrying
variants (the Rust/Swift/TS/Kotlin convention) — or a bare payload-less
variant (`enum Direction { North, South, East, West }`). `match`/`case`
reads as plain English, and the default/wildcard arm reuses the existing
`else` keyword rather than introducing new punctuation. A `match` that
doesn't cover every variant and has no `else` is a compile error, naming
exactly which variant(s) are missing (exhaustiveness checking).
`Option`/`Result` — still hardcoded built-ins, not migrated onto the enum
machinery — support `case Some(x) =>`/`case none =>`/`case Ok(x) =>`/
`case Err(e) =>` arms with no separate syntax needed:

```
match found {
    case Some(x) => println(x)
    case none => println("nothing")
}
```

Enums are **non-generic** and payloads are **positional only** (no
`Circle { radius: Float }` named-field form) in v1. `match` is a
**statement**, not an expression — it can't be used as `let x = match
...`. A payload-carrying variant (`Circle`) is registered as an ordinary
callable in global scope (`Circle(2.0)` type-checks exactly like any
other function call); a payload-less variant (`North`) is a plain global
value, the same way `none` already is — which means variant names share
one flat namespace with top-level function names (and each other), and
colliding is a compile error, since there's no module system yet to
write a qualified `Shape.Circle` (see §3.11 Modules, below). See
`docs/decisions.md` ADR #11 and `spec/03-types-and-inference.md` for the
full design.

### 3.6 Error handling — `Result<T,E>` and `?`

```
def parse_positive(raw: Int) -> Result<Int, String> {
    if raw < 0 {
        return Err("value must not be negative")
    }
    return Ok(raw)
}

def double_it(raw: Int) -> Result<Int, String> {
    let n = parse_positive(raw)?    // propagates Err up automatically
    return Ok(n * 2)
}
```

Omni has **no exceptions** — `Result<T, E>` plus the `?` postfix
try-operator is the sole error-handling mechanism (locked, ADR #8). `?`
unwraps an `Ok` or immediately returns the `Err` to the caller; it's only
legal inside a function whose own return type is `Result`-shaped (or
unannotated). Panics (`panic("message")`) are for programmer bugs, not
expected failures, and are **unconditional and unrecoverable by
design** — no `try`/`catch` around a panic exists or ever will (ADR #16)
— this is what keeps "no exceptions" from being reintroduced through a
back door. `assert(cond, msg)` panics if `cond` is false.

`unwrap(x)` extracts the value from either an `Option` or a `Result`
(runtime error if called on `none`/`Err`) — for the cases where you're
not inside a Result-returning function and already know the value is
present. `is_ok`/`is_err`/`unwrap_err` inspect a `Result` directly.

Controlled process termination: `exit(code: Int)` for a clean 0/non-zero
exit distinct from a panic — no error output, and (unlike `panic`) not
an error at all, just a program ending itself on purpose. Statically
typed `Any` like `panic` (never returns normally), and, like `panic`,
rejected inside `compute(pure)`:

```
def process(n: Int) {
    if n <= 0 {
        println("invalid input, stopping")
        exit(1)
    }
    println("processing ${n}")
}
```

`exit` stops the *whole program*, not just the current function or loop
— it unwinds past every enclosing call, including out of a `spawn`ed
async task. See `examples/14_exit_and_panic_model.om`.

**When success carries nothing, say so**: `Result<None, String>`. `None`
is the unit type — one value, written `None` — so the result reports
only whether the work happened:

```
def save(path: String, body: String) -> Result<None, String> {
    return write_file(path, body)      // already Result<None, String>
}

def check(n: Int) -> Result<None, String> {
    if n < 0 { return Err("negative") }
    return Ok(None)                    // nothing to carry
}
```

Use it rather than a `Result<Bool, ...>` whose `true` means nothing.
`None` is an ordinary name, not a keyword, so `let None = 5` shadows it
like any other binding — and it cannot be *stored*, since `let x = None`
asks for a variable holding nothing.

### 3.7 Null safety — `Option<T>`, `.?`, `??`

```
let found: Int? = Some(5)          // Int? is sugar for Option<Int>
let missing: Int? = none

println(found ?? 0)                // 5  (none-coalescing)
println(missing ?? 0)              // 0

let opt_box: Option<Box<Int>> = Some(Box { value: 7 })
println(opt_box.?value)            // Some(7) — optional chaining
```

No implicit null anywhere — a value is either its declared type or
explicitly `Option<T>`.

**`none` is not `None`.** Lowercase `none` is `Option`'s empty case —
"a value of this type is missing". Capitalised `None` is the unit type
and its single value (§3.6) — "there was never a value to have". An
`Option<Int>` that is `none` might have held an `Int`; a
`Result<None, String>` that is `Ok(None)` succeeded and had nothing to
return. Note the chaining operator is `.?`, **not** the
more familiar `?.` — `?.` would collide with the existing `?` try-operator
followed by ordinary `.member` access (`result?.field` already meant
"unwrap then access a field" before optional chaining existed), so
optional chaining was respelled to avoid silently changing what already-
shipped code meant. See `docs/decisions.md`/spec/03 for the full story.

### 3.8 Memory model — ARC

Every class instance is reference-counted automatically; there's no
manual `retain`/`release`, no GC pauses, and no borrow checker. Reference
cycles are detected (`omni run --trace-arc file.om` prints every
retain/release event — ARC bookkeeping itself is always on since M15;
`--trace-arc` only controls whether those events are printed).

Breaking a cycle on purpose: `weak`/`unowned` **class field modifiers**
(mutually exclusive) — Swift's model, and they work in compiled binaries
too: the object header carries a strong and a weak count, the destructor
runs when the strong count reaches zero, and the storage is freed only
when both do, so a weak read can safely observe a dead object's header
and answer `none` rather than dereferencing freed memory:

```
class Node {
    name: String
    weak parent: Node?      // must be Optional — auto-nils to `none`
}                            // the instant its target deallocates

class Badge {
    unowned owner: Owner    // must NOT be Optional — a runtime error to
}                            // read after its target's already gone
```

Neither keeps its target alive (no refcount increment either way) — the
difference is what happens once the target's gone. `weak` proactively
resets itself to `none` at the exact moment of deallocation, so it's
always safe to read. `unowned` has no such safety net: it trusts that the
reference won't outlive its target, and raises a runtime error
("accessed 'unowned' field '...' after its target was already
deallocated") if you're wrong — the trade Swift makes for skipping the
Optional wrapper. Both are restricted to class types (meaningless on
anything ARC doesn't track), and — the actual point of either existing —
`find_cycles()` no longer treats a `weak`/`unowned` field as a
cycle-forming edge, so respelling one field in a two-class cycle this way
is genuinely how you break it. See `examples/13_weak_and_unowned_references.om`.

ARC refcount operations becoming atomic is locked in as a decision (ADR
#16) with no accompanying code yet, and it is deliberately **the gate
before anything genuinely concurrent**: both runtimes are
single-threaded today — even `async`/`spawn` is cooperative scheduling,
not preemptive — so there is nothing to synchronize against, and
shipping native threads before atomic counts would be shipping a data
race. See `docs/roadmap.md`'s Phase D section.

### 3.9 Concurrency — structured async/await

```
async def square(n: Int) -> Int {
    return n * n
}

async def sum_of_squares(a: Int, b: Int, c: Int) -> Int {
    let ta = spawn square(a)
    let tb = spawn square(b)
    let tc = spawn square(c)
    return (await ta) + (await tb) + (await tc)   // all three run concurrently
}
```

Kotlin/Swift-style **structured** concurrency: `spawn` schedules a
concurrent child task on the nearest enclosing async function's task
scope, and that scope always joins its children before returning — a
child task can never outlive its parent. A direct (un-spawned) `await` on
a call just runs it and returns the result; real concurrency only comes
from `spawn`.

### 3.10 `compute(...)` modifiers

```
compute(pure)
def square(x: Int) -> Int {
    return x * x
}
```

Written directly before `def`, on top-level functions or class methods:
`compute(pure)` is compiler-enforced (no I/O, no mutating captured outer
state); `compute(gpu)` and `compute(unsafe)` are parsed and recorded
today, targeting GPU codegen and manual/arena memory control
respectively. Neither changes what a program does yet — a function
carrying one still executes as ordinary Omni code in both runtimes.

### 3.11 Modules

```
// math.om
export def add(a: Int, b: Int) -> Int { return a + b }
def internal_helper() -> Int { return 0 }   // not exported — file-private

// main.om
from "./math.om" import add
println(add(2, 3))
```

`export` marks a top-level `let`/`var`/`def`/`class`/`trait`/`enum` as
part of a file's public surface. **A name is visible in a file because
that file imported it, and for no other reason** — importing a library
costs you nothing but the names you asked for.

There are four ways to reach another file:

| Form | What it binds |
|---|---|
| `import "./x.om"` | every name `x.om` declares, unqualified |
| `from "./x.om" import a, b` | `a` and `b`, and nothing else |
| `import "./x.om" as g` | one name — the module — reached as `g.thing` |
| `import pkg` / `import pkg.sub` | one name — the module — reached as `pkg.thing` |

```
// Two libraries that both define `parse`. This is the ordinary case,
// and before modules it would not compile at all.
import json
import toml

println(json.parse(text))
println(toml.parse(text))
```

**Every import binds exactly one name, or an explicit list of names.**
`import geo.vec` binds `vec`, not a navigable `geo` — so `geo.vec.f()`
is an error. That is Go's rule, and it is why a partially-imported
package (where `import a` makes `a.b.c()` work or not depending on what
else got imported first) cannot happen here.

A third segment exists in exactly one case: a module that the one you
imported **declared as its own member**, with `export import` (§3.19,
and spec/14). `os.path.join` works because `std/os.om` says `path` is
part of it — not because anything else imported `std/os/path.om`. The
name belongs to the module you asked for, so there is still no
import-order dependence and still nothing to navigate.

A **module is not a value**: `let m = geo` is an error that tells you to
write `geo.name` instead. A module path is static, as in Rust, Go and
OCaml.

**A quoted path and a package differ in what they offer.** A quoted path
names a file in your own project, so it offers everything it declares,
exported or not — which is why every existing multi-file program kept
working. A package is reached by name and offers only what it `export`s,
so a library's private helpers are genuinely unreachable. Across a
package boundary `export` is a real boundary; earlier versions of this
manual said plainly that it was not one.

`as` is a contextual keyword, not reserved: `let as = 1` is still a
legal program.

Full details — symbol mangling, resolution rules, containment,
initialization order — are in
[spec/14-modules-and-packages.md](../spec/14-modules-and-packages.md),
and the reasoning is ADR #64.

### 3.11b Packages — `opm`

`import json` needs somewhere to look, and that somewhere is a manifest.
`opm` is the Omni package manager — a separate command from `omni`, the
way `cargo` is separate from `rustc`, and it ships in the same
toolchain.

```
opm init                                    # writes omni.toml
opm add geo --path ../geo                   # a directory
opm add json --git https://github.com/you/json.om --rev v1.2.0
opm add toml --url https://example.com/toml-1.0.0.tar.gz
opm install                                 # fetch and verify
opm list                                    # the locked graph
```

`omni.toml` is the manifest you edit; `omni.lock` is generated, and you
commit it:

```toml
[package]
name = "app"
version = "0.1.0"

[dependencies]
geo  = { path = "../geo" }
json = { git = "https://github.com/you/json.om", rev = "v1.2.0" }
toml = { url = "https://example.com/toml-1.0.0.tar.gz", version = "^1.0.0" }
```

Three sources — `path`, `git`, `url` — and **no bare version**, because
there is no registry yet; a bare `geo = "1.2.3"` is an error naming the
three forms that do work. A package's root module is its `lib.om`
(`import geo`), and `import geo.vec` is `geo/vec.om`.

**The pin is the point.** `rev = "main"` in the manifest is resolved to
a 40-hex commit in `omni.lock` and verified after checkout, so a branch
that moves does not move your project; an archive is pinned by the
SHA-256 of its bytes, checked before anything is unpacked. `opm update`
is the only thing that moves a pin.

**There are no build scripts.** Nothing in a package is ever executed by
installing it — no `build.rs`, no post-install hook, no plugin. And the
compiler cannot fetch at all: `omni run` *reads* `omni.toml` and
`omni.lock` and has no code path that reaches the network, which is why
this is `opm add` and not `omni add`.

Fetched sources land in `.omni/packages/`, which `opm init` adds to your
`.gitignore` — they are reproducible from the lockfile, so they are
build output rather than source.

Dependencies are not installed? Only the files that import them fail,
and the error says what to do:

```
package 'json' is declared in omni.toml but not installed — run `opm install`
```

The manifest is found by walking up from the file being compiled, never
from the current directory, so `omni run app/main.om` and `cd app &&
omni run main.om` see the same packages. Reasoning and the full list of
what `opm` deliberately does not do: ADR #69.

### 3.12 FFI

```
extern def sqrt(x: Float) -> Float from "libm"
extern def llabs(x: Int) -> Int from "libc"
extern def abs(x: Int32) -> Int32 from "libc"

println(sqrt(16.0))     // 4.0
```

`extern def NAME(params) -> ReturnType from "libname"` — a signature
only, no body. It **links and calls the real function**, in both
runtimes: `omni build` emits a direct call and passes `-lm`/`-lc` to the
linker, and `omni run` reaches the same symbol through `ctypes`. Neither
one simulates the other. A symbol that does not exist fails at the
declaration, which is where a compiled binary fails too.

**What crosses the boundary**: the register-passed scalars — `Int`,
`Int8`–`Int64`, `UInt8`–`UInt64`, `Float`, `Bool`, `None` as a return
type — and a `String` **argument**, which is a borrowed `const char*`:

```
extern def strlen(s: String) -> Int from "libc"
println(strlen("héllo"))        // 6 — bytes, as `len` also counts
```

An Omni String already *is* a NUL-terminated `i8*` with no interior NUL,
so that is the same direct call with no copy and no conversion, and
nothing is transferred in either direction. A String *return* is
refused: ownership of a returned `char*` isn't expressible in a C
signature — `strdup` expects you to free it and `getenv` crashes if you
do, and `char *f(void)` doesn't say which.

Anything else is refused at the declaration:

```
error: parameter 's' of extern function 'puts' has type 'String', which
can't cross the FFI boundary — an extern signature may only use Int,
Int8-Int64, UInt8-UInt64, Float, Bool. Omni has no 'unsafe', so types
whose layout or ownership a C function could violate are refused rather
than trusted
```

That restriction *is* Omni's FFI safety story. Rust reaches its FFI
through `unsafe extern`, C# through `unsafe`, Zig through pointer casts
— because their boundary admits types the callee can misuse. Omni admits
only types where there is nothing to misuse: no Omni memory reaches
foreign code, and no foreign pointer enters the refcount graph. The cost
is real — a C API taking a `char*` is out of reach today — and the way
in is a specific widening with its own design, not a general escape.

**`Int` is `int64_t`, not C's `int`.** A C function declared `int` needs
`Int32` on the Omni side; this is the mapping most likely to be got
wrong, and an argument that does not fit its declared width is refused
at the call rather than silently truncated.

A program may declare a libc symbol Omni's own runtime uses (`strlen`,
`malloc`, `write`) — it is the same function and the declaration is
shared. Two *disagreeing* signatures for one symbol are refused.

Not combinable with `async`/`compute(...)`. See `spec/11-ffi.md` and
`examples/16_ffi_extern_declarations.om`.

### 3.13 Sized integers

`Int8`/`Int16`/`Int32`/`Int64`/`UInt8`/`UInt16`/`UInt32`/`UInt64`,
alongside the existing `Int` and `Float`:

```
let small: Int8 = 100
let also_small: Int8 = 27
println(small + also_small)     // 127

let byte: UInt8 = 200
println(byte + 55)              // 255 — the literal 55 is a UInt8 here

def sum32(a: Int32, b: Int32) -> Int32 {
    return a + b
}
```

**`Int` is not an alias for `Int64`**, despite an earlier version of this
plan sketching it that way — making them literally the same type would
mean overflow-checking *every* arithmetic operation in the language,
since `Int` is used everywhere already; `Int` stays exactly the ordinary,
unsized default it always was, unaffected by this feature.

Two *different* sized types never implicitly mix — `Int8 + Int16` and
`Int8 * Float` are compile errors.

A written-out **literal** is not a sized type, though: it is a number
with no width until the context gives it one, so `byte + 55` and
`flags & 0xFF` compile and the literal takes the other side's width
(M41, the same rule Rust follows). The range check comes with it —
`byte + 300` fails naming `UInt8`. Reaching through `-` and `~` too, so
`~0xFF` is a `UInt64` where the context wants one.
Comparisons are more lenient than arithmetic on purpose: `x < 0` or
`x == 5` against a bare literal is fine (a comparison's result is always
`Bool` either way, unlike arithmetic where the result type would be
ambiguous).

**Overflow panics, at every width, in both runtimes.** An out-of-range
literal (`let x: Int8 = 300`) is a compile error, and arithmetic that
overflows its width at runtime panics rather than wrapping:

```
let a: UInt8 = 200
let b: UInt8 = 100
println(a + b)      // error: overflow in '+': result does not fit in UInt8
```

The same rule applies to plain `Int` at 64 bits. **No Omni integer
arithmetic is unchecked** — wrapping was never a policy sitting
alongside the others, it was the absence of one, and a silently wrong
number is the thing a language aiming to be as safe as Rust cannot
produce. See `docs/decisions.md` ADR #45 and #49.

### 3.14 `Any` — the dynamic escape hatch

Most code never needs it: generics ([§3.3](#33-generics)) cover the
cases that would otherwise reach for a dynamic value. What is left is
genuinely heterogeneous data — a config map, a JSON-shaped record:

```
let record: Map<String, Any> = {"name": "Aria", "age": 30, "active": true}
println(record)          // {"name": "Aria", "age": 30, "active": true}

let who: String = record["name"]
let age: Int = record["age"]
println("${who} is ${age}")
```

An `Any` holds an `Int`, `Float`, `Bool`, `String` or `None`, in a
reference-counted box that is reclaimed like any other value.

**Taking a value back out is checked.** `Any` is assignable in both
directions, so `let n: Int = record["name"]` type-checks and there is
nothing static left to catch it. Both runtimes compare the box's tag
against the type the slot demands:

```
error: this Any holds a String, but Int was expected
```

Omni has no `unsafe`, and an unchecked unbox is exactly the hole `Any`
would otherwise open in an otherwise statically typed language. Same
rule as bounds checks, integer overflow and `unowned` reads after
death: a static promise that cannot be kept statically is checked, not
trusted.

### 3.15 Regular expressions

```
import "std/regex.om"

match regex("\\d+\\.?\\d*") {
    case Ok(number) => {
        println(regex_find_all(number, "12 crates at 3.50"))   // ["12", "3.50"]
        println(regex_replace(number, "12 crates at 3.50", "N"))
    }
    case Err(message) => println(message)
}
```

`std/regex.om` is the standard library's first module, and **it is
written in Omni** — `omni run` and a compiled binary execute the same
source, so there is no second implementation free to disagree with the
first. An `import` path that is not explicitly relative (`./`, `../`)
resolves against the Omni installation rather than the importing file.

A pattern is compiled once by `regex(pattern) -> Result<Regex, String>`;
an invalid pattern is an `Err`, never a panic, because patterns are
often data. Then `regex_match`, `regex_find`, `regex_find_all`,
`regex_replace`, `regex_split`, and `regex_span` for the raw offsets.

Matching is **leftmost-first** — the semantics Perl, Python, Go and Rust
all give, so `a|ab` finds `a` in `"ab"`.

**It cannot backtrack, and that is the feature.** The engine is a
Thompson NFA simulated by a Pike VM: it visits each program counter at
most once per input position, so the work is proportional to
`len(pattern) × len(input)` on *every* input — including the ones that
make a Perl-style engine take exponential time.

```
let bomb = regex("(a+)+b")          // the canonical ReDoS pattern
// 2000 characters: immediate here; Python's own `re` needs roughly a
// third of a second for 22.
```

The consequence is stated rather than discovered: **no backreferences
and no lookaround**, because neither is expressible in a finite
automaton, and admitting either is what forces an engine back into
backtracking. Capture groups, non-greedy quantifiers and Unicode-aware
`\\w`/`\\d`/`\\s` are not here yet either — see
`spec/09-standard-library.md`.

### 3.16 Bitwise operations

```
println(0b1100 & 0b1010)        // 8
println(0b1100 | 0b1010)        // 14
println(0b1100 ^ 0b1010)        // 6
println(~0)                     // -1
println(1 << 10)                // 1024
println(0xFF >> 4)              // 15
```

On the integer types Omni already has — `Int` and `Int8`…`UInt64`.
There is deliberately no separate `Bits` type: a `UInt64` *is* a 64-bit
pattern, and a second integer hierarchy would restate that while
doubling the surface. Compound assignment (`&=`, `|=`, `^=`, `<<=`,
`>>=`) works as you'd expect, and literals come in hex, binary and octal
with `_` separators: `0xFF`, `0b1010_0110`, `0o755`, `1_000_000`.

**These are the only integer operations in Omni with no runtime check.**
Every arithmetic operator panics on overflow — but every bit pattern of
a given width *is* a value of that width, so `&`, `|`, `^` and `~`
cannot produce one that doesn't fit. One instruction, no branch.

**Precedence is Python's and Rust's, not C's.** All of it binds tighter
than a comparison:

```
if perms & FLAG_WRITE != 0 { ... }      // (perms & FLAG_WRITE) != 0
```

In C that same line means `perms & (FLAG_WRITE == 0)` — the language's
best-known precedence mistake, and one that compiles. The shifts sit
just above `+`/`-`, so `1 << n - 1` is `1 << (n - 1)`: the mask you
meant.

**`>>` follows the operand's own type** — arithmetic (sign-filling) for
a signed type, logical (zero-filling) for an unsigned one, the same rule
`<` already uses to decide how to order them.

**A shift at or past the width is defined.** Every bit moves out, so the
answer is 0, or the sign fill for an arithmetic `>>`:

```
println(1 << 64)                // 0
def top(h: UInt64, k: UInt64) -> UInt64 { return h >> (64 - k) }
```

`top(hash, 0)` asks for the top zero bits and gets zero. In C that is
undefined behaviour, and it is a well-known source of bugs. A
**negative** count has no defined answer at any width, so it panics —
the same standing as a negative array index.

#### Modular arithmetic

`+`, `-` and `*` panic on overflow, which is right for arithmetic and
wrong for the one place wrapping *is* the intent: hashes, PRNGs,
checksums. FNV-1a is not a computation that overflowed.

```
h = wrapping_mul(h, prime)
```

Named functions rather than Swift's `&+`/`&*` operators, on purpose:
wrapping is rare and load-bearing, and a reader shouldn't have to notice
that one glyph differs from another to see that a multiply is modular.

Together these make a real PRNG ordinary Omni code — `examples/22_bitwise.om`
has an xorshift64 that matches a reference implementation exactly, and
`interpreter/stress/bitwise.om` runs a Sieve of Eratosthenes over a
`UInt64` bitset.

### 3.17 Comparing values

`==` and `!=` compare **contents**, never addresses, on every type:

```omni
class Point { x: Int, y: Int }
Point { x: 1, y: 2 } == Point { x: 1, y: 2 }   // true

[1, 2, 3] == [1, 2, 3]                          // true
{"a": 1} == {"a": 1}                            // true -- order is irrelevant
Some(3) == Some(3)                              // true
Ok(1) == Err(1)                                 // false -- the variant differs
```

Two values built separately are equal if their contents are, which is
what you almost always want and what Python gives you. It recurses as
deep as the value goes, so an `Array<Map<String, Point>>` compares fine.

Only equality, though — there is no structural ordering. `<` on two
Arrays is an error rather than a lexicographic guess.

Two rules worth knowing, because a shallower implementation would give
different answers:

```omni
let nan: Float = 0.0 / 0.0
nan == nan          // false, as in every IEEE 754 language
[nan] == [nan]      // false -- the element is compared, not the container

let yes: Any = true
let one: Any = 1
yes == one          // false -- `true` is not `1`, however it is stored
[yes] == [one]      // false, for the same reason, one level in
```

To ask whether an `Option` is empty, compare it with `none`:

```omni
let found: Option<Int> = lookup("k")
if found == none {
    println("nothing there")
}
```

`is_none()` and `is_some()` do the same job and read better in a chain.

### 3.18 Time

```omni
import "std/time.om" as time

let started = time.monotonic()      // for measuring; never goes backwards
work()
println("took " + to_string(time.as_millis(time.elapsed(started))) + "ms")

println(time.format(time.now()))    // 2024-01-15T12:30:45.123456789Z
```

Durations are `Int` nanoseconds everywhere — one machine word, no
allocation, and exact. `time.seconds(3)`, `time.millis(250)` and
`time.micros(7)` build them; `time.as_seconds` and `time.as_millis`
convert out, which is the one place precision is given away.

Use `time.now()` for a *timestamp* and `time.monotonic()` for a
*duration*. They are not interchangeable: the wall clock is adjustable,
so NTP can step it backwards and a duration measured with it can come
out negative.

The calendar is UTC:

```omni
let dt = time.utc(1700000000000000000)
println(to_string(dt.year) + "-" + to_string(dt.month))  // 2023-11
println(to_string(time.weekday(dt)))                      // 2 (Tuesday, ISO)
println(time.iso8601(dt))
match time.parse_iso8601("2024-02-29T00:00:00Z") {
    case Ok(when) => println(to_string(time.timestamp(when)))
    case Err(e) => println("bad timestamp: " + e)
}
```

`parse_iso8601` requires the trailing `Z`. A numeric offset is refused
rather than quietly read as UTC, because `+05:00` treated as `Z` is
wrong by five hours and looks like it worked. There is no local time:
that needs the IANA time-zone database, which changes several times a
year, and a stale embedded copy is worse than none.

### 3.19 The process, the environment, and paths

```omni
import "std/os.om" as os                    // os.path.join(...) works
import "std/os/path.om" as path             // or import it directly
```

Reachable either way. `std/os.om` declares the submodule as a member of
itself —

```omni
export import "std/os/path.om" as path
```

— so `os.path` resolves because `os` **says it does**, not because
something else in the program happened to import it first. Importing
`std/os/path.om` on its own still works, and gives you the shorter
`path.join`; `os.path.join` is the same function reached through its
parent. (Python's `os.path` is a separate module too, which is why it is
spelled this way rather than being merged into `os`.)

One level only: a re-exported module may not re-export a third, because
`a.b.c.d` has no spelling. And `os.path` is not a value — `let p =
os.path` is an error, the same way a bare module alias always was.

```omni
println(os.path.join("etc", "hosts"))       // etc/hosts
println(path.join("etc", "hosts"))          // the same function
println(path.basename("/var/log/x.log"))    // x.log
println(path.extension("a.tar.gz"))         // .gz
println(path.normalize("a//b/./c/../d"))    // a/b/d
```

Path functions are pure text and never touch the disk, so they cannot
fail — and they do not follow symlinks, so `normalize` may name a
different file than resolving the path would.

The environment, where "unset" and "empty" are different answers:

```omni
match getenv("EDITOR") {
    case Some(editor) => println("editor: " + editor)
    case none => println("no EDITOR set")
}
println(os.env_or("PAGER", "less"))   // falls back only when unset
```

Files and directories:

```omni
match os.walk("/tmp/project") {
    case Ok(files) => for f in files { println(f) }
    case Err(e) => println(e)
}
match os.write_under("/tmp/out/reports", "today.txt", body) {
    case Ok(_done) => println("written")
    case Err(e) => println(e)
}
```

`rmdir` removes **one empty** directory. For a whole tree use
`os.remove_tree`, which recurses and refuses `""` and `/` — the builtin
is not recursive on purpose, because an unbounded delete behind a short
name is how a wrong path destroys everything reachable.

### 3.20 Hashing and randomness

```omni
import "std/crypto.om" as crypto

println(crypto.sha256("abc"))
println(crypto.hmac_sha256(secret_key, message))

match crypto.random_token(24) {
    case Ok(session_id) => println(session_id)
    case Err(e) => println("no entropy: " + e)
}
```

Compare secrets with `crypto.constant_time_equal`, not `==`: `==`
returns at the first difference, so how long it takes reveals how many
leading bytes an attacker guessed right — enough to forge a signature
one byte at a time.

```omni
if crypto.constant_time_equal(expected_mac, crypto.hmac_sha256(key, body)) {
    accept()
}
```

`random_bytes(n)` gives `Array<Int>` rather than a String, because
random bytes include `0x00` and an Omni String cannot hold one.
`crypto.hex_encode` and `crypto.base64_encode` turn bytes into text.

**Do not hash passwords with this.** A password needs a deliberately
slow, memory-hard function (scrypt, Argon2); SHA-256 is built to be
fast, which is exactly wrong for the job. Omni does not ship one yet, so
use a vetted external tool rather than `sha256`.

### Tests

A check lives next to the code it checks, in a `test` block:

```omni
def add(a: Int, b: Int) -> Int { return a + b }

test "adds two numbers" {
    assert(add(1, 2) == 3, "should be 3")
}
```

The name is a string, not an identifier, because it is read in a
report rather than called from code. `assert(cond, msg)` is the
ordinary builtin — the message is evaluated only when the assertion
fails, so an assertion in a hot loop costs a comparison.

`omni test file.om` runs them; a directory is walked. Each test runs
isolated, so a failure does not hide the results of the ones after it:

```
$ omni test suite.om
suite.om: 3 test(s)
  PASS  adds two numbers
  FAIL  this one is wrong
        error: assertion failed: deliberately broken
  PASS  and this passes

2 passed, 1 failed
```

`omni run` does **not** execute test blocks — they are dead code
there. Running a program's tests because it happened to contain some
would be guessing at what was meant, and a file may legitimately have
both. A tree with no tests exits 0 and says so; a path that does not
exist is an error rather than an empty, passing run.

Under the hood a test block is a zero-argument function under a name
no identifier can spell, which is why its body is type-checked,
compiled and covered by the differential oracle exactly like any
other code.

## 4. Standard library

Full signatures: [spec/09-standard-library.md](../spec/09-standard-library.md).
Everything below is a **free function** — `push(arr, x)`, never
`arr.push(x)` (dot syntax is reserved for your own classes/traits).

- **Scalars**: `Int`, `Float`, `Bool`, `String` — strings support
  `"${expr}"` interpolation, evaluated and stringified inline, arbitrarily
  nestable. A String is a NUL-terminated UTF-8 byte sequence containing
  no NUL byte, and `len`/`s[i]`/`substring` all count **bytes**, so
  `len("héllo")` is 6. Binary data belongs in `Array<UInt8>`.
  **`len(s)` is O(1)**, so `while i < len(s)` is a linear loop rather
  than a quadratic one.
- **`Array<T>`**: `push`, `pop`, `len`, `map`, `filter`, `reduce`,
  `sort`, `reverse`.
- **`Map<K,V>`**: `keys`, `values`, `has`, `remove`, plus `len`.
- **String functions**: `split`, `join`, `trim`, `trim_start`,
  `trim_end`, `upper`, `lower`, `replace`, `repeat`, `find`,
  `starts_with`, `ends_with`, `substring`, `chars`, `to_int`,
  `to_float`, `to_string`.
- **Numbers**: `abs`, `min`, `max`, `sqrt`, `pow`, `floor`, `ceil`,
  `round`, plus `wrapping_add`/`wrapping_sub`/`wrapping_mul`
  ([§3.16](#316-bitwise-operations)).
- **`Option<T>`**: `Some(v)` / `none`, `is_some`, `is_none`, `unwrap`.
- **`Result<T,E>`**: `Ok(v)` / `Err(e)`, `is_ok`, `is_err`, `unwrap_err`,
  plus `unwrap` (shared with `Option`, Rust's convention).
- **`print`/`println`**: variadic, any argument types.
- **`assert(cond, msg)` / `panic(msg)` / `exit(code)`**: see [§3.6](#36-error-handling--resultte-and-).
- **File I/O**: `read_file(path) -> Result<String, String>`,
  `write_file(path, contents) -> Result<None, String>`. The error is
  `strerror(errno)` — "No such file or directory" — in both runtimes.
- **`args: Array<String>`**: command-line arguments after `--` under
  `omni run`, and `argv[1:]` in a compiled binary. The program's own
  name is never included.
- **Omni source, not builtins**: `std/regex.om`
  ([§3.15](#315-regular-expressions)), reached with
  `import "std/regex.om"`. This is the preferred shape for anything new:
  a module both runtimes execute *as Omni* cannot drift between them.
- **Filesystem**: `exists`, `is_dir`, `file_size`, `mkdir` (parents
  included, idempotent), `append_file`, `list_dir` (sorted, without `.`
  and `..`) — alongside the existing whole-file `read_file`/`write_file`.
- **Time**: `std/time.om` — clocks, durations, the UTC civil calendar,
  RFC 3339.
- **Process/filesystem**: `std/os.om` and `std/os/path.om` — the
  environment, directory walking, lexical path manipulation.
- **Cryptography**: `std/crypto.om` — SHA-256, HMAC-SHA256, hex,
  base64, constant-time comparison, CSPRNG tokens.
- **JSON**: `std/json.om` — `parse`/`render` plus `Option`-returning
  accessors. The document is a recursive `enum`, so reading a field is a
  checked `match` rather than a cast. Written in Omni.
- **Bytes**: `byte_at(s, i)` and `from_byte(v)` — the two directions
  between a byte and a number, which UTF-8, hex, base64 and hashing all
  need and which nothing provided before.
- **Sorting**: `sort(arr)` for `Int`/`Float`/`String` (in place,
  unstable, introsort) and `sort_with(arr, less)` for any element type
  and any ordering (in place, **stable**) —
  `sort_with(people, def (a: P, b: P) -> Bool { return a.age > b.age })`.
- **Standard input**: `read_line() -> Option<String>` (`none` at end of
  input, terminator stripped) and `read_all() -> String`.
- **Explicitly out of scope for v1**: network I/O.

## 5. Tooling reference

| Command | Status | What it does |
|---|---|---|
| `omni run` | shipped | Type-check, then execute |
| `omni check` | shipped | Type-check only |
| `omni run --trace-arc` | shipped | Execute, printing every retain/release |
| `omni tokens` / `omni ast` | shipped | Debug dumps |
| `omni flatten` | shipped | The whole program as one source file, imports resolved away — a module-qualified reference (`geo.area(3)`) is rewritten to the bare name, and the result is type-checked before it is printed. What `compiler/bootstrap.sh` hands to the self-hosted compiler |
| `omni lint` | shipped | Warnings for legal-but-probably-wrong code: unused bindings and parameters, unused and duplicate imports, unreachable code, shadowing. Exits 1 on any finding so CI can gate; never affects `omni run`/`omni build`. A leading underscore (`_unused`) silences a binding — a *linter* convention only, with no meaning to the type checker or codegen |
| `omni test` | shipped | Discovers and runs `test "..." { ... }` blocks, each isolated so every failure is reported |
| `omni fmt` | **PLANNED** | Canonical formatter, pretty-prints the AST `compiler/omnic/parser.om` already produces |
| `omni doc` | **PLANNED** | Walks the AST, emits Markdown from `///` doc comments |
| `omni build` | shipped | Compile and link; `-o` is optional and defaults to the source's name |
| `omni run` | shipped | Compile natively and run, forwarding arguments and exit status (`go run`'s shape) |
| `omni exec` | deprecated | What `omni run` does now; the alias prints a note |
| `opm` | shipped | The package manager, a separate command (ADR #69): `opm init`, `opm add`, `opm remove`, `opm install`, `opm update`, `opm list`. Manifest `omni.toml`, lockfile `omni.lock`, `path`/`git`/`url` dependencies, SHA-256 and commit-id pinning, **no build scripts**. The compiler only ever *reads* the manifest — it has no code path that can fetch, which is why this is not `omni add` |
| `omni analyze` / `omni symbols` | shipped | LSP-shaped JSON for editors; `--json` is also on `check` and `lint` |
| VS Code extension | shipped | `editors/vscode/` — highlighting, diagnostics, outline, snippets. Zero dependencies, no build step |
| Language server (`omni lsp`) | shipped | Diagnostics on the unsaved buffer, document symbols, hover, go-to-definition, formatting. Completion, rename and find-references still want scope-aware resolution |

The planned commands are tracked in `docs/roadmap.md`'s "Ecosystem &
Process" section with their own sequencing notes.

## 6. Compiler architecture

Each phase is a real milestone series in `docs/roadmap.md`:

- **Phase A** (complete) — a Python-hosted tree-walking reference
  interpreter (`interpreter/omnilang/`: `lexer.py` → `parser.py` →
  `infer.py` (type checker) → `interpreter.py`). It stays in the
  toolchain permanently as a differential-testing oracle rather than
  being retired once the backend is trusted.
- **Phase C** (complete for the language) — the LLVM native backend, and
  what `omni build` runs:

  ```
  infer.py → ir/lower.py → llvm_from_ir.py → llvm_runtime.py → object file → cc
              (AST→OmniIR)   (OmniIR→LLVM)    (ARC, containers, I/O)
  ```

  OmniIR is an SSA intermediate representation with **ownership
  annotations on every instruction** and a verifier that rejects a
  function where an owned value is never consumed, consumed twice on one
  path, or still outstanding at a `return`. That verifier is why ARC
  bugs in this project are compile errors rather than leaks found later
  by `leaks`.

  Explicit ARC lowering, `weak`/`unowned`-based cycle breaking (no
  runtime cycle collector), static trait dispatch, generics by
  monomorphization, closures as a single managed box, and checked
  arithmetic at every integer width.
- **Phase D** (next) — optimization behind unchanged semantics:
  reference-count elision (Perceus), escape analysis, and **atomic
  refcounts as the gate before anything concurrent**.
- **Phase E** — self-hosting: `omnic`, the Omni compiler, written in
  Omni. `compiler/omnic/lexer.om` and `parser.om` are complete and
  verified against the Phase A reference (see
  [spec/10-self-hosting.md](../spec/10-self-hosting.md) for the
  methodology and the real language gaps it surfaced — file I/O, a
  spellable `Any` type, string indexing, `import`, trailing commas, a
  class-method-scoping bug, and more; every one of them has since
  shipped). `std/regex.om` is the first standard-library module written
  in Omni, and the first substantial evidence the language carries this
  kind of work.

The self-hosting bootstrap proof: Stage 0 (the Python interpreter runs
`omnic.om` directly) compiles `omnic.om` into Stage 1; Stage 1
recompiles the same source into Stage 2; Stage 1 and Stage 2 output must
be byte-identical — the fixed point that proves the self-hosted compiler
is correct.

## 7. Versioning, contribution, and license

- **License**: MIT — see [LICENSE](../LICENSE) at the repo root.
  ADR: `docs/decisions.md` #13.
- **Versioning**: pre-1.0, breaking changes are allowed between minor
  versions (documented in [spec/CHANGELOG.md](../spec/CHANGELOG.md), the
  practice every milestone has already followed). Post-1.0: strict
  SemVer, with a deprecation cycle of at least one minor version before
  removing anything. ADR: `docs/decisions.md` #14.
- **Security model**: v1 has no sandboxing — `compute(unsafe)`,
  `read_file`/`write_file` and `extern` FFI all run with full
  host-process privilege, the same trust model Python/Node/Ruby scripts
  already have. ADR: `docs/decisions.md` #15. Note that this is about
  *privilege*, not memory safety: the FFI boundary admits only scalar
  types precisely so that calling C cannot corrupt Omni's heap
  ([§3.12](#312-ffi)).
- **Contributing**: no formal RFC process yet (single-contributor project
  to date) — revisit once there are external contributors.
