# Stress programs

Whole programs, written the way someone would actually write them,
compiled natively and diffed byte-for-byte against `omni run`. Distinct
from `../benchmarks/`, which measures speed and allocation counts on
narrow workloads: these exist to find **correctness** bugs, and they
work because a real program reaches combinations that a focused test
never does.

```
cd interpreter
python3 -m omnilang.cli build stress/dsa.om -o /tmp/dsa
diff <(/tmp/dsa) <(python3 -m omnilang.cli run stress/dsa.om)
leaks --atExit -- /tmp/dsa
```

| Program | Covers |
|---|---|
| `dsa.om` | stack, queue, arena-backed linked list, bubble / merge / radix sort, binary and linear search, string building, 2000-element cross-check |
| `dsa_graphs.om` | `Map`-backed string set, adjacency-list graph with BFS/DFS, binary min-heap, quicksort, and the degenerate inputs that break sorts — empty, single, presorted, reversed, all-equal, negative |

## What they found

Six real bugs, in code that had already shipped and passed every test.
Each now has a regression test in `../tests/test_llvm_codegen.py`.

1. **`for x in [literal]` freed the array after one iteration.** The
   iterable was a `+1` temporary owned by the enclosing *statement*, and
   the first statement in the loop body drained that list. A
   use-after-free with no crash — the loop just stopped early, and a set
   built from six words ended up with one entry. Unreachable from the
   existing examples because every `for` in them iterates a variable or
   a range.

2. **An early `return` out of a `for` loop leaked its iterable.**
   Statement temporaries are released at the end of the statement that
   made them, which a `return` never reaches. The iterable is now
   scope-owned, so every exit path unwinds it.

3. **String ordering (`<`, `>`, `<=`, `>=`) was rejected by the type
   checker**, though both runtimes could already do it — the interpreter
   compares with Python's `<`, and the native backend's `strcmp` is
   three-way, so equality was already paying for ordering. Sorting an
   `Array<String>` is too ordinary a thing to want for that to stay a
   gap.

4. **Passing an owned value across a control edge was not treated as a
   move.** A `while` loop that reassigns an array from a call — radix
   sort's digit passes — looked to OmniIR's verifier like an unconsumed
   value. Crossing into an *owned* block argument transfers ownership,
   exactly as passing to a function that takes ownership does.

5. **SSA construction cached a stale value.** A recursive variable read
   could return a block argument that a *deeper* removal in the same
   recursion had already deleted as trivial. Found by an insertion sort:
   an inner `while` that reads the outer loop's counter without touching
   it.

6. **An `id()`-keyed forwarding table aliased freed objects.** The first
   fix for (5) keyed on `id(arg)`, and a removed block argument is
   unreferenced the moment it leaves its block — so its id was handed
   straight back to the next allocation and the table forwarded an
   unrelated value. Symptoms were nonsense type errors (`'push' doesn't
   support a Int`). Keyed by the object now, which is exact and keeps it
   alive.

## What they found next: M26b-2

When these programs were written, both still leaked, and every leaked
byte was a **String** — strings were the last unmanaged heap type, so
`_concat_strings` produced a buffer nothing freed. `render()` in
`dsa.om` alone accounted for 325 of them.

That was the argument for doing M26b-2 next, and it is now done (ADR
#32): both programs report **zero leaked bytes** on both lowering paths.
Verifying it turned up two more leaks these programs had been hiding —
iterating a `Map` leaked the key snapshot, and the AST tree walk still
had the early-`return`-out-of-a-`for` leak from finding (2) above.

The pattern is worth naming. Each of these programs found bugs, the fix
for those bugs found more, and none of it was reachable from a test
written against a feature. That is what a whole program buys.
