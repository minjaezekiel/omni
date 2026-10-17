# 02 — Syntax Grammar (EBNF)

Implemented in `../interpreter/omnilang/parser.py`. Grows with every
milestone — current coverage: M1–M18 (class/trait bodies fully evaluated,
see [05-traits-and-classes.md](./05-traits-and-classes.md); `typeExpr` now
accepts generic arguments for the built-in `Array`/`Map`/`Result`/`Task`/
`Option`, *and* for user-defined generic classes, see
[03-types-and-inference.md](./03-types-and-inference.md),
[07-error-handling.md](./07-error-handling.md) and
[06-concurrency.md](./06-concurrency.md); `compute(...)` modifiers, see
[08-compute-modifiers.md](./08-compute-modifiers.md); `async`/`await`/
`spawn`, see [06-concurrency.md](./06-concurrency.md); `<T>` type-param
lists, `T?`/`.?`/`??` Option sugar, M6b, see 03-types-and-inference.md;
`enum`/`match`, M13, see 03-types-and-inference.md; `export`/`from...import`,
M14, see 03-types-and-inference.md; `weak`/`unowned` field modifiers, M15,
see 04-memory-model-arc.md; sized integer type names, M17, see
03-types-and-inference.md; `extern` declarations, M18, see 11-ffi.md).
`?` (bare, unquoted) = optional (grammar metacharacter); `"?"` (quoted) is
the literal try-operator token. `*` = zero or more, `|` = alternative.

```
program        := (importStmt | fromImportStmt | exportDecl | declaration)* EOF

importStmt     := "import" importTarget ("as" IDENT)? ";"?
                  # top-level only (checked in parse_program's own loop,
                  # not part of `declaration` — writing `import` inside a
                  # block is a plain "unexpected token" parse error).
                  # The target's declarations are spliced into the
                  # program in its place; the statement never appears in
                  # the resulting AST. What it *binds* depends on its
                  # form — see 14-modules-and-packages.md. `as` is a
                  # contextual keyword, not reserved: `let as = 1` is a
                  # legal program. M14, M43.

fromImportStmt := "from" importTarget "import" IDENT ("," IDENT)*  ";"?
                  # top-level only, same as importStmt. No trailing comma
                  # in the name list — unlike every other comma-separated
                  # list in the grammar, there's no closing bracket/brace
                  # to disambiguate one against. Binds exactly the names
                  # listed and nothing else, and every one of them must
                  # be `export`ed in the target. M14, M43.

importTarget   := STRING | packagePath
packagePath    := IDENT ("." IDENT)*
                  # `import geo`, `import geo.vec` — a package reached by
                  # name, resolved against the package map the build
                  # driver supplies. Was a deliberate parse error
                  # ("package imports aren't supported yet") reserving
                  # this syntax; real as of M43. A package offers only
                  # what it `export`s, where a quoted path offers
                  # everything it declares. M43.

exportDecl     := "export" (letStmt | varStmt | functionDecl | classDecl
                            | traitDecl | enumDecl)
                  # top-level only. Marks the declaration's `exported`
                  # field true — consulted only by fromImportStmt's
                  # validation; the checker/interpreter never look at it
                  # (a `from...import`ed file's *non*-exported
                  # declarations are still spliced and still in scope,
                  # exactly as with a plain importStmt — see
                  # 03-types-and-inference.md for why). M14.

declaration    := letStmt | varStmt | functionDecl | classDecl | traitDecl
                 | enumDecl | externDecl | statement
statement      := returnStmt | ifStmt | whileStmt | forStmt | matchStmt
                 | "break" ";"? | "continue" ";"?
                 | block | exprStmt

letStmt        := "let" IDENT (":" typeExpr)? "=" expression ";"?
varStmt        := "var" IDENT (":" typeExpr)? "=" expression ";"?
returnStmt     := "return" expression? ";"?
ifStmt         := "if" expression block ("else" (ifStmt | block))?
whileStmt      := "while" expression block
forStmt        := "for" IDENT "in" (rangeExpr | term) block
rangeExpr      := term ".." term
block          := "{" declaration* "}"
exprStmt       := expression ";"?

functionDecl   := computeModifier? "async"? "def" IDENT typeParamList? "(" paramList? ")" ("->" typeExpr)? block
computeModifier := "compute" "(" IDENT ")"    # IDENT must be "gpu" | "pure" | "unsafe"
typeParamList  := "<" typeParam ("," typeParam)* ">"
                  # declaration position only — never in expression/call
                  # position, so there's no ambiguity with "<"/">" as
                  # comparison operators. See 03-types-and-inference.md.
typeParam      := IDENT (":" IDENT)?          # optional single trait bound
paramList      := param ("," param)*
param          := IDENT (":" typeExpr)?
typeExpr       := IDENT ("<" typeExpr ("," typeExpr)* ">")? "?"?
                  # "Array"/"Map"/"Result"/"Task"/"Option" resolve generic
                  # args as hardcoded built-ins (M6, M7, M10, M11); a
                  # user-defined generic class resolves its own type
                  # params the same way (M6b). "Int8"/"Int16"/"Int32"/
                  # "Int64"/"UInt8"/"UInt16"/"UInt32"/"UInt64" resolve as
                  # sized integer types (M17, no generic args) — just new
                  # recognized IDENTs, no new grammar production; see
                  # 03-types-and-inference.md. Trailing "?" is T? sugar
                  # for Option<T>, desugared here (M6b) — never reaches
                  # the checker/interpreter as anything but Option<T>.

classDecl     := ("ref" | "value")? "class" IDENT typeParamList? (":" IDENT)? "{" (classField | classMethod)* "}"
                  # `value class` is **temporary**: it opts one
                  # declaration into value semantics while `class` still
                  # means a reference type, and is deleted when `class`
                  # means it. `value` is contextual too — a field named
                  # `value` is legal, and common.
classMethod   := "private"? "mutating"? functionDecl
                  # In that order. `mutating` says the method writes
                  # `self`; it is required on a value class's method that
                  # does, and accepted and ignored on a `ref class`,
                  # where every handle already reaches a shared object.
                  # Rejected on `__init__`, which is implicitly mutating.
                  # Contextual, like `ref`: `mutating: Int` is a field.
                  # See 05-traits-and-classes.md, docs/value-types.md.
                  # `ref class` declares a reference type: heap, reference
                  # counted, shared. `class` currently means the same
                  # thing and is becoming a *value* type — see
                  # 05-traits-and-classes.md and docs/value-types.md.
                  # `ref` is a contextual keyword, not reserved:
                  # `let ref = 1` is a legal program, and `ref` followed
                  # by anything but `class` is an identifier.
classField    := ("weak" | "unowned")? IDENT ":" typeExpr ","?
                  # mutually exclusive; non-owning reference modifiers —
                  # "weak" must resolve to an Optional class type,
                  # "unowned" to a non-Optional one. M15, see
                  # 04-memory-model-arc.md.
traitDecl      := "trait" IDENT "{" classMethod* "}"
                  # `mutating` is part of a trait method's signature: a
                  # conforming class's override may be *less* mutating,
                  # never more — a caller that reached the method through
                  # the trait was checked against the trait's bit.

enumDecl       := "enum" IDENT "{" (enumVariant ",")* enumVariant? "}"
enumVariant    := IDENT ("(" typeExpr ("," typeExpr)* ")")?
                  # payload-carrying (Circle(Float)) or payload-less
                  # (North) — non-generic in v1, unlike classDecl. M13,
                  # see 03-types-and-inference.md.

externDecl     := "extern" "def" IDENT "(" paramList? ")" ("->" typeExpr)?
                  "from" STRING ";"?
                  # a signature only — no block, unlike functionDecl.
                  # Parsed and validated in M18; M38 made it link and
                  # call the real C function, in both runtimes. Only
                  # register-passed scalars may appear in the signature
                  # — everything else is refused here rather than
                  # trusted, since Omni has no `unsafe`. See 11-ffi.md.

# M41 — bitwise, loosest to tightest. Every tier binds *tighter* than a
# comparison, so `flags & MASK != 0` is `(flags & MASK) != 0`. C put
# `&`/`^`/`|` below `==` and made that line mean `flags & (MASK == 0)`;
# Python, Rust and Go all corrected it and so does this. The shifts sit
# just above `+`/`-`, so `1 << n - 1` is `1 << (n - 1)`.
#
#   comparison := bitOr (("<" | ">" | "<=" | ">=" | "in") bitOr)*
#   bitOr      := bitXor ("|" bitXor)*
#   bitXor     := bitAnd ("^" bitAnd)*
#   bitAnd     := shift ("&" shift)*
#   shift      := term (("<<" | ">>") term)*
#   unary      := ("!" | "-" | "~") unary | call
#
# `&=`, `|=`, `^=`, `<<=` and `>>=` join the compound assignments.
#
# `Box<Box<Int>>` lexes its tail as one `>>`. The *parser* splits that
# token when it is closing a type argument list — only the parser knows
# it is in a type context, and a lexer that special-cased `>>` would
# break `a >> b` everywhere else. C++11, Rust, Java and C# answer it the
# same way.

matchStmt      := "match" expression "{" matchArm* "}"
                  # a statement, not an expression, in v1. "expression"
                  # here is parsed the same way an if/while condition is
                  # (class literals disabled, so `match x { ... }` can't
                  # be misread as `x { ... }`). M13.
matchArm       := ("case" IDENT ("(" IDENT ("," IDENT)* ")")? | "else") "=>" declaration
                  # the pattern's IDENT names a variant of the subject's
                  # enum type, or "Some"/"none"/"Ok"/"Err" when matching
                  # an Option/Result (M13 — no separate syntax for these).
                  # "else" is the wildcard/default arm, reusing the
                  # existing keyword rather than new punctuation (e.g.
                  # Rust's "_"). The arm body is a single "declaration"
                  # (so a bare "return expr" or a "{ ... }" block both
                  # work, same as any other statement position).

expression     := assignment
assignment     := nilCoalesce ( ("=" | "+=" | "-=" | "*=" | "/=" | "%=") assignment )?
                  # left side must reduce to an Identifier or IndexExpr
nilCoalesce    := logicOr ( "??" logicOr )*     # M6b — left-associative
logicOr        := logicAnd (("||" | "or") logicAnd)*
logicAnd       := equality (("&&" | "and") equality)*
                  # "and"/"or" are additive keyword synonyms for "&&"/
                  # "||" — both spellings compile to the exact same
                  # BinaryExpr("&&"/"||", ...), permanently, not a
                  # deprecation. See docs/decisions.md ADR #17.
equality       := comparison (("==" | "!=") comparison)*
comparison     := term (("<" | ">" | "<=" | ">=" | "in") term)*
                  # "in" (membership test, e.g. "5 in numbers") shares
                  # this precedence tier with the comparisons, matching
                  # Python's own grouping — see 09-standard-library.md
                  # for its Array/Map/String semantics. Distinct from
                  # "for IDENT in expr { ... }"'s "in", which is
                  # consumed at a fixed position in the for-statement
                  # grammar above, never through this expression rule.
term           := factor (("+" | "-") factor)*
factor         := unary (("*" | "/" | "%") unary)*
unary          := ("!" | "-") unary | "await" unary | "spawn" unary | call
                  # "spawn" requires its operand to reduce to a call to an
                  # async function, and both "await"/"spawn" are only
                  # valid inside an async function body — see
                  # 06-concurrency.md
call           := primary ( "(" argList? ")" | "[" expression "]" | "." IDENT | ".?" IDENT | "?" )*
                  # ".?" is optional chaining (M6b) — deliberately not the
                  # more familiar "?.", which collides with "?" (the M7
                  # try-operator) followed by ordinary "." member access;
                  # see 03-types-and-inference.md
argList        := expression ("," expression)*
primary        := INT | FLOAT | STRING | interpolatedString | "true" | "false"
                 | functionExpr                  # M35 — an anonymous function literal
                 | IDENT (classLiteral)?         # classLiteral only if class literals are allowed here
                 | "(" expression ")"
                 | arrayLiteral | mapLiteral
functionExpr   := "def" "(" paramList? ")" ("->" typeExpr)? block
                  # M35 — the ordinary function syntax with the name
                  # omitted, in expression position. A "def" at statement
                  # level is a named declaration and is dispatched before
                  # this rule, so the two are never ambiguous. No type
                  # parameters, `compute` modifier or `async` here: a
                  # closure is a plain synchronous value in v1.
classLiteral  := "{" (IDENT ":" expression ("," IDENT ":" expression)*)? "}"
arrayLiteral   := "[" (expression ("," expression)*)? "]"
mapLiteral     := "{" (expression ":" expression ("," expression ":" expression)*)? "}"
interpolatedString := ISTRING_PART ( "${" expression "}" ISTRING_PART )*
                  # only produced when the string actually contains `${`;
                  # ISTRING_PART/"${"/"}" here are lexer-level tokens, not
                  # ordinary punctuation — see 01-lexical-grammar.md
```

Map literals only appear in expression position (`{` after `=`, a call arg,
etc.) — no ambiguity with block `{` since blocks only start a *statement*.

Class literals (`IDENT { field: expr, ... }`) share that same ambiguity
with `if`/`while` bodies: `if x { ... }` must parse as condition `x` plus a
block, not a class literal. The parser disables class-literal parsing
while inside an `if`/`while` condition or `for` iterable, and re-enables it
inside any `(...)`, `[...]`, or call-argument list — see
[05-traits-and-classes.md](./05-traits-and-classes.md) for the rationale
(same fix Rust uses).

**Every comma-separated list allows a trailing comma** before its closing
delimiter — array/map/class literals, function params, call args, type
param lists, generic type arguments (`paramList`, `argList`,
`typeParamList`, and the generic-args form of `typeExpr` in the grammar
above, plus `classLiteral`/`arrayLiteral`/`mapLiteral`), and, as of M13,
`enumDecl`'s variant list and a `matchArm` pattern's binding list too.
Not shown explicitly in each EBNF production for brevity; fixed uniformly
(Phase B — see [10-self-hosting.md](./10-self-hosting.md)) rather than
case by case, since it was rejected identically everywhere by the same
loop shape. **Exception: `fromImportStmt`'s name list** (M14) — it has no
closing bracket/brace to unambiguously detect a trailing comma against,
so (uniquely in the grammar) it doesn't support one; a comma must always
be followed by another name.

## Not yet in the grammar
- ARC is a runtime/semantic model, not new syntax — M8
- Explicit generic call-site instantiation (`identity<Int>(5)`) — never
  planned; inference-only by design, see 03-types-and-inference.md
- Multi-bound type params (`<T: A + B>`) or `where` clauses — single
  optional bound only, see 03-types-and-inference.md
- Generic enums (`enum Box<T> { Full(T), Empty }`) — enums are non-generic
  in v1, see 03-types-and-inference.md
- `match` as an expression (yielding a value, usable in `let x = match
  ...`) — a statement only in v1, see 03-types-and-inference.md
- Struct-like variants with named fields (`Circle { radius: Float }`) —
  positional/tuple-style payloads only, see 03-types-and-inference.md
- Re-export (`pub use`) — a module's public surface is its own
  `export`ed declarations, so a package cannot present a curated facade.
  See 14-modules-and-packages.md.
- Glob import (`from geo import *`) — deliberately absent: a glob
  reintroduces "which module did this name come from", which is the
  problem module scoping solves.
- Visibility finer than `export` (no `pub(crate)`) — a package cannot
  share a helper between its own modules without exporting it to the
  world. Additive later.
- Modules as values — `import geo` binds a static path, not an object;
  `let m = geo` is an error. See 14-modules-and-packages.md.
- Real FFI linking, calling conventions, or ABI concerns — `extern` (M18)
  is parse + validate only; see 11-ffi.md. Also not supported: `extern`
  combined with `async`/`compute(...)`, or `extern` on anything but a
  free function (no extern class methods, fields, or constants).
