"""The OmniIR instruction set.

One table, not one class per opcode. The table is the single place that
knows an instruction's arity, whether it terminates a block, whether it
can be deleted when its result is unused, and — the part that matters
most for Phase D — what it does to the reference counts of its operands.

Keeping that in a table is a deliberate bet about where this code is
going. D3 (RC elision), D4 (escape analysis), D5 (cycle collection), D9
(layout and bounds-check elimination) each add instructions and each add
a pass. With a class per opcode, every new instruction means a new branch
in the printer, the verifier, and every pass that walks instructions.
With a table, a pass asks the table and keeps working.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .core import Ownership, VoidType, is_managed

if TYPE_CHECKING:  # pragma: no cover
    from .core import Inst


@dataclass(frozen=True)
class OpcodeInfo:
    """What the compiler knows about one instruction."""

    name: str

    #: How many value operands, or None for variadic.
    arity: int | None = 0

    #: Ends its block. Nothing may follow it.
    terminator: bool = False

    #: Observably does something beyond producing its result — writes
    #: memory, performs I/O, can panic. An instruction *without* effects
    #: and without uses is dead and may be deleted; one with effects may
    #: not be, however unused its result.
    effects: bool = False

    #: How the result is owned.
    #:   "natural"  — +1 if the result type is managed (a fresh object)
    #:   "borrowed" — +0, aliasing memory some other value owns
    #:   "void"     — no result
    ownership: str = "void"

    #: Operand indices whose +1 this instruction takes over. After a
    #: consuming instruction the operand must not be dropped again —
    #: that is a double-free, and the verifier says so.
    consumes: tuple[int, ...] = ()

    #: Consumes every operand. For the variadic instructions where that
    #: is the rule — `class_new` takes ownership of each field
    #: initializer — since a fixed index tuple cannot express it.
    consumes_all: bool = False

    #: Operand indices this instruction consumes by **releasing** the +1
    #: rather than by storing it somewhere that outlives the
    #: instruction. `class_new` consumes a field initializer and the
    #: object keeps it; `drop` and `weak_store` consume and let go, so
    #: the object can die right there.
    #:
    #: The distinction exists because D3's ownership forwarding moves a
    #: consumption *earlier*, and that is only unobservable when the
    #: consumer keeps what it takes. A `weak` reference observes an
    #: object's liveness without naming it as an operand, so forwarding
    #: into a releasing consumer turns a live weak read into `none` —
    #: which is what `examples/13` reported the first time this pass ran.
    #: See `opt.py`.
    releases: tuple[int, ...] = ()

    #: Operand indices this instruction only **reads through**: the
    #: value does not become reachable from anywhere that outlives the
    #: instruction. `field_load`'s object is read; `field_store`'s
    #: *value* is not — it is stored, and whoever holds the object can
    #: reach it afterwards.
    #:
    #: Every position not listed here is assumed to capture, because the
    #: conservative answer is the safe one: D4 promotes an object to the
    #: stack on the strength of this field, and a wrongly-permissive
    #: entry is a use-after-return rather than a missed optimisation.
    #: Note that it is independent of `consumes` — `drop` consumes its
    #: operand and captures nothing.
    reads_only: tuple[int, ...] = ()

    #: Operand indices whose object may have its backing store
    #: **reallocated** by this instruction. Distinct from `reads_only`,
    #: which is about the handle: `array_push` does not capture the array
    #: it is given, but it may `realloc` the array's data buffer, and a
    #: `realloc` of a frame-allocated buffer corrupts the heap.
    #:
    #: This is the field that keeps D4's array promotion to the case
    #: every production compiler restricts it to — a *fixed-size* array.
    #: Go's own escape analysis stack-allocates a slice's backing store
    #: only when the size is a compile-time constant, and moves it to the
    #: heap the moment it is not.
    reallocates: tuple[int, ...] = ()

    #: Operand indices that must be an lvalue-ish reference (a GlobalRef
    #: or FuncRef) rather than an ordinary SSA value.
    symbolic: tuple[int, ...] = ()

    #: Attribute keys this opcode requires.
    attrs: tuple[str, ...] = ()


def _op(name: str, **kwargs) -> OpcodeInfo:
    return OpcodeInfo(name, **kwargs)


#: Every instruction OmniIR understands, keyed by opcode name.
OPCODES: dict[str, OpcodeInfo] = {
    info.name: info
    for info in (
        # -- integer and float arithmetic --------------------------------
        # **Every** Int arithmetic opcode carries effects, because every
        # one of them can panic: a zero divisor, and — since M39 — a
        # result that does not fit in 64 bits. The result being unused
        # does not make the operation removable.
        _op("iadd", arity=2, ownership="natural", effects=True),
        _op("isub", arity=2, ownership="natural", effects=True),
        _op("imul", arity=2, ownership="natural", effects=True),
        _op("idiv", arity=2, ownership="natural", effects=True),
        _op("imod", arity=2, ownership="natural", effects=True),
        _op("ineg", arity=1, ownership="natural", effects=True),
        _op("fadd", arity=2, ownership="natural"),
        _op("fsub", arity=2, ownership="natural"),
        _op("fmul", arity=2, ownership="natural"),
        _op("fdiv", arity=2, ownership="natural"),
        # IEEE remainder, truncating like C's `fmod`: the sign follows
        # the dividend, as Int `%` already does. No effects — unlike
        # `idiv`, a Float division by zero is an infinity, not a panic.
        _op("frem", arity=2, ownership="natural"),
        _op("fneg", arity=1, ownership="natural"),
        _op("not", arity=1, ownership="natural"),
        # -- M41: bitwise -------------------------------------------------
        # The only integer operations in Omni with **no** check and so no
        # `effects`: `&`, `|`, `^` and `~` on a fixed-width value cannot
        # produce a result that does not fit, because every bit pattern
        # of that width is a value of that type. That is what makes them
        # a single instruction where `iadd` is an instruction plus a
        # flag test — and it is the reason bit manipulation belongs on
        # the integer types rather than behind a checked abstraction.
        # Modular `+`/`-`/`*`, for hashes, PRNGs and checksums — the
        # code where wrapping *is* the definition rather than an
        # overflow. No effects, for the same reason the bitwise ops have
        # none: every result of that width is a value of that type.
        _op("wadd", arity=2, ownership="natural"),
        _op("wsub", arity=2, ownership="natural"),
        _op("wmul", arity=2, ownership="natural"),
        _op("band", arity=2, ownership="natural"),
        _op("bor", arity=2, ownership="natural"),
        _op("bxor", arity=2, ownership="natural"),
        _op("bnot", arity=1, ownership="natural"),
        # The shifts *can* fail — a negative count has no meaning — so
        # they carry effects. A count at or past the width is not a
        # failure: it is defined to move every bit out. See ADR #54.
        _op("shl", arity=2, ownership="natural", effects=True),
        _op("shr", arity=2, ownership="natural", effects=True),
        # `pred` is one of ==, !=, <, <=, >, >=. Signedness comes from the
        # operand type, not from the predicate.
        _op("icmp", arity=2, ownership="natural", attrs=("pred",)),
        # Structural `==` for every composite: class instances, enums
        # (so `Option` and `Result` too), Arrays and Maps.
        #
        # **One opcode, not one per shape.** The operands carry their
        # OmniIR type, so the backend derives the comparison from the
        # type it is handed and recurses on the type's own components.
        # The alternative -- which this replaced -- encoded the type in
        # a synthetic symbol name (`Point.__eq__`) that the backend
        # parsed back out of the string, and could therefore only ever
        # name the one shape someone had thought to spell. Four of the
        # five remaining `==` gaps were simply shapes nobody had spelled.
        #
        # Reads both operands and owns neither: equality is a question,
        # not a transfer.
        _op("value_eq", arity=2, ownership="natural"),
        # M46 — the clocks. `now_ns` and `monotonic_ns` take nothing and
        # answer an `Int`; `sleep_ns` takes one and answers nothing.
        # None of the three owns anything: a clock reading is a number.
        _op("now_ns", arity=0, ownership="natural"),
        _op("monotonic_ns", arity=0, ownership="natural"),
        _op("sleep_ns", arity=1, ownership="void"),
        # M47 — the process and its environment. Each hands back a fresh
        # +1 value (a String, an Option, a Result, a Map) except `pid`,
        # which is a number, so the ownership is the ordinary "natural"
        # one and the lowering registers the temporary.
        _op("getenv", arity=1, ownership="natural"),
        _op("setenv", arity=2, ownership="natural"),
        _op("unsetenv", arity=1, ownership="natural"),
        _op("environ", arity=0, ownership="natural"),
        _op("cwd", arity=0, ownership="natural"),
        _op("chdir", arity=1, ownership="natural"),
        _op("remove_file", arity=1, ownership="natural"),
        _op("rmdir", arity=1, ownership="natural"),
        _op("rename", arity=2, ownership="natural"),
        _op("pid", arity=0, ownership="natural"),
        # M48 — a fresh +1 `Result<Array<Int>, String>`.
        _op("random_bytes", arity=1, ownership="natural"),
        _op("fcmp", arity=2, ownership="natural", attrs=("pred",)),
        # -- numeric conversions -----------------------------------------
        # `cond ? a : b` on scalars. Branchless, and the reason `min` and
        # `max` are worth being builtins rather than Omni source. Values
        # only — a `select` over managed operands would have to consume
        # both arms and release the one not taken, which is a `cond_br`
        # with block arguments, not this.
        _op("select", arity=3, ownership="natural"),
        # -- numbers (M34) ---------------------------------------------------
        # Each of these is a single LLVM intrinsic or two instructions.
        # `effects` marks the ones that can **panic**: `iabs` on INT_MIN
        # has no representable answer, and narrowing a Float that does not
        # fit an Int would otherwise produce `fptosi`'s poison.
        _op("iabs", arity=1, ownership="natural", effects=True),
        _op("fabs", arity=1, ownership="natural"),
        _op("fsqrt", arity=1, ownership="natural"),
        _op("fpow", arity=2, ownership="natural"),
        # IEEE 754-2019 `minimum`/`maximum`, not 754-2008 `minNum`. The
        # older pair is two instructions cheaper and is what C's `fmin`
        # and Rust's `f64::min` use, but it leaves `min(-0.0, 0.0)`
        # **unspecified** — LLVM's `minnum` may return either operand —
        # and an unspecified answer is one the two runtimes are free to
        # disagree about. See docs/decisions.md ADR #45.
        _op("fmin", arity=2, ownership="natural"),
        _op("fmax", arity=2, ownership="natural"),
        # `mode` is floor/ceil/round — one opcode because all three are
        # "round the Float this way, then narrow to Int with the same
        # range check".
        _op("f_to_int", arity=1, ownership="natural", effects=True, attrs=("mode",)),
        _op("sitofp", arity=1, ownership="natural"),
        _op("trunc", arity=1, ownership="natural"),
        _op("sext", arity=1, ownership="natural"),
        _op("zext", arity=1, ownership="natural"),
        # -- reference counting ------------------------------------------
        # The two instructions this whole milestone exists to make
        # visible.
        #
        # `dup` *produces* a value rather than just bumping a count, the
        # way OSSA's `copy_value` does. That is what makes ownership a
        # property of an SSA value instead of a property of the counter
        # behind it: `%b = dup %a` says the function now holds two
        # references, one borrowed and one owned, and each has a name the
        # verifier can follow. A void `dup` could not express turning a
        # borrowed value into an owned one at all.
        #
        # It has no effects on purpose. An unused `dup` is dead and may
        # simply be deleted, which is the most basic form of the elision
        # D3 exists to do. `drop` does have effects — it can run a
        # destructor, which is arbitrary observable code — so removing
        # one is never plain dead-code elimination but a deliberate
        # ownership argument.
        _op("dup", arity=1, ownership="natural"),
        _op("drop", arity=1, effects=True, consumes=(0,), releases=(0,), reads_only=(0,)),
        # -- objects ------------------------------------------------------
        # Variadic: one operand per field, in layout order. Each is
        # consumed, because the new object's field becomes the owner.
        _op(
            "class_new",
            arity=None,
            ownership="natural",
            effects=True,
            consumes_all=True,
            attrs=("class",),
        ),
        _op("field_load", arity=1, ownership="borrowed", reads_only=(0,), attrs=("field",)),
        # -- weak / unowned fields (M30) ----------------------------------
        # A `weak`/`unowned` field holds a *non-owning* reference: it stores
        # a raw pointer to its target and bumps the target's weak count, not
        # its strong one, so the target's death is not deferred by the
        # field's existence. `weak_store` **consumes** the value it is given
        # (an `Option<T>` for a weak field, a `T` for unowned): it takes the
        # target out, weak-retains it, and drops the strong reference the
        # value carried, so the field ends up holding the target weakly.
        _op(
            "weak_store",
            arity=2,
            effects=True,
            consumes=(1,),
            releases=(1,),
            reads_only=(0,),
            attrs=("field", "kind"),
        ),
        # A weak read is `strong == 0 ? none : Some(retain(p))`; an unowned
        # read panics where a weak read is `none`. Ownership natural — the
        # result (a fresh `Option<T>`, or a retained `T`) is a +1 the reader
        # owns. `kind` is "weak" or "unowned"; the result type says which.
        _op(
            "weak_load",
            arity=1,
            ownership="natural",
            effects=True,
            reads_only=(0,),
            attrs=("field", "kind"),
        ),
        # -- sum types (M29) -----------------------------------------------
        # An enum value is a heap object with the same ARC discipline as a
        # class instance: `enum_new` consumes each payload operand because
        # the constructed value becomes their owner, and a `drop` runs a
        # destructor that switches on the tag.
        #
        # Deliberately *not* a second lifetime discipline. Rust makes an
        # enum an unboxed tagged union living in a register or on the
        # stack; here it is a counted heap object exactly like every
        # other Omni aggregate, so `is_managed`, the cleanup stack, the
        # verifier and the leak oracle all apply unchanged. D4 (partial
        # escape analysis + scalar replacement) is the milestone that
        # makes a non-escaping one cost nothing, and it does that for
        # classes and enums with one mechanism rather than two.
        _op(
            "enum_new",
            arity=None,
            ownership="natural",
            effects=True,
            consumes_all=True,
            attrs=("enum", "variant"),
        ),
        #: The discriminant, at a fixed offset every variant shares — the
        #: one thing that can be read without knowing which variant it is.
        _op("enum_tag", arity=1, ownership="natural", attrs=("enum",)),
        #: A payload field, valid only where the tag has been proved.
        #: Borrowed, like `field_load`: reading does not transfer the +1.
        _op(
            "enum_payload",
            arity=1,
            ownership="borrowed",
            attrs=("enum", "variant", "index"),
        ),
        # A *store into a slot* borrows. It does not consume, because the
        # slot takes its own reference and releases whatever it displaced
        # — retaining the new value before releasing the old one, so that
        # `p.x = p.x` cannot free the value between the two.
        #
        # This is a calling convention, not a philosophical position, and
        # it is the one the runtime already implements. `class_new` and
        # `array_init` are the exceptions and they consume, because they
        # *initialize*: there is no previous occupant to release and no
        # reason to pay for a retain the caller already paid for.
        _op("field_store", arity=2, effects=True, reads_only=(0,), attrs=("field",)),
        # -- module-level slots -------------------------------------------
        _op("global_load", arity=1, ownership="borrowed", symbolic=(0,)),
        _op("global_store", arity=2, effects=True, symbolic=(0,)),
        # -- arrays --------------------------------------------------------
        # `array_get` borrows: reading an element does not transfer its
        # +1, matching the convention M26b settled on (loads are +0).
        # Takes a length, and leaves those elements *uninitialized* for
        # `array_init` to fill. That is what makes an array literal one
        # allocation plus N stores rather than N pushes, each with its
        # own growth and bounds check.
        _op("array_new", arity=None, ownership="natural", effects=True, attrs=("element",)),
        # The unchecked companion to `array_set`, valid only for indices
        # `array_new` just reserved. Not a safety hole: the index is a
        # literal below a length the same instruction chose. D9 would
        # eventually derive this from `array_set` via ABCD, but there is
        # no reason to regress today's code and wait.
        _op("array_init", arity=3, effects=True, consumes=(2,), reads_only=(0,)),  # initializes: consumes
        _op("array_push", arity=2, effects=True, reads_only=(0,), reallocates=(0,)),
        _op("array_get", arity=2, ownership="borrowed", effects=True, reads_only=(0,)),
        # The unchecked read, for an index already known to be in range.
        # Emitted for a `for x in someArray` element, where the loop's
        # own condition established `index < len` on the line above; a
        # check there would re-prove what the branch just proved.
        # `array_init` is its write-side counterpart. Neither is a safety
        # hole, and D9's ABCD is what will let ordinary `array_get`s be
        # rewritten into these wherever the same proof holds.
        _op("array_at", arity=2, ownership="borrowed", reads_only=(0,)),
        _op("array_set", arity=3, effects=True, reads_only=(0,)),
        _op("array_len", arity=1, ownership="natural", reads_only=(0,)),
        _op("array_pop", arity=1, ownership="natural", effects=True, reads_only=(0,)),
        _op("array_contains", arity=2, ownership="natural", reads_only=(0,)),
        # -- maps -----------------------------------------------------------
        _op("map_new", arity=0, ownership="natural", effects=True, attrs=("key", "value")),
        _op("map_set", arity=3, effects=True),
        _op("map_get", arity=2, ownership="borrowed", effects=True),
        _op("map_has", arity=2, ownership="natural"),
        _op("map_remove", arity=2, effects=True),
        _op("map_keys", arity=1, ownership="natural", effects=True),
        _op("map_values", arity=1, ownership="natural", effects=True),
        _op("map_len", arity=1, ownership="natural"),
        # In place, like `push` and `map_remove`, so they mutate rather
        # than produce. `array_sort` carries the element ordering to use;
        # `array_reverse` is a permutation and needs none.
        _op("array_sort", arity=1, effects=True, reads_only=(0,), attrs=("order",)),
        # `sort_with(arr, less)` — in place, like `array_sort`, plus the
        # comparator. A **stable** merge sort rather than the introsort
        # `array_sort` uses: with a comparator two elements can compare
        # equal while differing, so the order of those becomes
        # observable and the two runtimes have to agree about it. See
        # `llvm_runtime.array_sort_with`.
        _op("array_sort_with", arity=2, effects=True, reads_only=(0, 1)),
        _op("array_reverse", arity=1, effects=True, reads_only=(0,)),
        # -- strings ---------------------------------------------------------
        # Managed since M26b-2, so the ones that produce a String
        # produce an owned one. `str_concat` has no effects: an unused
        # concatenation is dead and may simply be deleted, which is the
        # only reason building a string in a loop is ever cheap.
        _op("str_concat", arity=2, ownership="natural"),
        # **`acc = acc + piece`, which is how a string is actually
        # built.** Same result as `str_concat`, but it *consumes* the
        # accumulator: the caller has already decided that the `+1` in
        # the variable is going away, so handing it over lets the
        # runtime append into that buffer when nothing else references
        # it. That turns building `n` bytes from O(n²) copying into
        # amortised O(n) — see `llvm_runtime.string_append`.
        #
        # `releases=(0,)` because one of its two paths lets the operand
        # die right there (the reallocating one). The in-place path keeps
        # what it takes, but an opcode has one declaration and the
        # conservative half is the correct one to declare: it only stops
        # D3 from forwarding a consumption across it.
        _op(
            "str_append",
            arity=2,
            ownership="natural",
            consumes=(0,),
            releases=(0,),
        ),
        # Content comparison, never a pointer compare, which would
        # silently answer a different question. `pred` is any of the six
        # relational operators: `strcmp` already returns a three-way
        # result, so ordering costs exactly what equality costs.
        _op("str_cmp", arity=2, ownership="natural", attrs=("pred",)),
        _op("str_len", arity=1, ownership="natural"),
        # Substring search, for `needle in haystack` — the one case where
        # `in` does not mean element-wise membership.
        _op("str_contains", arity=2, ownership="natural"),
        # Bounds-checked, so it can panic.
        _op("str_index", arity=2, ownership="natural", effects=True),
        _op("to_str", arity=1, ownership="natural"),
        # -- the String library (M33) ----------------------------------------
        #
        # Every one of these is pure: a String is immutable, so a result
        # depends on nothing but its operands and an unused one is dead
        # code. `effects=True` appears on exactly the four that can
        # **panic** — deleting those would delete a diagnostic, which is
        # observable behaviour — and nowhere else. That distinction is
        # what lets a `trim` or an `upper` hoisted out of a loop by a
        # later pass simply disappear when nothing reads it.
        #
        # One opcode per operation, matching `str_concat`/`str_len`
        # above, except where a single runtime helper covers a family:
        # `str_trim` carries which end(s) to cut and `str_case` carries
        # the direction, because three and two names respectively would
        # be three and two spellings of one loop.
        _op("str_split", arity=2, ownership="natural", effects=True),
        _op("str_join", arity=2, ownership="natural"),
        _op("str_trim", arity=1, ownership="natural", attrs=("side",)),
        _op("str_case", arity=1, ownership="natural", attrs=("case",)),
        _op("str_replace", arity=3, ownership="natural", effects=True),
        _op("str_repeat", arity=2, ownership="natural", effects=True),
        # The byte offset of the first occurrence, or **-1**. The
        # sentinel never reaches a program: `ir/lower.py` turns it into
        # the `Option` spec/09 promises, in the one place that knows the
        # enum layout. Keeping it out of the runtime means the helper is
        # a `strstr` and a pointer subtraction rather than an allocation.
        _op("str_find", arity=2, ownership="natural"),
        _op("str_starts_with", arity=2, ownership="natural"),
        _op("str_ends_with", arity=2, ownership="natural"),
        # Bounds-checked like `str_index`, so it can panic.
        _op("str_substring", arity=3, ownership="natural", effects=True),
        _op("str_chars", arity=1, ownership="natural"),
        # Parsing is split into "does it parse?" and "what is it?" so
        # that neither needs a sentinel and neither allocates. The
        # lowering branches on the first and only evaluates the second on
        # the path where it is meaningful, so a string that fails to
        # parse is scanned exactly once.
        _op("str_is_int", arity=1, ownership="natural"),
        _op("str_to_int", arity=1, ownership="natural"),
        _op("str_is_float", arity=1, ownership="natural"),
        _op("str_to_float", arity=1, ownership="natural"),
        # -- closures (M35) ----------------------------------------------------
        # A function value is a managed heap box — `{ i8* code, ...captures }`
        # — carrying the same ARC header, destructor and leak accounting as
        # every other Omni aggregate, rather than a second `{ code, env }`
        # value kind. A closure that captures nothing is still a box, so the
        # calling convention (`code(self, args...)`) never needs revisiting,
        # which is exactly the property ADR #47 chose the representation for.
        #
        # `make_closure` initializes, so it *consumes* each capture the way
        # `class_new` and `enum_new` do — the box becomes their owner. The
        # impl symbol is an attr, not a symbolic operand, because it names a
        # function whose address is taken, never one that is called here.
        _op(
            "make_closure",
            arity=None,
            ownership="natural",
            effects=True,
            consumes_all=True,
            attrs=("closure",),
        ),
        # A capture read, valid inside the closure's own impl body. Borrowed
        # like `field_load`/`enum_payload`: the box still owns the +1.
        _op("closure_capture", arity=1, ownership="borrowed", attrs=("closure", "index")),
        # -- M38: the dynamic box ----------------------------------------
        # `Any` is one heap box — `{ i32 tag, i64 payload }` behind the
        # standard ARC header — and these two are its whole interface.
        # `any_box` takes a concrete value to `Any`; the tag is an attr
        # because it is a *static* fact (the checker knows the operand's
        # type), not something recomputed at runtime.
        _op("any_box", arity=1, ownership="natural", attrs=("tag",)),
        # And back: the tag is compared against the one the target type
        # demands, and a mismatch panics. Checked, not trusted — Omni has
        # no `unsafe` and an unchecked unbox is exactly the hole `Any`
        # would otherwise open in an otherwise statically typed language.
        # `effects` because it can panic. See ADR #52.
        _op("any_unbox", arity=1, ownership="natural", effects=True, attrs=("tag",)),
        # -- M38: file I/O -----------------------------------------------
        # `read_file(path)` -> `Result<String, String>` and
        # `write_file(path, contents)` -> `Result<None, String>`. The
        # Result is built by the emitter rather than by a runtime helper
        # returning one: the enum layout is a backend fact, and a helper
        # that constructed one would be the second place that knows it.
        _op("read_file", arity=1, ownership="natural", effects=True),
        # Standard input. `effects=True` and that is not bookkeeping: a
        # read *consumes* input, so two calls are not interchangeable
        # and an unused one may not be deleted. `read_line` builds
        # `Option<String>`; `read_all` yields a String.
        # Bytes and numbers, in both directions. An Omni String is a
        # byte array, and until these there was no conversion either
        # way — so UTF-8 encoding, hex, base64 and hashing were not
        # writable in Omni at all. `byte_at` can panic (an index
        # check), so it carries effects; `from_byte` returns an
        # interned String, which is why its ownership is natural.
        # M44 — the rest of the filesystem. `exists`/`is_dir` answer a
        # question and produce a Bool; the other four can fail and carry
        # a `Result`. All have effects: the filesystem can change
        # between two calls, so neither is redundant with the other and
        # an unused one may not be deleted.
        _op("exists", arity=1, effects=True),
        _op("is_dir", arity=1, effects=True),
        _op("file_size", arity=1, ownership="natural", effects=True),
        _op("mkdir", arity=1, ownership="natural", effects=True),
        _op("append_file", arity=2, ownership="natural", effects=True),
        _op("list_dir", arity=1, ownership="natural", effects=True),
        _op("byte_at", arity=2, effects=True),
        _op("from_byte", arity=1, ownership="natural", effects=True),
        _op("read_line", arity=0, ownership="natural", effects=True),
        _op("read_all", arity=0, ownership="natural", effects=True),
        # The program's own arguments, as a fresh `Array<String>`. Zero
        # operands: `main`'s `argc`/`argv` are a property of the process,
        # not a value any Omni function was passed.
        _op("args", arity=0, ownership="natural"),
        _op("write_file", arity=2, ownership="natural", effects=True),
        # -- calls -------------------------------------------------------------
        # Operand 0 is the callee; the rest are arguments, passed
        # borrowed. A callee that keeps an argument dups it itself.
        _op("call", arity=None, ownership="natural", effects=True, symbolic=(0,)),
        # An indirect call through a closure value (operand 0), the rest its
        # arguments. Unlike `call`, operand 0 is an ordinary SSA value, not a
        # symbolic FuncRef — the code pointer is read out of the box at the
        # call site. The box itself is passed borrowed (dropping it stays the
        # holder's job); arguments are borrowed like any other call's.
        _op("closure_call", arity=None, ownership="natural", effects=True),
        # -- tasks (M28c) --------------------------------------------------------
        # `spawn` has `call`'s operand shape — callee then arguments —
        # because the difference is what happens to the handle, not how
        # the arguments get there. Its result is a fresh `Task<T>`, so
        # "natural" ownership gives it the +1 every other heap object
        # gets, and dropping it destroys the coroutine.
        _op("spawn", arity=None, ownership="natural", effects=True, symbolic=(0,)),
        # `await` borrows the task (dropping it stays the caller's job)
        # and produces the task's value at +1 when that value is managed.
        #
        # **It suspends**, which no other instruction does: control
        # leaves the function here and comes back later, having run
        # arbitrary other code in between. That is invisible in the
        # operand shape and is the thing to remember when a Phase D
        # analysis starts trusting that a straight-line block is
        # straight-line.
        _op("await", arity=1, ownership="natural", effects=True),
        _op("print", arity=None, effects=True, attrs=("newline",)),
        # -- terminators ---------------------------------------------------------
        # `targets` holds the blocks control may reach; the verifier and
        # every CFG walk read it rather than pattern-matching on opcode.
        _op("br", arity=None, terminator=True, attrs=("targets",)),
        _op("cond_br", arity=None, terminator=True, attrs=("targets", "then_argc")),
        # `match` on a discriminant. `targets[0]` is the default arm and
        # `targets[1:]` line up with `cases`.
        #
        # A real multi-way branch rather than a chain of `cond_br`s,
        # because LLVM turns a `switch` into a jump table or a binary
        # search and turns a compare chain into a compare chain — at O0,
        # which is where this compiler runs (ADR #37), nothing rewrites
        # it later. **Its edges carry no block arguments**: a match arm
        # reads its payload out of the subject, which it already has, so
        # there is nothing for an edge to carry and the per-target
        # argument lists a general `switch` would need never arise.
        _op("switch", arity=None, terminator=True, attrs=("targets", "cases")),
        _op("ret", arity=None, terminator=True, consumes=(0,)),
        # `exit` and `panic` never return, so they terminate a block just
        # as `ret` does — which is what lets the verifier insist every
        # block ends in a terminator without special-casing them.
        _op("exit", arity=1, terminator=True, effects=True),
        # Consumes its message for the same reason `ret` consumes its
        # value: the +1 goes in and does not come back, so nothing
        # downstream owes a `drop` for it. Saying so here rather than
        # leaving the message unclaimed is what keeps the ownership check
        # honest — a message built by `str_concat` is a real allocation,
        # and a rule that ignored it would have to ignore every other
        # operand of a terminator too.
        _op("panic", arity=1, terminator=True, effects=True, consumes=(0,), releases=(0,)),
        _op("unreachable", arity=0, terminator=True),
    )
}


def result_ownership(inst: "Inst") -> Ownership:
    """What the holder of `inst`'s result owes.

    Read off the opcode table rather than guessed from the type: an
    `array_get` and a `class_new` can both produce a `Point`, but only
    one of them produced a *fresh* one.
    """
    info = OPCODES[inst.op]
    if info.ownership == "void" or isinstance(inst.type, VoidType):
        return Ownership.TRIVIAL
    if not is_managed(inst.type):
        return Ownership.TRIVIAL
    # D4 — a stack-promoted object with nothing managed inside it owes
    # nothing and is owed nothing: its storage belongs to the frame and
    # its destructor has no work, so there is no count for anyone to
    # read. Saying so here is what lets the verifier accept the absence
    # of a `drop` rather than report it as a leak, and it is the same
    # move `Const` makes for an immortal string literal.
    if inst.attrs.get("stack") and inst.attrs.get("inert"):
        return Ownership.TRIVIAL
    if info.ownership == "borrowed":
        return Ownership.BORROWED
    return Ownership.OWNED


def branch_destination(inst: "Inst", index: int):
    """For an operand of a `br`/`cond_br`, the block argument it is
    passed to — or None for a `cond_br`'s condition, which goes nowhere.

    The one place that knows how a terminator's operands map onto the
    edges' argument lists, other than the builder that assembles them.
    """
    targets = inst.attrs.get("targets", ())
    if inst.op == "switch":
        return None  # a switch's edges carry nothing; only the tag is an operand
    if inst.op == "br":
        target, arg_index = targets[0], index
    elif inst.op == "cond_br":
        if index == 0:
            return None  # the condition itself
        then_argc = inst.attrs["then_argc"]
        offset = index - 1
        if offset < then_argc:
            target, arg_index = targets[0], offset
        else:
            target, arg_index = targets[1], offset - then_argc
    else:
        return None
    if arg_index >= len(target.args):
        return None
    return target.args[arg_index]


def consumes_operand(inst: "Inst", index: int) -> bool:
    """Whether `inst` takes over the +1 of operand `index`.

    Two cases the table alone cannot answer:

    `ret` is variadic (`ret` with no value, or with one), so index 0 is
    only consumed when there is an operand to consume.

    **A branch consumes what it passes to an owned block argument.**
    Crossing a control edge into an owned parameter is a move: the
    argument becomes the new owner, and the value must not be dropped
    again on that path. This is the block-argument equivalent of passing
    an owned value to a function that takes ownership, and missing it
    made every loop-carried object look like a leak — which is how it was
    found, on a `while` loop that reassigns an array from a call.
    """
    info = OPCODES[inst.op]
    if index >= len(inst.operands):
        return False
    if info.terminator and inst.op in ("br", "cond_br"):
        destination = branch_destination(inst, index)
        return destination is not None and destination.ownership is Ownership.OWNED
    return info.consumes_all or index in info.consumes


def releases_operand(inst: "Inst", index: int) -> bool:
    """Whether `inst` consumes operand `index` by releasing it.

    True for `drop`, `weak_store`'s value, and `panic`'s message. False
    for every consumer that stores the +1 into something outliving the
    instruction — a field, a payload, the caller's frame, a block
    argument.
    """
    info = OPCODES[inst.op]
    return index < len(inst.operands) and index in info.releases


def reads_only_operand(inst: "Inst", index: int) -> bool:
    """Whether `inst` merely reads through operand `index`, leaving the
    value unreachable from anywhere once the instruction is done.

    False by default, including for every opcode that has not been
    classified. That is the point: D4's stack promotion is sound only
    while this answers "no" for anything that might store the value, and
    a new opcode is unclassified until someone looks at it.
    """
    info = OPCODES[inst.op]
    return index < len(inst.operands) and index in info.reads_only


def reallocates_operand(inst: "Inst", index: int) -> bool:
    """Whether `inst` may reallocate the backing store of operand
    `index`. True only for `array_push`, which is the only instruction
    that can grow an array.

    A promoted array's data buffer lives in the frame, and `realloc` on
    a frame pointer corrupts the heap, so this is checked separately from
    whether the handle escapes — `array_push` does not capture the array
    it is handed.
    """
    info = OPCODES[inst.op]
    return index < len(inst.operands) and index in info.reallocates
