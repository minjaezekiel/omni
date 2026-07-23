# 02 — Syntax Grammar (EBNF)

Implemented in `../interpreter/omnilang/parser.py`. Grows with every
milestone — current coverage: M1–M6b (class/trait bodies fully evaluated,
see [05-traits-and-classes.md](./05-traits-and-classes.md); `typeExpr` now
accepts generic arguments for the built-in `Array`/`Map`/`Result`/`Task`/
`Option`, *and* for user-defined generic classes, see
[03-types-and-inference.md](./03-types-and-inference.md),
[07-error-handling.md](./07-error-handling.md) and
[06-concurrency.md](./06-concurrency.md); `compute(...)` modifiers, see
[08-compute-modifiers.md](./08-compute-modifiers.md); `async`/`await`/
`spawn`, see [06-concurrency.md](./06-concurrency.md); `<T>` type-param
lists, `T?`/`.?`/`??` Option sugar, M6b, see 03-types-and-inference.md).
`?` (bare, unquoted) = optional (grammar metacharacter); `"?"` (quoted) is
the literal try-operator token. `*` = zero or more, `|` = alternative.

```
program        := (importStmt | declaration)* EOF

importStmt     := "import" STRING ";"?
                  # top-level only (checked in parse_program's own loop,
                  # not part of `declaration` — writing `import` inside a
                  # block is a plain "unexpected token" parse error).
                  # Resolved eagerly at parse time: spliced into the
                  # program's statements in place, never appears in the
                  # resulting AST. Phase B — see 10-self-hosting.md.

declaration    := letStmt | varStmt | functionDecl | classDecl | traitDecl | statement
statement      := returnStmt | ifStmt | whileStmt | forStmt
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
                  # params the same way (M6b). Trailing "?" is T? sugar
                  # for Option<T>, desugared here (M6b) — never reaches
                  # the checker/interpreter as anything but Option<T>.

classDecl     := "class" IDENT typeParamList? (":" IDENT)? "{" (classField | functionDecl)* "}"
classField    := IDENT ":" typeExpr ","?
traitDecl      := "trait" IDENT "{" functionDecl* "}"

expression     := assignment
assignment     := nilCoalesce ( ("=" | "+=" | "-=" | "*=" | "/=" | "%=") assignment )?
                  # left side must reduce to an Identifier or IndexExpr
nilCoalesce    := logicOr ( "??" logicOr )*     # M6b — left-associative
logicOr        := logicAnd ("||" logicAnd)*
logicAnd       := equality ("&&" equality)*
equality       := comparison (("==" | "!=") comparison)*
comparison     := term (("<" | ">" | "<=" | ">=") term)*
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
                 | IDENT (classLiteral)?         # classLiteral only if class literals are allowed here
                 | "(" expression ")"
                 | arrayLiteral | mapLiteral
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
above, plus `classLiteral`/`arrayLiteral`/`mapLiteral`). Not shown
explicitly in each EBNF production for brevity; fixed uniformly (Phase B
— see [10-self-hosting.md](./10-self-hosting.md)) rather than case by
case, since it was rejected identically everywhere by the same loop shape.

## Not yet in the grammar
- ARC is a runtime/semantic model, not new syntax — M8
- Explicit generic call-site instantiation (`identity<Int>(5)`) — never
  planned; inference-only by design, see 03-types-and-inference.md
- Multi-bound type params (`<T: A + B>`) or `where` clauses — single
  optional bound only, see 03-types-and-inference.md
