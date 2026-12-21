# Choosing C and C++ compute to move

What to move, in what order, and when not to move is in
`/usr/local/share/nsight/knowledge/gpu-port/targeting.md`. These are the C and C++ facts that bear
on the choice.

## Reading the profile

- C++ symbols are mangled (`_ZN...`); `nsys` and `perf report` demangle them, and `c++filt`
  demangles a raw name. A template shows once per instantiation.
- An optimized build inlines small functions into their callers, so a hot routine's time can
  appear under its caller. A profile of a build with `-g -fno-omit-frame-pointer` (or
  `perf record --call-graph dwarf`) keeps the call tree readable at the same optimization level.
- Loops already parallelized for the host — OpenMP pragmas, TBB, execution policies — mark the
  regions the program's authors found parallel, and are usually the first candidates.

## What keeps C and C++ code from moving

- Standard containers, strings and node-based structures read inside the hot loop.
- Virtual calls, `std::function` or function pointers per element.
- Exceptions thrown, or allocation, per element or per call.
- Member functions that read `this`, and lambdas capturing by reference.
- Calls into libraries with no device version; a call to BLAS, LAPACK or an FFT library maps to
  cuBLAS, cuSOLVER or cuFFT instead of a port.

Each needs a preparatory change first:
`/usr/local/share/nsight/knowledge/cpp-gpu/reference/refactoring.md`, and for data structures
`/usr/local/share/nsight/knowledge/cpp-gpu/reference/data.md`.

## The route

CUDA C++ in `.cu` files works with any host compiler `nvcc` supports
(`/usr/local/share/nsight/knowledge/cpp-gpu/reference/device-code.md`), in place. When the project
already uses OpenMP, OpenACC or standard parallelism, that is usually the route, in place too.
When it has its own device framework or a portability layer (Kokkos, RAJA) that its existing
GPU code is built on, the port is usually onto it: the computation rebuilt in the framework
beside the original, or — when the framework's operations take the original's data — the
framework's operations used region by region in place
(`/usr/local/share/nsight/knowledge/gpu-port/strategies.md`,
`/usr/local/share/nsight/knowledge/cpp-gpu/reference/other-routes.md`). The compilers in the
environment and the project's own conventions decide which routes exist.
