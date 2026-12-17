# Porting C and C++ to the GPU

The device code is CUDA C++ in `.cu` files compiled by `nvcc`, written directly or by the
project's own device framework; directive, standard parallelism and portability-layer routes are
in `other-routes.md`, directives in detail in
`/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md`. Whether the port is in place or onto the project's framework is the
proposal's `PORTED` shape. Read the file for the kind of change in full before making or judging
it. All are in `/usr/local/share/nsight/knowledge/cpp-gpu/reference/`:

- making code compile and run as device code — `device-code.md`: what device code cannot
  contain, annotations, lambdas, separate compilation, C under `nvcc`
- data structures the device reads — `data.md`: containers, objects, layout, managed memory
- the C/C++ side of the build — `building.md`: CMake and Make, the switch, linking
- the focused test program and input capture — `focused-test.md`
- preparing C/C++ code — `refactoring.md`
- a non-CUDA route — `other-routes.md`; the Kokkos route — `kokkos.md`

## What fails silently in C and C++

Each of these builds, runs, and can pass the gate while being wrong:

- **The switch reaches every call site.** A definition on the target that holds the `.cu`
  files, or one guarded by `$<COMPILE_LANGUAGE:CUDA>`, leaves a `.cpp` call site elsewhere
  compiling the original. Confirm it on the compile lines.
- **An inline function or template whose body depends on the switch,** compiled into both a
  `.cu` and a `.cpp` file, has two definitions of one symbol; the linker keeps one of them.
- **The reference is not the same source as the port.** A `__host__ __device__` function is the
  original and the port at once: called on the host as the reference, it carries every change
  made for the device. The reference is an untouched copy, or outputs captured from the original
  build.
- **Host memory reached from a kernel.** On a system where the GPU reads host memory (Grace,
  HMM), a kernel given `std::vector::data()` or another host pointer returns correct results
  while every access crosses to host memory; the same build faults on a discrete GPU without it.
- **`long double`** is treated as `double` in device code (warning #20208-D), and a `long double`
  value passed from host code is not converted: the device reads the host's wider layout as a
  `double`.
- **`__restrict__` on pointers that alias** is undefined behaviour; results change only on the
  inputs where they overlap.
- **The reference built with `-ffast-math`** in a comparison of results.
