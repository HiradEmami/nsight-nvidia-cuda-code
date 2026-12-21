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
reported 0 errors and corrupted the second; `--padding 64` reported it. On a
managed-memory build padding alone was not enough: see
[the memory-pool section](#memcheck-reports-0-errors-data-is-still-corrupted--memory-pool)
for the command line that covered both.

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
-gpu=mem:separate` compiled, but the program stopped at run time: run alone with
`parallel_for: failed to synchronize: cudaErrorIllegalAddress`, under initcheck
and under memcheck with `parallel_for: failed to synchronize: cudaErrorUnknown`
(`nvc++` 25.7, Compute Sanitizer 2025.2.1). For stdpar, do not rely on
initcheck.

Not observed: a false report on a host-filled array. A host-filled array on
`-gpu=mem:managed` (OpenACC, Fortran), under C++ `-stdpar=gpu` (run with the
`fill` argument), and in a Kokkos `SharedSpace` View all ended with `0 errors`
(`-gpu=mem:unified` was not run; `initcheck.md`, Limitations, names other cases
that may give false positives). In Kokkos, a `CudaSpace` View created with
`Kokkos::WithoutInitializing` and read by a kernel was reported
(`1024 errors`, `in kk_nofill.cpp:9`).

### memcheck reports 0 errors, data is still corrupted → memory pool

On a build by an NVIDIA HPC compiler (`nvfortran`, `nvc++`, `nvc`: OpenACC,
OpenMP offload, `do concurrent`, C++ stdpar, CUDA Fortran), run memcheck with
this command line, on `separate` and `managed` builds alike:

```bash
NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer --padding 64 ./app [args]
# CUDA Fortran: add --language fortran (see Run)
```

It reported a 64-element overrun in every program and memory mode of the table
under "What was run" below, and ended `0 errors` on the same programs without
the overrun. Each half alone missed the overrun in some of them.

memcheck checks bounds per CUDA allocation; an overrun that lands inside another
valid allocation goes unreported. `NVCOMPILER_ACC_POOL_ALLOC=0` turns off the
HPC compiler runtime's pool, which on managed memory hands out slices of one
large allocation. `--padding 64` puts a guard of 64 bytes after every CUDA
allocation, so an overrun into the array allocated next is reported.

| Toolchain | Action |
|---|---|
| NVIDIA HPC compilers | The command line above. |
| CuPy (pool is on by default) | Call `cupy.cuda.set_allocator(None)` before any other CuPy call. Not verified here (CuPy is not installed on the test machine). |
| PyTorch | Set `PYTORCH_NO_CUDA_MEMORY_CACHING=1` in the environment. Not verified here (PyTorch is not installed on the test machine). |
| Your own pool (C/C++) | Register its sub-allocations through the NVTX Memory API; memcheck then reports accesses to unregistered parts of the pool. Vendor statement, NVTX Memory API guide bundled with Compute Sanitizer 2025.2.1; not run here. |

For a library pool that slices one CUDA allocation (CuPy, PyTorch),
`--padding` cannot separate the slices: it pads after CUDA allocations, not
between slices. Turn the pool off as the table says. Not verified here.

**What was run.** HPC SDK 25.7 (`nvfortran` and `nvc++` 25.7-0, `-O2`),
Compute Sanitizer 2025.2.1, memcheck, CUDA Fortran with `--language fortran`.
Each program writes 64 elements past the end of an array: `do i = 1, 1088` on a
1024-element Fortran array, `i < 1088` on a 1024-element C++ array (indices
1024 to 1087), or `a[i + 64]` for `i < 4096` on a 4096-element C++ array.
"Two arrays": a second array of the same size allocated right after the first.
Counts are from the closing `ERROR SUMMARY`; the last column is the same program
without the overrun.

| Program | Build | Unset | `--padding 64` | `POOL_ALLOC=0` | Both | Both, no overrun |
|---|---|---|---|---|---|---|
| OpenACC Fortran, one allocatable array | `-gpu=mem:separate` | 66 | 66 | 66 | 66 | 0 |
| OpenACC Fortran, one allocatable array | `-gpu=mem:managed` | 0 | 0 | 66 | 66 | 0 |
| OpenACC Fortran, one fixed-size array (`real(8) :: a(1024)`) | `separate` and `managed` | 66 | 66 | 66 | 66 | 0 |
| OpenACC Fortran, two allocatable arrays | `-gpu=mem:separate` | 0 | 66 | 0 | 66 | 0 |
| OpenACC Fortran, two allocatable arrays | `-gpu=mem:managed` | 0 | 0 | 0 | 66 | 0 |
| OpenACC C++, two `new double[4096]` | `-gpu=mem:separate` | 0 | 66 | 0 | 66 | 0 |
| OpenACC C++, two `new double[4096]` | `-gpu=mem:managed` | 0 | 0 | 0 | 66 | 0 |
| `do concurrent`, one allocatable array | `-stdpar=gpu`, no `-gpu=mem` flag | 0 | 0 | 66 | 66 | 0 |
| OpenMP offload C++, one `static double a[1024]` | `separate` and `managed` | 0 | 66 | 0 | 66 | 0 |
| OpenMP offload Fortran, one fixed-size array | `separate` and `managed` | 0 | 66 | 0 | 66 | 0 |
| OpenMP offload C++, two `new double[4096]` | `-gpu=mem:separate` | 0 | 66 | 0 | 66 | 0 |
| OpenMP offload C++, two `new double[4096]` | `-gpu=mem:managed` | 0 | 0 | 0 | 66 | 0 |
| C++ stdpar, one `new double[1024]` | `-stdpar=gpu`, no `-gpu=mem` flag | 0 | 0 | 0 | 66 | 0 |
| C++ stdpar, two `new double[4096]` | `-stdpar=gpu -gpu=mem:managed` | 0 | 0 | 0 | 67 | 0 |
| CUDA Fortran, two `real(8), device, allocatable` arrays | `-cuda -gpu=mem:separate` | 0 | 66 | 0 | 66 | 0 |
| CUDA Fortran, two plain allocatable arrays passed to a kernel | `-cuda -gpu=mem:managed` | 0 | 0 | 0 | 66 | 0 |

What the table shows, each for the programs and modes in it:

- **`--padding 64` alone** reported the overrun on every `separate` build where
  it was not already reported, and on the OpenMP offload fixed-size arrays in
  both modes. On every `managed` build of allocatable or `new` arrays (every
  managed row but the fixed-size arrays) it reported nothing while the pool was
  on.
- **`NVCOMPILER_ACC_POOL_ALLOC=0` alone** added a report over the unset run only
  for one allocatable array on managed memory (OpenACC Fortran, `do concurrent`).
  The OpenMP offload builds gave the same counts with and without it. Outside
  the table, it also added one for the CUDA Fortran program under "Allocation
  rounding" below, on its managed build.
- **The two CUDA Fortran allocatable arrays on a managed build** behaved as the
  two OpenACC allocatable arrays on a managed build did: reported only with
  both halves. The report named the kernel and line
  (`at km_k_+0xf0 in cuf_man.cuf:8`). A CUDA Fortran port's
  test with a planted overrun gave 41 errors on `separate` and 65 on `managed`
  under the command line, and 0 on the correct port.
- **Allocation rounding (CUDA Fortran).** A device array of 1000 `real(8)`
  (8000 bytes) was reported as an allocation of 8192 bytes. An overrun of 24
  elements, which stays inside those 8192 bytes, gave `0 errors` on
  `-gpu=mem:separate` under all four command lines; on `-gpu=mem:managed`,
  where the array is a plain allocatable, it was reported (26 errors) with
  `NVCOMPILER_ACC_POOL_ALLOC=0`. A 64-element
  overrun of the same array on `separate` was reported (41 errors, `1 bytes
  after the nearest allocation ... of size 8192 bytes`). Other toolchains'
  rounding was not tried.

Earlier runs on the same stack, with larger overruns:

- C++ stdpar, one `new double[1024]` (`-stdpar=gpu`), writes up to index
  999999: reported with `NVCOMPILER_ACC_POOL_ALLOC=0` alone, not with the
  variable unset.
- OpenMP offload C++ on `-gpu=mem:separate`, writes up to index 999999:
  reported with the variable unset and with `=0`; the report named an
  allocation of 76800 bytes, not the 8192-byte array.
- OpenMP offload Fortran on `-gpu=mem:separate`, a 1024-element array written
  up to index 5000: `0 errors` without `--padding`, `66 errors` with
  `--padding 64`.

Not tried: Kokkos, other overrun sizes, other compiler versions, and
`-gpu=mem:unified`.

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
