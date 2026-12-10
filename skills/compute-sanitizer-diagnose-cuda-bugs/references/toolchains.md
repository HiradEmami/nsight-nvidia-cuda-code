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
| `nvfortran` / `nvc++` / `nvc` with `-acc`, `-mp=gpu`, `-stdpar`, or `-cuda` | **None needed on HPC SDK 25.7.** An out-of-bounds write reported `in <source file>:<line>` with no extra flag, with `-gpu=lineinfo`, and with `-gpu=nolineinfo`, for OpenACC (C, C++, Fortran), OpenMP offload (C++), `do concurrent` (Fortran) and CUDA Fortran. `-gpu=lineinfo` is accepted (`nvfortran -help -gpu`: "Generate GPU line information") and changed nothing observable; it leaves `-O` as given. Exception: C++ `-stdpar` reported the line inside the library header (`device_for.cuh:77`), not your source; localize with the `at` line, which still names your lambda (`main::[lambda(int) (instance 1)]`), and the last host frame, which named the call (`main in oob_stdpar.cpp:11`). |
| Kokkos, CUDA backend (`nvcc_wrapper`) | `-DCMAKE_CXX_FLAGS="-lineinfo"` — without it the report named `Kokkos::Impl::cuda_parallel_launch_local_memory<...>+0x140` and no file; with it, `main::[lambda(int) (instance 1)]::operator ()(int) const+0x140 in kk.cpp:6` (Kokkos 4.7.04, `-DCMAKE_CXX_COMPILER=$Kokkos_ROOT/bin/nvcc_wrapper`) |
| Numba | `@cuda.jit(lineinfo=True)` — not verified here (Numba is not installed on the test machine) |
| CuPy `RawKernel` | `options=("-lineinfo",)` — not verified here (CuPy is not installed on the test machine) |
| PyTorch, CuPy built-ins, any prebuilt library | none: there is no source to rebuild. Localize with the kernel name and the host backtrace. |

- **No `file:line` from an HPC-compiler build?** Rebuild with `-g`. Observed on
  `nvfortran` 25.7 with `-acc=gpu`: `-g` alone compiled at `-O0` and the device
  code carried full debug information (a `.debug_info` section in the cubin);
  `-g -O1` and `-g -O2` kept that `-O` level and the device code carried line
  information only. With `-O2 -gpu=debug`, `ptxas` warned
  `.debug_info section not found`, so full device debug information at `-O1`
  or higher is not confirmed.
- **Numba fallback:** `@cuda.jit(debug=True, opt=False)` — not verified here.
- **Host backtraces:** on `nvc` 25.7 with `-acc=gpu`, a static function in the
  launching executable appeared by name with file and line
  (`launch_inner in hostbt.c:2`) both with and without `-Wl,--export-dynamic`
  (the linker accepted it), so the flag was not needed in that case. Shared
  libraries and stripped binaries were not tried. Python frames: the Compute
  Sanitizer release notes list "Added support for native Python host
  backtraces" under 2025.1 (not run here; no Python GPU stack installed).
- **`compute-sanitizer` not on `PATH`** on an HPC SDK machine: the SDK bundles
  it. Locate it with
  `find "$(dirname "$(command -v nvfortran)")/../.." -name compute-sanitizer -type f`.
  On SDK 25.7 this printed three paths; the first was
  `.../cuda/12.9/compute-sanitizer/compute-sanitizer`.

Use the default binary instrumentation for every toolchain in this file.
`-fdevice-sanitize=memcheck` was rejected by `nvcc` 12.9 (`Unknown option`), by
`nvfortran` 25.7 and by `nvc++` 25.7 (`Unknown switch`); see `changelog.md` for
the release that added it to `nvcc`. Whether it reaches JIT-compiled kernels
(Numba, CuPy on NVRTC) was not tested. To catch an overflow into an adjacent
allocation, use `--padding N`: with two neighbouring OpenACC arrays on a
`-gpu=mem:separate` build, a 64-element overrun from the first into the second
reported 0 errors and corrupted the second; `--padding 64` reported it.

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

Observed on a `nvfortran -cuda` kernel launched `<<<9, 128>>>` that writes past
the end of its array: the default run named `by thread (0,0,0) in block (8,0,0)`;
with `--language fortran` the same access was `by thread (1,1,1) in block
(9,1,1)`. An OpenACC build printed the same 1-based indices under the option.

Directive compilers generate the kernel names (`oob_6` for an OpenACC loop at
line 6 of program `oob`; `nvkernel_main_F1L3_2` for an OpenMP offload region in
C++). Copy the substring for `--kernel-name kns=<substr>` from the
`at <kernel>+<offset>` line of a first unfiltered report. `kns=` matches a
substring (`kns=oob` selected kernel `oob_6`); a substring that matches nothing
(`kns=zzz`) checked nothing and ended with `0 errors`; a bare
`--kernel-name oob_6` was rejected with `Filter ill-formed: invalid filter key`.

## Routing Changes

### Results change run to run → usually out of scope (directive compilers, Kokkos)

racecheck reports hazards on `__shared__` memory only; the tool's documentation
says "Currently, this tool only supports detecting accesses to on-chip shared
memory." Observed on `nvfortran` 25.7 with OpenACC, two global-memory races
gave `RACECHECK SUMMARY: 0 hazards displayed`: every iteration writing
`a(1)`, and a loop-carried dependence (`a(i) = a(i-1) + 1` under
`independent`). These are the router's *out of scope* row. A clean racecheck
run is no evidence of race-freedom here. OpenMP offload, stdpar, and Kokkos
were not tried.

One run points the other way: a scalar accumulated without a `reduction`
clause (`s = s + a(i)`) was handled by the compiler (the result was correct)
and racecheck still printed 10 hazard warnings, five reported at the `do` line
and five at the `!$acc` directive line, none at the `s = s + a(i)` line; what
they flag was not investigated.

Say so, then redirect: review the clauses on the loop the symptom points at.
For OpenACC, a `-gpu=autocompare` build compares each region's GPU results
with a CPU run and prints where they differ: on the loop-carried dependence
above it printed `PCAST Double a(:) in function depacc, dep_acc.f90:10` and
`idx: 2 FAIL ABS  act: 2.0 exp: 3.0`, and so on for the later elements.

### Garbage results → initcheck, on a separate-memory build

An OpenACC `create` or `copyout` clause (OpenMP `map(alloc:)` / `map(from:)`)
allocates the device copy without copying host values in. A kernel that reads it
before writing it is an uninitialized `__global__` read: route to initcheck.

Observed with `-gpu=mem:separate` (`nvfortran` 25.7, OpenACC `create` and
`copyout`; `nvc++` 25.7, OpenMP `map(alloc:)` and `map(from:)`): initcheck
reported `Uninitialized __global__ memory read of size 8 bytes` with the source
line of the read (for example `in uninit.f90:9`). The same programs built with
`-gpu=mem:managed` ended with `0 errors`, so initcheck did **not** flag the real
uninitialized read there: a clean initcheck run on a managed-memory build proves
nothing. Reproduce on a `-gpu=mem:separate` build.

C++ `-stdpar=gpu` (built with no `-gpu=mem` flag) is the same: `new double[n]`
that is never written and then read by the kernel (`ic_stdpar.cpp`, run without
its `fill` argument) is a real uninitialized read, and initcheck ended with
`0 errors`. So a clean initcheck run on a stdpar build proves nothing either.
There is no `-gpu=mem:separate` check to fall back on: `nvc++ -stdpar=gpu
-gpu=mem:separate` compiled, but the program stopped at run time with
`parallel_for: failed to synchronize: cudaErrorIllegalAddress`, with and without
the sanitizer. For stdpar, do not rely on initcheck.

Not observed: a false report on a host-filled array. A host-filled array on
`-gpu=mem:managed` (OpenACC, Fortran), under C++ `-stdpar=gpu` (run with the
`fill` argument), and in a Kokkos `SharedSpace` View all ended with `0 errors`
(`-gpu=mem:unified` was not run; `initcheck.md`, Limitations, names other cases
that may give false positives). In Kokkos, a `CudaSpace` View created with
`Kokkos::WithoutInitializing` and read by a kernel was reported
(`1024 errors`, `in kk_nofill.cpp:9`).

### memcheck reports 0 errors, data is still corrupted → memory pool

memcheck checks bounds per CUDA allocation. A pool hands out slices of one large
allocation, so an overrun into a neighbouring slice lands inside a valid
allocation and goes unreported. `--padding` cannot help: it pads after CUDA
allocations, not between slices. Turn the pool off for the sanitizer run:

| Library | Disable pooling |
|---|---|
| NVIDIA HPC compilers: OpenACC and `do concurrent` heap arrays on managed memory | `NVCOMPILER_ACC_POOL_ALLOC=0`; for OpenACC also a `-gpu=mem:separate` build. OpenMP offload and C++ stdpar differ: see the bullets below the next table, and the one-command-line result there |
| CuPy (pool is on by default) | `cupy.cuda.set_allocator(None)` before any other CuPy call — not verified here (CuPy is not installed on the test machine) |
| PyTorch | `PYTORCH_NO_CUDA_MEMORY_CACHING=1` in the environment — not verified here (PyTorch is not installed on the test machine) |
| Your own pool (C/C++) | Register its sub-allocations through the NVTX Memory API; memcheck then reports accesses to unregistered parts of the pool (vendor statement, NVTX Memory API guide bundled with Compute Sanitizer 2025.2.1; not run here) |

HPC compiler row, observed on `nvfortran` 25.7 with `-acc=gpu`, one heap array
(`real(8), allocatable :: a(:)`, `allocate(a(1024))`) written to index 1088,
`compute-sanitizer ./app`:

| Build | `NVCOMPILER_ACC_POOL_ALLOC` unset | `NVCOMPILER_ACC_POOL_ALLOC=0` |
|---|---|---|
| `-gpu=mem:managed` | `0 errors` | `66 errors`, `Invalid __global__ write` `in oob_alloc.f90:9` |
| `-gpu=mem:separate` | `66 errors` | `66 errors` |

So the variable matters on a managed-memory build only. The same table held for
`do concurrent` with `nvfortran -stdpar=gpu` (no `-gpu=mem` flag given): `0 errors`
unset, `66 errors` with `=0`. It did not hold everywhere:

- A static array in the main program (`real(8) :: a(1024)`) on a managed build
  was reported with the variable unset.
- C++ `-stdpar=gpu` with `new double[1024]` written to index 1088: `0 errors`
  with the variable unset (with or without `--padding 64`) and with `=0` alone.
  Only `NVCOMPILER_ACC_POOL_ALLOC=0` **together with** `--padding 64` reported
  it (`66 errors`). A write to index 1000000 was reported with `=0` alone and
  not with the variable unset.
- OpenMP offload (`nvc++ -mp=gpu` C++, and `nvfortran -mp=gpu`) ignored the
  variable: the 64-element overrun gave `0 errors` with it unset and with `=0`,
  on `-gpu=mem:separate` and on `-gpu=mem:managed`; for Fortran a 5000-element
  overrun also gave `0 errors`. With `--padding 64` it was reported (`66 errors`;
  Fortran: `at nvkernel_MAIN__F1L6_2_+0x2e0 in oob_omp.f90:8`). The C++ report
  for a write to index 1000000 named an allocation of 76800 bytes, not the
  8192-byte array. A clean memcheck run on an OpenMP offload build proves
  nothing without `--padding`.
- With two neighbouring arrays, an overrun from one into the other lands inside
  the neighbour's allocation and is unreported with the pool off, too; add
  `--padding N` (above). With the pool on, `--padding 64` reported nothing.

**Is there one command line?** `NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer
--padding 64 ./app` reported the 64-element overrun (`66 errors` each time) in
every configuration tried: OpenACC Fortran heap and
static array, each on `-gpu=mem:separate` and `-gpu=mem:managed`; `do
concurrent`; OpenMP offload C++ and Fortran, each on `separate` and `managed`;
C++ stdpar. The same programs written to index 1024 instead of 1088 ended with
`0 errors` under that command line, with the correct program output. Not tried:
Kokkos, CUDA Fortran, other overrun sizes, other compiler versions. The
variable alone had no effect for OpenMP offload (there `--padding 64` did the
work), and alone was not enough for C++ stdpar; the combined line is the one
that covered all of them.

## Windows Subsystem for Linux

Facts from one machine: WSL 2 (kernel `6.6.87.2-microsoft-standard-WSL2`),
Ubuntu 24.04.3, Windows NVIDIA driver 573.24, Compute Sanitizer 2025.2.1 from
HPC SDK 25.7. Another driver or tool version may behave differently.

**Recognise the state from the output.** Before the Windows setting below was
enabled, `compute-sanitizer ./app` printed these two lines first:

```text
========= Error: Failed to initialize WDDM debugger interface. Please run EnableDebuggerInterface.bat as an administrator
========= Error: Device not supported. Please refer to the "Supported Devices" section of the sanitizer documentation
```

It then ran the program **unchecked**, ended with `ERROR SUMMARY: 2 errors`, and
exited with code 0. Neither the exit code nor the presence of a summary line
shows that anything was checked. If either line is at the top of the output, the
run checked nothing: do not report it as clean, and do not read its summary as
findings in the user's code. (Recorded earlier on this machine; not reproduced
afterwards, because the setting has since been enabled.)

**The cause is a Windows machine setting.** No `EnableDebuggerInterface.bat`
exists on this machine, although the message names one. The tool's bundled
documentation (HPC SDK 25.7,
`cuda/12.9/compute-sanitizer/docs/ComputeSanitizer/index.html`, "Windows
Specific Behavior", "Debugging interface") says: "The registry key
HKEY_LOCAL_MACHINE\SOFTWARE\NVIDIA Corporation\GPUDebugger\EnableInterface must
be set to (DWORD) 1. This is required to enable the debugging interface for the
Compute Sanitizer tools." That is key `HKEY_LOCAL_MACHINE\SOFTWARE\NVIDIA
Corporation\GPUDebugger`, value `EnableInterface`, type `DWORD`, data `1`.

**The user changes it, not the agent.** It is a Windows registry setting under
`HKEY_LOCAL_MACHINE`, set by the user from an elevated Windows prompt. An agent
does not change it; show the user the passage above and stop the sanitizer run
until they say it is done.

After the user set the value on this machine, the same command attached and
ended `ERROR SUMMARY: 0 errors` on correct programs, with no restart of WSL or
Windows. (Recorded; the runs reported in this file were made in that state.)

## Limitations and Caveats

- **CUDA Fortran shared memory:** the compiler may insert extra padding in
  shared memory. An access that lands in the padding may go unreported. (Vendor
  statement, Compute Sanitizer docs, "CUDA Fortran Specific Behavior"; not run
  here.)
- **Prebuilt kernels** (framework and library code) carry no line information;
  a report inside them is often third-party noise. See the router's
  suppressions section. (Not run here: no PyTorch or CuPy on the test machine.)
- **What was run:** every flag, variable, and output above marked as observed
  was run on NVIDIA HPC SDK 25.7 (`nvfortran`, `nvc++`, `nvc`), CUDA 12.9
  (`nvcc`), Compute Sanitizer 2025.2.1, Kokkos 4.7.04 (CUDA backend, `nvcc_wrapper`),
  an RTX 5070 Laptop GPU, under WSL 2. One GPU, one SDK version, one
  driver. Not run: Numba, CuPy, PyTorch, NVRTC, and the NVTX Memory API.
  On another stack, confirm a flag with `<compiler> -help -gpu` or the library's
  own reference before relying on it (`nvfortran -help -gpu` worked on 25.7).

## References

- [Compute Sanitizer docs — CUDA Fortran Specific Behavior, Compilation Options](https://docs.nvidia.com/compute-sanitizer/ComputeSanitizer/index.html)
- [NVTX Memory API for Compute Sanitizer](https://docs.nvidia.com/compute-sanitizer/SanitizerNvtxGuide/index.html)
- [NVIDIA HPC Compilers User's Guide — `-gpu`, DWARF Debugging Formats, PCAST](https://docs.nvidia.com/hpc-sdk/compilers/hpc-compilers-user-guide/index.html)
- [NVRTC — supported compile options](https://docs.nvidia.com/cuda/nvrtc/index.html)
- [Numba-CUDA — `cuda.jit`](https://nvidia.github.io/numba-cuda/reference/kernel.html)
- [CuPy — memory management](https://docs.cupy.dev/en/stable/user_guide/memory.html)
- [PyTorch — CUDA environment variables](https://docs.pytorch.org/docs/stable/cuda_environment_variables.html)
