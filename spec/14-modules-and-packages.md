# 14. Modules and packages

**Status**: normative. Implemented — see `docs/decisions.md` ADR #64.

Supersedes the "Modules" section of
[03-types-and-inference.md](./03-types-and-inference.md), which described
the textual-splice design this replaces, and the module-related non-goals
in [02-syntax-grammar.md](./02-syntax-grammar.md).

## What a module is

**One file is one module.** A module's identity is where it sits in the
dependency graph — a package name plus its path inside that package —
and nothing else. Not a content hash: a hash would change every symbol
the module declares on every edit, make `nm` output unreadable, make a
compiler error unintelligible, and make two checkouts of identical
source produce different binaries. Identity must also not depend on who
imported it, or the same file reached by two routes would be two
modules.

A module's declarations are renamed to module-qualified symbols:

| Declared in | Symbol |
|---|---|
| the entry file | unchanged — the **root module has no prefix** |
| `geo/vec.om` of package `geo` | `geo::vec::add` |
| `std/regex.om` | `std::regex::regex` |
| a method on `geo/vec.om`'s `Point` | `geo::vec::Point.area` |
| an `extern def` | the Omni binding is qualified; **the C symbol is not** |

The root module having no prefix is the compatibility guarantee, and it
is mechanically checkable: for any program that imports nothing, the
generated LLVM IR must be byte-identical to what it was before modules
existed. 41 of the 44 programs in the corpus satisfy that; the three
that do not are the three that import something.

### The separator is `::`, and not `$`

`$` is unavailable: the IR layer already uses it for generic
monomorphization (`Box<Int>` becomes `Box$Int`, a nested method
`Box$Int$$get`) and for closures (`closure$1$impl`), and `.` for method
qualification. Two mangling schemes cannot share a separator, because a
symbol then has no unambiguous decomposition: `geo$vec$Point` wants its
last component and `Box$Int` wants its first, and those are the same
shape.

`::` cannot occur in an Omni identifier (the lexer requires a letter or
`_` to start and alphanumerics or `_` to continue), so no source
spelling can collide with a mangled one, and it survives object
emission and linking on every supported platform.

A module path component may not contain `::` or `$`.

### Display names

A declaration's name reaches *program output*: both runtimes print a
class name when an instance is stringified, and a variant name when an
enum value is. The name shown is always the source spelling — the module
prefix and any monomorphization suffix are removed. `println(r)` on a
value of `std/regex.om`'s `Regex` prints `Regex { … }`.

This is normative rather than cosmetic, and it has no oracle behind it:
two runtimes can print the same mangled name and both be wrong, which
passes every differential check. `interpreter/stress/display_names.om`
is the program that reads it.

## Imports

```
importStmt     := "import" (STRING | packagePath) ("as" IDENT)? ";"?
fromImportStmt := "from" (STRING | packagePath) "import" IDENT ("," IDENT)* ";"?
packagePath    := IDENT ("." IDENT)*
```

Top level only. An import statement never appears in the resulting AST;
the target's declarations are spliced into the program in its place, in
source order, exactly as before. What changed is scope: **a name is
visible in a file because that file imported it**, and for no other
reason.

### The four forms

| Form | Binds |
|---|---|
| `import "./x.om"` | every name `x.om` declares, unqualified |
| `from "./x.om" import a, b` | `a` and `b`, and nothing else |
| `import pkg` / `import pkg.sub` | one name — the module — reached as `pkg.thing` |
| `import "./x.om" as g` | one name — the module — reached as `g.thing` |
| `export import "./x.om" as g` | the same, **and** makes `g` a member of *this* module |

**Every import binds exactly one name, or an explicit list of names.**
`import geo.vec` binds `vec`, not a navigable `geo`. There is no
namespace tree: a partially-imported package — where `import a` makes
`a.b.c()` work or not depending on what else was imported first — cannot
exist.

### `export import` — a submodule as a member (M49)

A qualified reference is two segments, *or three when the middle one is a
module the target itself re-exported*:

```omni
// in std/os.om
export import "std/os/path.om" as path
```

```omni
import "std/os.om" as os
os.path.join("etc", "hosts")      // three segments
```

**This is not a namespace tree, and the difference is the whole point.**
`os.path` resolves because `std/os.om` *declares* that it does. It
cannot work or not depending on what else the importing file imported,
which is the hazard the rule above rules out. The name is a member of
the module, exactly like a `def` it exports.

`export import` requires an alias — without one the target's
declarations are spliced in unqualified and there is no single name to
export.

**One level.** A re-exported module may not itself re-export a third:
`a.b.c.d` has no spelling, so declaring it would promise a reference the
language cannot express. Refused, naming the file that tried.

A module is still not a value, at any depth: `let m = os.path` is an
error that tells you to write `os.path.name`.

### A quoted path offers everything; a package offers its exports

A quoted path names a file in this project, so it offers every
declaration it contains, exported or not. That is the compatibility
hinge: without it, every existing multi-file program would change
meaning.

A **package** is reached by name and offers only what it `export`s.
Across a package boundary `export` is a real boundary — a non-exported
name is not reachable, by qualification or by `from ... import`.

`export` may prefix a top-level `let`, `var`, `def`, `compute`, `async`,
`class`, `trait` or `enum`.

### `as` is a contextual keyword

It occurs in exactly one grammar position, immediately after an import
path, and is not reserved: `let as = 1` is a legal program.

## Modules are not values

`import geo` binds a **static path**, not an object. `let m = geo`,
passing `geo` to a function, and storing it in a container are all
errors, and the error says to use `geo.name` instead.

This is deliberate. A module as a value needs a runtime representation
in both runtimes, dynamic member dispatch and ARC semantics for it, and
it would take a module member call off the direct-call path — for no
expressive gain. Rust, Go and OCaml all treat a module path as static;
Python's module-as-object is the outlier and is the source of its
confusing import-binding rules.

An alias may not also be a declaration in the same file, which removes
the last ambiguity about what `geo.thing` means.

## Resolution

Three rules, and deliberately not a search path with precedence:

1. `./` or `../` — relative to the importing **file**.
2. A bare package path — the package of that name, as supplied by the
   build driver.
3. Anything else quoted — relative to the Omni installation, where a
   top-level directory *is* a package (`std/regex.om` is package `std`,
   module `regex`).

Which file an import names therefore never depends on the current
directory.

**Containment**: a resolved path may not escape the root of the package
it belongs to, and a relative import inside a package is contained
against *that package*, not against whichever program is the entry
point. An absolute import path is refused outright. A path that is not
an `.om` file is refused.

The package map — a name to a directory — is the only thing the compiler
needs to be told about packages, and is what a manifest and a lockfile
produce. `omni.toml` and `omni.lock` are **normative as the source of
that map and as nothing else**: the compiler reads them and resolves
against what they name, and has no code path that can fetch. What
produces them is `opm` (ADR #69), which is a separate command for
exactly that reason.

## Initialization order

**Depth-first post-order of the import graph, rooted at the entry
module, in each module's source order of imports. A module initializes
exactly once. Within a module, top-level statements run in source order.
Teardown is the reverse.**

This is the Python/ES-module rule and the order the splice produces. A
cycle through plain imports is an error naming the cycle; it previously
resolved silently, which let a module run against a dependency whose
globals were not yet initialized.

Lazy or on-first-use initialization, and any user control over order,
are explicitly not provided.

## Diagnostics

- A name imported from two modules is an error naming both, with the
  first import's position as a note and a suggestion to qualify one.
- A name that is not declared in the module it was asked of is an error
  listing what the module does offer.
- `omni lint` and `omni symbols` are about **one file**: the outline of a
  file is its own declarations, and a warning belongs to the file that
  contains it.
- A type error inside an imported module names that module and its line.

## `omni flatten`

`omni flatten file.om` prints the whole program as one source file —
every module's source, dependencies first, with import statements
removed. The removed lines are exactly the ones the parser consumed, so
no form of import can be missed.

It exists because `compiler/bootstrap.sh` needs it: the self-hosted
parser does not splice imports (see
[10-self-hosting.md](./10-self-hosting.md)), so omnic's source must be
one file before omnic can compile it.

**A module-qualified reference is rewritten to the bare name.**
`import geo`, `import geo.vec` and `import "./x.om" as g` each bind a
single name, and the code that follows says `geo.area(...)`. Flattening
removes the import, so the prefix would refer to nothing; `geo.area(3)`
is therefore emitted as `area(3)`.

Which `g.x` is a module path is decided by name resolution and not by
the text — a local binding shadows an alias, and then `g.x` is an
ordinary field access and is left alone.

**One case is refused**: two modules that declare the same name. That is
what qualification exists for, and one flat file cannot hold both
declarations; the error names both modules. Renaming one of them would
require printing the program from its AST rather than from its source.

A rewritten program is type-checked before it is printed, so `flatten`
either emits a program that compiles or fails saying so. A program with
no module-qualified references is emitted as a plain concatenation, with
no rewrite and no check — which is every program `bootstrap.sh`
flattens.

## Deliberately not in v1

| Omission | Cost |
|---|---|
| No re-export (`pub use`) | a package cannot present a curated facade; consumers import `geo.vec`, not `geo` |
| No glob import (`from geo import *`) | reintroduces "which module did this name come from", the problem being solved |
| No visibility finer than `export` | a package cannot share a helper between its own modules without exporting it to the world; additive later |
| No separate compilation | compile time stays whole-program. Stable, module-derived symbols were the missing prerequisite, so this is now possible rather than blocked |
| Modules are not values | nothing needs it, and adding it later is not free — see above |
