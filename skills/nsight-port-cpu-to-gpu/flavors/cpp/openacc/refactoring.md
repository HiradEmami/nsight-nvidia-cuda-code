# Refactoring addendum — C/C++ + OpenACC

Read [../refactoring.md](../refactoring.md) first. This file is only
the OpenACC-specific facts. `refactor-task` opens it when
`from_lang == to_lang` and `framework` is `openacc`.

## Extract so a compute region can replace it

Host threading regions (`#pragma omp parallel`, `std::thread`) that
wrap several calls should become a standalone function, so the
translated function can put its `#pragma acc parallel loop` where the
host threading was. Phase 4c never nests `#pragma acc` inside a host
OpenMP region.

## No OpenACC in Phase 2

Standard C++ only (standard C in a C project, whose
`config.json:source_dialect` is `c`). Do not add `#pragma acc`, `-acc` flags, or the
`USE_OPENACC` guard. Directives come in Phase 4c.

## Containers and members stay out of compute regions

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
`{function}_openacc`, and the host wrapper dispatches under
`config.json:include_guard` (default `USE_OPENACC`):

```cpp
#ifdef USE_OPENACC
  compute_interaction_openacc(grid.dx.data(), state.h.data(), du.data(),
                              grid.is, grid.ie, grid.js, grid.je, grid.nk);
#else
  compute_interaction(grid, state, du);
#endif
```

## Refactoring to Expose Parallelism

Use when a function is already callable but its loop nest exposes too
little independent parallelism for a good gang / vector mapping (see
"Mapping loop nests to gang / worker / vector" in
[patterns.md](patterns.md)). These transforms preserve behaviour: same
rules as any refactor, build and run verified before and after.

| Transform | When | Effect |
|-----------|------|--------|
| Loop interchange | the wide independent loop sits inside a dependent one, or the loop over the contiguous (last) index is not innermost | the wide independent loop goes outermost (gangs), the contiguous index innermost (`vector`) |
| Loop fission | a nest mixes an independent part with a dependent one | the independent part becomes a clean `parallel loop`; only the recurrence stays `seq` |
| Loop fusion | many tiny loops over the same index | one loop, more work per launch |
| Scalar privatization | a scalar written then read across iterations serializes the loop | declare it inside the loop body, so each iteration has its own |
| Rectangular bounds | triangular or data-dependent inner bounds block `collapse` | pad or hoist the bound so the loops collapse |

Prefer to find these during planning, so they become `refactor_tasks`
done before Phase 4c. If Phase 4c finds a nest that cannot be mapped
well as written, stop and raise a refactor task.
