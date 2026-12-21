# Porting Fortran to the GPU

The route described here is CUDA C++ called from Fortran through `bind(C)`; a directive or
Fortran-native route the toolchain dictates is in `other-routes.md`. Read the file for the kind
of change in full before making or judging it. All are in
`/usr/local/share/nsight/knowledge/fortran-gpu/reference/`:

- translating a region — `translation.md`: the interface, layout and bounds, intrinsics,
  single precision, module state
- the Fortran side of the build — `building.md`
- the focused test program and input capture — `focused-test.md`
- preparing Fortran code — `refactoring.md`
- device memory for arrays the Fortran program owns — `device-memory.md`
- a non-CUDA route — `other-routes.md`; OpenACC and OpenMP offload in detail in
  `/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md`

## What fails silently in Fortran

Each of these builds, runs, and can pass the gate while being wrong:

- **The switch reaches the Fortran compile.** A Fortran file is preprocessed only with `-cpp` /
  `-Mpreprocess` / `-fpp` or an uppercase suffix. A switch that reaches nvcc but not the Fortran
  compile runs the original. Confirm it on the compile lines.
- **Separate build trees include `.mod` files.** A stale module file from another configuration
  compiles against the wrong interface.
- **Two symbols for a CPU C++ stage.** A stage that keeps its CPU translation beside the
  dispatcher (e.g. `<name>_host` and `<name>_c`) never puts the device switch in the
  translation. A test of the device against the CPU translation calls the translation; through
  the dispatcher it compares the device against itself.
- **Pass array addresses, not array dummies.** A `bind(C)` array dummy lets the compiler pass a
  contiguous copy, bypassing device-resident memory. Use `type(c_ptr), value` and `c_loc(a)`.
- **Column-major, never transposed;** strides from the declared bounds, loops over the compute
  bounds. Both cross the boundary as explicit integers.
- **Intrinsics and literals change meaning in C** (`modulo`, `sign`, `nint`, `pow`, `max` with
  NaN; `0.5` is double in C). `translation.md` has the table.
- **A `logical` is not a C `bool`;** it crosses as an integer with the compiler's `.true.`
  value.
- **A Fortran-side route changes the compiler** for the whole program; its CPU results under
  the new compiler are the baseline, and may differ from the original compiler's at roundoff.
