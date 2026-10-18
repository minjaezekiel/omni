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

## `class` is a value type; `ref class` is a reference type

```
class Point {            // a value type
    x: Int
    y: Int
}

ref class Node {         // a reference type
    value: Int
    next: Node?
}
```

**A `class` is a value type.** Assigning one *copies* it, so a change
through one binding is not visible through another. It needs no heap
allocation, no reference count and no ARC header: a value class lives in
the frame while it is a local, and inline wherever it is stored — an
array element, a map entry, a field, a global.

```
var a = Point { x: 1, y: 2 }
var b = a                 // a copy
b.x = 99
print(a.x)                // 1
```

**A `ref class` is a reference type.** Instances live on the heap, are
reference counted, and are *shared*: assigning one gives a second handle
to the same object, so a mutation through either is visible through both.
Reach for it when a type needs **identity** (a cursor every caller
advances, a node in a graph), needs to **contain itself** (M5 rejects that
by value), or needs `weak`/`unowned` (M6 requires a reference count at
both ends).

The copy is **shallow**: a `String`, `Array` or `Map` field is a
reference, so two copies of a value class share whatever container either
holds. See *The container wart* below.

**`ref` is a contextual keyword, not a reserved word.** It is special only
immediately before `class`, so `ref` remains usable as an ordinary
identifier:

```
let ref = 1          // still a variable named `ref`
ref class Node { }   // a reference-type declaration
```

### The container wart

```
class Node {
    fields: Map<String, Any>
}
```

`Node` is a value type, so a copy of one is a distinct `Node` — but both
copies share the same `Map`, because containers remain reference types.
Writing through either is visible through both. This is silent, identical
in every runtime, and invisible to the type system.

Swift has the same wart and is rescued by copy-on-write, which Omni
deliberately does not have (`docs/value-types.md` records the reasoning).
If a value type needs an independent container per copy, build one
explicitly; if it needs shared mutable state, say `ref class` and make
the sharing visible at the declaration.

`omni lint --audit-shared-containers` reports every copy of a value type
that shares a container with its original. It is **opt-in rather than on
by default**, and the reason is worth stating: whether a given copy is a
*bug* depends on whether anything later writes through the container,
which no linter can know. Measured on this repository it finds 47 sites,
essentially all of them benign table-building — a warning that fires 47
times on working code is one people switch off. So it is an audit to run
when this hazard is what you are looking for, not a warning you receive
while doing something else.

## `mutating`

```
ref class Account {
    balance: Int

    mutating def deposit(amount: Int) {
        self.balance = self.balance + amount
    }
}
```

`mutating` declares that a method writes `self`. It matters on a **value
class**, where `self` is an inline struct the caller owns — writing it
writes the caller's own copy, so the caller has to be holding something
writable. On a `ref class` the keyword is accepted and has no effect,
because every handle already reaches a shared mutable object.

Three rules, all enforced by the type checker:

1. A **value class's** method that assigns to a field of `self` must be
   declared `mutating`. It is **required, never inferred**: inferring it
   would make a method's contract change when its body changes, so
   adding one assignment could stop a caller in another file from
   compiling, with the error pointing at the call rather than at the
   line that caused it.
2. Reaching a `mutating` method needs a **mutable receiver**: a `var`, a
   mutable path through one, or `self` inside another `mutating` method.
   A temporary is rejected — `make().deposit(1)` would mutate a value
   nothing can observe afterwards.
3. On a trait, `mutating` is part of the method's **signature**. A
   conforming class's override may be *less* mutating, never more: a
   caller that reached the method through the trait was checked against
   the trait's bit.

`__init__` is implicitly mutating and the keyword is **rejected** on it:
it exists to assign every field, so saying so would be noise with no
alternative spelling.

What `mutating` does *not* cover: `self.items[0] = 1` where `items` is an
`Array` or a `Map`. Those stay reference types, so that write lands in a
shared buffer rather than in this struct's bytes, and it needs no
`mutating`. Swift's rule catches this case because Swift's `Array` is a
value type too; Omni's cannot, and `docs/value-types.md` records it as a
known wart with a lint rather than pretending otherwise.

Order, where several modifiers apply: `private mutating def`.

Like `ref`, `mutating` is a **contextual** keyword — a field named
`mutating` is still legal.

## Field access & mutation

`obj.field` reads a field. `obj.field = value` mutates it in place. What
"in place" means depends on which kind of class it is, and the two cases
are set out below: on a **value type** the write lands in the storage the
receiver names, so the receiver has to be a mutable, addressable path; on
a **reference type** it lands in the shared object, so the binding's
mutability is irrelevant — the Java and Python rule, unchanged.

Copy-on-write was considered and rejected; `docs/value-types.md` records
the reasoning and the one wart it leaves behind, which *The container
wart* above describes.

### What a value type's field store requires

On a **value type**, `p.field = value` needs `p` to be a mutable,
addressable path:

```
var p = Point { x: 1, y: 2 }
p.x = 3                       // ok

let q = Point { x: 1, y: 2 }
q.x = 3                       // error: q is not mutable

def make() -> Point { ... }
make().x = 3                  // error: the receiver is a temporary
```

The last one is rejected rather than merely useless, because a write to a
returned temporary lands in different places in the two runtimes and the
difference is invisible unless the program reads the value back.

On a **reference type** none of this applies and nothing changed: the
binding is immutable, the object it names is not, as in Java and Python.

An element of an `Array` or `Map` is mutable **however the container was
bound**, because those stay reference types — `let ps = [...]` then
`ps[0].x = 2` is legal. That is the same wart noted under `mutating`
above: copies of a value type share any container it holds.

### A value type cannot contain itself by value

```
class Node { next: Node? }       // error as a value type
ref class Node { next: Node? }  // fine
class Node { kids: Array<Node> }  // also fine
```

An inline struct containing itself inline has no finite size, so this is
arithmetic rather than policy. An `Optional` field counts: `Node?` is a
tag plus an inline payload, not a pointer. A `ref class` field, or an
`Array`/`Map` of itself, breaks the cycle because a reference is one
pointer whatever it points at. The error prints the containment chain,
which matters in a program with thirty classes.

### `weak` and `unowned` need a reference type at both ends

Neither modifier may appear on a value type, and neither may point at
one. A `weak` reference exists to *not* keep its target alive, and an
inline struct has no reference count for anyone to hold or drop. See
[04-memory-model-arc.md](./04-memory-model-arc.md) for what they do.

## `for` binds its variable immutably

```
for i in 0..n {
    i = 9        // error
}
```

The variable is rebound on every iteration, so assigning to it is either
dead by the next iteration or a confused attempt to steer the loop. Rust,
Swift and Go's `range` all bind afresh per iteration.

This rule is **not** limited to value types, and that is deliberate: with
a mutable binding, `for p in ps { p.x = 1 }` would copy in the compiled
runtime and alias in the interpreter the moment `p`'s type is a value
type, and no other rule here would catch it — there is no method and no
explicit receiver to check. An immutable binding removes the question.

Everything else about loops is unchanged: read the variable freely,
declare a `var` inside the body for per-iteration state, and declare one
before the loop for state that carries across iterations.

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
