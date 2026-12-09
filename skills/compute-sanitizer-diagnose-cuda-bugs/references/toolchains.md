# Compute Sanitizer — Toolchains Other Than nvcc

> Reference sub-skill of the `compute-sanitizer` skill. Read this when the
> kernels under test were **not built with `nvcc`**: NVIDIA HPC compilers
> (OpenACC, OpenMP offload, stdpar, CUDA Fortran), Kokkos, or Python (Numba,
> CuPy, PyTorch).
> Detects nothing itself — it replaces the router's `nvcc` build step and
> changes how three symptoms route.

## What Stays the Same

Compute Sanitizer checks the CUDA kernels a process launches and needs no
special compilation flags to function. The four tools, their options, and the
report format in the per-tool references apply unchanged. The toolchain decides
only two things: which flag puts `file:line` in the report, and the memory
behaviour under [Routing Changes](#routing-changes).

## Build for Attribution

| Kernels built by | Flag for `file:line` |
|---|---|
| `nvfortran` / `nvc++` / `nvc` with `-acc`, `-mp=gpu`, `-stdpar`, or `-cuda` | `-gpu=lineinfo` — GPU line information, optimization level unchanged |
| Kokkos, CUDA backend (`nvcc_wrapper`) | `-DCMAKE_CXX_FLAGS="-lineinfo"` — the wrapper forwards it to `nvcc` |
| Numba | `@cuda.jit(lineinfo=True)` |
| CuPy `RawKernel` | `options=("-lineinfo",)` — accepted by both backends, NVRTC and `nvcc` |
| PyTorch, CuPy built-ins, any prebuilt library | none: there is no source to rebuild. Localize with the kernel name and the host backtrace. |

- **Still no `file:line` from an HPC-compiler build?** Rebuild with `-g`. It
  emits full debug information for host and device, and sets `-O0` unless a
  `-O` flag is present; at `-O1` or higher the device code gets line
  information only. `-gpu=debug` forces full device debug information at any
  `-O` level.
- **Numba fallback:** `@cuda.jit(debug=True, opt=False)`.
- **Host backtraces** need exported function symbols. The HPC compilers take the
  linker flag directly: `-Wl,--export-dynamic`. Python frames appear natively
  (Compute Sanitizer 2025.1 and later).
- **`compute-sanitizer` not on `PATH`** on an HPC SDK machine: the SDK bundles
  it. Locate it with
  `find "$(dirname "$(command -v nvfortran)")/../.." -name compute-sanitizer -type f`.

Use the default binary instrumentation for every toolchain in this file.
`-fdevice-sanitize=memcheck` is implemented in `nvcc` and `ptxas` and does not
reach JIT-compiled kernels (Numba, CuPy on NVRTC). To catch an overflow into an
adjacent allocation, use `--padding N`.

## Run

Native binaries (HPC compilers, Kokkos) run exactly as in the router:

```bash
compute-sanitizer --tool <tool> [options] ./app [args]
```

Python — the interpreter is the application:

```bash
compute-sanitizer --tool <tool> [options] python script.py [args]
```

CUDA Fortran — add `--language fortran` so thread and block indices print
1-based, matching the source (the default, `c`, prints them 0-based):

```bash
compute-sanitizer --tool memcheck --language fortran ./app
```

Directive compilers generate the kernel names. Copy the substring for
`--kernel-name kns=<substr>` from the `at <kernel>+<offset>` line of a first
unfiltered report.

## Routing Changes

### Results change run to run → usually out of scope (directive compilers, Kokkos)

racecheck reports hazards on `__shared__` memory only. OpenACC, OpenMP offload,
stdpar, and Kokkos kernels keep user arrays in **global** memory, so their usual
races — a loop-carried dependence, a missing `private` or `reduction` clause,
two iterations writing one `View` element — are global-memory races: the
router's *out of scope* row. A clean racecheck run is no evidence of
race-freedom here.

Say so, then redirect: review the clauses on the loop the symptom points at.
For OpenACC, a `-gpu=autocompare` build runs each region on CPU and GPU and
reports where the results differ.

### Garbage results → initcheck, on a separate-memory build

An OpenACC `create` or `copyout` clause (OpenMP `map(alloc:)` / `map(from:)`)
allocates the device copy without copying host values in. A kernel that reads it
before writing it is an uninitialized `__global__` read: route to initcheck.

initcheck sees writes made by kernels and by CUDA memcpy/memset only (see
`initcheck.md`, Limitations). A buffer the host fills directly has no such
write, so it may be reported as uninitialized — the normal case under
`-gpu=mem:managed`, `-gpu=mem:unified`, and Kokkos `SharedSpace`. Reproduce the
report on a `-gpu=mem:separate` build, where data clauses move data through
CUDA memcpy, before calling it a bug.

### memcheck reports 0 errors, data is still corrupted → memory pool

memcheck checks bounds per CUDA allocation. A pool hands out slices of one large
allocation, so an overrun into a neighbouring slice lands inside a valid
allocation and goes unreported. `--padding` cannot help: it pads after CUDA
allocations, not between slices. Turn the pool off for the sanitizer run:

| Library | Disable pooling |
|---|---|
| CuPy (pool is on by default) | `cupy.cuda.set_allocator(None)` before any other CuPy call |
| PyTorch | `PYTORCH_NO_CUDA_MEMORY_CACHING=1` in the environment |
| Your own pool (C/C++) | Register its sub-allocations through the NVTX Memory API; memcheck then reports accesses to unregistered parts of the pool |

## Limitations and Caveats

- **CUDA Fortran shared memory:** the compiler may insert extra padding in
  shared memory. An access that lands in the padding may go unreported.
- **Prebuilt kernels** (framework and library code) carry no line information;
  a report inside them is often third-party noise. See the router's
  suppressions section.
- **Sources of the flags above:** NVIDIA HPC SDK 26.11, Compute Sanitizer
  2026.4, NVRTC 13.5, PyTorch 2.15, and the Numba-CUDA and CuPy stable docs.
  On an older stack, confirm a flag with `<compiler> -help -gpu` or the
  library's own reference before relying on it.

## References

- [Compute Sanitizer docs — CUDA Fortran Specific Behavior, Compilation Options](https://docs.nvidia.com/compute-sanitizer/ComputeSanitizer/index.html)
- [NVTX Memory API for Compute Sanitizer](https://docs.nvidia.com/compute-sanitizer/SanitizerNvtxGuide/index.html)
- [NVIDIA HPC Compilers User's Guide — `-gpu`, DWARF Debugging Formats, PCAST](https://docs.nvidia.com/hpc-sdk/compilers/hpc-compilers-user-guide/index.html)
- [NVRTC — supported compile options](https://docs.nvidia.com/cuda/nvrtc/index.html)
- [Numba-CUDA — `cuda.jit`](https://nvidia.github.io/numba-cuda/reference/kernel.html)
- [CuPy — memory management](https://docs.cupy.dev/en/stable/user_guide/memory.html)
- [PyTorch — CUDA environment variables](https://docs.pytorch.org/docs/stable/cuda_environment_variables.html)
