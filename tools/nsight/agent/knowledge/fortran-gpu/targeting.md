# Choosing Fortran compute to move

What to move, in what order, and when not to move is in
`/usr/local/share/nsight/knowledge/gpu-port/targeting.md`. These are the Fortran facts that bear on
the choice.

## Reading the profile

Fortran symbols appear mangled in a CPU profile (`__module_name_MOD_routine` for module
procedures, `routine_` for external ones); the module and routine names are recoverable from
them.

## What keeps a Fortran routine from moving

- An internal (`contains`) procedure that reads its host's variables.
- Module state it reads or writes that it cannot be handed as arguments.
- Derived-type arguments whose components cannot be flattened to arrays.

Each needs a preparatory change first:
`/usr/local/share/nsight/knowledge/fortran-gpu/reference/refactoring.md`.

## The route

CUDA C++ called through `bind(C)` works with any Fortran compiler
(`/usr/local/share/nsight/knowledge/fortran-gpu/reference/translation.md`, which also covers
translating to C++ on the CPU first). Directive, `do concurrent` and CUDA Fortran routes keep
the code in Fortran; `nvfortran` provides all of them, `gfortran` only OpenACC and OpenMP
offload where it was built with an offload target
(`/usr/local/share/nsight/knowledge/fortran-gpu/reference/other-routes.md`). The compilers in the
environment decide which routes exist.
