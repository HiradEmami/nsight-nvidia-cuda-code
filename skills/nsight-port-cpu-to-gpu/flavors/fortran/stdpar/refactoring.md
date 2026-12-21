# Refactoring addendum — Fortran do concurrent

Read [../refactoring.md](../refactoring.md) first. This file is only
the `do concurrent`-specific facts. `refactor-task` opens it when
`from_lang == to_lang` and `framework` is `stdpar`.

## No GPU code in Phase 2

Standard Fortran in the project's own dialect only. Do not add `do
concurrent` loops, `!$acc` lines, `-stdpar` flags, or the `USE_STDPAR`
guard. `do concurrent` comes in Phase 4c, in the `{parent}/stdpar/`
files.

## Storage the GPU can reach

[The managed-mode rule](patterns.md#the-managed-mode-rule) needs every
array a translated procedure touches to be allocated in project code. A
Phase 2 task moves storage there when the `allocations:` line found it
elsewhere:

| Found | Refactor |
|---|---|
| a fixed-size local array passed to the target | an allocatable array of the same bounds, allocated where the local was declared |
| a module array of fixed size, a `save`d array or a `common` block | an allocatable module array (or one owned by the caller), allocated once at start-up, keeping its name and bounds |
| a buffer allocated by an external library | not a refactor: tell the user (it is copied on every execution of a loop that touches it) |

The behaviour stays the same; build and run are verified before and
after, as for any refactor.

## Derived types stay out of loop bodies

The translated procedure keeps the original's dummy arguments and
points local pointers at components before each loop (see
[Body rules](patterns.md#body-rules)). So a target that takes a derived
type with allocatable or pointer components needs **no** decoupling
refactor. Refactor first only when that flattening is impossible: an
array of derived types, allocatable components nested more than one
level deep, or a polymorphic object used in the loop (the language
guide's case 6).

## Decoupled GPU entry point

When flattening is impossible, the new flat-argument symbol is
`{function}_stdpar`, and the host wrapper dispatches under
`config.json:include_guard` (default `USE_STDPAR`):

```fortran
#ifdef USE_STDPAR
  call compute_interaction_stdpar(grid%dx, grid%dy, h, du, &
       grid%is, grid%ie, grid%js, grid%je, grid%nk)
#else
  call compute_interaction(grid, h, du)
#endif
```

## Refactoring to Expose Parallelism

Use the language guide's table when a loop matches one of
[Loops this pack does not translate](patterns.md#loops-this-pack-does-not-translate),
or exposes too little independent work for one `do concurrent`. One
transform it does not list:

| Transform | When | Effect |
|-----------|------|--------|
| Double buffering | an in-place stencil reads neighbours of the array it writes | the loop reads one array and writes a second one; the caller copies or swaps the two after each call |

Prefer to find these during planning, so they become `refactor_tasks`
done before Phase 4c. If Phase 4c finds a loop it cannot write as a
`do concurrent`, stop and raise a refactor task.
