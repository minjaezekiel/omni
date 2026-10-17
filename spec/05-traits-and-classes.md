# 05 — Traits & Classes (Composition Model)

Implemented in `../interpreter/omnilang/interpreter.py` (M5). Parsed since
M2; evaluated starting here.

## Class declaration & field syntax

```
class Player: PlayerActions {
    name: String,
    health: Int

    def move() { ... }
}
```

`class Name { ... }` declares a class with zero or more `field: Type`
entries and zero or more methods (`def name(params) { ... }`, no explicit
`self` parameter — see below). `class Name: TraitName { ... }` additionally
declares conformance to a trait.

## Class literals

`Name { field1: expr1, field2: expr2 }` constructs an instance. Every
declared field must be provided exactly once — missing or unknown field
names are a runtime error naming the offending field(s) (full compile-time
checking of this arrives with M6). Field order in the literal does not need
to match declaration order.

Because `IDENT { ... }` is also how a class literal starts, and `{` also
opens a block, `if x { ... }` is always parsed as condition `x` followed by
a block body — never as a class literal `x { ... }` used as the condition
(the same fix Rust uses for this ambiguity). Class literals are re-enabled
inside parentheses, brackets, and call arguments even within a condition,
e.g. `if f(Point { x: 1, y: 2 }) { ... }` parses as expected.

## `ref class`

```
ref class Node {
    value: Int
}
```

A `ref class` is a **reference type**: instances live on the heap, are
reference counted, and are *shared* — assigning one to a second variable
gives two handles to the same object, so a mutation through either is
visible through both.

Today `class` means exactly this too, and the two spellings produce the
same declaration. That is deliberate and temporary: `class` is becoming a
**value type**, and `ref class` is the spelling that keeps the current
meaning for the cases that need identity, sharing or a reference cycle.
The keyword exists ahead of the change so that code can be written
against the final meaning before the default moves. See
`docs/value-types.md` for the design and the staging, and the note under
*Field access & mutation* below for what is still open.

**`ref` is a contextual keyword, not a reserved word.** It is special only
immediately before `class`, so `ref` remains usable as an ordinary
identifier:

```
let ref = 1          // still a variable named `ref`
ref class Node { }   // a reference-type declaration
```

## Field access & mutation

`obj.field` reads a field. `obj.field = value` mutates it in place — classes
are reference values at the interpreter level (assigning a class to a new
variable does not deep-copy it).

**This is changing.** `class` becomes a value type, where assignment
copies; `ref class` (above) is how a declaration keeps the behaviour
described here. Copy-on-write was considered and rejected — the
consequences, including the one wart it leaves behind, are in
`docs/value-types.md`. Until the default flips, the paragraph above is
still accurate for both spellings.

## Trait declaration & default methods

```
trait PlayerActions {
    def move() { ... }
    def jump() { ... }
}
```

A trait is a named set of methods with bodies. There is currently no
"required, no default" method — every trait method has a body, even if
empty (`{}`), which is itself a valid (no-op) default. Distinguishing
required vs. defaulted trait methods is deferred until it's needed.

## Method resolution order

Calling `obj.method(...)`:

1. If `obj`'s class declares its own `method`, that implementation runs.
2. Otherwise, if the class conforms to a trait (`class Name: Trait`) and
   the trait declares `method`, the trait's default body runs.
3. Otherwise it's a runtime error: `'Name' has no field or method 'method'`.

Inside a method body, `self` is implicitly bound to the receiver — it is
**not** declared as an explicit parameter (unlike Rust's `&self`). This
keeps method signatures uniform with plain functions while still giving
method bodies access to their receiver.

## No inheritance — rationale

Classes never inherit from other classes. Shared behavior is expressed by
implementing the same trait, not by subclassing — there is no method
resolution order to reason about beyond "own method, then trait default,"
and no diamond problem, because a class conforms to at most one trait in
this version of the language (multiple trait conformance is an open
question for a later milestone).
