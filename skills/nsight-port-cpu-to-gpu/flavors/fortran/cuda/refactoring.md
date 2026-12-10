# Refactoring addendum — Fortran + CUDA Fortran

Read [../refactoring.md](../refactoring.md) first. This file is only
the CUDA-Fortran-specific facts. `refactor-task` opens it when
`from_lang == to_lang` and `framework` is `cuda`.

## No GPU code in Phase 2

Standard Fortran in the project's own dialect only. Do not add `.cuf`
files, `attributes(...)`, `device` declarations, `!$cuf` lines, `-cuda`
flags, or the `USE_CUDA` guard. CUDA Fortran comes in Phase 3 and 4c,
in the `{parent}/cuda/` files.

## Storage for `managed` mode

In `managed` mode a translated procedure receives an array without a
copy only when the actual argument is allocatable where
`{function}_cuda` is called (or an allocatable component), and its
`allocate` runs in a project source (see
[Data](patterns.md#data-what-each-kind-of-array-does)). A Phase 2 task
changes the code when the `allocations:` line found another kind:

| Found | Refactor |
|---|---|
| `passthrough`: the caller passes its own non-allocatable dummy (`x(:)`, `x(n)`) | declare that dummy `allocatable`, by its intent as in [Pass-through dummies](#pass-through-dummies) below |
| a fixed-size, automatic or `save`d local array passed to the target | an allocatable array of the same bounds, allocated where the local was declared |
| a module array of fixed size or a `common` block | an allocatable module array (or one owned by the caller), allocated once at start-up, keeping its name and bounds |
| a pointer array | an allocatable array, where nothing points into it; otherwise the user decides (it is copied on every call) |
| a buffer allocated by an external library | not a refactor: tell the user |

### Pass-through dummies

The intermediate procedure (the one that calls `{function}_cuda` with
its own dummy) declares that dummy `allocatable`, with deferred shape
(`x(:)`, one `:` per dimension), and its intent as follows:

| Intent of the dummy now | Write |
|---|---|
| `intent(in)` | `allocatable, intent(in)` |
| `intent(out)` | `allocatable, intent(inout)`: an `allocatable, intent(out)` dummy is deallocated on entry, so the translated procedure would receive an unallocated array (measured: `allocated on entry: F`, `after call allocated: F`, no launch) |
| `intent(inout)` | `allocatable, intent(inout)` |
| none | `allocatable`, no intent |

Measured (`nvfortran` 25.7, `-gpu=mem:managed`, `main` allocates the
arrays and calls the intermediate procedure, which calls
`{function}_cuda`): with each row's declaration the array is still
allocated after the call, holds the values the kernel wrote, and the
call makes 0 copies (2 per call before the change).

Every other caller of the intermediate procedure must then pass an
allocatable actual, and must see the intermediate procedure's explicit
interface (a module procedure, or an interface block): a non-allocatable
actual is then a compile error (measured: `NVFORTRAN-S-0188-Argument
number 2 (non-allocatable) to mid_inout: type mismatch`). Without an
explicit interface the compiler does not check the call (no run backs
what such a call does). Find the callers with the `allocations:`
method of [Data](patterns.md#data-what-each-kind-of-array-does) and
make each actual allocatable in the same task. A caller whose actual
cannot be made allocatable (an array section, an expression, storage a
library owns, or a procedure the user does not want changed) stops the
task: leave the intermediate procedure as it is, keep the entry
`passthrough` in the `allocations:` line with the reason, and tell the
user that in `managed` the call copies its arrays in and out on every
call (measured: 2 copies per call for two arrays), and that `separate`
or a restructured caller avoids it.

In `separate` mode none of these is needed: the host specific copies
every kind of storage. The behaviour stays the same; build and run are
verified before and after, as for any refactor.

## Decoupled GPU entry point

A kernel takes arrays and scalars, never a derived type. When the
target's dummy arguments include a derived type, `{function}_cuda`
takes, in its place, the components the loops use: each array
component as an array dummy, each scalar component as a scalar dummy,
in the order the loops first use them. In this pack that is the rule
for every derived-type dummy, not only for one that cannot be
flattened inside: the generic chooses its specific from the array
actual arguments, so they must be arrays at the call (Phase 4b step 1
of [translation.md](translation.md) fixes the interface). The call site passes the
components; an allocatable component is passed without a copy in
`managed` mode (measured). Only the translated procedure's interface
changes; the original keeps its own. The call-site dispatch, under
`config.json:include_guard` (default `USE_CUDA`):

```fortran
#ifdef USE_CUDA
  call compute_interaction_cuda(grid%dx, grid%dy, h, du, &
       grid%is, grid%ie, grid%js, grid%je, grid%nk)
#else
  call compute_interaction(grid, h, du)
#endif
```

An array of derived types, allocatable components nested more than
one level deep, or a polymorphic object used in the loop has no such
flat form: refactor it first (the language guide's case 6).

## Refactoring to Expose Parallelism

Use the language guide's table when a loop matches one of
[Loops this pack does not translate](patterns.md#loops-this-pack-does-not-translate),
or exposes too little independent work for one kernel. One transform
it does not list:

| Transform | When | Effect |
|-----------|------|--------|
| Double buffering | an in-place stencil reads neighbours of the array it writes | the loop reads one array and writes a second one; the caller copies the second into the first after each call |

Prefer to find these during planning, so they become `refactor_tasks`
done before Phase 4c. If Phase 4c finds a loop it cannot write as a
kernel, stop and raise a refactor task.
