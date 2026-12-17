# Building C and C++ with device code

The build facts every port shares are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/building.md`. These are the C and C++ ones.

## The switch reaches every call site

- A compile definition on a CMake target applies to that target's sources only, and reaches
  targets that link it only when it is `PUBLIC` or `INTERFACE`. A switch set on the target that
  holds the `.cu` files does not reach a call site in another target, which compiles the
  original.
- A definition guarded by `$<COMPILE_LANGUAGE:CUDA>` reaches the `.cu` files of its target and
  none of its `.cpp` files.
- In a Makefile, the switch goes into the flags of both the host compiler and `nvcc`.
- Confirm it on the compile lines (`make VERBOSE=1`, `ninja -v`, `compile_commands.json`).

## CMake

- CUDA is a language of the project: `project(<name> LANGUAGES CXX CUDA)`, or
  `enable_language(CUDA)`. `.cu` files are then compiled by `nvcc`.
- `CMAKE_CUDA_ARCHITECTURES` (CMake 3.18+) sets the device architectures:
  `-DCMAKE_CUDA_ARCHITECTURES=$NSIGHT_CUDA_ARCH` (e.g. `90` for H100). `native` (CMake 3.24+)
  compiles for the GPUs on the build machine, which may have none, and is not used.
- `CMAKE_CUDA_STANDARD` sets the C++ standard `nvcc` compiles to; it matches the host code's.
- `find_package(CUDAToolkit)` provides `CUDA::cudart` and the libraries (`CUDA::cublas`, ...)
  to link a target that calls the runtime from `.cpp` files.
- `CUDA_SEPARABLE_COMPILATION ON` on a target compiles its `.cu` files with `-rdc=true` and adds
  the device link step.
- `nvcc`-only flags (`--extended-lambda`, `--expt-relaxed-constexpr`) go behind
  `$<$<COMPILE_LANGUAGE:CUDA>:...>`; a host compiler flag reaches the host side of a `.cu` file
  through `-Xcompiler`.

## Make and direct `nvcc`

- `.cu` files compile with `nvcc -c`, `.cpp` files with the host compiler. Linking with the host
  compiler adds `-lcudart` and the toolkit's library path; linking with `nvcc` adds them itself.
- Objects compiled with `-rdc=true` need `nvcc -dlink` over them, and its output linked with the
  rest.

## NVTX

`<nvtx3/nvToolsExt.h>` is header-only and needs no library; the ranges are a refactor of their
own (`/usr/local/share/nsight/knowledge/cuda/instrumentation.md`).
