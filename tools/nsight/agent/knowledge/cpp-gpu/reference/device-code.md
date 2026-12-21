# Making C and C++ code run as device code

Thread mapping, launch configuration, errors, reductions and device memory are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/device-code.md`. These are the C and C++
facts: what `nvcc` accepts in device code, and how it fails when it does not.

## What device code can call

- A function called from a kernel is `__device__` or `__host__ __device__`. Calling an
  unannotated function is a compile error ("calling a __host__ function ... is not allowed"),
  including a `constexpr` one unless the build passes `--expt-relaxed-constexpr`.
- `<cmath>` functions (`std::sqrt`, `std::exp`, `std::sin` and the rest) are available in device
  code for `float` and `double`.
- The C++ standard library containers and utilities are host code: `std::vector`, `std::string`,
  `std::map`, `std::function`, iostreams and allocation through `new` in them do not compile in
  device code. libcu++ (`cuda::std::`, shipped with the toolkit) has device-usable `array`,
  `tuple`, `complex`, `atomic` and others.
- Exceptions do not exist in device code ("device code does not support exception handling"):
  a `throw` on the hot path becomes an error flag or code the host checks after the kernel.
  RTTI (`dynamic_cast`, `typeid`) is not available either.
- A host global or `static` variable is not visible to device code ("identifier ... is undefined
  in device code"). Values the kernel reads become arguments, `__constant__` or `__device__`
  variables set once from the host, or `constexpr` values.
- `long double` is treated as `double` in device code (warning #20208-D), and a `long double`
  crossing from host code arrives reinterpreted, not converted. Keep it out of anything the device
  touches.

## Objects and virtual functions

- Kernel arguments are copied by value, so an argument type is trivially copyable and holds no
  host-owned resources: a small view struct of raw pointers and extents, not an object holding a
  `std::vector`.
- A class with virtual functions compiles as a kernel argument, but a virtual call on an object
  constructed on the host jumps through a host vtable on the device — the launch fails with
  "invalid program counter". Polymorphism in a hot loop becomes a template parameter, a `switch`
  over a type tag, or one kernel per type after grouping elements by type.
- A lambda or member function launched from a member function that captures or uses `this` hands
  the device a host pointer to the object. Copy the members it needs into locals, or capture the
  object by value (`[=, *this]`).

## Lambdas

A lambda passed from host code to a kernel is annotated `__device__` (or `__host__ __device__`),
which needs `--extended-lambda` on the `nvcc` line; without it the build fails ("__host__ or
__device__ annotation on lambda requires --extended-lambda"). It captures by value: a reference
capture of a host variable is a host address on the device.

## Templates and separate compilation

- Device code for a template is generated in the `.cu` file that instantiates it from device
  code; its definition is visible there (in a header the `.cu` includes), annotated
  `__host__ __device__`.
- By default each `.cu` file is compiled on its own, and a `__device__` function defined in
  another file fails at `ptxas` ("Unresolved extern function"). Calling across files needs
  relocatable device code (`-rdc=true`, CMake `CUDA_SEPARABLE_COMPILATION ON`) and a device link
  step (`nvcc -dlink`, which CMake adds); linking the objects with the host compiler without it
  fails on `__cudaRegisterLinkedBinary_*`. Keeping a kernel and the device functions it calls in
  one file, or in headers, needs neither and lets them inline.

## What `nvcc` compiles

- `nvcc` compiles a `.cu` file as C++, host code included. C moved into a `.cu` needs C++
  syntax: an explicit cast from `void*`, `__restrict__` instead of C's `restrict`, no variable-
  length arrays; and functions a C caller links against are declared `extern "C"`.
- Host code in a `.cu` passes through `nvcc`'s front end and is then compiled by the host
  compiler `nvcc` was configured for, in a version range each toolkit release supports. Heavy
  template metaprogramming, compiler extensions, and host SIMD types and intrinsics (vector
  types of AVX wrappers, for one) can fail there or be rejected in device code. Keep `.cu` files
  to the kernels and their launch wrappers, behind a plain C++ header; the rest of the program
  stays in `.cpp` files and its own compiler.
- `nvcc` contracts multiply-adds into FMA by default (`--fmad=true`). Results differ from the
  host build in the last bits; `--fmad=false` brings them closer while localizing a defect, and
  is not a fix.
