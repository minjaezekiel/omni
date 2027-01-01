# Spec Changelog

## Unreleased

- **`omni lsp` — the language server.** JSON-RPC on stdin/stdout:
  diagnostics, document symbols, hover, go-to-definition and
  formatting.

  **Every answer comes from the module the CLI already uses** —
  `diagnostics.analyze`, `symbols.document_symbols`,
  `fmt.format_source`. Nothing here re-implements an answer, because
  an editor showing a different error than `omni check`, or
  formatting a buffer differently than `omni fmt`, is worse than an
  editor with no support at all: the disagreement is invisible until
  CI rejects a file the editor said was fine. `test_lsp.py` asserts
  the diagnostics match `analyze` exactly rather than leaving it to
  the docstring.

  **Diagnostics are computed from the editor's buffer**, which is the
  whole reason the process exists. The VS Code extension shelled out
  to `omni analyze` per change, paying a Python startup on every
  keystroke and able to see only the file on disk — never the text
  being typed.

  Hover and go-to-definition resolve by *name* against the open
  document, not by scope: a local shadowing a top-level function
  points at the function. A stated limit rather than a hidden one.
  Both aim at the declaration's **name**, not the `def` keyword that
  `Parser.positions` records, which would otherwise land the cursor
  four characters to the left of what it said it was finding.

  The VS Code extension does not use the server yet (that needs
  `vscode-languageclient`, and with it an npm dependency and a build
  step it has never had), but it now registers a
  `DocumentFormattingEditProvider` backed by `omni fmt --stdout`, so
  `Format Document` and format-on-save work. Neovim and Helix
  configuration is in `editors/vscode/README.md`.

- **`test "name" { ... }` blocks, and `omni test` to run them.** New
  `TEST` keyword, reusing the existing `assert(cond, msg)` builtin —
  no new assertion machinery.

  A block lowers to an ordinary zero-argument function under an
  unspellable name (`<test 0>`), with the reported name kept beside
  it. That *is* the implementation: the type checker, the
  interpreter, the IR and the LLVM backend each see a function and
  need no changes, test bodies are type-checked and compiled like any
  other code, and the differential oracle covers them for free.
  Nothing generates a call, so a test block is dead code under `omni
  run` rather than something to suppress.

  Each test runs isolated. A failed `assert` ends the process in
  *both* runtimes, so a single pass could only ever report the first
  failure — and "one test failed, the rest unknown" is the least
  useful thing a runner can say. `omni test` compiles the file once
  and runs the binary once per test, selected by argument;
  `--interpret` does the same in-process, since the tree-walker
  raises rather than exiting.

  A separate verb from `omni run` deliberately. `run`/`exec`/`build`
  all answered "execute this program" and differed only in speed, so
  they collapsed into one. "What is broken in this tree?" is a
  different question, and running a file's tests because it happens
  to contain a `test` block would be guessing at intent rather than
  resolving it — a file may legitimately have both.

  **Both front ends know the keyword.** `compiler/omnic/lexer.om` has
  its own keyword table and `test` is in it, as a *hard* keyword
  matching the Python lexer rather than a contextual one like `ref`:
  a word that is an identifier in one of the two front ends and a
  keyword in the other is a language fork, and one the bootstrap
  would never catch, because nothing omnic compiles uses the word
  either way. `omnic`'s `test_decl` names the generated function
  `__omni_test_N` and keeps the quoted text in a `test_name` field,
  because its AST nodes are `Map<String, Any>` with no stable
  identity to key a side table by. ADR #83.

- **Breaking: `omni run` compiles now.** It was the tree-walking
  reference interpreter, and compiling was a second verb, `omni exec`.
  The split existed because `omni run` is one half of the differential
  oracle (ADR #1): flipping it would have pointed the oracle at the
  native backend on both sides, where it would agree with itself on
  every program and detect nothing.

  That is fixed with one flag rather than a second verb. `omni run
  --interpret` is the tree-walker, and it is what `verify.py`,
  `tests/two_runtimes.py`, `compiler/bootstrap.sh`, the benchmark
  checker and the regex sweep now ask for **by name**. `omni exec` is
  a deprecated alias that prints a note.

  The reason to change it: the choice between the two verbs was a
  performance choice the programmer could not see and had no way to
  make correctly, and the obvious one was the slow one.
  `examples/21_regex.om` measures **10.8s interpreted against 2.9s
  compiled-and-run from cold** — the compiled path wins outright even
  paying for the compile, with no cache. There was nothing to trade.

  Two behaviours worth knowing. Without the `native` extra installed
  there is no compiler, so `omni run` says so in one line and
  interprets — a missing toolchain is a fact about the machine, not a
  defect in the program. A program the native backend *cannot* compile
  is the opposite case and fails loudly, with `--interpret` as the
  documented way past it: a quiet fallback there would let a codegen
  regression ride in CI with nothing to show for it but a slower job.

- **The parser keeps the source spellings the AST throws away.**
  Redundant parentheses, the base a number was written in, a string's
  raw slice, trailing commas, `x += 1` before it desugars to `x = x +
  1`, `T?` before it desugars to `Option<T>`, and the line a
  collection's elements were grouped on. `omni fmt` is the only
  consumer. Without them it rewrote `s ^ (s << 13)` as `s ^ s << 13`
  and `0x100000001b3` as `1099511628211` — the same program every
  time, and not the same code.

  Class and trait members are recorded too, which also fixed a
  diagnostic: `'Counter.bump' ... not declared 'mutating'` used to
  report `line 0, column 0` with no snippet, because a method had no
  position to report.

  These tables are keyed by `id()`, and CPython reuses a freed
  object's `id()`. `Parser._key` pins every recorded node so a row can
  never come to describe a different node, `Parser._inherit` moves the
  rows when a node is rebuilt (`export enum Tag { A, B }` was losing
  its own, and with them the fact that it was written on one line),
  and `test_parser.py` asserts over the whole corpus that every
  recorded node is still reachable from the tree it came from.

- **`omni fmt` — one way to write an Omni program.** Rewrites files in
  place, `--check` writes nothing and exits 1 if anything would change
  (the form CI gates on), `--stdout` prints the result for
  format-on-save. A directory argument is walked, so `omni fmt .` is
  the whole project. A file that does not parse is reported and left
  untouched.

  **The AST was not enough on its own.** The lexer discarded comments
  before the parser ever saw them, so a pretty-printer over the AST —
  which is how the roadmap scoped this — would have deleted every
  comment in the file, and `std/json.om` opens with twenty-four lines
  of design prose. `tokenize_with_comments` now records comments
  alongside the tokens; `tokenize` is unchanged and the parser still
  never sees them. That is also the groundwork `///` doc comments need.

  Correctness is three properties checked over **every `.om` file in
  the repository**, not over samples: re-parsing the output yields an
  equal AST, formatting twice changes nothing, and no comment is lost.
  The first found four round-trips that produced a *different program*
  — `a?.b` for `a.?b` (which parses as `(a?).b`), `{:}` for an empty
  map, `case else` for `else`, and a `compute(pure)` that dropped its
  `def`. Each is now its own regression test.

- **Windows x86_64 is supported**, with a graphical installer that needs
  no administrator rights and carries its own linker, and that installs
  `opm` beside `omni`. `getentropy`, `setenv`, `unsetenv`, `nanosleep`
  and `mkdir` are supplied there by shims over the C runtime Windows
  does have. See ADR #81, which also says what about this is unrun.

- **A compiled program renders `Ok(None)` as `Ok(None)`.** It printed
  `Ok(false)`: the unit value is an `i1`, and the variant renderer went
  by storage type. The third of the three paths ADR #80 named, and wrong
  on every platform.

- **Source files may start with a byte-order mark**, in UTF-8 or UTF-16,
  which is how Windows editors and PowerShell save them. Any other
  encoding is an error naming the line instead of a wrong character.

- **`omni --version`**, and a missing source file is a one-line error
  instead of a Python traceback.

- **Time.** `now_ns()`, `monotonic_ns()` and `sleep_ns()` as builtins,
  and `std/time.om` on top: durations, the civil calendar, and RFC 3339
  parsing and formatting. Nanoseconds as an `Int` rather than seconds as
  a `Float`, because a Float cannot hold an epoch nanosecond count
  without losing precision. UTC only. See
  [spec/09](./09-standard-library.md) and ADR #77.

- **The process and its environment.** `getenv`, `setenv`, `unsetenv`,
  `environ`, `cwd`, `chdir`, `remove_file`, `rmdir`, `rename` and `pid`,
  with `std/os.om` for the composite operations (`walk`, `remove_tree`,
  `copy_file`, `write_under`, `home`, `temp_dir`, `env_or`, `is_file`)
  and `std/os/path.om` for lexical path manipulation. `getenv` answers
  an `Option`, because an unset variable and an empty one are different
  states. `rmdir` removes one empty directory and is **not** recursive.
  See ADR #78.

  `std/os/path.om` is reachable both as `os.path` and as its own
  import. `std/os.om` declares it with `export import` (see below), so
  `os.path.join` resolves because `os` says it does. It exports `join`,
  which shadows the builtin of that name under an *unqualified* import —
  loudly, as a type error — which is why it is always reached through an
  alias.

- **SHA-256, HMAC-SHA256 and encodings**, in `std/crypto.om`, with
  `random_bytes` as the only builtin because a CSPRNG has to come from
  the operating system. Checked against CPython's `hashlib`, `hmac` and
  `base64` rather than against copied test vectors. `random_bytes`
  answers `Array<Int>` rather than `String`, since random bytes include
  `0x00` and an Omni String cannot hold one. No password hashing
  function is offered, deliberately. See ADR #79.

- **`export import` — a submodule as a member of its parent.** A module
  may declare a submodule as part of itself:

  ```omni
  export import "std/os/path.om" as path   // in std/os.om
  ```

  which makes `os.path.join("etc", "hosts")` resolve for anyone who
  imports `std/os.om`. A qualified reference is no longer capped at two
  segments, but the hazard the cap existed to prevent is still ruled
  out: `os.path` resolves because `std/os.om` **declares** it, so no
  other import anywhere in the program can change whether it works.
  There is no partial-import state to be in. One level only — a
  re-exported module may not re-export a third, since `a.b.c.d` has no
  spelling — an alias is required, and a module is still not a value at
  any depth. See [spec/14](./14-modules-and-packages.md) and ADR #80.

- **`None` is spellable, as a type and as a value.** The type already
  printed in signatures the compiler handed back — `write_file` answers
  `Result<None, String>` — but could not be written down, so a function
  forwarding that result could not declare its own return type.
  `-> None` lowers as `void`, exactly like no annotation at all; inside
  `Result<None, String>` it remains the one-bit unit, because an enum
  variant's arity cannot differ between the checker and the layout.
  `let x: None = f()` is refused, and `let x = None` with it: both ask
  to store a value that does not exist. No existing program changes
  meaning, because no existing program could contain the name.

  `None` is also a **value** — the unit of the unit type, so that
  `Ok(None)` can be built and `Result<None, String>` is constructible
  rather than only forwardable. It is a builtin binding, like `none`
  and `args`, so `let None = 5` shadows it by the ordinary scoping
  rule. It is *not* `Option`'s empty variant, which is lowercase
  `none`. `println(None)` prints `None`, and `None == None` is `true`.

  `os.copy_file`, `os.write_under` and `std/json.om`'s `expect` answer
  `Result<None, String>` as a result; every caller already discarded
  the payload. `mkdir` and `append_file` keep their `Result<Bool,
  String>` — see [spec/09](./09-standard-library.md). ADR #80.

- **Fixed: a `var` holding a String and conditionally reassigned inside
  a function failed to compile.** `var sign = "a"` followed by
  `if n < 0 { sign = "b" }` produced `Instruction does not dominate all
  uses!` from LLVM, while `omni run` executed it. A string literal's
  pointer was emitted as an instruction in whichever block was current,
  so a literal that outlived its block made the module malformed. It is
  now a constant expression, which has no position and therefore
  dominates every use. ADR #77.

- **`==` compares structurally on every type that has it, in both
  runtimes.** It previously worked on `Int`, `String` and `Float` in
  compiled code and on everything in the reference interpreter, so
  `Bool`, `Option`, `Result`, `Array`, `Map`, `Any` and any class with a
  container field were programs `omni run` executed and `omni build`
  refused. `a == b` on two `Bool`s was a compile error. See
  [spec/03](./03-types-and-inference.md) and ADR #76.

  Recursion goes all the way down, which **changes two answers** the
  reference interpreter used to give: `[nan] == [nan]` is now `false`
  (it was `true`, while `nan == nan` was already `false`), and
  `[true] == [1]` is now `false` (it was `true`, while `true == 1` was
  already `false`). Both came from handing a container to Python's `==`,
  whose list comparison checks identity first and whose hashing treats
  `True` as `1`; compiled code had always given the new answers. Rust
  and Swift agree on the NaN case.

  `==` and `!=` only: there is no structural ordering, so `<` on two
  Arrays remains an error.

  **`x in a` compares the same way**, which it did not in compiled code:
  its comparison was a separate one that handled only scalars, so `in`
  failed to compile for an Array of Arrays, of class instances, of
  `Option`s or of `Any`. `true in [0, 1, 2]` is `false`, as
  [spec/09](./09-standard-library.md) has always said.

- **`x == none` is how you ask whether an option is empty.** It was a
  type error — `cannot compare Option<Int> and Option<Any>` — because
  `none` on its own is an `Option<Any>`, so `is_none()` was the only
  way. The bare literal now adopts the other side's `Option` type. A
  variable that genuinely holds an `Option<Any>` still does not compare
  against an `Option<Int>`.

- **A generic class literal takes its type arguments from the expected
  type.** `let b: Bag<Int> = Bag { items: [] }` inferred `Bag<Any>`,
  because an empty literal carries nothing to bind `T` from — accepted
  by `omni run` and refused by `omni build`. The expected type now
  pre-binds the parameters before the fields are checked. Inference from
  content is unchanged where the literal has any.

- **Building a string is no longer quadratic.** `acc = acc + piece`
  allocated a new buffer and copied the whole accumulator into it every
  time, so building `n` bytes copied `n²/2`. When the accumulator is a
  local and nothing else references its buffer, the piece is now
  appended in place, and a reallocation doubles the headroom — so 200
  appends cost 5 allocations instead of 200, and 800 cost 7.

  Observable behaviour is unchanged, including for a String that is
  shared: `let b = a` before `a = a + "c"` leaves `b` as it was. The
  two runtime checks that guarantee it, and why a literal is excluded
  without a second test, are in ADR #73. `word_frequency` runs 32.8%
  faster with 70.5% fewer allocations.

- **`omni flatten` rewrites a module-qualified reference** to the bare
  name, rather than printing a program that cannot compile.
  `import geo` + `geo.area(3)` flattens to `area(3)`; a local that
  shadows the alias keeps its field access. Two modules declaring one
  name is refused, naming both. See
  [spec/14](./14-modules-and-packages.md) and ADR #71.

- **Packages have a manifest, and a tool that writes it — `opm`.**
  [spec/14](./14-modules-and-packages.md) said "the package map — a name
  to a directory — is the only thing the compiler needs to be told about
  packages, and is what a manifest and a lockfile produce", and nothing
  produced one: `import geo` could only answer "no package named 'geo'
  is available". `omni.toml` and `omni.lock` are now normative **as the
  source of that map and as nothing else** — the compiler reads them and
  resolves against what they name, and has no code path that can fetch.

  The map is discovered by walking up from the file being compiled,
  never from the current directory, which is the resolution rule spec/14
  already states. With no manifest the map is empty and resolution is
  byte-for-byte what it was, so a program outside a project cannot
  observe that any of this exists.

  Three dependency sources — `path`, `git`, `url` — and no bare version,
  because there is no registry: `geo = "1.2.3"` is a refusal naming the
  three forms that work. git is pinned by commit id (a `rev = "main"` is
  locked to the commit it pointed at, and the checkout is verified after
  fetching); an archive by the SHA-256 of its bytes, checked before
  anything is unpacked. **No build scripts**, no post-install hooks: no
  code from a package is ever executed by installing it.

  `opm init`, `opm add`, `opm remove`, `opm install`, `opm update`,
  `opm list`. Reasoning, and why this is not `omni add`: ADR #69.

- **`s[i]` no longer allocates.** Indexing a String returned a freshly
  heap-allocated one-character String, so a character-at-a-time scan
  allocated about two objects per character. The 256 one-byte Strings are
  now interned — a static table with an immortal refcount, the same
  mechanism string literals already use — so `s[i]` allocates nothing.
  Observable behaviour is unchanged, including byte semantics for
  multi-byte characters: `s[i]` is still a `String` of length 1 holding
  one byte.

  `benchmarks/programs/string_scan.om` drops from 604,998 allocations to
  **5,000** and runs 52% faster; `word_frequency.om` drops from 76,400 to
  24,400 and runs 35% faster.

- **Concatenation is linear again.** `a + b` recorded no length on its
  result, so accumulating in a loop (`acc = acc + piece`) made every
  concatenation re-measure the previous one — the quadratic shape M42
  removed from `len(s)`, one level up. It now records the length it
  already computed and copies with `memcpy` at known offsets rather than
  `strcpy`/`strcat`, the latter of which rescanned the destination.

- **Checked arithmetic no longer carries its panic message inline.**
  `+`, `-` and `*` are `alwaysinline` helpers, and each built its
  "does not fit in an Int" message in its own body — about 130
  instructions forced into *every* arithmetic operation in a program.
  The message now lives in one `cold noreturn` helper per wording. No
  check was removed and every message and exit code is byte-identical;
  `array_locals` and `escape_locals` run 10-19% faster as a result.

- **`omni lint --audit-shared-containers`** reports every copy of a value
  type that shares an `Array` or `Map` field with the original — the one
  wart value types leave behind. Opt-in, because whether a copy is a bug
  depends on whether anything later writes through the container, which a
  linter cannot know: it finds 47 sites in this repository and
  essentially all of them are benign.

  The linter now also *attempts* a type check and uses the result when it
  succeeds. Nothing else changes: every structural rule still reports on
  code that does not type-check, which is what `omni lint` has always
  promised.

- **`examples/23_value_types.om`** walks through value types end to end:
  copies, `mutating`, borrowed parameters, containers holding values
  inline, `ref class` for identity, the shallow-copy wart, and a loop
  that builds 200,000 values with zero allocations. Twelve
  `examples/errors/` fixtures cover the rules M1-M7, each with its
  checked-in message.

- **Breaking, and the big one: `class` is now a value type.** Assigning
  one copies it. It costs no heap allocation, no reference count and no
  ARC header. `ref class` is the reference type — heap, counted, shared —
  for the cases that need identity, self-containment or `weak`/`unowned`.

  The same program, 100,000 iterations of construct/copy/read, differing
  only in the keyword: **100,000 allocations and 300,000 refcount
  operations become zero of each.** `benchmarks/programs/rc_churn.om`
  drops 800,000 allocations and runs 67% faster.

  **What to change in existing code.** A declaration needs `ref class`
  when it has identity (a cursor callers advance, a node in a graph),
  contains itself (an inline struct containing itself has no finite
  size), or carries a `weak`/`unowned` field. The compiler says which
  rule applies and names `ref class` in the error, so the migration is
  compile-and-fix rather than audit-and-guess. Ten declarations in this
  repository needed it, out of fifty-six.

  **The copy is shallow.** A `String`, `Array` or `Map` field is a
  reference, so two copies of a value type share any container either
  holds. Swift has the same wart and is rescued by copy-on-write, which
  Omni does not have; spec/05 has a section on it.

  The temporary `value class` keyword that staged this is **removed**.
  Writing it now gives an error telling you to delete the word.

  Spec: 05 is substantially rewritten. Design, costs and what is
  deliberately out of scope: `docs/value-types.md`. The decision, the
  six bugs the oracles caught that type-checking could not, and what is
  known-and-not-done: ADR #66 in `docs/decisions.md`.

- **Breaking: a `for` loop's variable is now immutable.** `for i in 0..n
  { i = 9 }` was accepted and is now a compile error. Nothing else about
  loops changed — reading the variable, declaring a `var` inside the
  body, and shadowing the name after the loop all work exactly as before.

  Why it is worth breaking: with a mutable binding, `for p in ps
  { p.x = 1 }` will copy natively and alias under `omni run` the moment
  `p`'s type is a value type, and every other rule in the value-type
  design misses it — there is no method and no explicit receiver to
  check. An immutable binding removes the question rather than answering
  it. It is also the right rule on its own terms: the variable is rebound
  on every iteration, so assigning to it is either dead by the next
  iteration or a confused attempt to steer the loop. Rust, Swift and Go's
  `range` all bind afresh per iteration.

  Zero programs across `examples/`, `std/`, `interpreter/stress/`, the
  benchmarks and `compiler/omnic/` assign to a loop variable — 105
  programs checked — and the generated IR for all 109 is byte-identical.
  The error says what to do instead rather than suggesting `var`, since
  there is no `var` form of a `for` binding.

- **A value type's field store is checked.** `p.x = v` where `p` is a
  value type now requires `p` to be a mutable, addressable path: a `var`,
  a path through one, an element of a container, or `self` inside a
  `mutating` method. `f().x = 3` is rejected outright — it would write a
  returned temporary natively and a live object under `omni run`, and the
  two differ only if the program reads the value back.

  This closes a hole that is not new: the checker performs **no**
  mutability check on a field store today, which is why `let p = Player
  { ... }` followed by `p.takeDamage(150)` mutates a `let`. On a
  reference type that is defensible and unchanged — the binding is
  immutable, the object it names is not, as in Java and Python. On a
  value type the object *is* the binding, so it is not.

  Dormant until a declaration becomes a value type. An element of an
  `Array` or `Map` stays mutable however the container was bound, because
  those remain reference types.

- **A value type cannot contain itself by value.** Arithmetic rather than
  policy: an inline struct containing itself inline has no finite size.
  An `Optional` field counts — `class Node { next: Node? }` is an error as
  a value type, because `Node?` is a tag plus an inline payload, not a
  pointer. Swift rejects the same program for the same reason. The fix is
  `ref class Node`, which is what a linked list wants anyway. A `ref
  class` field or an `Array`/`Map` of itself breaks the cycle at a finite
  size, and the error prints the containment chain.

- **`weak` and `unowned` need a reference type at both ends.** Neither
  may appear on a value type, and neither may point at one: the modifier
  exists to *not* keep its target alive, and an inline struct has no
  reference count for anyone to hold or drop. Dormant, like the two
  rules above.

- **`mutating` is new syntax.** It declares that a method writes `self`,
  and it is what makes a value class safe to mutate: on a value class
  `self` is an inline struct the caller owns, so a method writing it
  writes the caller's copy and the caller has to be holding something
  writable. Three rules — a value class's method that assigns a field of
  `self` must say `mutating`; reaching such a method needs a mutable
  receiver rather than a `let` or a temporary; and on a trait the bit is
  part of the signature, so an override may be *less* mutating but never
  more. `__init__` is implicitly mutating and the keyword is rejected on
  it.

  No class is a value type yet, so the first two rules are **dormant**,
  and on a `ref class` the keyword is accepted and ignored — which is
  what makes converting a declaration to `ref class` a way to *silence*
  the error rather than a second thing to fix. The trait rule is live
  today. Writing `mutating` now means a declaration survives the flip.

  `mutating` is **contextual**, like `ref`: a field named `mutating` is
  still legal. The order, where both apply, is `private mutating def`.

  Spec: 01 (contextual keywords), 02 (`classMethod`, `traitDecl`), 05
  (the three rules, and the one case `mutating` deliberately does not
  cover). Design: `docs/value-types.md`.

- **`ref class` is new syntax.** It declares a reference type: heap,
  reference counted, shared. `class` currently means the same thing, and
  the two spellings produce the same declaration, which is deliberate —
  `class` is becoming a **value type**, and `ref class` is how a
  declaration keeps today's behaviour for the cases that need identity,
  sharing or a reference cycle. The keyword ships ahead of the change so
  code can be written against the final meaning before the default moves.

  `ref` is a **contextual** keyword, not a reserved word: it is special
  only immediately before `class`, so `let ref = 1` remains a legal
  program. The grammar needs two tokens of lookahead and no more, because
  `class` cannot follow an identifier in any other construct. Reserving
  the word would take a short, obvious name away from every program ever
  written for nothing — Rust reserved `ref` and had to add raw
  identifiers (`r#ref`) to give it back.

  Spec: 01 (contextual keywords), 02 (`classDecl`), 05 (`ref class`, and
  what is still open about field mutation). Design and staging:
  `docs/value-types.md`.

- **The native backend now optimises. `sieve` is 3.0x faster.** `omni
  build` ran LLVM's pipeline at `speed_level=0`; it now runs at 2, which
  is `clang -O2`. ADR #36 had justified level 0 narrowly and correctly —
  the pipeline exists so `async` coroutines get split — and that
  concealed the fact that the level could not have been raised anyway,
  because raising it miscompiled working programs.

  The cause was not in the IR this compiler emits, and four documented
  predictions about it were wrong. **The module declared
  `target datalayout = ""`**, so LLVM fell back to defaults that were not
  the target's and every size it computed was a guess. `_sizeof` gets a
  type's size with the GEP-one-past-null trick, which at level 0 survives
  as real pointer arithmetic the CPU evaluates correctly; the moment any
  optimisation ran, `instcombine` folded it to a constant using the
  module's data layout, `malloc` got too few bytes, and the heap was
  corrupted.

  What found it: compiling the *same textual IR* with `clang` at -O1, -O2
  and -O3, which was always correct, because clang sets the layout from
  its target. Identical IR, right under clang, wrong under ours — which
  localises the fault to the driver without reading either. What did
  *not* find it: AddressSanitizer, which made the program **pass**,
  because its allocator does not reuse freed blocks the way the system
  one does.

  Level 2 rather than 3 is measured: level 3's extra loop transforms cost
  more than they return on this corpus. All 37 corpus programs pass all
  seven oracles at every level from 0 to 3. See ADR #65.

- **Corrected: `matrix` was attributed to the wrong cause.**
  `docs/performance.md` said the `matrix` benchmark's gap was object
  representation — `Array<Array<Int>>` being an array of pointers to
  refcounted rows. Measuring it four ways shows the nested representation
  is the *smallest* of three contributions (1.8x), behind Omni's codegen
  versus clang on identical semantics (2.8x) and the irreducible cost of
  Omni's own safety checks (2.0x). `cpp-O0` with the identical nested
  representation runs at the same speed as Omni.

  LLVM names the cause when asked: Omni lowers its **own loop counter**
  through overflow-checked arithmetic, so the trip count is not
  computable, which kills vectorisation, unrolling and the hoisting of
  loop-invariant bound loads. `matrix` performs 372 reference-count
  operations in total and 10,368,012 bounds checks. The fix is check
  elimination (ABCD, PLDI 2000), not a change of representation, and it
  needs no language change at all.


- **Omni has a module system (M43).** `import` was a parse-time textual
  splice into one flat global scope, with no namespacing and no symbol
  mangling. That was ADR #12's documented scope cut, and the shipped
  standard library had already outgrown it: `std/regex.om` has 56
  top-level declarations and exports 9, so importing it occupied 56
  global names and a program that declared its own `search` would not
  compile. Two dependencies that each define `parse` could not coexist
  at all.

  Name resolution is now a pass between parse and typecheck, so both
  runtimes consume the same rewritten AST and cannot disagree about
  scoping. A module's declarations are qualified with its place in the
  dependency graph (`std::regex::regex`), the separator being `::`
  because `ir/lower.py` already owns `$` for monomorphization and `.`
  for methods — and two mangling schemes cannot share a separator. The
  root module has no prefix, so the generated LLVM IR for all 41 corpus
  programs that import nothing is byte-identical to before.

  New: `import "./x.om" as geo` and qualified `geo.thing`; bare package
  imports `import geo` / `import geo.vec` / `from geo import a`, which
  were reserved syntax; `omni flatten`. A module is not a value. See
  spec/14-modules-and-packages.md and ADR #64.

- **`export` is now a real boundary across a package boundary.** A
  quoted path offers everything the target declares — the compatibility
  hinge that kept every existing program working — and a package offers
  only what it `export`s. The manual previously said in as many words
  that `export` hid nothing.

- **Fixed: the two runtimes disagreed about printing a generic class
  instance.** `println(b)` on a `Box<Int>` printed `Box { value: 42 }`
  under `omni run` and `Box$Int { value: 42 }` from a compiled binary,
  and had for as long as generic classes have existed. No program in
  examples/ or stress/ printed one, so the differential oracle had
  nothing to compare. Both runtimes can agree on a mangled name and both
  be wrong, which passes every check here; only a program that prints
  one and gets read catches it. `interpreter/stress/display_names.om` is
  that program. A declaration's display name is now normative.

- **Fixed: diagnostics named the wrong file.** `omni symbols` on a
  three-line file importing `std/regex.om` returned 57 symbols
  positioned against another file's lines; `omni lint` reported an
  imported module's warning at the entry file's name and a line it did
  not have; and `omni check` reported a type error from a dependency at
  the entry file's corresponding line, under correct code. An
  `OmniError` can now carry the file it is about.

- **Fixed: two linter checks were asking the wrong question.**
  `unused-import` compared source names against reads, but a program
  references symbols. `duplicate-import` meant "already imported
  anywhere in the program", which fired on a legitimate diamond and on
  importing one file both by name and under an alias — the latter made it
  fire on `examples/12`, the documentation example for the feature. It
  now means what the message says, computed rather than guessed.

- **`compiler/bootstrap.sh` stops reimplementing imports.** It
  concatenated omnic's files in a hand-written order and stripped
  imports with `grep -v '^import "./'`, which did not match
  `from "./x.om" import a` — a second answer to what an import is, and
  one that had drifted. `omni flatten` answers from the loader and
  removes exactly the lines the parser consumed. Its output on omnic is
  byte-identical to what the shell produced. See ADR #64.

- M0: initial skeleton for all spec sections; decisions.md and roadmap.md
  established in `../docs/`.
- M1–M3: lexical grammar, syntax grammar (minimal subset), tree-walking
  interpreter + `omni` CLI. First checkpoint: `omni run examples/01_hello.om`.
- M4: loops (`while`/`for`/`break`/`continue`), arrays, maps, indexing,
  compound assignment.
- M5: classes & traits evaluated (composition model) — class literals,
  field access/mutation, method dispatch (own method, then trait default).
- M6: static type checking (bidirectional, not full HM) wired into
  `omni run`/`omni check`, with plain-English statement-level diagnostics.
  User-defined generics and `Option<T>` explicitly deferred — see
  03-types-and-inference.md.
- M7: `Result<T, E>` with `Ok`/`Err` constructors and the `?` try-shorthand
  operator, checked both at runtime (propagates the exact `ErrValue`) and
  statically (the propagated error type must match the enclosing function's
  declared `Result` error type).
- M8: opt-in ARC simulation (`Interpreter(track_arc=True)` / `omni run
  --trace-arc`) covering class instances — retain/release accounting plus
  cycle detection. Documents why a genuine two-class cycle can't be built
  in pure Omni source until nullable references exist (M6b).
- Post-M8: renamed the `struct` keyword to `class` throughout the language,
  interpreter, and docs (decisions.md #4/#5) — same no-inheritance
  composition model as before, just a more familiar keyword. No behavior
  changed.
- M9: `compute(gpu)`/`compute(pure)`/`compute(unsafe)` modifiers before
  `def`, on both top-level functions and class methods. `gpu`/`unsafe` are
  parsed and recorded only; `pure` is statically enforced (no I/O, no
  mutating a captured outer variable) — see 08-compute-modifiers.md for
  what's deliberately still out of scope (field mutation, transitive
  purity).
- M10: structured `async def`/`await`/`spawn`, backed by real
  `asyncio.TaskGroup` per async-function-activation (the interpreter's
  whole `_exec`/`_eval`/`_call` dispatch is now genuinely async, not
  simulated) — see 06-concurrency.md. Calling an async function yields a
  `Task<T>`, which `await` unwraps; `spawn` schedules a concurrent child
  task on the nearest enclosing async function's task scope, and that
  scope always joins its children before returning (child tasks cannot
  outlive their parent, per decisions.md #7). No new special-cased "must
  await" check was needed — it falls out of `Task<T>` vs `T` being
  ordinary assignability.
- M11: standard library breadth pass — `push`/`pop`/`len`/`map`/`filter`/
  `reduce` for `Array<T>`, `keys`/`values`/`has`/`remove` for `Map<K,V>`,
  `assert`/`panic`, and a concrete (non-generic-system) `Option<T>`
  (`Some(v)`/`none`/`is_some`/`is_none`/`unwrap`), all as free functions
  (`push(arr, x)`, not `arr.push(x)` — dot-method dispatch only exists
  for user-defined classes). Also `"${expr}"` string interpolation,
  handled entirely at the lexer level (new `ISTRING_PART`/`INTERP_START`/
  `INTERP_END` tokens) so a plain string with no `${` is unaffected. New
  `interpreter/omnilang/builtins.py` module holds the pure-Python
  builtins; `map`/`filter`/`reduce` stay in interpreter.py since they
  need to call back into the interpreter to invoke a caller-supplied
  function value.
- Post-M11: `ArcSimulator` now unwraps `Some(...)` before its heap checks
  — `Option<T>` is exactly what spec/04 predicted would eventually make
  genuine two-class reference cycles constructible in real Omni source
  (a field can be left `none` and filled in after both instances exist),
  and that prediction started holding the moment M11 shipped. Without the
  unwrap, `Some(classInstance)`-wrapped fields were invisible to
  retain/release and to `find_cycles()`. See 04-memory-model-arc.md.
- M12: v0.1 polish / release checkpoint. Audited every diagnostic-raising
  call site across the lexer/parser/interpreter/type-checker/builtins for
  plain-English consistency (one real fix: `push`'s element-type-mismatch
  message named the wrong argument — reworded to match the existing
  "argument N expects..." convention). Reconciled every spec/*.md file
  against actual code behavior — 03-types-and-inference.md and
  docs/decisions.md still said `Option<T>` was unimplemented/gated on
  generics; corrected now that M11 shipped a concrete version.
  README.md's quickstart still said "once M3 lands"; updated to describe
  the full v0.1 feature set and verified every documented CLI command
  actually runs. No new language features — Phase A (M0–M12) is complete.
- M6b: user-defined generics (`def f<T>(...)`, `class Box<T> { ... }`,
  `<T: Trait>` bounds) and the `Option<T>` sugar layer (`T?`, `.?`
  optional chaining, `??` nil-coalescing) — see 03-types-and-inference.md.
  Type erasure at runtime (zero interpreter changes; all the work is a new
  `TypeVar`/`substitute()` mechanism in the type checker). Inference only,
  no explicit call-site instantiation — explicit type args only appear in
  annotation positions, avoiding backtracking in the parser. One real
  design fix discovered mid-implementation: `?.` (the originally-sketched
  spelling for optional chaining) collides with the existing M7 `?`
  try-operator followed by `.member` (`result?.field` already meant
  "unwrap then dot-access" and was tested, shipped syntax) — respelled to
  `.?` instead, with zero impact on existing `?` behavior. ARC needed no
  changes here (it's fully type-erased at the runtime-value level, so a
  cycle built through a generic class's fields looks identical to one
  through a non-generic class — already covered by the post-M11
  regression test in test_arc.py). This is the last milestone gating
  Phase B — self-hosting is now unblocked.
- Phase B (started): `compiler/omnic/lexer.om` — a complete, faithful
  Omni-language port of `interpreter/omnilang/{tokens,lexer}.py`,
  including `${...}` string interpolation. Verified byte-for-byte
  identical to the Python reference lexer's token stream across every
  file in `examples/` and, tokenizing its own ~500-line source,
  3046/3046 tokens matching exactly. Writing it surfaced six real gaps
  in the Phase A language/interpreter that ~300 unit tests across ten
  milestones hadn't caught — all fixed rather than worked around (bar
  one, arguably not a bug): no file I/O or `args`; no spellable `Any`
  (needed for a class field that can hold more than one type); strings
  weren't indexable at all; trailing commas were rejected in every
  comma-separated list in the grammar; class method bodies couldn't see
  top-level functions or `let`/`var` (the type checker's
  `_register_class_details` body-checked methods against
  `TypeEnv(self._builtin_env)`, never the file's own global scope — the
  single most impactful bug found, silently broken since M5 and never
  hit because no prior example had a method call a free function); and
  no escape for a literal `${` in a string (worked around, not fixed).
  Also added `Result<T,E>` inspection (`is_ok`/`is_err`/`unwrap_err`),
  symmetric with `Option<T>`'s existing `is_some`/`is_none`/`unwrap` —
  needed so `omnic`'s own CLI driver can report a file-read error instead
  of silently propagating it. Full writeup: spec/10-self-hosting.md.
- Phase B: `import "./other.om"` — a real prerequisite once `omnic` needs
  more than one file (`parser.om` referencing `lexer.om`'s `Token`/
  `tokenize`/token-type constants), not speculative infrastructure.
  Textual-include only, resolved eagerly at parse time, per
  decisions.md's open items — no exports list, no qualified names, no
  module scoping. `Parser` gained a `file_path` param (to resolve `./`-
  relative imports) and a shared *mutable* `import_stack` set (fixing a
  real bug found immediately: an initial `frozenset`-per-branch design
  correctly stopped cycles but let diamond imports — `a.om` and `b.om`
  both importing `helper.om` — double-import, since sibling branches
  couldn't see each other's already-imported files). See
  spec/10-self-hosting.md.
- Phase B: `compiler/omnic/parser.om` — a complete port of
  `interpreter/omnilang/{ast_nodes,parser}.py`. AST nodes represented
  uniformly (`Node { kind, line, column, fields: Map<String, Any> }`,
  since Omni has no tagged-union/sum-type construct for ~34 distinct node
  shapes) — optional fields simply omitted from the map, position
  embedded directly on every node rather than needing ast_nodes.py's
  identity-keyed side table (Omni has no `id()`-equivalent to replicate
  it with anyway, and doesn't need to: a plain class field sidesteps the
  whole problem). Verified via top-level statement counts matching `omni
  ast` exactly across every file in `examples/`, plus a self-hosted test
  driver (`parser_self_test.om`, `assert`/`panic`, no Python oracle)
  checking operator precedence, generics, `.?`/`??`, string
  interpolation, trailing commas, and specifically that `foo()?.bar`
  still parses as try-then-member, not optional chaining.
  Two more real discoveries: (1) array/map literal type synthesis only
  ever unifies a literal's own values against each other, never against
  an expected type from context — so a literal mixing e.g. `String` and
  `Node` fields (which almost every AST-node constructor needs) fails to
  type-check outright, regardless of any `Map<String,Any>` annotation on
  what it's assigned to. Worked around (not fixed — the correct fix is
  making container-literal synthesis bidirectional, a real type-checker
  change not worth the risk mid-Phase-B) by building such nodes'
  field-maps incrementally through indexed assignment into an empty
  literal instead of one mixed literal, since an *empty* map literal
  already synthesizes as `Map<Any,Any>` and assigning into it only ever
  checks each value against `Any`. (2) `import`'s textual-include
  semantics mean a library file ending in a bare top-level call (as
  `lexer.om` did, for its own CLI driver) runs that call *every time it's
  imported* — parser.om importing lexer.om silently ran lexer.om's driver
  too. Fixed by convention: dependency files define `main()` but never
  call it; separate `lexer_cli.om`/`parser_cli.om` files do the
  importing-and-calling for standalone use. Also extended `unwrap()` to
  accept `Result` as well as `Option` (previously `Option`-only, with no
  equivalent for `Result` at all outside of `?`) — matching Rust's own
  convention of one shared `.unwrap()` rather than two names. Full
  writeup: spec/10-self-hosting.md.
- M13 (Phase A2 — language completeness pass, gating Phase B's resume):
  user-defined `enum`s with positional payload-carrying or payload-less
  variants (`enum Shape { Circle(Float), Empty }`), and a `match`
  statement (`match s { case Circle(r) => ...  else => ... }`) with
  compiler-enforced exhaustiveness — a `match` missing a variant and with
  no `else` arm is a compile error naming exactly what's missing. `else`
  reuses the existing keyword as the wildcard/default arm rather than new
  punctuation. `Option`/`Result` — still hardcoded built-ins, not
  migrated onto the new enum machinery — gained `case Some(x)`/`case
  none`/`case Ok(x)`/`case Err(e)` match-arm support with no separate
  syntax needed. New tokens: `enum`, `match`, `case`, `=>`. Scope cuts:
  non-generic enums, positional (not named/struct-style) payloads,
  `match` is a statement not an expression — see
  03-types-and-inference.md. One real design consequence surfaced during
  implementation: a payload-carrying variant is registered as an ordinary
  global function (`Circle(2.0)` type-checks through the exact same
  `CallExpr`/`FunctionType` path a real function call does, zero new
  checker logic needed for construction) and a payload-less variant as a
  plain global value (the same way `none` already is) — so variant names
  now share one flat global namespace with top-level function names and
  each other, and colliding (`enum Shape { Circle(Float) }` plus `def
  Circle(...)`) is a new checked error rather than silent shadowing, with
  no qualified `Shape.Circle` spelling to fall back on yet (no module
  system — see docs/decisions.md ADR #12). See docs/roadmap.md's Phase A2
  and docs/decisions.md ADR #11 for the keyword-choice rationale.
- M14 (Phase A2, continued): `export` marks a top-level `let`/`var`/
  `def`/`class`/`trait`/`enum` declaration eligible to be named by
  another file's `from "./math.om" import add, subtract`. Entirely
  parser-level — zero changes to types.py/infer.py/interpreter.py, since
  `from...import` still splices the *whole* target file (same textual-
  include machinery, same `import_stack` diamond-dedup, as the unchanged
  plain `import "./other.om"`); the only new behavior is that every name
  explicitly listed after `from...import` must be `export`ed in the
  target, checked at parse time ("'X' is not exported from '...'" / "'X'
  is not declared in '...'"). This means `export` documents and *checks*
  a public surface without actually hiding anything — a target's
  non-exported declarations still end up spliced in and callable, since
  real per-symbol visibility needs a real module system, which this
  isn't (deliberate scope cut, not an oversight — see
  03-types-and-inference.md). Also added: a `parsing_stack` guard turning
  a circular `from...import` between two files into a clear parse error
  instead of infinite recursion (needed because, uniquely,
  `from...import` must inspect a target's declarations even when it's
  already fully spliced elsewhere, which means re-parsing it
  independently of the existing splice-dedup decision); and a dedicated
  "package imports aren't supported yet" parse error for a bare
  unquoted-identifier import (`import http`), reserving that syntax for a
  future (non-gating) package manager rather than either working or
  failing with a confusing message. New tokens: `export`, `from`. See
  docs/roadmap.md's Phase A2 and docs/decisions.md ADR #12.
- M15 (Phase A2, continued): `weak`/`unowned` class field modifiers
  (mutually exclusive) — `weak parent: Node?` (must be Optional class
  type; auto-nils to `none` the exact moment the target deallocates,
  tracked via a new `ArcSimulator.weak_holders` registry) and `unowned
  owner: Owner` (must be a non-Optional class type; a runtime error if
  read after the target's already gone, checked lazily at access time via
  `ArcSimulator.is_alive`). Neither retains its target — both are no-ops
  for refcounting purposes — and `find_cycles()` now excludes both as
  graph edges (`ArcSimulator.non_owning_fields`), so a cycle that only
  closes through a `weak`/`unowned` field is correctly no longer reported
  as one; that's the actual mechanism this milestone's "how do you break
  a cycle" answer, first sketched in Phase C's original outline and
  spec/04-memory-model-arc.md's M8-era prediction, finally lands as real,
  runnable behavior. New tokens: `weak`, `unowned`. **ARC tracking is no
  longer opt-in** — `weak`/`unowned` need real bookkeeping to function,
  not just `--trace-arc`'s debug printing, so `Interpreter` now always
  constructs an `ArcSimulator`; `track_arc` is kept as an accepted,
  now-inert parameter for backward compatibility, and `trace_arc` still
  controls only event printing. This has no observable effect on programs
  that don't use `weak`/`unowned`/inspect `interp.arc` directly. The
  "ARC refcount ops must be atomic" half of this roadmap item is a locked
  decision (docs/decisions.md ADR #16) with no accompanying code — Phase
  A/B are single-threaded (even `asyncio` concurrency is cooperative, not
  preemptive), so there's no real race to protect against until Phase C's
  native threads exist. See spec/04-memory-model-arc.md for the full
  writeup, `examples/13_weak_and_unowned_references.om` for a worked
  example.
- M16 (Phase A2, continued): the panic model lock-in half of this
  milestone is pure documentation — `panic` was already unconditional and
  uncatchable from M11 onward, so nothing changed in code; `docs/decisions.md`
  ADR #16 now records that as a deliberate, permanent design decision
  (there is no `try`/`catch` in Omni and never will be), not an
  unaddressed gap. The real addition: `exit(code: Int)`, a clean,
  deliberate stop distinct from `panic` — a real process exit code, no
  error output. Implemented as `ExitSignal`, an internal control-flow
  exception raised by the `exit` builtin and deliberately *not* caught
  anywhere in `interpreter.py` (unlike `_Return`/`_PropagateErr`, each
  bounded to their nearest function call) — it has to unwind past every
  function call, loop, and `asyncio.TaskGroup` boundary a `spawn`ed task
  might be running inside, all the way to `cli.py`'s `cmd_run`, which
  catches it (directly, or unwrapped from a `BaseExceptionGroup` via the
  same `_unwrap_exception_group` helper already used for ordinary
  runtime errors) and uses it as the process's real exit code. Statically
  typed `AnyType` like `panic` (never returns normally); rejected inside
  `compute(pure)` (halting the whole process is about as observable a
  side effect as exists). See spec/07-error-handling.md for the full
  writeup, `examples/14_exit_and_panic_model.om` for a worked example.
- M17 (Phase A2, continued): sized integer types — `Int8`/`Int16`/
  `Int32`/`Int64`/`UInt8`/`UInt16`/`UInt32`/`UInt64`
  (`SizedIntType(bits, signed)` in types.py). `Int` is deliberately *not*
  made an alias for `Int64` — that would have meant overflow-checking
  every existing arithmetic operation in the language, a sweeping change
  to already-shipped code disproportionate to this milestone's actual
  goal (explicit-width types for FFI/systems use). Type-erased at
  runtime, the same pattern M6b's generics already established — zero
  interpreter.py changes, and the honest, documented consequence:
  runtime arithmetic overflow is **not** checked (`UInt8(200) +
  UInt8(100)` silently prints 300, doesn't panic or wrap). What **is**
  checked, statically: an out-of-range integer literal assigned directly
  to a sized-int-typed `let`/`var` (handles a negated literal too, since
  `-100` parses as `UnaryExpr("-", IntLiteral(100))`); and two
  *different* sized types never implicitly mix in arithmetic (`Int8 +
  Int16`, `Int8 + Int`, `Int8 * Float` are all compile errors, via a
  `numeric_result()` extension reusing the exact existing "cannot
  add"/"expects numbers" error paths — no new error strings needed
  there). Comparisons are deliberately more lenient than arithmetic — a
  sized int comparing against the ordinary unsized `Int` (`x < 0`, a bare
  literal) is allowed, since a comparison's result is always `Bool`
  regardless of operand types, unlike arithmetic where the result type
  would be genuinely ambiguous between two different sized types.
  `assignable()` treats sized-int-to-plain-Int as bidirectional (same
  runtime representation) — this is also the mechanism that makes `let
  x: Int8 = 5` possible at all, since an `IntLiteral` always synthesizes
  as plain `IntType`. See spec/03-types-and-inference.md for the full
  writeup, `examples/15_sized_integers.om` for a worked example.
- M18 (Phase A2, final milestone): `extern def sqrt(x: Float) -> Float
  from "libm"` — foreign function *declarations*, parse and statically
  validate only (the same scope cut `compute(gpu)` used in M9) — real
  native linking has no meaning until Phase C's LLVM backend exists.
  `ExternFunctionDecl` (signature only, no body) hoisted into global
  scope exactly like an ordinary function; a call type-checks through the
  *exact same* `CallExpr`/`FunctionType` path a plain function call does
  (arity/argument-type checking, zero new checker logic). At runtime,
  calling one is a **deliberate error, not a silent no-op** — unlike
  `compute(gpu)`, which still has a real Omni body to execute in Phase
  A/B, an `extern` declaration has no body at all, so there's nothing to
  fall back to running; `Interpreter._exec_ExternFunctionDecl` registers
  a `NativeFunction` that unconditionally raises a clear "not linkable
  yet" runtime error naming the function and its library. Not
  combinable with `async`/`compute(...)` in v1 (no Omni body for either
  to apply to). New token: `extern` (reuses the existing `from` token
  from M14 — no ambiguity, since it appears in a completely different
  syntactic position). **This closes out Phase A2** — every gating item
  from the language-completeness audit (M13–M18) is now landed; Phase B
  (self-hosting) resumes at `compiler/omnic/types.om` next. Full
  writeup: spec/11-ffi.md (new file — FFI's own subsystem, not folded
  into 03-types-and-inference.md, since it's conceptually distinct even
  though the type-checker changes were thin). Worked example:
  `examples/16_ffi_extern_declarations.om`.
- Phase B: `compiler/omnic/types.om` — a *subset* self-hosted type
  checker, ported from `types.py`/`infer.py` but deliberately not full
  parity (per docs/roadmap.md's Phase B framing). Scoped against what
  `lexer.om`/`parser.om` themselves actually use: no user-defined
  generics, no `enum`/`match`/`weak`/`unowned`/sized-ints/`extern` as
  target-program features (each a clear, specific rejection — and
  `parser.om` itself can't parse M13–M18 syntax yet either, a separate
  pre-existing gap), no `async`/`await`/`spawn`, no import splicing, no
  `compute(pure)` enforcement. Represents the type system itself as a
  recursive Omni `enum` (`ArrayT(OmniType)`, `FunctionT(Array<OmniType>,
  OmniType)`, ...) — M13's `enum`/`match` landed after `lexer.om`/
  `parser.om` were written, so this is the first `omnic` file free to
  use it, and a much better fit than the AST's own `Node`-style
  `Map<String, Any>` workaround. Verified via a 23-case self-hosted test
  driver (`types_self_test.om`), the real `examples/*.om` sweep, and —
  the actual bar for this milestone — `lexer.om` checking cleanly
  standalone plus a manual `lexer.om`+`parser.om` concatenation (to work
  around the import-splicing gap) confirming the combined ~1,400-line
  file type-checks cleanly and agrees with `omni check`. Found and fixed
  a real pre-existing bug along the way: `lexer.om` and `parser.om` each
  independently declared a driver function named `main` — silently
  shadowed before M14's collision detection landed, never caught until
  three files were combined into one namespace for the first time here
  — renamed to `lexer_main`/`parser_main`. Full writeup:
  spec/10-self-hosting.md.
- Phase B: `compiler/omnic/codegen.om` — the Omni → Python transpiler.
  Same subset scope as `types.om`; a program is type-checked first, so
  codegen never re-derives static types, it's a purely syntactic
  transform structured almost identically to `interpreter.py`'s own
  `_eval_X`/`_exec_X` tree-walk (producing a Python-source string
  instead of computing the value directly). Two things checked
  empirically before committing to a design, not assumed: `Int / Int`
  in the reference interpreter is Python's own true division (`7 / 2`
  is `3.5`, despite the type checker claiming `Int` — a real,
  pre-existing static/dynamic mismatch, faithfully reproduced rather
  than silently "fixed" here), and nested/recursive `enum` equality
  (reused from `types.om`'s own verification). `?` propagation is
  ported as a real Python exception (`_OmniPropagateErr`, every
  generated function body wrapped in a matching `try/except`) rather
  than a general statement-hoisting pass — chosen after grepping real
  usage first and finding `?` nested inside call arguments throughout
  `lexer.om`/`parser.om`/`types.om`, not just as a bare `let x = f()?`;
  this directly transplants how `interpreter.py` already implements `?`
  at runtime, rather than inventing a new mechanism. Classes compile to
  Python `@dataclass` (free correct `__init__` and, importantly,
  correct *structural* `__eq__` — matching `ClassInstance.__eq__`, which
  plain undecorated Python classes would get wrong via identity
  equality instead); traits compile to plain base classes, letting
  Python's own method resolution implement trait-default inheritance
  with no bespoke dispatch logic. `==`/`!=` route through a ported
  `omni_equals` helper (not raw Python `==`), since raw Python's `True
  == 1` is `True` but must be `False` in Omni — verified directly
  against that exact case before being wired in. Verified three ways: a
  13-case self-hosted test suite (`codegen_self_test.om`); the real
  `examples/*.om` compatible with the scope cuts, each compiled and
  **actually executed** via a real `python3` subprocess and diffed
  byte-for-byte (including exit code) against `omni run` — all matched;
  and `lexer.om` (plus the combined `lexer.om`+`parser.om`) compiled and
  used, as generated Python, to actually tokenize/parse `lexer.om`
  itself, matching the reference exactly (3,051 tokens; 79 top-level
  statements). Full writeup: spec/10-self-hosting.md.
- Phase B: `compiler/bootstrap.sh` — orchestrates the Stage 0/1/2
  self-hosting fixed-point proof, completing Phase B. Required one
  prerequisite fix: `types.om`'s `OmniType` used M13's `enum`/`match`,
  which `parser.om` (written before M13) can't parse, so the
  self-hosted parser could never parse `types.om`'s own source — the
  sole blocker, confirmed by grep (`types.om` had 44 real `enum`/`match`
  declarations; `lexer.om`/`parser.om`/`codegen.om` had none). Rewrote
  `OmniType` to a tag-`String`-plus-`fields: Map<String, Any>`
  representation (matching `parser.om`'s own `Node` pattern) instead of
  extending the self-hosted lexer/parser for all of M13–M18's syntax
  (disproportionate to what bootstrap.sh needs — `lexer.om` doesn't even
  tokenize the relevant keywords). Same behavior throughout;
  `types_self_test.om`'s 23 cases needed no changes. This surfaced a
  real, previously-latent `codegen.om` bug along the way: a local
  variable named `args` in `parser.om`'s `type_expr()` was silently
  rewritten to the CLI-args global by a scope-blind special-case in
  `emit_expr` — fixed by binding the generated global to the name
  `args` itself instead of `omni_args`, so Python's own lexical scoping
  shadows it correctly, matching the reference interpreter's real scope
  chain with no scope-tracking added to `codegen.om`. `bootstrap.sh`
  flattens `lexer.om`+`parser.om`+`types.om`+`codegen.om` (stripping
  cross-file `import` lines, since the self-hosted parser doesn't splice
  them), runs Stage 0 → Stage 1 (trusted interpreter compiles the
  flattened source to Python) and Stage 1 → Stage 2 (that generated
  Python, standalone, compiles the same source again), and diffs the
  two — byte-identical. A self-compiled-compiler sanity check against
  `examples/05_classes_and_traits.om` also matches `omni run` exactly.
  Full writeup: spec/10-self-hosting.md.
- Stress-testing pass (before Phase C): a robustness pass, not a
  performance one — Omni runs on Python underneath either way right
  now, so throughput isn't actionable yet. Three efforts, motivated by
  bootstrap.sh's own experience (a large real input surfaced two bugs
  no unit test caught). (1) Fuzzed the lexer/parser
  (`interpreter/tests/test_fuzz.py`): corpus-mutation fuzzing over
  every `examples/*.om` file, pure-random fuzzing, and deep-nesting
  cases, asserting `tokenize()`/`parse_program()` only ever succeed or
  raise a clean `OmniError`. Found deeply-nested input (>~1000 levels)
  leaked a raw `RecursionError` from the recursive-descent parser —
  fixed by catching it at `parse_program()`'s entry point and
  re-raising as a normal `ParseError`. (2) Broadened `compiler/
  bootstrap.sh`'s sanity check into a full sweep of every
  self-hosted-subset-compatible example plus a generated ~11,900-line
  synthetic stress program, all matching the reference exactly — no
  new bugs, but now a permanent, repeatable check instead of a one-off.
  (3) ARC/cycle stress (`interpreter/tests/test_arc_stress.py`):
  high-churn allocation loops, a long reference chain into
  `ArcSimulator.find_cycles`, many independent cycles, weak-ref churn
  under load. Found the same class of bug as (1) in a different
  subsystem: `find_cycles`'s DFS was recursive, so a long
  owning-reference chain (buildable with a real loop) raised a raw
  `RecursionError` past ~1,000 nodes — fixed in `omnilang/arc.py` by
  making the DFS iterative (explicit stack), same behavior, no
  recursion. Both fixes get regression tests, same standard as every
  other bug found this session. Full pytest suite: 484 passing.
- Phase C, M19: the first LLVM native-codegen milestone — Omni's first
  real machine code, not just Python either way. New
  `interpreter/omnilang/llvm_codegen.py`: lowers the existing AST (the
  same one `Parser.parse_program()`/`TypeChecker.check_program()`
  already produce/validate) to an LLVM module via `llvmlite.ir
  .IRBuilder`. Deliberately tiny subset — string literals and
  `print`/`println` (-> libc `puts`) only, matching Phase A's own
  M1–M3 checkpoint bar (`omni run examples/01_hello.om`'s equivalent
  for native codegen) — everything else raises a clear
  `LLVMCodegenError`. New `omni build file.om -o out` CLI subcommand:
  parse, type-check, codegen, verify (`llvmlite.binding
  .parse_assembly(...).verify()`), emit a native object file, link via
  the system linker (`cc`). Verified against the real bar, not just
  "it compiled": the resulting binary's stdout matches `omni run`'s
  byte-for-byte. Tooling picked after two rejected approaches, both
  real risks, not hypothetical: hand-written textual IR + whatever
  `clang` is on PATH (version-skew risk between LLVM majors) was
  rejected first in favor of `llvmlite` (a specific, pinned, bundled
  LLVM version) — which then turned out to have no prebuilt wheel for
  this machine's own platform (x86_64 macOS), requiring `brew install
  llvm` (LLVM 22, matching what `llvmlite` 0.48.0 actually needs — an
  initial `llvm@18` guess was wrong) and a from-source `llvmlite`
  build against it. `llvmlite` is the project's first native
  dependency (`interpreter/pyproject.toml`). Also found and fixed a
  real macOS-specific linking bug empirically: the default LLVM
  relocation model produces object code with illegal text relocations
  on modern macOS `ld` — fixed via explicit `reloc="pic"`. Full
  scope-cut list and the "Toolchain distribution" future-work writeup
  (Windows/Linux/macOS installers, Android/iOS as cross-compile
  targets, a pinned-LLVM-per-release policy) are in `docs/roadmap.md`'s
  new Phase C section. Full pytest suite: 495 passing.
- Phase C, M20: arithmetic, variables, and Int/Bool `print` in native
  codegen — the point where compiled Omni programs start actually
  *computing*, not just printing fixed text. `let`/`var` both lower to
  a stack `alloca` (store/load), uniformly — LLVM's own `mem2reg`
  passes (`opt=2`, already set in M19) clean this up in the emitted
  machine code regardless. `Int` -> `i64`, `Bool` -> `i1`; `+ - * % <
  > <= >= == !=` map to LLVM's integer instructions; `&&`/`||` get real
  short-circuit evaluation via basic blocks + `phi`, not eager `and`/
  `or` — matching the interpreter's actual semantics and the correct
  pattern once side-effecting operands exist later. `print`/`println`
  extended to Int (`printf` + `"%lld\n"`) and Bool (`select` between
  "true"/"false" constants + `puts`). Three things deliberately *not*
  done, each named rather than silently skipped: `/` (interpreter.py
  does real float division for `Int / Int` despite the static `Int`
  type — needs its own deliberate lowering decision, not an assumed
  integer division); `%`'s negative-operand sign convention (LLVM's
  `srem` truncates toward zero, Python's `%` floors — a known,
  documented gap, not exercised by M20's checkpoint); and Float
  entirely (Python's `str()` always shows a decimal point for floats,
  `printf("%g", ...)` doesn't for whole numbers, and matching Python's
  shortest-round-trip digit algorithm is real, separate work — its own
  future milestone, not rushed into M20). Also documents a new, real,
  honestly-stated divergence from the reference interpreter: `Int` as
  `i64` has a range limit the arbitrary-precision-backed interpreter
  doesn't. Verified against the real bar: a hand-written checkpoint
  program (no existing `examples/*.om` file avoids Float while covering
  this subset) compiled via `omni build`, run natively, diffed
  byte-for-byte against `omni run` on the same source — identical. 12
  new unit tests in `interpreter/tests/test_llvm_codegen.py`. Full
  pytest suite: 505 passing.
- `and`/`or` keyword synonyms for `&&`/`||`, plus a new `in` membership-
  test operator — a language-readability addition, not a Phase C
  milestone. `and`/`or` are additive, permanent synonyms (not a
  replacement — `&&`/`||` stay valid); turned out to be a
  single-keyword-table-entry change in `tokens.py`, since
  `TokenType.AND`/`TokenType.OR` already existed and the parser only
  ever checks the token type, not the source spelling — zero changes
  needed anywhere else. `in` (`x in collection`, `Array<T>`/`Map<K,V>`/
  `String`, always `Bool`) is a real new operator: parser (`_comparison`
  level, same precedence tier as `<`/`>`/`<=`/`>=`, matching Python's
  own grouping — doesn't conflict with the pre-existing `for x in y`
  loop syntax, which consumes `in` at a fixed grammatical position
  never reached through expression parsing), `infer.py` (new `op ==
  "in"` type rule), `interpreter.py` (new `_contains` helper — Array
  membership uses `_equals`, not raw Python `==`, so `true in [0,1,2]`
  is correctly `false`, not conflated with `1`; Map membership
  delegates to the existing `_map_has` so `in`/`has()` agree exactly).
  Deliberately excluded, after checking what it would actually require
  first: `is` — Omni has no reference-identity concept at all (`==` is
  always structural equality by design), so aliasing `is` to `==` would
  teach Python developers the wrong thing about their own new language;
  skipped rather than shipped misleading. Also flags, without fixing
  (a separate, pre-existing issue, out of scope here): `_map_has`
  itself does raw `key in dict`, not `_equals`-based comparison — the
  same class of gap `omni_equals` was built to avoid elsewhere. Full
  writeup: `docs/decisions.md` ADR #17. New tests across
  `test_lexer.py`/`test_parser.py`/`test_types.py`/`test_interpreter.py`
  (21 new cases, including a for-loop-`in`-still-works regression check
  and the `true`/`1` equality-safety case for Array membership). Full
  pytest suite: 526 passing.
- Phase C, M21: `if`/`while` control flow in native codegen. `if`/
  `else`/`else if` lowered via the existing `else_block: Block | IfStmt
  | None` shape (else-if is already a nested IfStmt, recursion handles
  it for free); `while` with `break`/`continue` via a stack of
  `(continue_target, break_target)` block pairs — `continue`'s target
  is the condition block, not the body, confirmed against
  `interpreter.py`'s real `_exec_WhileStmt` behavior before assuming
  it. The real new problem this milestone had to solve: once `break`/
  `continue` exist, a basic block can end early, and LLVM allows only
  one terminator per block — every bridging branch now checks
  `builder.block.is_terminated` first, and a new `_lower_stmts` helper
  skips dead code after an early terminator instead of producing
  invalid IR. Named, not silently accepted: M20's flat variable symbol
  table is unchanged, so `let`/`var` declared inside an `if`/`while`
  body isn't correctly scoped out afterward — deferred to a later
  milestone once function parameter scopes make a real scope chain
  worth building all at once. `and`/`or`/`in` (landed in Phase A just
  before this milestone) needed zero codegen changes. Verified against
  the real bar: a checkpoint program (nested `if`s with `break`/
  `continue` inside a `while`, plus `if`/`else if`/`else`) compiled,
  run natively, diffed byte-for-byte against `omni run` — identical.
  14 new unit tests in `interpreter/tests/test_llvm_codegen.py`,
  including direct IR-level checks that `break`/`continue` target the
  right blocks and that early-terminated blocks don't get a bogus
  second terminator. Full pytest suite: 540 passing.
- M22: real encapsulation — raised directly (does Omni have true
  Java-like encapsulation?), checked first rather than assumed (it
  didn't — `export`, ADR #12, is file-level visibility only). A Phase A
  feature; `llvm_codegen.py` doesn't support classes yet, so zero Phase
  C changes. `private` on class fields/methods: public by default,
  opt-in, scoped to *the class, not the file* (Java's model — a method
  can read a different same-class instance's private members too),
  enforced statically only (matching every other real, not cosmetic,
  Omni guarantee). `private` inside `trait { }` bodies: Java 9's
  interface-private-method pattern (a helper for a trait's own other
  default methods, never part of the public contract) — `protected`
  deliberately not added, since Omni has no subclassing for it to mean
  anything. Constructors: `def __init__(...) { self.field = value }`,
  chosen over an initially-drafted `static def factory(...)` design
  specifically because that was real, ongoing boilerplate with no
  single obvious idiom; adapted to Omni's own conventions (no explicit
  `self` param, positional-only args) rather than copied from Python.
  Defining `__init__` disables class-literal construction for that
  class from outside it. Making this actually safe (not Python's
  version, which enforces nothing) needed a real, scoped **definite-
  assignment check** — every field must be provably assigned on every
  path through `__init__`, conservative by design (`while`/`for`/
  `match` bodies never count toward "assigned after," the same
  standard Java's own definite-assignment rules hold to in their own
  edge cases). Also fixed a real, pre-existing bug found while scoping
  this: nested classes (a `class { }` inside a function/method body)
  parsed fine but failed type-checking with "unknown class" — testing
  the *interpreter* directly (bypassing the type checker) showed it
  already handled them correctly, so this was purely a type-checker
  registration gap, fixed with two explicit scope cuts (order-sensitive
  registration matching the interpreter's real sequential behavior —
  not hoisted, to avoid a genuine static/dynamic soundness gap — and a
  flat, global namespace shared with top-level classes) rather than
  building full Java-style non-static inner classes. Nested (inner)
  functions were checked too and already worked correctly, including
  recursion — no gap there. Verified end to end: a real combined
  program (private fields, `__init__`, a trait-private helper, a nested
  class, cross-instance private-field comparison) actually run via
  `omni run`, not just type-checked. 33 new unit tests across
  `test_lexer.py`/`test_parser.py`/`test_types.py`/`test_interpreter
  .py`, plus a new `examples/17_encapsulation.om` golden example. Full
  writeup: `docs/decisions.md` ADR #18. Full pytest suite: 576 passing.
- Stress-testing pass: six real, complex programs (a BST with weak
  parent refs/`private`/`__init__`, generic containers/higher-order
  functions, a recursive enum-AST expression evaluator with `match`/
  `Result`, sorting algorithms at scale plus `match` on `Option`/
  `Result` directly, `async`/`spawn`/sized-integers/`compute(pure)`
  combined, and a parent/child graph with a real `weak`-broken cycle
  plus chained traits) — not unit tests, genuine multi-feature programs
  meant to combine as much of the language as possible at once. Found
  and fixed two real bugs:
  - **No function-type annotation syntax existed at all** (`f: (Int) ->
    Int`) — a user's own higher-order function had no way to type its
    callback parameter (only `map`/`filter`/`reduce`, special-cased
    builtins, could accept one). Added `FunctionTypeExpr` (`ast_nodes
    .py`), parser support in `_type_expr`, and `infer.py` resolution
    into the same `FunctionType` every ordinary signature already uses
    — no interpreter changes needed (call dispatch was never the
    problem, only the missing annotation syntax was).
  - **Generic type-variable unification never had a case for
    `FunctionType`** — surfaced immediately by the fix above making
    `FunctionType` reachable through user annotations for the first
    time: `map_array<T, U>(xs: Array<T>, f: (T) -> U)` silently left
    `U` unbound (defaulting to `Any`) instead of inferring it from the
    callback's actual return type. `_unify_type_var` gained a
    `FunctionType` case (unify params + return, same recursive pattern
    already used for `Array`/`Map`/`Option`/`Result`/`Task`/
    `ClassTypeRef`); `substitute()` already handled it correctly.
  - **A third occurrence of the "raw `RecursionError` leaks to the
    user" bug class** (previously found and fixed in the parser's
    deep-nesting case, and in `ArcSimulator.find_cycles`) — this time
    in the interpreter's own tree-walking evaluator: an entirely
    ordinary ~2000-deep recursive function (nothing pathological)
    crashed `omni run` with a raw Python traceback. Measured
    empirically (not guessed) that this needs ~40000 real Python stack
    frames — this interpreter passes through many nested Python calls
    per single Omni-level recursive step. Rewriting the evaluator to be
    non-recursive would be a disproportionate rearchitecture, so the
    same precedent as the parser fix applies: `cmd_run` (`cli.py`) now
    raises Python's recursion limit to 50000 for the duration of the
    run (checked in a subprocess that even 200000 still raises a clean,
    catchable `RecursionError` rather than segfaulting on this
    machine, before picking a safer, still-generous value) and catches
    any `RecursionError` that still occurs — including through the
    `BaseExceptionGroup` path `spawn`ed/async code already unwraps —
    reporting it as a clean, typed message instead of a raw traceback.
  - All six stress programs re-verified passing after both fixes
    (nothing regressed). 10 new regression tests across `test_parser
    .py`/`test_types.py`/`test_interpreter.py`. Full pytest suite:
    586 passing.

- **Stabilization pass, S1 — `_map_has`'s raw-equality bug, actually
  fixed** (see ADR #19 for the full write-up). Moved `_equals` out of
  `interpreter.py` into `values.py` as `equals()` (zero behavior
  change) so `builtins.py` can use it too. `_map_has`, `_map_remove`,
  `_read_index`, and `_assign_index` now compare Map keys via
  `equals()` instead of raw `key in dict`/`dict[key]`. Fixes a real,
  previously-reachable bug: `has(m, true)` used to wrongly match an
  `Int`-keyed entry (`hash(True) == hash(1)` in raw Python) — now
  correctly `false`. Also fixed, same bug class, same area: an
  unhashable Map key (`Array`, `ClassInstance`, `EnumInstance`) used to
  crash with a raw Python `TypeError`; now raises a clean
  `OmniRuntimeError`. A narrower, pre-existing storage-representation
  limitation (a single Map can't hold both an `Int` and a
  Python-equal `Bool` key as separate entries) is named in ADR #19 as
  a documented, out-of-scope residual, not silently left. 4 new
  regression tests in `test_interpreter.py`. Full pytest suite:
  590 passing.

- **Stabilization pass, S2 — `\$` escape for a literal `${` in string
  interpolation** (see ADR #19). There was previously no way to write
  a literal `${` in an Omni string — it was always read as the start
  of an interpolation. Added `"$": "$"` to `lexer.py`'s `_ESCAPES`
  table, matching the existing `\n`/`\t`/`\r`/`\"`/`\\` pattern exactly
  — no other code needed to change, since the escape branch already
  consumes the backslash and the following character together before
  the interpolation-start check ever sees it. 4 new tests across
  `test_lexer.py`/`test_interpreter.py`. Full pytest suite: 594
  passing.

- **Stabilization pass, S3 — native codegen's block-scoping gap,
  closed** (see ADR #19; roadmap.md's M21 section has the full
  write-up). `llvm_codegen.py`'s `self._vars`, a single flat
  `dict[str, ir.AllocaInstr]` since M20, let a `let`/`var` declared
  inside an `if`/`while` body stay visible (and re-assignable) after
  the block ended — a named, documented gap since M21. Replaced with a
  real scope chain (`self._scopes: list[dict[str, ir.AllocaInstr]]`),
  pushed in `_lower_block` for every `{ ... }` and popped on exit
  (including early exit via `break`/`continue`/`return`), resolved
  innermost-to-outermost via a new `_lookup_var` — mirroring `infer
  .py`'s own `TypeEnv`. 6 new tests in `test_llvm_codegen.py`
  (structural/error-raising cases, matching this file's own established
  style — the real semantic proof, that shadowing correctly resolves to
  the *outer* variable's value, was verified manually as a real
  compiled binary against `omni run` on the same source, identical
  output, per this project's standing verification bar). Full pytest
  suite: 600 passing.

- **Stabilization pass, S4 — Int/Int truncating division and modulo, a
  real soundness fix** (see ADR #19 for the full write-up). `let x:
  Int = 7 / 2` used to type-check as `Int` but hold `3.5` (real Python
  float division) at runtime — a value violating its own declared
  type. Now performs real C/Rust/Java-style truncating division/modulo
  for Int/Int (`_truncating_divmod` in `interpreter.py`, pure integer
  arithmetic — not `int(a / b)`, to preserve Omni's unsized-Int
  precision), matching LLVM's `sdiv`/`srem` exactly. `llvm_codegen.py`
  no longer excludes `/` (`_ARITH_OPS` now maps it to `sdiv`) — the
  fix closes both the soundness bug and native codegen's stated reason
  for the exclusion at once. Float operands are unaffected. A
  deliberate breaking runtime-semantics change: audited all existing
  `/`/`%` usages on Int operands across `examples/*.om` and the test
  suite; one existing test encoded the old behavior and was updated.
  10 new regression tests across `test_interpreter.py`/
  `test_llvm_codegen.py`, including a real compiled binary verified
  byte-for-byte identical to `omni run` for negative-operand `/`/`%`.
  Full pytest suite: 607 passing.

- **Stabilization pass, S5 — bidirectional container-literal type
  synthesis** (see ADR #19 for the full write-up). Previously flagged
  during the self-hosted parser port as "worked around, not fixed —
  not worth the risk mid-Phase-B": `let m: Map<String, Any> = {"a": 1,
  "b": "text"}` used to raise a spurious "map values must all have the
  same type" error, because `_synth_ArrayLiteral`/`_synth_MapLiteral`
  only ever unified a literal's elements against *each other*, never
  against a known expected type. Added `_synth_with_expected` as a
  small, additive entry point (not a change to `_synth`'s own generic
  dispatch table, used by all ~44 expression kinds) wired up at every
  call site with a concrete expected type available: `let`/`var`
  annotations, `return`, call arguments, class-literal fields. A real
  regression (generic calls like `map_array([1, 2, 3], double)` broke,
  since `assignable()` has no case for a bare `TypeVar`) was caught and
  fixed with a `_contains_type_var` guard before landing. The old
  indexed-assignment workaround still works unchanged. New example:
  `examples/18_container_literal_inference.om`. 12 new regression
  tests in `test_types.py`. Full pytest suite: 620 passing.

- **Stabilization pass, S6a — Float in native codegen: values,
  arithmetic, comparisons** (see ADR #19 for the full write-up). Float
  was entirely absent from `llvm_codegen.py` before this. Added `_F64`,
  `FloatLiteral` lowering, `fadd`/`fsub`/`fmul`/`fdiv` arithmetic (Float
  `/` is always real division, independent of S4's Int-only truncating
  `/`), and `fcmp_ordered` comparisons. A mixed Int/Float operand widens
  the Int side via `sitofp`, matching `numeric_result()`'s existing
  rule. `%` on two Floats and Float *printing* both stay explicitly
  unsupported (no `frem` yet; printing is S6b, its own milestone). 7
  new tests in `test_llvm_codegen.py`; verified as a real compiled
  binary (mixed Int/Float arithmetic feeding a comparison feeding an
  `if` branch) byte-for-byte identical to `omni run`. Full pytest
  suite: 626 passing.

- **Stabilization pass, S6b — Float print formatting, matching
  Python's `str(float)` exactly** (see ADR #19 for the full write-up).
  `printf("%g", ...)` alone can't do this — its fixed-vs-scientific
  choice is driven by precision vs. exponent, not the value's actual
  magnitude, found to mismatch Python for values like `100.0`
  (`"1e+02"` vs `"100.0"`). `_print_float` picks `%f` or `%e` based on
  the value's own magnitude (matching Python's fixed/scientific
  threshold), searches increasing precision via new `snprintf`/
  `strtod` externs until the formatted string round-trips exactly, and
  appends `.0` via a new `strpbrk` extern when the result has no
  `.`/`e`/`E`/`n`/`i` (the last two correctly leaving `nan`/`inf`/
  `-inf` bare). Verified their exact lowercase spelling matches
  Python's on this platform's libc. 6 new tests in
  `test_llvm_codegen.py`; verified against a broad value spread
  (fixed/scientific boundaries, an irrational quotient, whole numbers,
  `0.0`, `-0.0`, `inf`/`nan`) as a real compiled binary, byte-for-byte
  identical to both Python's `str(float)` and `omni run`. This closes
  the stabilization pass — every item scoped in (S1-S6) is landed.
  Full pytest suite: 631 passing.

- **M23 — user-defined functions + recursion in native codegen** (see
  ADR #20 for the full write-up). Two-pass compilation: every top-level
  `FunctionDecl`'s signature is declared first, then every body is
  defined — the only change needed for forward references and
  self-/mutual recursion to work, with zero special-casing. Each
  function gets a fresh top-level scope (built on ADR #19's S3 real
  scope chain). A value-returning function must provably return on
  every path (checked via the existing `is_terminated` tracking, free);
  a void function gets an implicit `ret void`. Only `Int`/`Bool`/
  `Float` params/returns are supported; `async def`, generic functions,
  nested function declarations, and non-scalar params/returns all raise
  `LLVMCodegenError` cleanly. An Int value flowing into a Float
  parameter/return widens via `sitofp`.

  **Found and fixed along the way**: verifying Float-parameter support
  against `omni run` surfaced a real, previously-undiscovered runtime
  bug — the interpreter never actually performed the Int-to-Float
  runtime conversion its own static types promise (`let x: Float = 5`
  printed `5`, not `5.0`; same for function parameters/returns). The
  same bug class as the stabilization pass's S4 (a static type promise
  not honored at runtime), just for widening instead of division.
  Fixed via `_coerce_int_to_declared_float` (`interpreter.py`), applied
  at `let`/`var` annotations and function/constructor/method
  parameter/return sites — native codegen's new, honest widening
  surfaced this and now leads; the interpreter was brought in line. A
  related, broader gap (`Array<Float>` elements, class `Float` fields)
  was confirmed but deliberately left as a named, still-open follow-up
  — fixing it properly needs the same expected-type-threading approach
  `infer.py` gained for container literals (S5), ported to runtime
  evaluation, a distinct larger piece of work.

  Verified as real compiled binaries: self-recursion (factorial),
  forward-referenced mutual recursion (`isEven`/`isOdd`), a void helper
  function, and Int-to-Float widening at both a call site and a return
  site — each byte-for-byte identical to `omni run`, including after
  the widening fix. New tests in `test_llvm_codegen.py` and
  `test_interpreter.py`. Full pytest suite: 653 passing.

- **Closing ADR #20's Float-widening follow-up** (see ADR #21). Done
  immediately after M23, before M24: generalized
  `_coerce_int_to_declared_float` to recurse into `Array<T>`/`Map<K,
  V>` declared types, closing the Array<Float>/Map<_, Float> element
  gap for free at every existing call site (let/var, params, returns,
  now also class-literal field construction) — no new call sites
  needed for the container case. Also found and fixed a related gap
  ADR #20 hadn't named: `self.x = value` field *reassignment* had the
  same problem as construction (a new `_field_type_annotation` helper,
  mirroring the existing `_field_kind`, backs both). Verified against
  `Array<Float>`, nested `Array<Array<Float>>`, `Map<String, Float>`,
  class fields at both construction and reassignment, and a
  regression guard confirming non-Float declared types are untouched.
  8 new tests. Full pytest suite: 659 passing.

- **M24a — String as a real value in native codegen** (see ADR #22
  for the full write-up). A prioritization pass (ranking native
  codegen's remaining language-coverage gaps by importance/impact)
  found only 3 of 18 example programs would compile via `omni build`
  at all, and picked String as the top priority — previously it could
  only appear as a direct literal argument to `print`/`println`, never
  a variable, parameter, return value, or comparison operand. Added a
  general `StringLiteral` case to `_lower_expr` (the representation —
  an `i8*` into a global constant — already existed via
  `_string_constant`; the gap was purely that nothing routed through
  it generally), removing `print`'s old special case as redundant. `+`
  concatenates via new `malloc`/`strcpy`/`strcat` externs; `==`/`!=`
  compare via a new `strcmp` extern (content comparison, not pointer
  comparison). Renamed `_resolve_scalar_type`/`_LLVM_SCALAR_TYPES` to
  `_resolve_value_type`/`_LLVM_VALUE_TYPES` (a pointer isn't a
  "scalar"). Deliberate, named scope cut: concatenation's buffer is
  never freed, pending real Classes/ARC memory management in a later
  milestone. String interpolation is a separate follow-up, M24b.
  Verified as a real compiled binary, byte-for-byte identical to
  `omni run`. New tests in `test_llvm_codegen.py`; two M23-era tests
  updated to verify the new capability. Full pytest suite: 665
  passing.

- **M24b — string interpolation in native codegen** (see ADR #23 for
  the full write-up). `"${expr}"` needed each non-String part turned
  into a real `i8*` value before concatenating. Rather than new
  formatting logic, `_print_int`/`_print_bool`/`_print_float` were
  each split into a thin print wrapper plus a `_stringify_*` sibling
  returning the formatted buffer instead of printing it —
  `_stringify_float` reuses the entire existing round-trip-search
  machinery unchanged. Verified this refactor alone was
  behavior-preserving (665 tests, unchanged) before adding new logic.
  A new `_stringify_value` dispatches by LLVM type; a new
  `_lower_interpolated_string` folds parts together via
  `_concat_strings` (extracted from M24a's `+`, which now shares it
  too, rather than duplicating the logic). Verified as a real compiled
  binary mixing String/Int/Float/Bool interpolated parts, byte-for-byte
  identical to `omni run`. New tests in `test_llvm_codegen.py`. Full
  pytest suite: 669 passing.

- **Real bug fix, found while checking example coverage after M24**
  (see ADR #23's addendum). `examples/03`'s `classify` — an
  `if`/`else if`/`else` where every branch `return`s — was wrongly
  rejected as "doesn't return on every path": `_lower_if`'s
  `merge_block` is created unconditionally, and when both branches
  terminate, nothing branches into it, leaving it empty (not itself
  "terminated," despite being genuinely unreachable). Fixed by
  emitting `unreachable` into `merge_block` exactly when there's an
  `else` and both branches terminated. Verified against `omni run`. 2
  new tests. Full pytest suite: 671 passing.

- **Stress-testing pass: global variables in native codegen, a real,
  significant gap found and fixed** (see ADR #24 for the full
  write-up). A function referencing *any* top-level `let`/`var` — an
  ordinary pattern (counters, loggers, config) and ordinary Omni
  semantics (every top-level function's closure is the global
  environment) — unconditionally raised "doesn't support this use of
  X yet," since M23's fresh-per-function-scope design had no way to
  represent it, untested until a real stress-test program (a global
  accumulator mutated from inside functions) surfaced it. Fixed via a
  new `_declare_globals` pass: every directly-top-level `let`/`var`
  with a literal initializer becomes a real `ir.GlobalVariable`,
  `_lookup_var` falls back to it after local scopes are exhausted. A
  real correctness trap was caught before landing: checking "already
  promoted" by name alone would have silently turned a legitimate
  nested shadowing declaration into a no-op — fixed by checking the
  exact statement object (`id(stmt)`) instead. A non-literal top-level
  initializer referenced by a function remains a narrower, honestly-
  scoped remaining gap. Verified as a real compiled binary (global
  counter mutation across functions, short-circuit `&&` with real
  function-call operands, deep nested shadowing) byte-for-byte
  identical to `omni run`. 6 new tests in `test_llvm_codegen.py`. Full
  pytest suite: 677 passing.

- **Stress-testing pass: a real crash fixed in the interpreter's
  Float-widening fix** (see ADR #25). A closure-returning-a-closure
  program (`def makeAdder(base: Int) -> (Int) -> Int { ... }`, an
  ordinary pattern) crashed with a raw `AttributeError:
  'FunctionTypeExpr' object has no attribute 'name'`.
  `_coerce_int_to_declared_float` assumed every declared type was a
  plain `TypeExpr`, but a function-typed annotation is a distinct
  `FunctionTypeExpr` node with no `.name`. Fixed by guarding with
  `isinstance(type_expr, ast.TypeExpr)` — a function value is never
  itself Float-widenable, so treating any non-`TypeExpr` as a no-op is
  always correct. Verified the exact failing program (closures
  returning closures, independent counter closures, nested closures in
  a loop each correctly capturing their own per-iteration state) now
  runs correctly. 1 new test. Full pytest suite: 678 passing.

- **M24c: unary operators (`-x`, `!x`) and `exit(code)` in native
  codegen** (see ADR #26). `UnaryExpr` had zero support in the LLVM
  backend — which is why every negative number in this repository's own
  native-codegen tests was written `0 - x`, and why
  `examples/14_exit_and_panic_model.om` couldn't compile at all
  (`!validate(n)`). `-` lowers to `neg`/`fneg`, `!` to `not_`. A `-`
  applied directly to a numeric literal is constant-folded, so
  `let x = -5` — which parses as a `UnaryExpr` wrapping a *positive*
  literal, the lexer having no negative-number token — doesn't silently
  lose the global promotion ADR #24 gave it. `exit` maps onto libc's
  own `exit`, declared `noreturn`. Checkpoint: `examples/14` compiles
  and matches `omni run` on stdout, stderr, and exit code. 8 new tests.
  Full pytest suite: 686 passing.

- **M25: `Array<T>`, `Map<K, V>`, and `for` in native codegen** (see
  ADR #27). Collections were the single largest remaining blocker to
  compiling real programs — only 3 of 18 examples compiled natively
  before this.

  The generated-IR container helpers live in a new lower layer,
  `interpreter/omnilang/llvm_runtime.py`, holding the shared LLVM type
  constants, `LLVMCodegenError`, and a `RuntimeHelpers` class that
  builds and caches each helper on first request. Deliberately
  generated IR rather than a separate C runtime library, so `omni
  build` stays "one object file plus a `cc` link" with no new build
  inputs to cross-compile per target.

  `Array<T>` is `%Array.<T>* = { i64 len, i64 cap, T* data }`, one
  monomorphized struct per element type — elements stored unboxed and
  contiguous (Rust's own `Vec<T>` layout, not Python's
  list-of-pointers), with a pointer handle giving the reference
  semantics the interpreter already has. Nested `Array<Array<Int>>`
  falls out of recursive type resolution for free. `push` doubles
  capacity, so N pushes cost O(N) total reallocation.

  `Map<K, V>` is a **real insertion-ordered hash table** — a compact
  append-ordered `entries` array plus a separate open-addressed,
  linear-probed `index` table (CPython-dict / Swift-Dictionary shape) —
  not a linear-scan association list. O(1) average operations *and*
  insertion order preserved, so printing, `keys`, `values`, and
  `for k in m` match the interpreter exactly. `remove` writes a
  tombstone rather than clearing the slot (clearing would cut probe
  chains and hide later keys); rehashing compacts dead entries out
  while preserving order, which is what reclaims them.

  Indexing is **bounds-checked** on reads and writes, a missing Map key
  panics, and `pop` on an empty Array panics — safety out of the box is
  the point, and the checks cost a predicted branch LLVM hoists out of
  loops where it can. Every failure routes through a shared
  `omni.panic` whose message matches `interpreter.py`'s wording exactly,
  so native **stderr and exit code** are diffable against `omni run`,
  not just stdout.

  `for` covers `0..n` ranges (end-exclusive), Arrays, and Maps (which
  iterate their keys). `_declare_globals` now promotes *every*
  directly-top-level `let`/`var`, with non-constant initializers
  getting a zero-initialized global plus a real store in `main` —
  closing the gap the post-M24 stress-testing pass named and left open.
  String also gained the container operations it was missing: `len(s)`,
  `s[i]` (a length-1 String), and `sub in s` (substring matching).

  Named scope cuts: containers are `malloc`'d and never freed (the same
  cut M24a took, resolved at M26 with Classes/ARC); `==` on two
  containers is rejected rather than lowered to a pointer compare that
  would silently answer a different question than the interpreter's
  structural `equals`; `Array<Any>` belongs with generics and
  `map`/`filter`/`reduce` with closures.

  Checkpoint: `examples/04_collections.om` compiles to a native binary
  matching its `.expected` file byte for byte. Native example coverage
  went from 3 of 18 to **7 of 18**. Four realistic hand-written
  programs (word-frequency counting, a sieve plus matrix multiply,
  nested containers mutated through aliases, containers across function
  boundaries with recursion) were compiled and diffed byte-for-byte
  against `omni run` — all identical, no bugs found. The hash table was
  stressed with 200 inserts, 100 removals and 200 more inserts,
  confirming tombstone reclamation and order preservation. On
  performance: 200k map inserts + 200k lookups + 500k array pushes +
  500k iterations run natively in ~0.04 s of user time, where the
  reference interpreter needs ~2.8 s for one *hundredth* of the same
  work. 31 new tests in `test_llvm_codegen.py`. Full pytest suite:
  **719 passing**.

- **M26a: classes, traits, methods, and constructors in native codegen**
  (see ADR #28). A class is `%Class.<Name>*` — a pointer to its
  heap-allocated field struct, which is what gives instances the
  reference semantics spec/05 requires. Classes and traits are hoisted
  into one flat namespace (including classes nested inside a function
  body), matching the reference interpreter; identified struct types
  are created opaque first so a field may name another class, or its
  own.

  **Method dispatch is fully static and needs no vtable**: own method
  first, then the conformed trait's default, resolved at compile time.
  Omni composes rather than inherits, so there is no subtype whose
  method could override at runtime — every call lowers to a direct
  `call`. A trait default is compiled once per conforming class
  (monomorphized, since `self` has a concrete type there), keeping the
  call direct rather than routing through shared generic code.

  `__init__`'s LLVM signature returns the instance it initialized, so
  `Player(...)` is one call at the use site; a bare early `return`
  inside a constructor hands back `self` rather than emitting an
  invalid `ret void`. `==` on instances is **structural**, generated
  per class field-by-field and recursing into instance-typed fields —
  never a pointer comparison, which `examples/05` would catch
  immediately. A class holding a container field can't be compared yet
  and says so. `private` needs no codegen work: the type checker
  already enforces the boundary.

  Checkpoints: `examples/05_classes_and_traits.om` and
  `examples/17_encapsulation.om` both compile natively and match their
  `.expected` files byte for byte. Native example coverage went from
  7 of 18 to **9 of 18**. A hand-written checkpoint covering field
  reads/writes, methods returning new instances and mutating in place,
  aliasing, nested-instance structural equality, trait defaults with a
  trait-private helper, constructors with early returns, and instances
  in both an Array and a Map was diffed byte-for-byte against
  `omni run` — identical. 12 new tests. Full pytest suite: **731
  passing**.

  Deliberately deferred and named: generic classes; `weak`/`unowned`
  fields (they're Optional-typed, so they need `Option<T>` in this
  backend first); and **ARC** — instances, arrays, maps, and
  concatenated strings are all `malloc`'d and never freed. Correct
  reference counting needs retain/release at every binding,
  reassignment, field store, container insert and scope exit, plus
  statement-level temporary cleanup, and getting it subtly wrong
  produces use-after-free crashes rather than leaks. It gets its own
  designed milestone (M26b). The reference interpreter's ARC is an
  opt-in *simulation* (`--trace-arc`), so this gap affects memory
  usage, never program output.

- **M26b: real ARC in native codegen** (see ADR #29). The native backend
  never freed anything; class instances, arrays, maps and concatenated
  strings were all `malloc`'d and leaked. `spec/04-memory-model-arc.md`
  says outright that the interpreter's `ArcSimulator` exists to validate
  these rules "before Phase C has to implement them for real at the LLVM
  IR level" — this is that milestone, and it changes memory usage
  without changing any program's output.

  Every managed heap object is allocated by `omni.alloc`, which places
  an `%omni.Header = { i64 refcount, void (i8*)* destroy }` immediately
  *behind* the payload. Putting the header behind rather than in front
  is what kept this contained: every pointer type, every field index and
  every libc call keeps working untouched. `omni.retain`/`omni.release`
  are type-erased, so the whole program shares one pair; all per-type
  knowledge lives in the header's `destroy` pointer, a minimal
  vtable-for-destruction. A class of scalars shares a no-op destructor;
  an Array's `data` and a Map's `entries`/`index` are owned outright by
  their header object and freed by its destructor.

  The ownership convention is the simple, provably-correct one, before
  any optimisation: producers hand back +1 (literals, constructor calls,
  function/method results, `pop`, `keys`/`values`), loads hand back +0,
  every store into a slot retains (taking the new value *before*
  releasing the old, so `x = x` is safe), every statement releases the
  temporaries it produced, scope exit releases and then nulls every
  slot, and `return` hands back at +1 — the "+1 returned, no release"
  convention spec/04 recommends for Phase C. Arguments are caller-owned,
  so a callee just retains its parameters into its own slots.
  `__init__` is the one exception: the caller transfers the fresh
  instance's +1 into it and gets that same reference back.

  Refcounts are updated **non-atomically** — correct and fastest here,
  since this backend is single-threaded. ADR #16 requires them to become
  atomic before native threads exist; that is now recorded in both
  `docs/decisions.md` and `docs/roadmap.md` as a **blocking
  prerequisite** of thread or async support, not a follow-up.

  **A serious pre-existing bug had to be fixed first**: `alloca` was
  emitted into whatever block was being lowered, so one inside a loop
  body allocated a fresh stack slot per iteration. A plain
  `while i < 2000000 { let x = i * 2 ... }` — no classes, no containers,
  no ARC — segfaulted, and had done since M20. Every function now gets
  an alloca-only `entry` block branching into `body`.

  Verified by the checks that can actually prove this, since a leaking
  program produces identical output: macOS `leaks --atExit` reports
  **zero** leaked instances/arrays/maps across every example and stress
  program; AddressSanitizer finds no double-free or use-after-free; and
  peak RSS stays flat (614KB → 676KB) with **ten times** the
  allocations. That leak check found a real bug during the work —
  `_begin_function_body` was resetting the ARC temporary list, silently
  discarding an enclosing statement's pending releases whenever a
  runtime helper was built mid-statement. Nothing but `leaks` would have
  caught it. 10 new tests. Full pytest suite: **741 passing**.

  Carried forward and named: strings were the one remaining unmanaged
  heap type and the only leaks `leaks` reported anywhere — closed later
  by M26b-2, which joined them to this same header model via an immortal
  refcount on literal globals. And reference *cycles* are not collected, exactly
  as spec/04 describes. `weak`/`unowned` are the answer and are
  Optional-typed, so they are blocked on `Option<T>` reaching this
  backend (M26c).

- **Phase D designed; D1 (benchmarks) complete** (see ADR #30 and the new
  `spec/12-performance-and-concurrency-model.md`). A survey of the
  current literature against this repository's own documents found that
  the architecture needed to reach Omni's slogan was not deferred
  anywhere — it was **absent**. Two findings dominated: Omni has **no
  data-race-freedom design at all** (ADR #7 and spec/06 cover task
  lifetimes, never shared state, because Phase A runs asyncio
  cooperatively on one thread), and there is **no IR** (the type checker
  discards its results; codegen tree-walks the AST), which puts every
  optimisation in the literature out of reach.

  **The organizing principle**, now stated in the README, spec/12 and
  ADR #30: *the compiler does the proving; where the proof succeeds Omni
  optimizes to Rust-class code, where it fails Omni falls back to a safe
  dynamic mechanism and keeps compiling — it never hands the obligation
  to the programmer.* Its corollary settles future arguments in advance:
  **no design may make a program's correctness depend on the programmer
  having written an annotation.** That immediately reclassifies
  `weak`/`unowned` as optimisations rather than obligations, and makes a
  backup cycle collector mandatory rather than optional.

  **The concurrency model is a deliberate hybrid** of regions and
  Pony-style reference capabilities: regions supply granularity (bulk
  ownership, O(1) bulk free, and region-local objects needing no atomic
  refcounts at all), capabilities supply the proof (Pony's deny
  formulation yields one crisp sendability criterion). Omni's lattice is
  four capabilities — `iso`/`imm`/`mut`/`cown` — rather than Pony's six,
  because regions absorb the distinctions `ref`/`box`/`trn` exist for.
  Capabilities are **inferred, never required**, and where isolation
  can't be proved the compiler emits a checked dynamic failure with an
  explainable message rather than rejecting the program — the approach
  validated at PLDI 2025 by retrofitting dynamic region ownership onto
  Python itself. `async`/`await`/`spawn` keep their current spelling.

  **D1 (benchmarks) is built**: `interpreter/benchmarks/` with six
  programs and a runner recording wall time, peak RSS, allocations,
  retains/releases, **RC operations per allocation**, bounds checks
  executed, and static call-site counts. Dynamic counters come from
  `compile_to_object(..., instrument=True)` — off for every ordinary
  build, reported on **stderr** so an instrumented binary's stdout stays
  byte-identical, which the runner asserts on every run. `--compare`
  fails on exact counter regressions but only reports noisy wall time
  and RSS. 4 new tests. Full pytest suite: **745 passing**.

  The baseline already makes the case for what follows in numbers rather
  than argument: 6–7 reference-count operations *per allocation* across
  the RC-heavy benchmarks (D3's target), half a million provably
  non-escaping allocations in `escape_locals` (D4's target), and 10.4M
  and 5.9M executed bounds checks in `matrix` and `sieve` (D9's target).

- **D2a–D2c — OmniIR: a typed, ownership-annotated SSA IR.**
  `interpreter/omnilang/ir/`, the milestone every remaining Phase D
  optimisation is blocked on, since RC elision, escape analysis, region
  inference and ABCD are all dataflow over SSA and none can be expressed
  as a tree walk.

  **D2a — the type checker keeps its results.** `check_program` returned
  `None`; it now returns a `TypedProgram` carrying every expression's
  inferred type, every `let`/`var` slot type, and the resolved
  class-field, method, constructor, function and trait-default
  signatures. Recording happens in `_synth`, the single dispatcher every
  typed expression already passes through, so the table is complete by
  construction rather than by a second walk that could drift out of step.
  An expression synthesized at two different types (one generic body,
  two instantiations) is recorded as *ambiguous* and reported as
  untyped rather than silently keeping the last binding checked.

  **D2b — the IR.** Block arguments rather than phi nodes, so that a
  control edge and the values crossing it live together and ownership has
  somewhere natural to live. `dup` **produces a value**, as OSSA's
  `copy_value` does, because a void `dup` cannot express turning a
  borrowed value into an owned one — and it carries no side effects, so
  an unused one is dead code, while `drop` does, because it can run a
  destructor. Types are *language* types, not machine types.
  SSA is constructed directly by Braun et al.'s algorithm with no stack
  slots and no `mem2reg`: Omni has no address-of operator, no reference
  parameters and no by-reference capture, so every local is promotable.
  A verifier enforces one terminator per block, SSA dominance,
  branch-argument agreement, and that every owned value is consumed
  exactly once per path — checked against the dominator tree, so
  dropping in both arms of an `if` passes and two sequential drops fail.

  **D2c — AST -> OmniIR.** Types from the checker, control flow as a real
  CFG (`&&`/`||` included), ARC as explicit `dup`/`drop` under M26b's
  unchanged rules. All nine natively-compiling examples, all six
  benchmark programs, and all 46 programs the LLVM backend compiles
  across the test suite lower to IR that passes the verifier. Scope cuts
  are word-for-word the existing backend's.

  **D2d — OmniIR -> LLVM.** `llvm_from_ir.py`. Every binary Omni
  produces is now lowered from OmniIR. `LLVMCodegen` is subclassed
  rather than replaced: about half of it was never analysis (libc
  declarations, string constants, the `_stringify_*` formatters that
  make native output match `omni run` byte for byte, the container
  runtime, the ARC header), and reimplementing that would have risked
  exactly the byte-level divergences the verification bar exists to
  catch. Block arguments become phi nodes, filled in after every block
  is lowered.

  A **store into a slot borrows** — the slot retains what it is given
  and releases what it displaces — because that is what the runtime
  already did; only `class_new` and `array_init` consume, since they
  initialize. Getting this backwards leaked every object pushed into a
  container, and was caught by `leaks`.

  Verified by compiling every example and benchmark **both ways**,
  linking, running and diffing: 15 of 15 byte-identical in stdout and
  exit status. `leaks --atExit` zero, ASan clean, no benchmark counter
  regressions. Three bugs surfaced that reasoning had missed: string
  constants materialized after a terminator, blocks lowered in creation
  rather than dominance order, and `main` returning `i64` instead of
  C's `i32`.

  **Reference-count traffic fell 63–86% with no optimisation pass**,
  because SSA makes visible what stack slots hid: binding a freshly
  built object to a local is a *move*, not a store plus a retain.
  `rc_per_alloc` went 6.33 -> 2.33 on `rc_churn` and 7.00 -> 1.00 on
  `escape_locals`. Allocation and bounds-check counts are unchanged to
  the digit.

  The AST tree walk survives as the other half of the differential
  harness, and because ~100 tests assert on the LLVM text it returns;
  migrating those is recorded as remaining D2d work. Full pytest suite:
  **812 passing**.

- **DSA stress pass — six real bugs in shipped code.** Two whole programs
  (`interpreter/stress/dsa.om`, `dsa_graphs.om`) covering stacks, queues,
  linked lists, bubble/merge/radix/quick/heap sort, binary search,
  graph BFS/DFS, a min-heap, and the degenerate inputs that break sorts.
  Both compile natively, run byte-identically to `omni run`, and are ASan
  clean. See `interpreter/stress/README.md`.

  What they found, none of it reachable from the existing examples or
  benchmarks:

  1. `for x in [literal]` **freed the array after one iteration** — the
     iterable was a `+1` temporary the first body statement drained. A
     silent use-after-free: the loop just stopped early. Every existing
     `for` iterates a variable or a range, so nothing had exercised it.
  2. An early `return` out of a `for` loop **leaked its iterable**;
     statement temporaries are released at a point `return` never
     reaches. The iterable is now scope-owned.
  3. **String ordering (`<`, `>`, `<=`, `>=`) was rejected by the type
     checker**, though the interpreter compares with Python's `<` and the
     native backend's `strcmp` is already three-way. Now supported in
     all three stages.
  4. **Passing an owned value across a control edge is a move.** OmniIR's
     verifier did not know that, so a loop reassigning an array from a
     call read as an unconsumed value.
  5. **SSA construction cached a stale value** — a recursive read could
     return a block argument that a deeper removal had already deleted.
  6. The first fix for (5) used an **`id()`-keyed table**, which aliased
     freed objects and produced nonsense type errors. Keyed by object
     identity now.

  Ten regression tests added; suite **820 passing**. Every remaining leak
  in both programs is a **String** — the documented M26b-2 gap — and no
  class, array or map allocation leaks in either.
- **M26b-2 — Strings join the ARC header model.** See ADR #32. The last
  unmanaged heap type, and until now the only thing `leaks` reported
  anywhere: a concatenated or interpolated buffer was `malloc`'d and
  never freed, so a `while` loop that appends to a string leaked one
  buffer per iteration, unboundedly.

  A String is still one `i8*` at NUL-terminated bytes; those bytes now
  always sit immediately behind an `%omni.Header`, whether they came
  from `omni.alloc` or from a literal global emitted as
  `{ %omni.Header, [N x i8] }`. Every `strlen`/`strcmp`/`strstr`/`puts`
  in the backend works on both unchanged — the same header-behind-payload
  choice that made M26b tractable.

  **Literals are immortal by saturation** (count starts at 2^62) rather
  than by a checked flag, so `retain`/`release` stay branch-free for
  every managed type; the branch would have been paid by classes,
  arrays and maps to benefit strings alone. A string literal is also
  `TRIVIAL` in OmniIR, so `let s = "hi"` costs exactly zero reference
  counting.

  `is_managed` gaining one clause did most of it: the container runtime
  already asked that question about element and key/value types, so
  `Array<String>` and `Map<String, V>` picked up retain/release with no
  string-specific path. What needed writing was the string *builders* —
  `fold_strings` now releases each intermediate in `_concat_strings`,
  `array_str`, `map_str`, `repr_value` and `build_message`.

  **Two further leaks surfaced while verifying it**, neither
  string-related and both pre-existing: iterating a `Map` snapshots its
  keys into a fresh Array that nothing released, and the AST tree walk
  still had the early-`return`-out-of-a-`for` leak the IR path was fixed
  for. Both are now the loop owning its iterable in a scope of its own.

  Verified on **both** lowering paths: `leaks --atExit` reports zero
  bytes on both stress programs, all nine natively-compiling examples,
  and a purpose-built string-torture program; ASan clean; output
  byte-identical to `omni run` throughout. Peak RSS on the string-heavy
  benchmark fell **68%** (1,816KB -> 576KB). Benchmark counters were
  re-baselined deliberately — string allocations are now *counted*
  rather than being invisible `malloc`s that leaked. 9 new tests, suite
  **830 passing**.
- **D2e — one cleanup stack.** See ADR #33. Four leaks across three
  milestones had the same shape, because scope exits, `return`, `break`
  and `continue` each carried their own idea of what to release and each
  had to enumerate two different lists in the right order. Replaced by
  one stack, one depth type, and one `_emit_cleanups(depth)` primitive
  that every exit path uses — no construct emits a `drop` of its own.
  Modelled on Swift SILGen's `CleanupManager`, including the two
  load-bearing details: unwinding does not *pop* (the other path still
  needs those cleanups), and claiming a value marks its cleanup dead
  rather than removing it (so a depth handed out earlier stays valid).

  Plus a verifier rule, `_check_cleanup_coverage`. The ownership check
  only asked "does a consumer exist?", which a value dropped after a
  loop satisfies even though a `return` inside the loop never reaches
  the drop. The new check walks forward from each definition and rejects
  any path that reaches a `ret` still holding the value, or that arrives
  back at the definition with the previous one unconsumed. `exit` and
  `panic` end the process rather than the function and are exempt.

  **It found three more real bugs on its first run against existing
  code**: a `return` inside a statement leaked that statement's
  temporaries (4,000 arrays, 1.15 MB, output byte-identical to `omni
  run`); a `while` condition leaked one allocation per iteration,
  because the header re-executes while the statement ends once; and
  `a && (2 in evens(n))` did not compile at all, since a short-circuit's
  conditionally-evaluated right operand put its `drop` in a block the
  definition does not dominate. The last is a capability gained, not
  only a leak closed.

  Verified on both lowering paths: `leaks --atExit` zero, ASan clean,
  byte-identical output, no benchmark counter changes. 9 new tests, suite
  **839 passing**.
- **M27 — the leak bug class fixed at its root.** See ADR #34. D2e fixed
  the proximate cause of eight leaks; this fixes the root, which sat one
  layer down in two places.

  **spec/04's rules table was binding-centric** — no row for a value
  produced and bound to nothing, and no statement of coverage. Every one
  of the eight bugs was a temporary or a path that skipped a release, so
  the spec described the space where no bug occurred and was silent on
  the space where all of them did. It now carries the ownership
  convention as four rules, the missing temporary row, and the
  **coverage invariant**: *every +1 reference is released exactly once on
  every path from its creation to its function's exit*, with three
  corollaries each traceable to a shipped bug, and a table naming how
  each layer enforces it.

  **The reference interpreter was blind to the failure mode.**
  `ArcSimulator` tracked only class instances bound to a name, so it
  could neither leak that way (Python's `finally` covers it) nor detect
  it. It now models temporaries, arrays and maps, adopts
  `+1 returned, no release`, and gained the destructor it never had —
  class fields had been retained since M8 and never released, leaking one
  object per instance in the model, invisible for nineteen milestones
  because nothing had asked what was alive at the end. Strings stay
  excluded on purpose: CPython interns `str`, so identity-based
  accounting would be unsound.

  **Both layers now have a leak oracle that runs everywhere.** A `free`
  counter beside D1's `alloc` makes `alloc - free` the exact live count
  at exit for a native binary — no sanitizer, no macOS `leaks`, and more
  precise than either since it counts only Omni's own objects. `omni run
  --check-leaks` does the same for the interpreter and covers the nine
  examples the native backend cannot compile at all. Making the counter
  exact required tearing down module-level globals in reverse
  declaration order. **Before this, a Linux or Windows CI run proved
  nothing about memory**: every leak test was skipped without macOS
  `leaks`, and Apple's ASan refuses `detect_leaks=1`.

  The oracle was **proven to fire before being trusted** — with a
  M26b-2 fix reverted in a scratch tree the same program reported 799
  live objects against 0, a leak *below* OmniIR that the D2e verifier
  cannot see. It then found a real one: `word_frequency` leaves 23,200
  objects alive on the deprecated AST tree-walk path, which is the D2e
  bug class still live there. Recorded rather than patched — patching a
  path scheduled for deletion is the temporary fix — and it gives D2d a
  correctness justification it previously lacked.

  Interpreter cost measured, not assumed: +18% on arithmetic-heavy code,
  +34% on allocation-heavy, down from +54% after three optimisations.
  Made cheaper, not optional. 41 new tests, suite **880 passing**.

- **D2d cleanup — the AST tree walk is deleted, and the soundness hole it
  was hiding is fixed** (ADR #36). `LLVMCodegen.compile_program`,
  `_static_type_of`, the `via_ir` switch and 56 other methods: **1,672
  lines**. `llvm_codegen.py` is now the shared runtime half —- libc
  declarations, string constants and the ARC header, entry-block
  allocas, the `_stringify_*` formatters that keep native output
  byte-identical to `omni run` -— which `IRToLLVM` inherits. All ~115
  tests that asserted on the tree walk's LLVM text were migrated onto the
  shipping path one assertion at a time.

  **A value-returning function must return on every path — and that rule
  had gone missing.** It lived only in the tree walk, so when D2d made
  OmniIR the shipping backend the rule left with it, and
  `def f(x: Int) -> Int { if x > 0 { return 1 } }` began compiling to a
  fall-through marked `unreachable`: undefined behaviour LLVM is
  entitled to optimise around. It is now enforced in `infer.py`, where
  it belongs — a rule of the language rather than of one of its
  implementations, so `omni run` and `omni build` agree and the
  interpreter never invents a nil for a function declared to return an
  `Int`. Conservative in the same places as the `__init__`
  definite-assignment analysis, with two exceptions: `while true` with no
  `break` counts as not falling through (Java's rule, so
  `loop { ... return ... }` stays writable), and an **exhaustive `match`
  counts** — the checker has already rejected a non-exhaustive one, and
  without this `examples/11` would have been rejected.

  **Four diagnostics restored.** `async def`, generic functions, a void
  call initializing a variable, and an empty `[]`/`{}` literal had all
  degraded to a single message that named none of them — "the native
  backend needs a concrete type here — 'Any' can't be lowered yet".
  Each is now reported at the declaration or binding where the mistake
  is, rather than wherever `_llvm_type` first met a bare `Any`. Fixed in
  the compiler rather than by weakening the assertions: a test migration
  that lowers its bar to match a regression has migrated nothing.

  **The benchmark harness had been measuring two compilers.**
  `_static_counts` still read the tree walk while every dynamic counter
  beside it described the OmniIR binary. Pointed at the shipping path,
  static retain sites fall by roughly half (`matrix` 8 -> 4, `rc_churn`
  7 -> 2, `word_frequency` 15 -> 7, `sieve` 1 -> 0) — the first correct
  measurement rather than a change. The baseline was re-recorded on a
  verified tree: `matrix` and `containers` sat above their stored
  `rc_ops` because it had been saved partway through M26b-2, before
  strings became managed.

  Tests that asserted on stack slots (`alloca i64`, `store`, `load`) had
  no referent once locals became SSA values; they were rewritten to state
  the stronger property that replaced them — an unread local costs *zero*
  instructions, not one stack slot — rather than deleted. 13 new tests,
  suite **893 passing**; every example, benchmark and stress program
  byte-identical to `omni run`, `alloc == free`, `leaks --atExit` zero.

- **M28a — the compiler runs an LLVM pass pipeline, because native
  `async` needs one** (ADR #37). `compile_to_object` went from
  `parse_assembly` straight to `emit_object` and had never run a single
  LLVM pass. `async def` lowers to a real LLVM coroutine, and a
  coroutine leaves this compiler half-built: the `llvm.coro.*` calls are
  placeholders that LLVM's own `CoroSplit` turns into a resume function
  and a heap frame. Without the pipeline the object file references
  symbols that do not exist.

  **At O0, deliberately.** Omni's optimisations are Phase D and operate
  on OmniIR, where types and ownership are still visible; LLVM's operate
  on a form that has forgotten both. Raising it now would make every
  Phase D measurement read a number LLVM had already moved. Verified:
  893 tests pass, every benchmark counter identical to the digit, every
  program still byte-identical to `omni run`.

  **The design decision this serves** is stackless coroutines rather
  than a deferred-run scheduler. Omni has no I/O, so the only suspension
  point is `await` on a spawned task — which invites a scheduler that
  runs queued tasks to completion and needs no coroutines at all. It is
  observationally wrong: two async functions that each spawn a child and
  await it print in a different order than `omni run` does, because a
  task must *suspend* and let a sibling reach its own suspension point
  before either resumes.

  **The risk was retired with a binary.** llvmlite exposes no
  `add_coro_split_pass`, so whether it could lower coroutines at all was
  the load-bearing unknown behind spec/06's "Phase C: native scheduler
  (open risk)". A minimal switched-resume coroutine was built, run
  through `PassBuilder`'s pipeline, emitted, linked and executed — it
  printed either side of its suspension, with zero `llvm.coro`
  intrinsics left and `task.resume` generated. The coroutine passes turn
  out to be in the **O0** pipeline, so async imposes no optimisation
  level on the rest of the language; and **`llvm.coro.end` returns
  `void` in LLVM 22**, not the `i1` the documentation shows.

- **M28b — an `async def` is an LLVM coroutine** (ADR #37). The first
  half of paying off `spec/06-concurrency.md`'s "Phase C: native
  scheduler (open risk) — deferred". An `async def` now compiles to a
  `presplitcoroutine` function returning a handle, with its result held
  in a promise the caller reads off that handle.

  **The final suspend is the load-bearing detail.** Without
  `isFinal = true` a coroutine runs entry -> body -> cleanup -> suspend
  and frees its own frame *before* returning, so the caller reads the
  promise out of memory already back with the allocator. C++20 spells
  this `final_suspend`; it is why a coroutine that never suspends still
  needs a suspend point, and it was found by building the shape in raw
  LLVM and running the binary rather than by reasoning about it.

  **The frame is allocated through `omni.alloc`, not `malloc`** — a
  frame is a heap object with a lifetime, and M27 made `alloc - free`
  the portable leak oracle, so a frame allocated behind the runtime's
  back would make that count a lie.

  OmniIR gained one field, `Function.is_coroutine`. The IR's
  `return_type` stays the *plain* declared type: `Task<T>` describes
  what a caller sees, which is what makes "forgot to await" an ordinary
  assignability error, while OmniIR describes what the function
  computes. `await` on a direct call lowers to the call — not a
  simplification but what `omni run` does, since a tree-walker has no
  mid-expression suspension and spec/06 states the pass-through
  normatively.

  Verified against a real native binary, byte-identical to `omni run`,
  across an Int-returning async function, an async *method* with a
  `self`, `await` on a direct call, a String return (a managed value
  crossing the promise) and a void async function. `alloc == free`,
  `leaks --atExit` zero, no benchmark counter changes. 7 new tests,
  **900 passing**. `spawn` and the scheduler are M28c, and say so.

- **M28c — `spawn`, `await`, and the task scheduler** (ADR #37).
  `examples/08_async_await.om` compiles natively and matches its
  expected output byte for byte — one of the nine examples the backend
  could not compile at all, now eight.

  **The design chosen in M28a is now the design that runs, and the
  program it was chosen on is the test that proves it.** Natively:
  `A-mid B-mid a1 b1 A-end B-end`, identical to `omni run`, and not the
  `A-mid a1 A-end B-mid b1 B-end` that running each task to completion
  produces — `A` parks at its `await` and lets `B` reach its own before
  either child runs.

  Every coroutine gained an **initial suspend**, because `create_task`
  schedules rather than starts and `spawn f()` must hand back a task
  that has not run an instruction of `f`. The promise became
  `{ i8* waiter, T value }` with the waiter first, so the scheduler can
  find who is waiting on a task from a bare handle without knowing what
  it returns. `Task<T>` is `%omni.Task = { i8* handle }`, ARC-managed,
  with a destructor that calls `llvm.coro.destroy` — a wrapper rather
  than the bare handle, because a task is an ordinary Omni value with an
  ordinary lifetime and because the handle being the frame pointer is an
  ABI detail `llvm.coro.free` exists so a compiler need not depend on.
  `await` suspends; only synchronous callers block, since blocking
  inside an `async def` would serialise the tasks `spawn` exists to
  interleave.

  **The portable leak counter found a silent bug for the third
  milestone running.** `%omni.Task*` was not recognised by `is_managed`,
  so every release of a task emitted nothing at all — correct output,
  nothing for `leaks` to see on a short-lived process, no complaint from
  the type system. `alloc=7 free=1` caught it.

  **What is not done, and what was done about that.** Structured
  concurrency (ADR #7) joins every spawned task before its `async def`
  returns; M28c has no join, so an unawaited task would never run and
  the program would print something `omni run` does not. A wrong answer
  that looks like a right one is the worst outcome available, so a task
  dropped unfinished stops the program and names the missing milestone.
  M28d deletes that check by making the situation unreachable.

  `alloc == free` and `leaks --atExit` zero on every async program, no
  benchmark counter changes. 11 new tests, **911 passing**.

- **Async stress testing — three programs, three bugs, two of them not
  about async** (ADR #38). `stress/` gains `async_pipeline.om`,
  `async_control.om` and `async_arc.om`: tasks that build and return
  heap objects held across suspensions, the ready queue's growth path,
  awaiting the same task twice, spawn nesting three deep, spawning from
  inside nested loops, and allocation churn while a task is in flight.
  All three byte-identical to `omni run`, `alloc == free`,
  `leaks --atExit` zero.

  **An ordinary loop with a `break` did not compile.**

      var out = ""
      while i < 5 { out = out + "x"
          if i == 2 { break }
          i = i + 1 }

  was rejected as a double free — and so was the same shape with an
  `Array`, a `Map` or a class instance, as an internal verifier error
  rather than anything a developer could act on. Two independent faults
  in one check, the first masking the second: a `cond_br`'s edge
  argument was treated as consumed on *every* path when it is consumed
  only on the edge that carries it, and dominance was used to order two
  consumes of a value the loop redefines every iteration. Replaced with
  the question actually meant — *can control get from one consume to the
  other without creating the value again?* — which is the same forward
  walk `_check_cleanup_coverage` already does, because coverage and
  double-free are two halves of one property. The relaxation is pinned
  from both sides: three new tests construct IR that must still be
  rejected.

  **`spawn f(i)` in a loop captured `i` late, in the interpreter.**
  `create_task(_eval(call))` hands over an unstarted coroutine and
  `_eval` is itself a coroutine, so the *arguments* were evaluated inside
  the child — four spawns of `tag(i)` gave `t4t4t4t4`. The native
  backend was right, because `spawn` lowers to a call and a call
  evaluates its arguments: **the differential harness caught the
  reference implementation rather than the compiler, for the first time
  in this project.** Now evaluated in the spawning task, as Go specifies
  for `go f(x)` and as `create_task(f(x))` already does.

  **`Array<Task<T>>` could not be lowered** — the natural way to write
  "spawn N tasks, then await them all". `Task<T>` is one machine type
  whatever `T` is, since the value lives in the coroutine's promise
  rather than in the task.

  Nine bugs have now come from stress programs rather than from tests
  written against a feature. **928 passing**, no benchmark counter
  changes.

- **M29 — sum types natively: `match`, enums, `Option`, `Result` and
  `?`** (ADR #39). The largest remaining native scope cut.
  `examples/06_result_and_try.om` and
  `examples/11_enums_and_pattern_matching.om` compile natively and match
  their expected output byte for byte, leaving six of the original nine
  non-compiling examples.

  **`Option` and `Result` are lowered as enums, not as built-ins.**
  `Option<T>` really is `enum { none, Some(T) }`; giving it its own
  representation would mean a second `match`, a second destructor and a
  second set of ARC rules for a type whose whole definition is already
  expressible. Printing `Err("bad")` with the string quoted, matching
  `interpreter.py`'s `_repr`, then took no code at all.

  **An enum value is an ARC-managed heap object laid out at the
  constructed variant's exact size** — `%Enum.Shape = { i64 tag }` as
  the prefix every variant shares, `%Enum.Shape.Circle = { i64 tag,
  i64 radius }` per variant. `omni.alloc` takes a runtime size, so a
  payload-less `Empty` costs one word where an unboxed union costs as
  much as the widest arm in every value. Heap rather than unboxed
  because every other Omni aggregate is: one lifetime discipline rather
  than an exception, with D4 making non-escaping classes, tasks and
  enums free through one mechanism.

  **`match` lowers to a real `switch`**, a new OmniIR terminator. At O0
  — where this compiler runs, deliberately — nothing rewrites a compare
  chain afterwards, and LLVM turns a `switch` into a jump table or a
  binary search. Its edges carry no block arguments, because an arm
  reads its payload out of the subject it already holds. `?` reuses the
  same `switch` with the `Err` arm returning instead of joining, at the
  enclosing function's own return type.

  **The portable leak counter found the one bug, for the fourth
  milestone running.** The first enum program to run natively reported
  `alloc=3 free=0` — `is_managed` had not been told about
  `EnumTypeRef`/`OptionType`/`ResultType`, so no `drop` was ever
  emitted. Correct output, silent leak.

  **942 passing**, no benchmark counter changes. The remaining blocker
  for `10_generics_and_option_sugar.om` is generic functions —
  monomorphization, the last whole-declaration scope cut.

- **M29b — stress-tested against three levels of nesting** (ADR #40).
  `interpreter/stress/nested_scan.om`: every loop in it is the innermost
  of three, every layer owns a heap value, and the exits (`break`,
  `continue`, an early `return`, `?`, `await`) cross those layers. Three
  findings, taking the running total to twelve bugs found by whole
  programs.

  **A `break` in a nested loop did not compile** whenever the inner loop
  read a managed value from an enclosing scope — four lines of ordinary
  code, rejected with an internal verifier error about a reference that
  was never taken. `break` leaves the inner loop's step block
  unreachable; that block still branches to the header passing `undef`
  for every variable it has no definition of; SSA construction compared
  `undef` against the one real incoming value and kept a block argument
  that carries one value on every reachable path. A managed block
  argument is *owned*, so the verifier then demanded a release. `undef`
  is the absence of information, not a second value, and is now skipped
  in the triviality test exactly as the argument itself is — Braun et
  al.'s `tryRemoveTrivialPhi`, and what LLVM's phi simplification does.

  **`let s = f()?` leaked its String.** `?` handed the `Ok` payload back
  at +1 without registering it as a statement temporary, so the binding
  took a second reference and neither was released. `Result<Int, _>` hid
  it — an `Int` has no release to skip — which is why `examples/06` and
  every existing test passed.

  **`??` and `.?` now lower natively.** Documented since M6b and working
  in `omni run`, but `omni build` rejected both. Each is a two-arm match
  on `Option`, so after M29 they reuse the `switch` that already exists;
  the `??` fallback gets its own cleanup scope, for the reason `&&`'s
  right operand does.

  **`weak` and `unowned` were silently strong in the native backend.**
  Found by a sweep run alongside the stress program: compile every
  example natively and diff it against the `.expected` file `omni run`
  is already held to. `13_weak_and_unowned_references.om` compiled and
  printed the opposite of its own expected output — the modifier was
  dropped at lowering, so a `weak` field retained its target, the target
  outlived its last strong reference, and a cycle through a `weak` field
  leaked. Rejected loudly now, because every other gap in this backend
  is a refusal to compile and a refusal is something a developer can
  plan around. `docs/roadmap.md` M30 implements it properly: a second
  count in the object header (Rust's `RcBox`), so a weak read is
  `strong == 0 ? none : Some(retain(p))` — O(1), no side table, and
  indistinguishable from the proactive nil-out spec/04 currently
  describes, since Omni can observe a weak slot only by reading it.

  **Every `examples/*.om` is now gated**: it either fails to compile
  with a diagnostic or matches its `.expected` byte for byte, with no
  third outcome, driven off a glob so a new example cannot be quietly
  omitted.

  **968 passing**, `alloc == free` on every stress and probe program
  (including a 248,549-allocation triple nest), zero under macOS
  `leaks`, byte-identical to `omni run`, no benchmark counter changes.

- **Completeness audit (2026-08-08)** — what a developer can actually
  write today, measured by compiling and running it. Recorded as ADR #41
  and as milestones M31–M38 in `../docs/roadmap.md`; no behaviour
  changed by the audit itself.

  Compound assignment (`+=` `-=` `*=` `/=` `%=`) is complete on locals,
  fields, `arr[i]` and `map[k]`, for `Int`/`Float`/`String`, in both
  runtimes.

  **12 of the 20 stdlib builtins do not lower natively** — `panic`,
  `assert`, `is_some`, `is_none`, `unwrap`, `is_ok`, `is_err`,
  `unwrap_err`, `read_file`, `write_file`, `map`, `filter`, `reduce`,
  `args`. `panic`/`assert` among them means a compiled program has no
  way to fail deliberately (M31, M32).

  **The `String` surface is `len`, `s[i]`, `+`, the six comparisons,
  `in`, and interpolation** — no `split`, `trim`, case mapping,
  `replace`, `find`, `substring`, or `to_int`; no math builtins; no
  `sort`/`reverse`; and no closures, so `map`/`filter`/`reduce` accept
  only named functions. Text processing is not possible in Omni today,
  which is also what blocks Phase E — `omnic`'s own lexer needs most of
  M33. Regex does not exist in any form.

  Eight design questions settled ahead of the work (ADR #41): `assert`
  lowers to control flow rather than a call; `find`/`to_int` return
  `Option` rather than a sentinel; String helpers are runtime code
  rather than libc calls that allocate outside the ARC header; strings
  stay byte-indexed and spec/09 will say so; no `StringBuilder`, because
  immutability plus D3/D4 is the answer; a function value is a closure
  pair from the start rather than a bare pointer; generics monomorphize
  rather than erase; and regex is a Thompson NFA, never a backtracker —
  with no backreferences or lookaround, stated up front.
- M31/M32: **a failure model in compiled programs, and native
  `Option`/`Result` inspection.** `panic`, `assert`, `is_some`,
  `is_none`, `is_ok`, `is_err`, `unwrap` and `unwrap_err` all lower to
  a binary — eight of the twelve builtins the audit above found
  missing. See `../docs/decisions.md` ADR #42.

  `panic` is a **terminator** and `assert` is a **`cond_br`**, not
  calls. A passing assert costs one compare and one not-taken branch;
  measured, 1000 passing asserts with an interpolated message allocate
  nothing at all.

  **`assert`'s message is now evaluated only when the assertion fails**,
  in both runtimes — a language rule, recorded in
  09-standard-library.md. An ordinary call would build the string on
  every passing iteration, which is what makes assertions too expensive
  to leave in. A `msg` expression with side effects therefore runs only
  on failure, as in Rust, C and Java.

  **A panic does not unwind**, now normative in 07-error-handling.md:
  the managed values a panicking program held are abandoned, not
  released, because nothing downstream of an uncatchable failure can be
  trusted to run. The instrumented runtime reports its counters from the
  panic path with a `panicked` flag, so the leak gate can read the live
  count as abandonment rather than excluding panicking programs.

  Failure wording is now identical across the two runtimes over stdout,
  stderr *and* exit status. `panic(true)` printed `True` under
  `omni run` and `true` natively until the interpreter's renderer moved
  from `interpreter.py` to `values.py` (`stringify`/`repr_value`, beside
  `equals`) so `builtins.py` could reach it instead of falling back to a
  Python f-string.
- M33: **the String library** — `split`, `join`, `trim`/`trim_start`/
  `trim_end`, `upper`, `lower`, `replace`, `repeat`, `find`,
  `starts_with`, `ends_with`, `substring`, `chars`, `to_int`,
  `to_float`, `to_string`. Seventeen functions, both runtimes, in one
  milestone. Text processing is now possible in Omni, which is also what
  unblocks Phase E: `omnic`'s own lexer needed most of this. See
  `../docs/decisions.md` ADR #43 and the new table in
  09-standard-library.md.

  Semantics are **written down here rather than inherited from Python**.
  `trim` cuts a fixed six-character ASCII whitespace set, not Python's
  Unicode `.strip()`; `upper`/`lower` map ASCII letters only, and say so;
  `to_int`/`to_float` accept a documented grammar and nothing else, so
  `"inf"`, `"0x10"`, `" 1"` and an out-of-range value are all `none`.
  `find` and `to_int` answer with `Option`, never a sentinel.
  `substring` is half-open and **panics** out of range rather than
  clamping.

  **Strings are byte-indexed, and 09-standard-library.md now states it.**
  `len` counts bytes, `s[i]` indexes bytes, `find` returns a byte offset,
  and `substring`/`chars` cut on byte boundaries. This was already true
  of compiled programs and had never been true of `omni run`: the
  interpreter carried a Python `str` and counted code points, so
  `len("Ω")` was 1 under one runtime and 2 under the other, and had been
  since M3. Found by differential fuzzing across the new surface;
  the interpreter was corrected to match the spec and the backend.

  A user-defined function now **shadows a same-named builtin during
  inference**, as it already did in the interpreter and the native
  lowering. `def find(n: Int)` was a type error until M33 added `find` to
  the builtin table and made the long-recorded gap unignorable.
- M34: **numbers and Array ordering** — `abs`, `min`, `max`, `sqrt`,
  `pow`, `floor`, `ceil`, `round`, `sort`, `reverse`, plus `%` on
  `Float`, which had been a native scope cut. See `../docs/decisions.md`
  ADR #44 and the two new tables in 09-standard-library.md.

  `min`/`max` are the definition `a < b ? a : b` — one compare and one
  select — rather than an intrinsic, so `nan` lands the same way in both
  runtimes. `floor`/`ceil`/`round` return **`Int`**, because `Float`
  never narrows implicitly and Omni has no conversion function; the
  narrowing is checked, since `fptosi` out of range is poison. `round`
  breaks ties away from zero (C, Rust), not to even (Python).

  `sort` is **introsort** — no input makes it quadratic — and on `Float`
  it uses a *total* order, so the sorted array is a function of its
  input rather than of the algorithm. Every `nan` sorts last regardless
  of sign: IEEE 754 leaves the sign of a produced `nan` unspecified, and
  LLVM's constant folder and x86 genuinely disagree about it.

  **Arithmetic edge cases are now specified**, in a new section of
  09-standard-library.md, because the two runtimes had never agreed:

  - **`Int` division or modulo by zero crashed a compiled program with
    SIGFPE** — signal 8, no message — where `omni run` printed
    `error: division by zero in '/'` and exited 1. `INT_MIN / -1` too.
    Both are undefined behaviour in LLVM; both now panic in both
    runtimes.
  - **`Float` division by zero** raised in the interpreter (following
    Python) and produced `inf`/`nan` natively (following IEEE 754, like
    every other language with floating point). The interpreter now
    follows the standard.
  - **`%` on `Float`** floored under `omni run` and truncates natively.
    It truncates in both now — the sign follows the dividend, the rule
    Int `%` has documented since M4.
  - **`pow`** raised in Python where libm returns `inf` or `nan`.

  `Int` **overflow** remains divergent — it wraps natively and is
  unbounded under `omni run` — and is deferred to **M39** as a language
  decision rather than settled inside a milestone about `sqrt`.
- M39: **`Int` arithmetic is checked.** `+`, `-`, `*` and unary `-` panic
  on overflow rather than wrapping, in both runtimes — see
  09-standard-library.md's arithmetic section and ../docs/decisions.md
  ADR #45.

  The divergence M34 deferred: `9223372036854775807 + 1` was
  `9223372036854775808` under `omni run` — a value no Omni `Int` can
  hold, because a Python `int` has no range — and `-9223372036854775808`
  in a compiled binary. Two runtimes, two different wrong answers.

  Panicking is not a new policy. Omni already refused `INT_MIN / -1`,
  `abs(INT_MIN)`, and a `floor` result too large to narrow, so one
  program could print `0 - INT_MIN` as a silently wrong negative and
  then panic on `abs(INT_MIN)` — the same computation. Wrapping was the
  absence of a rule, not an alternative to one.

  **An out-of-range integer literal is now a compile-time error**, as in
  Rust and Go: `9223372036854775808` printed the bignum under `omni run`
  and the wrapped negative natively, for a value that was never an `Int`
  either way. `-9223372036854775808` stays legal — a literal directly
  under a unary `-` may be one larger, since the smallest `Int` has no
  other spelling.

  Two more fixes from the cross-language audit that framed this
  milestone — every case was run as a real C, Java, Go and Rust program
  rather than recalled, because the two-runtime comparison cannot see a
  case where *both* runtimes are wrong:

  - **`min`/`max` on `Float` were asymmetric on `nan`.** `min(nan, 1.0)`
    was `1.0` and `min(1.0, nan)` was `nan`, and `min(nan, 1.0)` equalled
    `max(nan, 1.0)`. They are now IEEE 754-2019 `minimum`/`maximum`:
    `nan` propagates and `-0.0` sorts below `0.0`, matching Java and Go
    exactly and agreeing with the total order `sort` already used.
  - **`INT_MIN % -1` is `0`**, not a panic. Only the quotient overflows;
    the remainder is exact. Java and Go both specify `0`; Omni had
    inherited x86's excuse for trapping.

  Sized integers (`Int8`–`UInt64`) still wrap at their own widths, which
  03-types-and-inference.md documents — they are now the one place
  Omni's integer arithmetic is unchecked.
- Research pass over the remaining milestones (M30, M35–M38) against
  languages that have shipped an answer — ../docs/references.md §7–§11,
  decided in ../docs/decisions.md ADR #46. Two spec changes fall out of
  it:

  **01-lexical-grammar.md — Float gains an exponent form.** `1.0e300`
  did not lex, and that was *conformant*: the Float rule said "digit
  sequence with a required fractional part", so Omni had no exponent
  syntax and no way to write a large float literal at all. The
  fractional part stays required, so `1e300` is still not a Float and
  `1.0e300` now is. Implemented in **M40**.

  **03-types-and-inference.md — sized-int overflow and sized-int
  printing are one milestone.** Both are blocked on the same missing
  fact, the reference interpreter seeing static types at the point of
  use, so they are now **M40** together rather than an M39 footnote and
  an M38 bullet. After it, no Omni integer arithmetic is unchecked and
  the two runtimes have no known disagreement left.
- M35: **closures and function values.** A function is a first-class
  value — an anonymous `def (x: Int) -> Int { return x * 2 }` literal, a
  top-level function passed by name, or the result of another call — with
  the type `(T, ...) -> R`. `map`/`filter`/`reduce` compile **natively**
  for the first time, and `examples/09_stdlib_breadth.om` compiles and
  matches `omni run` byte for byte: the first of the six remaining example
  cuts, closed. Both runtimes, leak-free (`alloc == free`). See
  ../docs/decisions.md ADR #47 and the new sections in
  03-types-and-inference.md and 02-syntax-grammar.md.

  **Capture is by value, at creation time** — the rule `spawn` settled on
  (ADR #37), so a loop variable captured late is not a bug factory:
  `for i in 0..3 { push(fns, def (x: Int) -> Int { return x + i }) }`
  gives three closures that see 0, 1, 2. Enclosing *locals* are captured
  by value; *globals* are referenced live. The free-variable set both
  runtimes capture is computed once, in `../interpreter/omnilang/freevars.py`,
  so the tree-walker and the native backend can never disagree about it.

  **Representation: one managed box, not a `{ code, env }` pair.** ADR #46
  had recorded the pair; implementing it showed a single ARC-managed box
  `{ code, captures... }` — a bare managed pointer — reuses the existing
  header, per-type destructor and leak oracle with no new value kind, so
  that is what shipped. The calling convention (`code(self, args...)`)
  never needs revisiting, and a top-level function used as a value is a
  zero-capture box wrapping a thunk, so even a bare function pointer is a
  box. See ADR #47.

  **`NoneType` (was `NilType`).** The type of a function or closure with
  no `-> T`, and of the mutating builtins, now prints as `None` — a
  naming change requested during the work, distinct from `Option`'s
  `none` *value*.

  `sort` with a comparator is the one M35-scoped item deferred: the
  runtime `sort` takes a fixed total order, and a comparator sort has to
  `closure_call` per comparison with the element-swap ARC hazard that
  needs its own care — both runtimes reject it with a message pointing at
  M35 until then. 8 new native tests in `test_llvm_codegen.py`. Full
  pytest suite: **1061 passing**.
- M36: **generic functions and classes, natively (monomorphization).**
  The last whole-declaration scope cut. A generic is a template with no
  single machine form, so the backend emits one specialization per
  distinct concrete instantiation — `identity$Int`, `Box$String` — keyed
  on the substituted type tuple, rather than erasing the way the
  interpreter does. `examples/10_generics_and_option_sugar.om` compiles
  natively and matches `omni run` byte for byte, leak-free. Generic
  functions, generic classes and their methods, multiple type parameters,
  generics nested in generics (`Box<Box<Int>>`), generics through
  `map`/closures, and trait-bounded generics (`show<T: Displayable>`) all
  work. See ../docs/decisions.md ADR #48 and the generics section in
  03-types-and-inference.md.

  **Monomorphize, do not erase**, because erasure would box every generic
  value and make a generic call pay a dynamic cost — the opposite of the
  slogan. Witness tables buy ABI stability Omni does not need (it is a
  whole-program compiler with no stable ABI), so it would pay Swift's
  price without Swift's problem. Built by generalizing M29's
  per-instantiation `Option.Int` machinery, not a third mechanism:
  instantiations are collected transitively on a worklist to a fixed
  point (shared with M35's closures, since each can spawn the other),
  with a depth bound that rejects a non-terminating generic. Code-size —
  monomorphization's real cost — is not yet measured; polymorphization is
  the named remedy for when it is. 8 new native tests (including two
  cross-cutting cases stress-testing found: a closure that references its
  enclosing generic's `T`, and a generic function whose signature is
  itself a generic class). Full pytest suite: **1071 passing**.
- M40: **sized integers, checked at their own width in both runtimes.**
  M39 left `Int8`..`UInt64` arithmetic wrapping, and wrapping
  *differently* from `omni run` (a Python `int` with no range): `Int8`
  100 + 50 was 150 under the interpreter and -106 natively — two
  different wrong answers, and the last known case where the two runtimes
  could disagree. M40 applies M39's rule at 8/16/32/64 bits, signed and
  unsigned: `+`/`-`/`*` through `llvm.{s,u}{add,sub,mul}.with.overflow`,
  `/`/`%` with the width's zero and (signed) `MIN / -1` checks, and an
  overflow panics rather than wraps. `examples/15_sized_integers.om`
  compiles natively and matches `omni run` byte for byte. See
  ../docs/decisions.md ADR #49.

  **The interpreter now sees the checker's result.** The tree-walker
  computes in unbounded Python `int`s, so it could not know a value was an
  `Int8` from the value alone. `TypedProgram` — which already existed and
  which the native backend already consumed — is now threaded into
  `Interpreter`, and `_fit_sized` reads an arithmetic node's static type
  and holds the result to that width. One lookup and one range check at
  the return of an arithmetic node, the sized counterpart of M39's
  `_fit_int`; the interpreter keeps its "walk the AST" character.

  **Signedness where it shows.** An unsigned sized value prints unsigned
  (`%llu`) — `%lld` rendered a `UInt64` above 2^63 negative — and compares
  unsigned (`byte > 0` on a `UInt8` 200 is true, not the -56 a signed
  compare would see). **After M40, no Omni integer arithmetic is
  unchecked, and the two runtimes have no known disagreement left.** 12
  new native tests. Full pytest suite: **1083 passing**. One named native
  scope cut: rendering a sized integer *inside a container*
  (`Array<UInt8>`) is refused — the container renderer is keyed by LLVM
  type, and `Int8`/`UInt8` are both `i8`, so it cannot see signedness;
  scalar sized values print, interpolate and compare correctly.
- M30: **`weak` and `unowned` references, natively.** The object header
  gains a second count — `{ i32 strong, i32 weak, destroy* }`, Rust's
  `RcBox`, still 16 bytes so no object grows. A `weak`/`unowned` field
  stores a raw pointer to its target and bumps the target's *weak* count,
  never its strong one, so it does not keep the target alive. The
  destructor runs when `strong` hits zero; the storage is freed only when
  `weak` also hits zero, so a weak read can observe a dead object's header
  and answer safely rather than dereferencing freed memory. A weak read is
  `strong == 0 ? none : Some(retain(p))`; an unowned read panics where a
  weak read is `none`. `examples/13_weak_and_unowned_references.om`
  compiles natively and matches `omni run` byte for byte — a weak
  reference nils to `none` when its target dies, an unowned read after the
  target dies panics, and a cycle through a weak field is reclaimed — all
  leak-free. See ../docs/decisions.md ADR #50 and spec/04-memory-model-arc.md.

  Chosen over Objective-C's global weak hash map (a mutex and a hash on
  every object create/destroy) and Swift's side table (an indirection for
  weak-referenced objects): packing two `i32`s into the space one `i64`
  already held means no object grows and none indirects, so neither
  alternative's savings apply. Vale's generational references were
  deferred to D9, where the allocator is on the table. The counts stay
  non-atomic (single-threaded backend; atomic refcounts gate native
  threads). 4 new native tests. Full pytest suite: **1087 passing**.
- M38 — **the last four native scope cuts, and the example gate is now
  empty.** Every example in the repository compiles natively and matches
  `omni run` byte for byte. Four items, two of which carried real design
  content and have their own ADR.

  **`extern` links and calls for real, in both runtimes** (ADR #51).
  M18's declarations were parsed and type-checked; calling one raised
  "FFI calls aren't linkable yet". Now `omni build` emits a direct LLVM
  call and passes one `-l` per named library (`"libm"` → `-lm`), and
  `omni run` reaches the same symbol through `ctypes` and
  `ctypes.util.find_library` — the stdlib's own C ABI and the same
  platform library search the linker performs. The interpreter calls the
  *real* function rather than simulating one, which is what keeps the
  byte-for-byte bar meaningful with an FFI in the language. Symbol
  resolution is eager, at the declaration, because that is where a
  compiled binary fails.

  **The FFI boundary admits only register-passed scalars** — `Int`,
  `Int8`–`UInt64`, `Float`, `Bool`, and `None` as a return — enforced at
  the declaration by the type checker. Omni has no `unsafe` and does not
  want one, so instead of an escape hatch the boundary admits only types
  where there is nothing to misuse: no Omni memory reaches foreign code
  and no foreign pointer enters the ARC graph. That restriction *is* the
  safety story. `Int` maps to `int64_t`, not to C's `int`; a C function
  declared `int` needs `Int32`, and an argument that does not fit its
  declared width is refused rather than truncated. spec/11-ffi.md
  rewritten.

  **`Any` is a tagged, reference-counted box** — `{ i64 tag, i64
  payload }` behind the standard ARC header (ADR #52). Deliberately not
  NaN boxing: that pays off when the dynamic representation is the
  universal one, and in Omni it is an escape hatch reached by
  `Map<String, Any>` and little else. Adding `Any` to `is_managed` is
  the single fact that makes a `Map<String, Any>` release its values.

  **And the unbox is checked.** `assignable()` treats `Any` as a
  wildcard in *both* directions, so `let n: Int = m["name"]`
  type-checks with nothing static left to catch it. Both runtimes now
  compare the tag and panic on a mismatch — "this Any holds a String,
  but Int was expected" — which closed a live soundness hole in the
  reference interpreter, not just a gap in the backend. Same rule as
  bounds checks, integer overflow (ADR #45) and unowned reads after
  death (ADR #50): a static promise that cannot be kept statically is
  checked, not trusted.

  **`read_file`/`write_file` compile natively**, on POSIX
  `open`/`read`/`write`/`close` rather than `fopen` — the same choice
  `panic` made, and for the same reason (a `FILE*` means a platform
  global). A partial `write` is retried until the buffer is drained.
  **The error message is now `strerror(errno)` in both runtimes**: the
  interpreter stopped reporting Python's `[Errno 2] ...: 'path'`
  rendering, which a C program has no way to reproduce.

  **`args` compiles natively.** `main` gained C's `(argc, argv)`;
  OmniIR's `main` stays parameterless, because the arguments are a
  property of the process rather than something an Omni function
  declares. `argv[0]` is dropped, matching `omni run`, and each element
  is copied into an ARC string rather than aliasing the C runtime's
  storage.

  Two named native scope cuts carried forward, both the *same* missing
  fact: a sized integer inside a container (M40) and an `Array`/`Map`/
  class/enum inside an `Any` — each needs an element type threaded
  through the container renderer, and both should be closed together.

  `examples/16` was rewritten to actually call libm and libc, and to
  demonstrate the `Int` ↔ `int64_t` mapping. 13 new native tests plus a
  new `stress/dynamic_and_ffi.om` (5242 allocations, zero live, both
  runtimes byte-identical). Two tests that pinned "which construct is
  still unsupported" inverted into their positive form, since there is
  no builtin and no statement left for them to name. Full pytest suite:
  **1107 passing**.
- M37 — **regular expressions, and the standard library's first module
  written in Omni.** `std/regex.om`, reached with `import
  "std/regex.om"`. The last language-completeness milestone: with it,
  every milestone on `docs/roadmap.md`'s list has shipped.

  **A Thompson NFA simulated by a Pike VM — never backtracking.** A
  program counter is visited at most once per input position, so the
  work is O(len(pattern) × len(input)) on *every* input, including the
  ones that make a Perl-style engine take exponential time. `(a+)+b`
  against 2000 `a`s returns immediately; Python's own `re` needs roughly
  a third of a second for 22 characters. ReDoS is a security bug rather
  than a performance quirk, which is why Go's `regexp` and Rust's
  `regex` refuse backtracking too. The consequence is stated rather than
  discovered: **no backreferences and no lookaround**, because neither
  is expressible in a finite automaton.

  **Written in Omni, not in either runtime.** The tree-walker and a
  compiled binary execute the same source, so there is no second
  implementation free to disagree with the first — and a regex engine is
  a good-sized proof that the language carries real work, which is Phase
  E's whole thesis. It needed one language addition: an `import` path
  that is not explicitly relative resolves against the Omni installation
  rather than the importing file. Two rules, not a search path with
  precedence.

  Because two runtimes running the same engine agreeing with each other
  proves nothing about whether the engine is *right*, it is verified
  against an independent one: `stress/regex_sweep.py` compares 4836
  (pattern, subject) cases against Python's `re`, through both runtimes.
  **Zero disagreements.**

  Matching is **leftmost-first** — Perl, Python, Go and Rust semantics,
  not POSIX leftmost-longest: `a|ab` finds `a` in "ab". The Pike VM gets
  it from thread priority. The search is **one pass**, seeding a thread
  at the current position on every step rather than restarting the
  simulation per starting offset; the obvious implementation is the
  latter and it is O(n²·m). A literal-prefix prefilter reuses M33's
  `find`. The lazy DFA is deliberately not here — performance work
  behind an unchanged surface, over an NFA already built to be shared.

  Surface: `regex(pattern) -> Result<Regex, String>` compiles once (an
  invalid pattern is an `Err`, never a panic), then `regex_match`,
  `regex_find`, `regex_find_all`, `regex_replace`, `regex_split` and
  `regex_span`. Deliberately **no** convenience form taking a pattern
  String and caching on it: the compile is the expensive step, and a
  cache keyed on the pattern is a global the program can neither see nor
  bound. No `/pattern/` literal either.

  **Two real bugs found by writing it, neither about regex:**

  * **Arrays and maps had value semantics under `omni run` and reference
    semantics natively.** The interpreter rebuilt the container at
    *every* annotated slot — `let`/`var`, parameters, returns, class
    fields — so a function that appended to the array it was passed was
    invisible to its caller under `omni run` and visible in a compiled
    binary. spec/04 makes containers reference types, so the backend was
    right; the widening walk now returns the original object whenever it
    converted nothing.
  * **An owned local live at a `panic` was reported as a leak** by the
    ownership verifier, which did not know what its own cleanup-coverage
    walk already knew: `exit`, `panic` and `unreachable` end the
    process, so a value outstanding at one is *abandoned* — which
    spec/07 makes deliberate. Nothing before M37 had held an owned value
    across a panic site.

  `examples/21_regex.om` compiles natively and matches `omni run` byte
  for byte, leak-free across 25,240 allocations. 41 new tests, every one
  run through both runtimes, plus the differential sweep and
  `stress/regex_engine.om` (593,968 allocations, zero live, both
  runtimes byte-identical). See ../docs/decisions.md ADR #53.
- **Float exponent literals**, closing the last of the two defects the
  M39 audit tracked. `1.0e300` was `error: expected ')'` — it lexed as
  `1.0` followed by the identifier `e300`, so Omni had no exponent
  syntax at all and no way to write a large float literal. `e`/`E` with
  an optional sign is in the lexer now; the value was already a
  Python/LLVM double, so nothing downstream changed.

  **The fractional part stays required**, as spec/01 said it would:
  `1e9` is not a Float literal, `1.0e9` is. C, Rust, Go and Python all
  accept the bare form and Omni deliberately does not — `Int` and
  `Float` never implicitly narrow into each other, so a literal that is
  a Float has to look like one. Since `1e9` is exactly what a newcomer
  types, it is refused with a message naming the fix rather than left to
  lex as two tokens. And `1.0e400` is `inf` as an IEEE double, so a
  literal that cannot be held is refused at compile time the same way an
  out-of-range Int literal is (ADR #45).

  The M39 audit's other tracked defect — the generic-class refusal not
  naming its milestone — was closed by M36, which deleted the refusal.

  **`docs/manual.md`, the user-facing manual, was brought current**: it
  still described Phase C as "not started", `weak`/`unowned` as
  planned, sized-integer overflow as unchecked, and `extern` as parse-
  only, and had no section for `Any` or for regular expressions. Full
  pytest suite: **1163 passing**.
- M41 — **bitwise operations.** Omni had none: `&`, `|`, `^`, `~`, `<<`
  and `>>` were all `error: unexpected character`, so a hash, a bitset,
  a flags word, a checksum and a PRNG were each unwritable. Found by
  asking what a `Binary`/`Bits` type would have to be.

  **They live on the integer types, not in a separate `Bits` family.** A
  `UInt64` already *is* a 64-bit pattern, and a second hierarchy would
  restate what the sized types say while doubling the integer surface —
  the shape that makes people bounce off a language. The argument that
  settled it: the code that wants bitwise operators also wants
  arithmetic, since FNV-1a is `h = (h ^ byte) * prime`, so a
  no-arithmetic bit type would not be the type hash functions are
  written in. ADR #54.

  **They are the only integer operations in Omni with no runtime
  check**, and that is a fact about them rather than a concession: every
  bit pattern of a given width is a value of that width, so `&`, `|`,
  `^` and `~` cannot produce a result that does not fit. One
  instruction, no branch, where every arithmetic operator is an
  instruction plus a flag test.

  **Precedence is Python's and Rust's, not C's.** All of it binds
  tighter than a comparison, so `flags & MASK != 0` reads as it looks;
  in C the same line means `flags & (MASK == 0)`. The shifts sit just
  above `+`/`-`, so `1 << n - 1` is the mask you meant. That cost one
  thing: `Box<Box<Int>>` lexes its tail as a single `>>`, and the
  *parser* splits that token — only the parser knows it is in a type
  context, and a lexer that special-cased `>>` would break `a >> b`
  everywhere else. C++11, Rust, Java and C# all answer it the same way.

  **A shift at or past the width is defined**, not undefined: every bit
  moves out, so the answer is 0 — or the sign fill for an arithmetic
  `>>`. This is *not* the wrapping ADR #45 refused. Wrapping gives a
  number that is not the answer; shifting every bit out of a fixed width
  gives exactly the answer, because truncation to the width is what a
  fixed-width shift means. It is also the case that matters:
  `hash >> (64 - k)` with `k == 0` is ordinary bucket-selection code and
  undefined behaviour in C. A **negative** count panics, standing where
  a negative array index does. `>>` is arithmetic for a signed type and
  logical for an unsigned one, decided by the operand's own type exactly
  as `<` already is.

  **Hex, binary and octal literals with `_` separators** — `0xFF`,
  `0b1010_0110`, `0o755`, `1_000_000`. The base is notation, not a type.

  **`wrapping_add`/`wrapping_sub`/`wrapping_mul`** for the modular
  arithmetic hashes and PRNGs need, as named functions rather than
  Swift's `&+`/`&*`: wrapping is rare and load-bearing, and a reader
  should not have to notice that one glyph differs from another to see
  that a multiply is modular.

  **An integer literal now adopts the other operand's width.** Found
  while writing the example: `let b: UInt8 = 200; b + 55` did *not*
  compile, which made the sized integers unusable for the bit
  manipulation they exist to serve — and `docs/manual.md` had claimed it
  worked since M17. M17's rule stands for two *types* (`Int8 + Int16` is
  still an error), but a literal is not a type: it is a number with no
  width until the context supplies one, exactly as in Rust. The chain
  reaches through `-` and `~`, and the range check comes along — `b +
  300` now fails naming `UInt8`.

  `examples/22_bitwise.om` compiles natively and matches `omni run` byte
  for byte. A real xorshift64 PRNG written in Omni matches a reference
  implementation exactly. 27 new tests, every semantic one run through
  *both* runtimes, plus `stress/bitwise.om`: a Sieve of Eratosthenes
  over a `UInt64` bitset (1229 primes below 10000), every shift distance
  at 8, 16 and 64 bits including the ones past the width, and six
  bitwise identities over 20,000 random 64-bit values — zero failures,
  zero leaks, byte-identical.
- **A String is NUL-terminated, and that is what lets one cross the FFI**
  (ADR #55). ADR #51 closed the FFI boundary to everything but
  register-passed scalars and named the cost — "a C API taking a `char*`
  is out of reach until a specific, designed widening." This is that
  widening, and finding its right shape turned up a live bug.

  **`len` disagreed between the two runtimes.** A native Omni String is
  a bare NUL-terminated `i8*`, so `len(s)` is `strlen`; the interpreter
  holds a Python `str` and counts characters. For every string the
  language could previously *produce* those agree — but `read_file` can
  read a file containing a NUL byte, and then `omni run` answered 3
  where a compiled binary answered 1, on the same input.

  Fixed as a definition rather than a patch: **an Omni String contains
  no NUL byte.** `read_file` reads *text* and now returns `Err` for a
  file that holds one, in both runtimes with the same words. Binary data
  belongs in `Array<UInt8>`. Rust draws the same line with two types
  (`String` allows NUL, `CString` does not); Omni has one string type
  and takes `CString`'s rule, because that is what makes a String usable
  at the C boundary with no copy and no conversion.

  **So a String *parameter* crosses and a String *return* does not.** At
  the boundary an Omni String already *is* a `const char*`; it is passed
  borrowed, alive for the duration of the call, with nothing transferred
  either way. A returned `char*` is refused because ownership of one is
  not expressible in a C signature: `strdup` expects the caller to free
  it, `getenv` crashes if you do, and `char *f(void)` does not
  distinguish them. The boundary stays symmetric.

  Two more things found while implementing, both divergences:

  * **A program declaring a libc symbol the runtime already uses**
    (`extern def strlen(...)`) crashed the compiler while `omni run`
    succeeded. A module has one `strlen`: the declaration is now shared
    when the signatures agree, and refused clearly when they do not,
    since two disagreeing declarations of one symbol is an ABI mismatch
    that surfaces as corrupted arguments rather than as a link error.
  * **A foreign function that prints interleaved wrongly under `omni
    run`.** A compiled program shares one stdout with the C function it
    calls; the interpreter has Python's buffer and libc's, flushing at
    different times. Both are drained around every foreign call now. The
    bytes were never wrong, but the ordering was, and "byte-for-byte
    identical stdout" is the bar.

  `examples/16` calls `strlen` and `atoi` on Omni strings, including a
  concatenated and a multi-byte UTF-8 one (`strlen("héllo")` is 6 —
  bytes, consistently with `len`). Leak-free and byte-identical.

  **Tracked, not fixed**: `len` being O(n) at all. `strlen` is now
  provably *correct*, it is just not O(1), so `while i < len(s)` is
  accidentally quadratic. That is a representation change with a real
  cost — the shared 16-byte ARC header has nowhere to put a length — so
  it belongs in Phase D behind a benchmark rather than in a language
  milestone. Three options and a recommendation are in
  `../docs/roadmap.md`.

  Full pytest suite after M37, M38, M41 and this: **1205 passing**, plus
  22 examples and 13 stress programs each diffed byte-for-byte between
  the two runtimes and each reporting `alloc == free` — 615,000
  allocations across the stress set, zero live.
- M42 — **an O(1) String length** (ADR #56). `len(s)` was `strlen`, so
  the most ordinary loop in the language was quadratic:

  ```
  while i < len(s) { ... s[i] ... }
  ```

  The string was rescanned once per iteration to evaluate the bound, and
  again inside `s[i]`'s bounds check — two `strlen`s per character.
  `std/regex.om` contains that shape, and so does
  `benchmarks/programs/word_frequency.om`, which had been in the suite
  since M25 without anyone noticing what it paid.

  A String allocation now carries one word in front of its ARC header:

  ```
  [ i64 len_cache ][ header(16) ][ bytes... NUL ]
                                   ^ the i8* Omni holds
  ```

  The header still sits immediately behind the characters, so
  `retain`, `release`'s counting and every weak operation are untouched,
  and the pointer is still an ordinary `i8*` that `strlen`, `strcmp`,
  `puts` and `printf("%s")` accept. Only the *base* moves, which matters
  in exactly one place: `free`. `release` recognises a String by its
  destructor pointer — already in a register there — and hands back
  `p - 24` instead of `p - 16`.

  **Rejected: widening the shared header**, which would have cost +8
  bytes on *every* heap object to serve one type — with malloc's
  16-byte granularity, a 32-byte `Any` box becomes 48, a permanent 50%
  tax on every class, enum and closure. **Also rejected: leaving it to
  Phase D loop hoisting**, which does nothing when the string is
  reassigned inside the loop and nothing at all for the bounds check
  inside `s[i]`.

  **The cache is lazy, and that is the safety argument.** Seventeen
  places allocate a String and several do not know the final length when
  they ask for the memory — `snprintf` into a fixed 24-byte buffer,
  `read` into a file-sized one that may come up short. A design where
  each producer reported its own length would be seventeen chances to
  report it wrongly, and a wrong length here is a silently truncated
  string rather than a crash. Measuring on demand means a new producer
  needs to know nothing about the cache at all, and it is sound because
  an Omni String is immutable. Literals are the exception: their length
  is known while compiling them, so `len` on a literal never calls
  `strlen` at all.

  **Measured**, in the new `benchmarks/programs/string_scan.om` —
  deliberately larger than the rest of that directory, because the
  existing programs run in 20–140 ms and the suite's noise floor at that
  size is wider than most effects (`matrix` swings between −3.9% and
  +17.5% across identical runs). Before: 6.93s / 7.11s / 7.08s. After:
  0.07s / 0.07s / 0.07s. **~100×**, on identical output, and the factor
  grows with the input because it is a complexity change.

  Allocation counts are unchanged across every example and stress
  program, which is the check that the accounting moved with the layout;
  `leaks --atExit` reports zero leaks and no malloc error, which is the
  check that the shifted base is freed correctly — a wrong base would
  abort there rather than show as a leak.

  **Carried forward, and named**: several runtime helpers still call
  `strlen` on an **interior** pointer (`text + offset`, inside `split`,
  `trim`, `find`), which has no header and no prefix, so reading a cache
  there would read adjacent bytes as a length. Only the two hot,
  provably-whole-String sites were converted — `s[i]`'s bounds check and
  `+`'s operand lengths. The rest are each O(n) once per operation
  rather than once per character.

- D3a: **reference-count elision begins** — `interpreter/omnilang/ir/opt.py`,
  a pass over OmniIR that implements Perceus's central claim where it needs
  no dataflow framework: *a last use that is a `drop` is a move, not a
  copy*. Where a value's only uses are `dup`s and one `drop`, both are
  deleted and the consuming instruction takes over the original's +1. No
  language-visible change: this is an optimisation behind unchanged
  semantics, and every example and stress program still prints
  byte-identically to `omni run`.

  **`rc_churn`: rc ops 3,600,000 -> 2,000,000 (−44.4%), rc/alloc 3.000 ->
  1.667, retains 800,000 -> 0, static retain sites 2 -> 0.** Allocations
  unchanged — that is D4's number, not this one.

  Two findings worth recording. **D3's planned first step does not exist**:
  deleting an unused `dup` is unreachable, because a `dup` produces an
  owned value and D2e's verifier refuses a function where an owned value
  is never consumed — the rule written to end the leak bug class had
  already paid for the optimisation. And `OpcodeInfo` gained a `releases`
  field, because `consumes` had been treated as one thing and is two: a
  consumer that *keeps* a +1 (`class_new`, `ret`) can be forwarded into,
  and one that *lets go* of it (`drop`, `weak_store`, `panic`) cannot,
  since forwarding would move the object's death earlier. `examples/13`
  printed `none` for a live `weak` reference the first time the pass ran
  — a `weak` read observes liveness without naming the object as an
  operand, which is why counting uses is necessary but not sufficient.
  See ADR #57.

- D4a: **escape analysis, and the first object that costs nothing** — a
  `class_new` whose result provably never leaves its frame becomes an
  `alloca` of `{ %omni.Header, payload }` in the entry block instead of a
  `malloc`, and where nothing inside it is managed it carries no reference
  count either. No language-visible change; every example and stress
  program still prints byte-identically to `omni run`.

  **`escape_locals`: allocations 500,000 -> 0, reference-count operations
  500,000 -> 0, wall time −69.1%. `rc_churn`: allocations 1,200,000 ->
  800,000 (−33.3%), wall time −31.9%.** spec/12 §3.2's "a non-escaping
  object should cost zero" is now met literally for that shape.

  **It needed no new runtime machinery**, which is the decision worth
  recording. The promoted header is born `{ strong = 1, weak = 1 }`, and
  M30 already made `release` run the destructor at `strong == 0` and hand
  the storage back only at `strong == 0 && weak == 0` so that a live
  `weak` reference could outlive its target. A stack object is that
  situation exactly — storage owned by something other than the count —
  so fields are released on time and `free` is never reached, with no
  branch added to `retain`/`release` (ADR #32 measured one at +10.9% on
  `word_frequency`) and no second destructor per class.

  `OpcodeInfo` gained `reads_only`, default-deny: a use is non-escaping
  only where the table says the instruction reads through that operand.
  `weak_store`'s value captures, and that one is a crash rather than a
  leak if it were wrong — `weak_release` is what finally frees a target
  whose strong count already reached zero, so a frame-allocated target
  would mean `free` on a stack pointer. Note also that `rc_per_alloc`
  rises on `rc_churn` (1.667 -> 2.5) while the program gets a third
  faster: it is D3's metric and D4 changes its denominator. See ADR #58.

- D4b: **fixed-size arrays join stack promotion** — an `array_new` whose
  length is a compile-time constant, which nothing grows and whose handle
  never leaves the frame, becomes two entry-block `alloca`s (the
  `%Array.<T>` handle and its data buffer) instead of an `omni.alloc` plus
  a `malloc`. No language-visible change. 40 promotions across the corpus,
  up from D4a's 11.

  The rule is the one production compilers use — Go's documentation says
  the compiler can put a slice's backing store in the frame *because it
  knows what size it needs to be*, and a non-constant size means it no
  longer can. `OpcodeInfo` gained `reallocates` (set only for
  `array_push`, the one instruction that can grow an array) and a
  `_MAX_STACK_ELEMENTS` cap, because an unbounded one would turn a
  working program into a stack overflow. A map is left out: a hash table
  rehashes, so its size is never fixed by its construction.

  `benchmarks/programs/array_locals.om` is part of the milestone rather
  than an afterthought: **no existing benchmark covered this shape**, so
  all 40 promotions moved not one counter and D4b could have shipped
  broken without a number changing. 300,000 allocations -> 0, 300,000
  reference-count operations -> 0.

- **Fixed: a class with `__init__` released uninitialized memory.** Not a
  Phase D bug — present since M22. A class with a constructor is built in
  two steps, an empty `class_new` followed by `call @C.__init__`, and
  `field_store` releases the slot's previous occupant, which on the first
  store is whatever the allocator last left there.

  It passed every existing oracle on `examples/17` for months — output
  diff, `alloc - free`, and `leaks --atExit` all green — because a fresh
  page reads as zero and `omni.release(null)` returns immediately. Under
  `MallocNanoZone=0 MallocPreScribble=1`, macOS's own allocator filling
  fresh blocks with no sanitizer involved, `examples/17` exited 139. The
  silent case is worse: once the program has freed anything of that size
  class, the release corrupts a live reference count with no diagnostic.

  Fixed by zeroing the payload before `__init__` runs, which is Java's
  model and the one `examples/17`'s own comments cite. Deliberately not
  by making `__init__`'s stores initializing: a constructor that assigns
  a field twice must release the first value, and telling the two apart
  needs a definite-assignment analysis a zeroed slot makes unnecessary.

  Two oracles joined the verification bar, neither redundant with the
  existing three: **AddressSanitizer** (linked — llvmlite exposes no ASan
  pass, so Omni's code cannot be instrumented and
  `detect_stack_use_after_return` is unavailable) and **the scribbling
  allocator** (`MallocNanoZone=0 MallocPreScribble=1 MallocScribble=1`,
  which needs no instrumentation and so runs against the same object file
  an ordinary `omni build` produces). See ADR #59.

- **Fixed: `write_file` could not write an Omni String, and `read_file`
  could not read a file that is not valid UTF-8.** An Omni String is a
  byte array (spec/09), and the interpreter carries one as a Python `str`
  through `values.as_bytes`'s `surrogateescape` round trip so that a slice
  cutting a multi-byte character in half still works. Both file builtins
  used the text layer, which refuses to encode a surrogate — so
  `compiler/bootstrap.sh`, Phase B's self-hosting fixed-point proof,
  aborted with an uncaught `UnicodeEncodeError` where a compiled binary
  (a plain `write(2)` of the String's bytes) had never had the problem.
  A divergence between the two runtimes of exactly the `len("Ω")` kind.
  `print` already had the fix; both builtins now use binary mode.

- **Fixed: `bootstrap.sh`'s synthetic-stress stage generated a program
  that overflows an Int.** It chains `total = total + compute_i(total)`,
  doubling `total` 86 times — harmless while Int arithmetic wrapped, and
  a hard stop since M39 made overflow stop the program. Bounded with a
  modulus rather than by breaking the chain, since the chained data
  dependency is what makes the stage a real program. **`bootstrap.sh` now
  runs end to end** — stage 1 and stage 2 byte-identical, all seven
  example sweeps passing, and the 11,897-line synthetic stress file
  matching the reference interpreter — for the first time since M39.

- **Fixed: `benchmarks/run.py --check` aborted the whole run** on
  `string_scan.om`, which has no `let SCALE = N` line on purpose. The one
  command the benchmarks README tells you to run when adding a benchmark
  had never completed; it now says why it is skipping that program and
  checks the other seven.

- **Tooling: `omni lint` ships.** Warnings for legal Omni that is probably
  a mistake — an unused `let`/`var`, parameter, loop variable or `match`
  payload binding; an unused or duplicate import; code after an
  unconditional `return`/`break`/`continue`/`panic`/`exit`; and a binding
  shadowing one from an enclosing scope. Every finding carries a stable
  kebab-case code and at least one suggested fix. Exits 1 on any finding
  so CI can gate on it, which is not the same as a warning being an
  error: `omni run` and `omni build` are unaffected. It does not
  type-check first, because a linter is most useful on code that is
  mid-edit.

  **Suppression is a leading underscore** (`_unused`), as in Rust, Go and
  Python — and deliberately a *linter* convention only. The type checker
  gives `_x` no special meaning, nothing in codegen looks at it, and no
  program's behaviour can depend on it: a lint-silencing mechanism that
  changed what a program does would be a worse bug than the lints it
  silences.

  Deliberately **not** reported: an unused top-level `def`, `class`,
  `trait` or `enum`, or any `export`ed binding. `import` splices a whole
  file (ADR #12), so a helper module's every declaration lands in the
  importing program whether used or not.

- **`errors.py` gained the `Diagnostic` the docs had described since M6.**
  It did not exist: `errors.py` held `OmniError`, an exception with a
  message, a line and a column — no severity (an exception is always
  fatal), no code, no related information. `Diagnostic`, `Span`, `Note`
  and `Severity` are now real, and are what a future language server
  would serve. `OmniError` is unchanged and still renders byte-identically
  — every error string in the suite is pinned to its exact text — and now
  converts with `to_diagnostic()` rather than delegating.

- **`Parser.imports` records imports, because they do not survive into the
  AST.** Omni's `import` is a textual include (ADR #12): the target's
  statements are spliced in and the import statement never becomes a node,
  so nothing downstream could tell an import had been written. That made
  the unused-import check impossible rather than unimplemented. One
  `ImportRecord` per import, in the same spirit as `Parser.positions`.
  See ADR #60.

- **Editor support: a VS Code extension**, `editors/vscode/` — syntax
  highlighting for `.om`, errors and warnings in the editor as you type,
  outline / breadcrumbs / go-to-symbol, 15 snippets, and run/build
  commands. **Zero dependencies and no build step**: it installs by
  symlinking the folder into `~/.vscode/extensions`.

  **The compiler is the single source of truth.** Diagnostics come from
  `omni analyze` and the outline from `omni symbols`, both LSP-shaped JSON
  built by the real parser and type checker; the extension re-implements
  no part of the language. Syntax highlighting is the one unavoidable
  exception, because a TextMate grammar is how VS Code colours text before
  anything has run — so a test checks the grammar against the lexer's own
  `KEYWORDS` and `_ESCAPES` tables, and the grammar was validated by
  tokenising all 23 examples plus `std/regex.om` through VS Code's own
  TextMate engine (9182 tokens, nothing falsely flagged invalid).

- **New commands: `omni analyze` and `omni symbols`, plus `--json` on
  `omni check` and `omni lint`.** There was no machine-readable output of
  any kind, so a tool had to regex-parse human-readable text. The payload
  is LSP's own `PublishDiagnosticsParams` rather than an invented format,
  so it is already correct for any editor and cannot drift from what a
  language server would send. `omni analyze` always exits 0 — the analysis
  succeeded and the diagnostics are the result.

- **The type checker can now report every error rather than the first.**
  `check_program(..., collect_errors=True)`, off by default so `omni run`,
  `omni build` and every existing caller behave exactly as before, down to
  which error they report. A compiler is right to stop at the first error;
  an editor is not. Statement granularity, which is what the checker
  already reports at, plus a recovery binding so one bad `let` does not
  make every later use of that name a second, fictional error.

- **Parameters now carry a source position** (`Parser._param_list`), so an
  unused-parameter warning points at the parameter instead of at the whole
  `def` line, and a binding's diagnostic covers the name's own extent
  rather than the enclosing statement's. See ADR #61.

- **Fixed: a clean install did not work.** `pip install -e interpreter/` —
  the first command in the README — failed. `llvmlite>=0.48.0` resolved to
  0.50.0, which has no prebuilt wheel for every supported platform, so pip
  fell back to a source build against an LLVM the machine did not have.

  Pinned to `>=0.48,<0.49`, which is the policy `docs/roadmap.md` already
  stated for shipping Omni ("a deliberate, pinned-LLVM-version-per-release
  policy (Rust's model), not 'whatever the developer's machine happens to
  have'") and had never applied to its own manifest. The second
  consequence of the open bound mattered more than the first: this backend
  is written against *observed* LLVM 22 behaviour — ADR #37 records that
  `llvm.coro.end` returns `void` there where the documentation and every
  tutorial show `i1` — so for a compiler an unpinned toolchain is a
  correctness risk and not merely an install risk.

  `tests/test_toolchain.py` now fails if the dependency is unbounded above
  or the installed LLVM is not the pinned major, so a bump is a deliberate
  act rather than something a resolver does. Verified by installing into a
  clean virtualenv with one command and compiling a native binary from it.
  The README now also states what the install needs from the machine
  (Python 3.11+, and `cc` for `omni build`) and that only macOS is tested.

- **CI: the oracles are a gate.** `.github/workflows/ci.yml`, seven jobs on
  macOS *and* Linux. `interpreter/verify.py` is the oracle runner, and CI
  calls the same entry points a developer calls — `verify.py`,
  `benchmarks/run.py`, `bootstrap.sh`, `regex_sweep.py` — so nothing is
  reimplemented in YAML. The gate was proved rather than assumed:
  reintroducing the `__init__` bug makes it fail on both the scribbling
  allocator and ASan, and removing it makes it pass.

  Two platform-specific oracles are paired rather than skipped: the leak
  detector is `leaks --atExit` on macOS and **LeakSanitizer** on Linux
  (the roadmap's D11 item, since Apple's ASan runtime refuses
  `detect_leaks=1` on x86_64 macOS), and the scribbling allocator is
  `MallocPreScribble` there and **glibc's `MALLOC_PERTURB_`** here.
  **Linux is new and is the experiment** — the code distinguishes Darwin
  from glibc/musl where it must, so it is untested rather than
  unsupported.

- **Every reference count is atomic** (ADR #16's condition, met).
  `retain`/`weak_retain` are `atomicrmw add … monotonic` — a retain
  publishes nothing — and `release`/`weak_release` are
  `atomicrmw sub … release` with an **acquire fence before the
  destructor**, which is the one load-bearing ordering in the runtime.
  Measured cost: `rc_churn` 11–21% slower; `escape_locals` and
  `array_locals`, whose RC traffic D4 removed to zero, pay nothing.

- **The memory model is written**: `spec/13-memory-model.md` (D6).
  Normative on what is atomic and with what ordering, the happens-before
  edges `spawn`/`await` guarantee, publication safety, and what
  `compute(unsafe)` suspends (nothing, deliberately, until it says).

  Writing it found that atomic counters are **necessary and not
  sufficient**: storage is freed when both counts reach zero and each path
  reads the other independently, so a concurrent `release` and
  `weak_release` can both free. The fix is `Arc`'s structure — the strong
  references collectively hold one weak reference — and it is not applied
  yet because it moves a value M30 and D4a both depend on. **Omni must not
  spawn an OS thread until it is closed**, and now one document says so.

- **Omni ships the way Rust does.** `packaging/` builds one
  self-contained `omni` carrying a frozen CPython and LLVM 22 — no Python,
  pip, virtualenv or LLVM needed on the machine that runs it, ~50 MB, from
  `curl -LsSf …/install.sh | sh`. It still needs a system linker for
  `omni build`, exactly as `rustc` does on most targets.

  Two things only a real packaging attempt found: LLVM must be collected
  explicitly (without it the bundle weighs 8 MB and fails on the first
  `omni build`), and **the standard library must travel with the
  executable** — a frozen build has no source tree, so `import
  "std/regex.om"` looked for `/private/tmp/std/regex.om`.
  `parser._omni_home` now resolves `$OMNI_HOME`, then the bundle, then the
  source tree, which is `rustc` locating `../lib/rustlib`.

- **`llvmlite` is the `native` extra, not a hard dependency.** `cmd_build`
  imports it lazily "so run/check/tokens/ast keep working even on a setup
  that never installed the native toolchain", and requiring it made that
  impossible. Upstream ships no macOS x86_64 wheel, so on an Intel Mac
  `pip install -e .` took the interpreter, type checker and linter down
  with it. `omni build` without it now names the fix in one line.
  See ADR #62.

- **`omni exec file.om` — one command from source to a running native
  program**, `go run`'s shape: compile, run, forward the program's
  arguments and its exit status, keep nothing. And **`-o` is now optional
  on `omni build`**, defaulting to the source's name beside it, which is
  `rustc file.rs` producing `./file`. Requiring it meant the shortest path
  from source to a running program was two commands and an invented
  filename.

  `omni run` deliberately stays the reference *interpreter*: it is a
  permanent differential oracle (ADR #1) and changing what it means would
  break every other check here. `examples/21_regex.om` takes 4.1 s
  interpreted against 1.2 s including compilation under `omni exec`.

  Both share one `_compile_and_link`, because a second copy would be a
  second answer free to disagree about link flags. A missing linker now
  names the package that provides it.

- **The distribution is a directory, not one file — a 45x fix.**
  PyInstaller's onefile mode re-extracts its whole archive on every
  invocation: with LLVM inside, **8407 ms per run against 187 ms
  unpacked**. For the VS Code extension, which runs `omni analyze` on
  every keystroke, the onefile bundle would have been unusable. `rustup`
  ships a directory tree for the same reason, and `install.sh` now
  unpacks a tarball into `~/.omni/toolchain` with `~/.omni/bin/omni` as
  the symlink — staged and swapped, so an interrupted install cannot
  leave a half-replaced toolchain.

  **"One download, no prerequisites" is the property that matters; "one
  file" was never the property.**

- **Startup: `omnilang.interpreter` and `omnilang.ffi` are imported where
  they are used.** The first pulls in `asyncio` (27 ms of a 187 ms
  startup) and the second `ctypes.util` (16 ms), and neither is touched by
  `check`, `lint`, `analyze`, `symbols`, `tokens` or `ast`. `omni lint`
  went 180 ms -> 122 ms and `omni analyze` 181 ms -> 146 ms. It matters
  because `omni analyze` runs on every keystroke from the editor. See
  ADR #62.

- **Fixed: the native backend did not link on Linux.** Six of the
  twenty-two examples failed with `undefined reference to 'fabs'`,
  `'pow'`, `'floor'`, `'ceil'`, `'round'`. Omni's float builtins call
  libm, and on macOS that linked *by accident* — libm is part of
  libSystem, so `cc` resolves those symbols with no flag at all. On glibc
  it is a separate library.

  libm is now declared in `ffi._RUNTIME_LIBRARIES` as a dependency of
  **Omni's runtime**, not inferred from an `extern def`: a program that
  never mentions libm still reaches it through `sqrt(x)` or `round(x)`,
  and `examples/20` declares no externs at all. `-lm` on macOS is a no-op,
  so one list serves both platforms with no platform switch to get wrong.

- **Fixed: `nan` printed as `-nan` on Linux.** glibc's `printf` honours a
  nan's sign bit and x86 produces a *negative* quiet nan for `0.0 / 0.0`;
  Darwin's libc prints `nan` either way. So the same program printed
  different text on the two platforms — a two-runtime divergence of
  exactly the kind ADR #45 exists to prevent.

  `_format_float` now folds every nan to the canonical positive quiet nan
  before formatting, by bit pattern rather than by `fabs` (which is
  equally unspecified on a nan). This is the same decision the *sort* path
  already made for the same reason — IEEE 754 leaves a nan's sign
  unspecified — applied to the *printing* path.

- **Fixed: the test harness linked without the runtime's libraries.**
  Seven places in `tests/test_llvm_codegen.py` invoked `cc` with no `-l`
  flags, which was a third place the link line was decided besides
  `omni build` and `verify.py`, and the one that drifted. 35 tests passed
  on macOS and failed on Linux. `ffi.runtime_link_flags()` is now the one
  place that knows, and `_run_object_bytes`'s mutable `= []` default is
  gone with it.

  **All three were found by running the Linux half of CI in a container**
  rather than waiting for CI to report it. Linux now passes in full:
  1427 tests, and all 35 examples and stress programs pass every oracle
  including LeakSanitizer and glibc's `MALLOC_PERTURB_`.
