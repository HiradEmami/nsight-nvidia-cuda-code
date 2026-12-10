# Refactoring addendum — C++ standard parallelism

Read [../refactoring.md](../refactoring.md) first. This file is only
the standard-parallelism-specific facts. `refactor-task` opens it when
`from_lang == to_lang` and `framework` is `stdpar`.

## No GPU code in Phase 2

Standard C++ in the project's own standard only. Do not add parallel
algorithms with an execution policy, `-stdpar` flags, `-std=c++20`, or
the `USE_STDPAR` guard. Parallel algorithms come in Phase 4c, in the
`{parent}/stdpar/` files.

## Storage the GPU can reach

[The managed-mode rule](patterns.md#the-managed-mode-rule) needs every
array a translated function touches to be heap data allocated in
project code. A Phase 2 task moves storage there when the
`allocations:` line found it elsewhere:

| Found | Refactor |
|---|---|
| a stack array or `std::array` passed to the target | a `std::vector` of the same size, passed by `.data()` |
| a global or `static` array | a `std::vector` owned by the caller (or a heap allocation made once at start-up), passed as a parameter |
| a buffer allocated by an external library | not a refactor: tell the user (it stays ordinary host memory) |

The behaviour stays the same; build and run are verified before and
after, as for any refactor.

## Containers and members stay out of lambdas

The translated function keeps the original's parameters and takes
`.data()`, sizes and members into locals before each algorithm call
(see [Lambda rules](patterns.md#lambda-rules)). So a target that takes
a `std::vector&` or a flat struct needs **no** decoupling refactor.
Refactor first only when that flattening is impossible: containers of
containers, objects with virtual methods, data reached through more
than one pointer hop, or a target that is a class method (the language
guide's "Extract from a Class Method").

## Decoupled GPU entry point

When flattening is impossible, the new flat-argument symbol is
`{function}_stdpar`, and the host wrapper dispatches under
`config.json:include_guard` (default `USE_STDPAR`):

```cpp
#ifdef USE_STDPAR
  compute_interaction_stdpar(grid.dx.data(), state.h.data(), du.data(),
                             grid.is, grid.ie, grid.js, grid.je, grid.nk);
#else
  compute_interaction(grid, state, du);
#endif
```

## Refactoring to Expose Parallelism

Use when a loop matches one of
[Loops this pack does not translate](patterns.md#loops-this-pack-does-not-translate),
or exposes too little independent work for one algorithm call. These
transforms preserve behaviour: same rules as any refactor, build and
run verified before and after.

| Transform | When | Effect |
|-----------|------|--------|
| Loop interchange | the wide independent loop sits inside a dependent one | the wide independent loop goes outermost, where the algorithm iterates |
| Loop fission | a nest mixes an independent part with a dependent one | the independent part becomes one algorithm call; only the recurrence stays sequential |
| Double buffering | an in-place stencil reads neighbours of the array it writes | the loop reads one array and writes a second one; the caller swaps the two after each call |
| Loop fusion | many tiny loops over the same index | one call, more work per launch |
| Scalar privatization | a scalar written then read across iterations serializes the loop | declare it inside the loop body, so each iteration has its own |
| Rectangular bounds | triangular or data-dependent inner bounds block one flat index | pad or hoist the bound so the box flattens |

Prefer to find these during planning, so they become `refactor_tasks`
done before Phase 4c. If Phase 4c finds a loop it cannot write as an
algorithm, stop and raise a refactor task.
