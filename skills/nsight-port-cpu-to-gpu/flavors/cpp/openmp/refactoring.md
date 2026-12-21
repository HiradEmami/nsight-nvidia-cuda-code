# Refactoring addendum — C/C++ + OpenMP offload

Read [../refactoring.md](../refactoring.md) first. This file is only
the OpenMP-offload-specific facts. `refactor-task` opens it when
`from_lang == to_lang` and `framework` is `openmp`.

## Host OpenMP vs `target`

A host threading region (`#pragma omp parallel`, `std::thread`) that
wraps several calls should become a standalone function, so the
translated function can put its `#pragma omp target teams distribute
parallel for` where the host threading was. Phase 4c launches every
target construct from host code outside any host `parallel` region.

A host `#pragma omp parallel for` on a single loop needs no refactor:
Phase 4c replaces it with the target construct in the translated copy,
and the original keeps it (see
[Host OpenMP already in the source](patterns.md#host-openmp-already-in-the-source)).

## No offload in Phase 2

Standard C++ only (standard C in a C project, whose
`config.json:source_dialect` is `c`), plus the host OpenMP directives the project already
has. Do not add `#pragma omp target`, `-mp=gpu` flags, or the
`USE_OPENMP` guard. Offload directives come in Phase 4c.

## Containers and members stay out of target regions

The translated function keeps the original's parameters and takes
`.data()`, sizes and members into locals before each region (see
[Containers and class members](patterns.md#containers-and-class-members)).
So a target that takes a `std::vector&` or a flat struct needs **no**
decoupling refactor. Refactor first only when that flattening is
impossible: containers of containers, objects with virtual methods,
data reached through more than one pointer hop, or a target that is a
class method (the language guide's "Extract from a Class Method").

## Decoupled GPU entry point

When flattening is impossible, the new flat-argument symbol is
`{function}_openmp`, and the host wrapper dispatches under
`config.json:include_guard` (default `USE_OPENMP`):

```cpp
#ifdef USE_OPENMP
  compute_interaction_openmp(grid.dx.data(), state.h.data(), du.data(),
                             grid.is, grid.ie, grid.js, grid.je, grid.nk);
#else
  compute_interaction(grid, state, du);
#endif
```

## Refactoring to Expose Parallelism

Use when a function is already callable but its loop nest exposes too
little independent parallelism for a good teams / threads mapping (see
"Mapping loop nests to teams and threads" in
[patterns.md](patterns.md)). These transforms preserve behaviour: same
rules as any refactor, build and run verified before and after.

| Transform | When | Effect |
|-----------|------|--------|
| Loop interchange | the wide independent loop sits inside a dependent one, or the loop over the contiguous (last) index is not innermost | the wide independent loop goes outermost (teams), the contiguous index innermost |
| Loop fission | a nest mixes an independent part with a dependent one | the independent part becomes a clean target loop; only the recurrence stays sequential |
| Loop fusion | many tiny loops over the same index | one loop, more work per launch |
| Scalar privatization | a scalar written then read across iterations serializes the loop | declare it inside the loop body, so each iteration has its own |
| Rectangular bounds | triangular or data-dependent inner bounds block `collapse` | pad or hoist the bound so the loops collapse |

Prefer to find these during planning, so they become `refactor_tasks`
done before Phase 4c. If Phase 4c finds a nest that cannot be mapped
well as written, stop and raise a refactor task.
