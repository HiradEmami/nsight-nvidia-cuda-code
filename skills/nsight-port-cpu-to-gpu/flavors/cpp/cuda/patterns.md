# CUDA Patterns and Pitfalls — C/C++ + CUDA

Flavor pack: `flavors/cpp/cuda/`. Used in translate-function phase 4c.
Read `config.json:memory_mode` before choosing how device memory is
allocated and whether `cudaMemcpy` appears at all.

## Compilation Model (read this first)

CUDA C++ has a **host/device compilation split** that shapes every
file you write:

- **`.cu` files** are compiled by `nvcc` (or `nvc++ -cuda`). Only
  `.cu`/`.cuh` may contain CUDA syntax: `__global__`, `__device__`,
  `<<<...>>>` launches, `threadIdx`, `cudaMalloc`, `cudaError_t`, etc.
- **The public header** (`.hpp`/`.h`) that the original `.cpp` call
  site `#include`s must be **plain C++** — a normal function
  declaration with NO CUDA syntax. It is compiled by the project's
  host compiler, which does not understand `<<<>>>` or `cudaError_t`.

So the translated unit is always **two files**:

```text
{function}_cuda.hpp   ← plain C++ declaration (host-compilable)
{function}_cuda.cu    ← kernels + host wrapper (nvcc-compiled)
```

The wrapper in the `.cu` is an ordinary C++ (or `extern "C"`) function
the host code can call; it hides all CUDA internals.

## Kernel Basics

### A `__global__` kernel + launch

```cpp
// in {function}_cuda.cu
__global__ void add_kernel(const double* a, const double* b,
                           double* c, int n) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;
  if (i < n) c[i] = a[i] + b[i];          // ALWAYS bounds-check
}

void add_cuda(const double* a, const double* b, double* c, int n) {
  int threads = 256;
  int blocks  = (n + threads - 1) / threads;
  add_kernel<<<blocks, threads>>>(a, b, c, n);
  CUDA_CHECK(cudaGetLastError());          // catch launch errors
  CUDA_CHECK(cudaDeviceSynchronize());     // wait + catch run errors
}
```

Key rules:
- Compute the global index from `blockIdx`, `blockDim`, `threadIdx`.
- **Always** guard with `if (i < n)` — the last block over-runs `n`.
- Choose a block size that is a multiple of 32 (warp size); 128/256
  are good defaults.
- After every launch, check `cudaGetLastError()` (launch config /
  compile) and synchronize-or-check later for async runtime errors.

### Multi-dimensional indexing

Map nested loops onto a 2D/3D grid. Match the **fastest-varying loop
index to `x`** so consecutive threads touch consecutive memory
(coalesced access for row-major C arrays):

```cpp
__global__ void scale_kernel(const double* in, double* out,
                             int nx, int ny, int nz) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;  // fastest (cols)
  int j = blockIdx.y * blockDim.y + threadIdx.y;
  int k = blockIdx.z * blockDim.z + threadIdx.z;
  if (i < nx && j < ny && k < nz) {
    size_t idx = (size_t)k * ny * nx + (size_t)j * nx + i;  // row-major
    out[idx] = in[idx] * 2.0;
  }
}

// launch:
dim3 block(32, 8, 1);
dim3 grid((nx + block.x - 1) / block.x,
          (ny + block.y - 1) / block.y,
          (nz + block.z - 1) / block.z);
scale_kernel<<<grid, block>>>(in, out, nx, ny, nz);
```

Use `size_t` for flattened indices to avoid 32-bit overflow on large
arrays.

### Grid-stride loops (preferred for portability)

A grid-stride loop lets one launch cover any problem size and any
grid size — robust and the recommended idiom:

```cpp
__global__ void saxpy(int n, double a, const double* x, double* y) {
  for (int i = blockIdx.x * blockDim.x + threadIdx.x;
       i < n;
       i += blockDim.x * gridDim.x) {
    y[i] = a * x[i] + y[i];
  }
}
```

## Device Functions (`__device__`)

Helper functions called from inside a kernel (index math, math
helpers, boundary functions) must be `__device__` (or
`__host__ __device__` if the host also calls them — useful for the
device-utils test). This is the CUDA analog of OpenACC
`!$acc routine seq` / Kokkos `KOKKOS_INLINE_FUNCTION`.

Collect these during planning and place them in the per-parent
header `{parent}/cuda/device_utils.cuh` during Phase 3:

```cpp
// src/utils/cuda/device_utils.cuh
#pragma once

__host__ __device__ inline
int periodic_index_device(int i, int N) {
  return ((i % N) + N) % N;
}
```

Translated kernel files `#include "device_utils.cuh"` and call the
device version directly — no `#ifdef` guards inside the GPU-only `.cu`:

```cpp
im = periodic_index_device(i - 1, N);
```

Rules:
- `__host__ __device__ inline` (host-callable too) makes the
  device-utils test able to compare host vs device versions.
- Keep them header-only (`inline`) so every including `.cu` gets the
  device definition.
- Signatures must match the original host helper exactly (only the
  name gets a `_device` suffix).
- Use device math intrinsics where helpful (`__fmul_rn`, `rsqrt`) but
  prefer plain `sqrt`/`exp` first for correctness.
- Do NOT make utility functions separate porting targets — Phase 3
  handles them collectively.

## Error Checking

Wrap every CUDA runtime call. Put the macro in a shared header (e.g.
`{parent}/cuda/cuda_check.cuh`) and include it from the `.cu` files:

```cpp
#define CUDA_CHECK(call)                                              \
  do {                                                               \
    cudaError_t err__ = (call);                                      \
    if (err__ != cudaSuccess) {                                      \
      std::fprintf(stderr, "CUDA error %s at %s:%d: %s\n",          \
                   #call, __FILE__, __LINE__,                        \
                   cudaGetErrorString(err__));                       \
      std::abort();                                                  \
    }                                                               \
  } while (0)
```

After a kernel launch, check **both**:
```cpp
kernel<<<g,b>>>(...);
CUDA_CHECK(cudaGetLastError());        // launch/config error (sync)
CUDA_CHECK(cudaDeviceSynchronize());   // execution error (async)
```

Silent kernel failures are the #1 cause of "GPU ran but results are
wrong/zero" — never skip the launch error check.

## Memory-Mode Policy

**Read `config.json:memory_mode` before allocating anything.** The
mode decides whether you call `cudaMalloc`/`cudaMemcpy` at all.

### `managed` — `cudaMallocManaged` (UVM)

**The contract:** `managed` is *software-level* memory management. Every
allocation a kernel touches must come from the managed allocator, and
the CUDA runtime then migrates pages between host and device on demand.
In exchange you write no `cudaMemcpy`. This works on **any** CUDA GPU,
discrete included, precisely because the allocator — not the hardware —
supplies the coherence. Do not confuse it with `unified` mode, which
changes no allocations and relies on hardware coherence.

The obligation that follows: an allocation the runtime does not know
about is plain host memory, and on a discrete GPU a kernel dereferencing
it faults or reads garbage. So **whoever owns the array must allocate it
as managed**, even if that owner is not the code you are translating.

Allocate with `cudaMallocManaged`; the same pointer is valid on host
and device. **No `cudaMemcpy`** — just synchronize before the host
reads results:

```cpp
double* a;
CUDA_CHECK(cudaMallocManaged(&a, n * sizeof(double)));
// init on host directly:
for (int i = 0; i < n; ++i) a[i] = ...;
kernel<<<blocks, threads>>>(a, n);
CUDA_CHECK(cudaGetLastError());
CUDA_CHECK(cudaDeviceSynchronize());   // required before host reads
double x = a[0];                       // valid, no copy
CUDA_CHECK(cudaFree(a));
```

When the **caller already passes managed pointers** (e.g. from a
managed-memory wrapper), the kernel/wrapper uses them directly — do
NOT allocate device copies or `cudaMemcpy`.

#### Fortran caller: the allocation shim is not optional

When the original code is Fortran (`from_lang: fortran`) the Fortran side
still owns the arrays, and a plain `allocate(a(n))` yields host memory.
Passing it to a kernel in `managed` mode is a silent correctness bug on
any discrete GPU. Give Fortran a managed allocator and bind the result
back to a Fortran pointer with `c_f_pointer`:

```fortran
! src/cuda_managed.F90  (.F90 so the guard is preprocessed)
module cuda_managed
  use iso_c_binding
  implicit none
  integer(c_int), parameter :: cudaMemAttachGlobal = 1

  interface
    integer(c_int) function cudaMallocManaged(ptr, bytes, flags) &
        bind(C, name="cudaMallocManaged")
      import :: c_ptr, c_size_t, c_int
      type(c_ptr),       intent(out) :: ptr
      integer(c_size_t), value       :: bytes
      integer(c_int),    value       :: flags
    end function
    integer(c_int) function cuda_free(ptr) bind(C, name="cudaFree")
      import :: c_ptr, c_int
      type(c_ptr), value :: ptr
    end function
  end interface

contains

  ! Drop-in replacement for `allocate(a(n))` on kernel-visible arrays.
  subroutine alloc_managed_1d(a, n)
    real(c_double), pointer, intent(out) :: a(:)
    integer,                 intent(in)  :: n
    type(c_ptr)    :: cptr
    integer(c_int) :: stat
    stat = cudaMallocManaged(cptr, int(n, c_size_t) * c_sizeof(1.0_c_double), &
                             cudaMemAttachGlobal)
    if (stat /= 0) error stop "cudaMallocManaged failed"
    call c_f_pointer(cptr, a, [n])
  end subroutine
end module
```

Call sites become guarded, so the CPU build keeps ordinary allocations:

```fortran
real(c_double), pointer :: a(:)      ! pointer, NOT allocatable
#ifdef USE_CUDA
call alloc_managed_1d(a, n)
#else
allocate(a(n))
#endif
```

Three ways this shim gets silently defeated — check all three:

- **`-DUSE_CUDA` never reaches the Fortran compiler.** The managed branch
  compiles out, the code still runs, and the device sees host memory. The
  guard must be on the Fortran flags too (`-Mpreprocess` / `.F90`).
- **The array is declared `allocatable`.** `c_f_pointer` targets need
  `pointer`; leaving it `allocatable` forces a second, unmanaged buffer.
- **The pointer is copied into a temporary at the `bind(C)` boundary.**
  nvfortran materializes contiguous host temporaries for array dummies,
  so the kernel operates on the temp rather than the managed buffer. Pass
  the address by value (`type(c_ptr), value` + `c_loc`) or receive it as
  an assumed-size `u(*)` dummy.

A managed-mode Fortran build that produces correct results *only* because
every array happens to be small enough to migrate is not correct code. Before
any test, satisfy the mandatory
[Fortran managed-memory guard gate](build-integration.md#fortran-managed-memory-guard-gate):
capture the actual Fortran compile commands and inspect their preprocessed
output to prove that `-DUSE_CUDA` selected the shim branch. Result agreement
alone cannot waive this gate.

### `unified` — hardware-coherent memory (e.g. GH200)

Standard host allocations are device-accessible. Pass the caller's
raw host pointers straight to the kernel; **no `cudaMalloc`, no
`cudaMemcpy`**:

```cpp
void compute_cuda(double* host_ptr, int n) {
  kernel<<<blocks, threads>>>(host_ptr, n);   // host_ptr usable on device
  CUDA_CHECK(cudaGetLastError());
  CUDA_CHECK(cudaDeviceSynchronize());
}
```

Unlike `managed`, **no** allocation changes anywhere — including on a
Fortran caller's side, so there is no shim to write. That is also why
`unified` is not a portability fallback: the same code faults on a
discrete GPU without coherence. Requires a coherent platform (HMM /
Grace Hopper); record the assumption in `.nsight-ai-port/build_notes.txt`, and if you
cannot confirm coherence, fall back to `managed` rather than hoping.

### `separate` — explicit device memory

The translated function has **two entries** with the same parameter
list, both declared in the plain header and defined in the `.cu`:

| Entry | Pointer arguments | What it does | Called by |
|-------|-------------------|--------------|-----------|
| `{function}_cuda` | host pointers | allocates one device buffer per array, copies in, calls `{function}_cuda_device`, copies out, frees | the standalone test; a call site outside any loop; a call site inside a loop only in Phase 4e's first commit, or with a `residency-deferred:` line recorded |
| `{function}_cuda_device` | device pointers (`d_*`) | execution marker, kernel launches, checks; allocates nothing, copies nothing | `{function}_cuda`; a caller's loop that keeps the data on the device |

```cpp
// compute_cuda.hpp  (PLAIN C++ — no CUDA syntax)
#pragma once
void compute_cuda(const double* in, double* out, int n);             // host pointers
void compute_cuda_device(const double* d_in, double* d_out, int n);  // device pointers
```

```cpp
// compute_cuda.cu  (nvcc), below the kernels
void compute_cuda_device(const double* d_in, double* d_out, int n) {
  // execution marker first (translation.md, Phase 4c)
  int threads = 256;
  int blocks  = (n + threads - 1) / threads;
  kernel<<<blocks, threads>>>(d_in, d_out, n);
  CUDA_CHECK(cudaGetLastError());         // after every launch
  CUDA_CHECK(cudaDeviceSynchronize());    // once, after the last launch
}

void compute_cuda(const double* in, double* out, int n) {
  size_t sz = (size_t)n * sizeof(double);
  double *d_in = nullptr, *d_out = nullptr;
  CUDA_CHECK(cudaMalloc(&d_in,  sz));
  CUDA_CHECK(cudaMalloc(&d_out, sz));
  CUDA_CHECK(cudaMemcpy(d_in, in, sz, cudaMemcpyHostToDevice));    // in
  compute_cuda_device(d_in, d_out, n);
  CUDA_CHECK(cudaMemcpy(out, d_out, sz, cudaMemcpyDeviceToHost));  // out
  CUDA_CHECK(cudaFree(d_in));
  CUDA_CHECK(cudaFree(d_out));
}
```

What `{function}_cuda` holds, per pointer parameter:

- one `cudaMalloc` of that array's size in bytes, and one `cudaFree`;
- a copy in (`cudaMemcpyHostToDevice`) for every `const` pointer, and
  for every non-`const` pointer whose array the kernels read or do not
  write in full (measured: an array doubled in place over part of its
  range, without its copy in, came back wrong in every element);
- a copy out (`cudaMemcpyDeviceToHost`) for every non-`const` pointer.

`C`, the copies per call that Phase 4e counts, is the number of these
`cudaMemcpy` lines (2 above).

`{function}_cuda_device` ends with one `cudaDeviceSynchronize`: when it
returns, the results are complete and a failed kernel has stopped the
program there. It is the entry every path runs, so the execution marker
goes in it and nowhere else.

### Calls inside a loop — keep the data on the device

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8). Phase 4e runs it in `separate` mode when the call
to `{function}_cuda` sits inside a loop (a timestep, an iteration).
`{function}_cuda` allocates, copies and frees on every call, and in a
loop that is most of the run. Measured on the 1-D advection program at
32768 cells and 32768 steps (RTX 5070 Laptop under WSL 2, CUDA 12.9):
19 to 31 s with `{function}_cuda` in the loop; 1.1 to 1.8 s with the
data kept on the device as below (two runs of about 30 took 3.8 s and
7.7 s); 2.6 to 3.5 s for the CPU build (`g++ -O2`).

`managed` and `unified`: skip this section. The translated function
works on the caller's own pointers and there is no device buffer to
keep. No run of this pack covers a call inside a loop in those modes.

A cross-language port (`from_lang` is not `cpp`): skip this section.
The call of `{function}_cuda` is in the transition's dispatcher
`{function}_cpp`, which holds no loop; the loop is in the caller
written in the original language. No run of this pack keeps data on
the device across such a loop.

**Who owns the device buffers.** The caller does. It holds one device
pointer `d_<array>` per array, beside the host array, from before the
loop until after it; the translated `.cu` keeps nothing between calls.
The caller is compiled by the host compiler and never sees CUDA
syntax, so it reaches the device through five plain functions. Write
them **once per port**, at the source root, as
`cuda/device_buffers.hpp` and `cuda/device_buffers.cu` (skip a file
that is already there), and wire them into the build as
[build-integration.md](build-integration.md#device-buffer-helpers)
shows:

```cpp
// cuda/device_buffers.hpp  (plain C and C++ — no CUDA syntax)
#pragma once
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
void* nsight_ai_port_device_alloc(size_t bytes);
void  nsight_ai_port_device_free(void* d_ptr);
void  nsight_ai_port_device_upload(void* d_dst, const void* h_src, size_t bytes);
void  nsight_ai_port_device_download(void* h_dst, const void* d_src, size_t bytes);
void  nsight_ai_port_device_copy(void* d_dst, const void* d_src, size_t bytes);
#ifdef __cplusplus
}
#endif
```

```cpp
// cuda/device_buffers.cu  (nvcc)
#include "device_buffers.hpp"
#include <cstdio>
#include <cstdlib>
#include <cuda_runtime.h>

// Its own check, not CUDA_CHECK: cuda_check.cuh sits beside a translated
// file, and that need not be this directory.
static void check(cudaError_t err, const char* what) {
  if (err != cudaSuccess) {
    std::fprintf(stderr, "CUDA error in %s: %s\n", what, cudaGetErrorString(err));
    std::abort();
  }
}

// 8-byte words, one per thread; thread 0 also copies the last bytes % 8 bytes.
__global__ void device_copy_k(unsigned long long* dst, const unsigned long long* src,
                              size_t words, size_t bytes) {
  size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
  if (i < words) dst[i] = src[i];
  if (i == 0) {
    unsigned char* dst_b = (unsigned char*)dst;
    const unsigned char* src_b = (const unsigned char*)src;
    for (size_t b = words * 8; b < bytes; ++b) dst_b[b] = src_b[b];
  }
}

void* nsight_ai_port_device_alloc(size_t bytes) {
  void* d_ptr = nullptr;
  check(cudaMalloc(&d_ptr, bytes), "device_alloc");
  return d_ptr;
}

void nsight_ai_port_device_free(void* d_ptr) {
  check(cudaFree(d_ptr), "device_free");
}

void nsight_ai_port_device_upload(void* d_dst, const void* h_src, size_t bytes) {
  check(cudaMemcpy(d_dst, h_src, bytes, cudaMemcpyHostToDevice), "device_upload");
}

void nsight_ai_port_device_download(void* h_dst, const void* d_src, size_t bytes) {
  check(cudaMemcpy(h_dst, d_src, bytes, cudaMemcpyDeviceToHost), "device_download");
}

void nsight_ai_port_device_copy(void* d_dst, const void* d_src, size_t bytes) {
  if (bytes == 0) return;
  const size_t words = bytes / 8;
  const unsigned int threads = 256;
  const unsigned int blocks = (unsigned int)((words + threads - 1) / threads);
  device_copy_k<<<(blocks > 0 ? blocks : 1), threads>>>(
      (unsigned long long*)d_dst, (const unsigned long long*)d_src, words, bytes);
  check(cudaGetLastError(), "device_copy");
}
```

| Function | What it does | CUDA runtime calls |
|----------|--------------|--------------------|
| `nsight_ai_port_device_alloc(bytes)` | returns a new device buffer | `cudaMalloc` |
| `nsight_ai_port_device_upload(d_dst, h_src, bytes)` | host to device | one `cudaMemcpy` |
| `nsight_ai_port_device_download(h_dst, d_src, bytes)` | device to host, after every kernel launched before it has finished | one `cudaMemcpy` |
| `nsight_ai_port_device_copy(d_dst, d_src, bytes)` | device to device: the first `bytes` bytes of one buffer into another, both pointers as `nsight_ai_port_device_alloc` returned them | one kernel launch, no `cudaMemcpy` |
| `nsight_ai_port_device_free(d_ptr)` | releases the buffer | `cudaFree` |

`nsight_ai_port_device_copy` is a kernel so that every `cudaMemcpy` of
the run is a host-device transfer, which is what Phase 4e counts
(measured: written as `cudaMemcpy(..., cudaMemcpyDeviceToDevice)` it
added one `cudaMemcpy` per iteration, 259 against 3 for 256 steps). It
returns before the copy has finished; the next launch, upload or
download runs after it. Measured with sizes of 0 to 1048588 bytes,
multiples of 8 or not: every copy exact, `compute-sanitizer --padding
64` with `0 errors`.

Work in the **caller**, on the GPU branch of the call-site guard:

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, copy, swap, a host loop,
   I/O, a library call). Each one needs that array on the host.
2. **Write each one for the GPU branch**, by its kind:

   | Host statement in the loop | On the GPU branch |
   |----------------------------|-------------------|
   | a whole-array copy between two of the loop's arrays (`u = u_new;`, `std::copy`, `memcpy`) | `nsight_ai_port_device_copy(d_u, d_u_new, bytes);` in its place |
   | a swap of two of the loop's arrays (`u.swap(u_new);`, `std::swap(u, u_new);`, `std::swap(p, q);` of two pointers to them) | the same statement, then the same swap of their device pointers: `std::swap(d_u, d_u_new);` (`<utility>`) |
   | anything else | step 4 |

   Measured against the CPU run of the same program: with the copy row
   and with the swap row (each of the three swap statements; 256 steps
   and 101 steps) both arrays held the CPU run's values after the loop.
3. **Give the caller the device buffers**, under the guard. Name each
   host array as the CPU branch's call names it (`u.data()`, `p`):
   - before the loop: `const size_t bytes = (size_t)n * sizeof(double);`
     with the array's own element count and element type (arrays of
     another size or type get a `bytes_<array>` of their own); one
     `d_<array>` from `nsight_ai_port_device_alloc` for every array a
     GPU call in the loop takes; one `nsight_ai_port_device_upload` for
     every array `{function}_cuda` copies in;
   - after the loop: one `nsight_ai_port_device_download` for every
     array the GPU branch writes inside the loop (an array
     `{function}_cuda` copies out, the destination of a step 2 copy,
     both arrays of a step 2 swap); then one
     `nsight_ai_port_device_free` per buffer.
4. **A statement that cannot run on the device** (I/O, a host loop over
   the array, a library call, a diagnostic every N steps) stays on the
   host, as written, on both branches. On the GPU branch bracket it, on
   the iterations that run it, with a download of each array it reads
   before it and an upload of each array it writes after it. Measured
   over 256 steps with a statement every 64 steps: reading one array, 4
   downloads more (7 transfers against 3); also writing it, 4 uploads
   more (11), results identical to the CPU run. If such a statement
   runs on **every** iteration, the data cannot stay on the device:
   leave the loop as the plain call-site swap, which calls
   `{function}_cuda`, and record the deferral (Rules, below).

The advection program's loop, with the CPU branch kept as written:

```cpp
#ifdef USE_CUDA
#include "cuda/advection_kernel_cuda.hpp"
#include "device_buffers.hpp"
#endif

  // ... existing code ...

#ifdef USE_CUDA
  const size_t bytes = (size_t)n * sizeof(double);
  double* d_u     = static_cast<double*>(nsight_ai_port_device_alloc(bytes));
  double* d_u_new = static_cast<double*>(nsight_ai_port_device_alloc(bytes));
  nsight_ai_port_device_upload(d_u, u.data(), bytes);
#endif
  while (t < t_final) {
    if (t + dt > t_final) dt = t_final - t;
#ifdef USE_CUDA
    advection_kernel_cuda_device(d_u, d_u_new, n, dt, dx, a);
    nsight_ai_port_device_copy(d_u, d_u_new, bytes);
#else
    advection_kernel(u.data(), u_new.data(), n, dt, dx, a);
    u = u_new;
#endif
    t = t + dt;
    nsteps = nsteps + 1;
  }
#ifdef USE_CUDA
  nsight_ai_port_device_download(u.data(), d_u, bytes);
  nsight_ai_port_device_download(u_new.data(), d_u_new, bytes);
  nsight_ai_port_device_free(d_u);
  nsight_ai_port_device_free(d_u_new);
#endif
```

Rules:
- Pass only `d_` pointers to `{function}_cuda_device`. A host pointer
  there stops the program at the entry's synchronize (measured: `CUDA
  error cudaDeviceSynchronize() at <file>:<line>: an illegal memory
  access was encountered`, exit code 134).
- Inside the loop the host arrays are stale until the downloads after
  it, or a step 4 bracket.
- The header is C as well as C++. In a C project it is
  `cuda/device_buffers.h`, and the caller writes the allocations
  without `static_cast` (`double *d_u =
  nsight_ai_port_device_alloc(bytes);`). Run with the copy row only: a
  C99 caller built with `gcc -std=c99 -Wall -Wextra -pedantic` and
  linked by `g++` gave the CPU program's output, 3 transfers and `0
  errors` under the sanitizer.
- Check the result with the transfer count of Phase 4e
  ([translation.md](translation.md#residency-check)): `D + M × R`
  there, against `M × (C + R)` for a loop that still calls
  `{function}_cuda` (measured on the advection program, 256 steps: 3
  against 512). The
  [sanitizer run of the loop](translation.md#sanitizer-run-of-the-loop)
  then checks the sizes and pointers the caller hands the helpers.
- **Deferral.** When step 4 leaves the loop as the plain swap, append
  one line to `progress.json:notes`:
  `residency-deferred: {file}:{function}: <host statement, file:line>: <reason>`.
  `{file}:{function}` names the translated function's original
  (`src/physics/solver.cpp:compute_kernel`), never the caller that
  holds the loop; the third field names the host statement that stays,
  with the caller's `file:line` (`apply_boundary(u), src/main.cpp:42`),
  one line per statement. That line is the next round's planning
  input: a Phase 2 refactor of the caller.

| Mode | Allocation | Host↔device copies |
|------|-----------|--------------------|
| `managed` | `cudaMallocManaged` (or caller's managed ptr) | None — just `cudaDeviceSynchronize` |
| `unified` | none (use host ptr) | None |
| `separate` | `cudaMalloc` device buffers | `cudaMemcpy`: per call in `{function}_cuda`; once before and after the loop for a call inside one |

In `managed`/`unified` modes there must be **zero** `cudaMemcpy` /
`cudaMalloc` calls in the translated kernel. If you find yourself
adding one, you picked the wrong mode.

## Reductions

A naive `out[0] += x` across threads is a race. Options, simplest
first:

### Atomics (simplest, correct)

```cpp
__global__ void sum_kernel(const double* a, double* result, int n) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;
  if (i < n) atomicAdd(result, a[i]);   // result is a single device double
}
```
Initialize `*result = 0` (host on managed, or `cudaMemset`) before the
launch. `atomicAdd` for `double` requires SM 6.0+.

### Library reduction (preferred for large reductions)

Use CUB / Thrust rather than hand-rolling block reductions:
```cpp
#include <thrust/reduce.h>
#include <thrust/execution_policy.h>
double total = thrust::reduce(thrust::device, d_a, d_a + n, 0.0);
```

Only hand-write block/warp-shuffle reductions when CUB/Thrust is
unavailable. Correctness first.

In `separate` mode each scalar result reaches the host by one copy per
call of `{function}_cuda_device`: the `cudaMemcpy` you write for the
device scalar of an atomics reduction, or the one `cudaMemcpyAsync`
that `thrust::reduce` makes itself (measured, CUDA 12.9: one per call
at 256, 32768 and 4194304 elements, with 1 kernel launch per call at
256 elements and 2 at the larger sizes). Phase 4e counts these copies
as `R`.

## Shared Memory and Streams

- **Shared memory** for block-local scratch / tiling:
  ```cpp
  __global__ void k(...) {
    __shared__ double tile[256];
    tile[threadIdx.x] = ...;
    __syncthreads();              // barrier before reading neighbors
  }
  ```
  Dynamic shared memory: `extern __shared__ double s[];` with the size
  as the 3rd launch parameter `<<<g, b, bytes>>>`.
- **Streams** for overlap (advanced; not needed initially). Default
  stream (0) is fine for first translation. Add streams only after
  correctness is established.

## Ifdef Guard Pattern

**Where `#ifdef USE_CUDA` guards go — and where they don't:**

Translated files in `{parent}/cuda/` are **pure GPU code** compiled by
nvcc only when the GPU path is built. Write CUDA constructs directly;
do **not** wrap them in `#ifdef USE_CUDA` inside the `.cu`/`.cuh`:

```cpp
// In src/physics/cuda/solver_cuda.cu (GPU-only file):
rad_kernel<<<grid, block>>>(a, b, c, nx, ny);   // direct, no #ifdef
```

`#ifdef USE_CUDA` guards belong in **two places only**:

1. **Call sites** (integration, Phase 4e) — switching between original
   and translated function, including the `#include` of the plain
   translated header:
   ```cpp
   #ifdef USE_CUDA
   #include "cuda/compute_kernel_cuda.hpp"
   #endif
   ...
   #ifdef USE_CUDA
     compute_kernel_cuda(args);
   #else
     compute_kernel(args);
   #endif
   ```
2. **Test harnesses** — the GPU comparison block.

C/C++ sources are always preprocessed, so there is no `.f90` vs
`.F90` concern. The requirement is that the build pass `-DUSE_CUDA` to
**every** translation unit that carries the guard (project source,
in-tree dependencies, and the standalone test — see
build-integration.md).

## Common Pitfalls

### 1. Missing bounds check

Every index-based kernel needs `if (i < n)` (and `j < ny`, …). The
last block launches extra threads that would read/write out of bounds.

### 2. CUDA syntax in a host-compiled header

The public `{function}_cuda.hpp` is included by the original `.cpp`
(host compiler). It must contain **only** a plain C++ declaration — no
`__global__`, `<<<>>>`, `dim3`, or `cudaError_t`. Put all CUDA syntax
in the `.cu`/`.cuh`.

### 3. Forgetting the launch error check

`kernel<<<>>>()` returns void. A bad launch config or device fault is
silent unless you call `cudaGetLastError()` (sync errors) and
`cudaDeviceSynchronize()` / a later sync call (async errors).

### 4. Row-major vs coalescing

C arrays are row-major: `a[k*ny*nx + j*nx + i]`. Map the `i`
(fastest) index to `threadIdx.x` so consecutive threads read
consecutive addresses. A transposed mapping is correct but slow;
correctness first, then fix coalescing.

### 5. 32-bit index overflow

`int idx = k*ny*nx + ...` overflows for large arrays. Use `size_t`
for flattened indices and extents that can exceed 2^31.

### 6. Host pointer used on device (separate mode)

In `separate` mode you must pass **device** pointers (`d_*`) to the
kernel, not host pointers. Passing a host pointer to a kernel is an
illegal access; so is passing one to `{function}_cuda_device`, which
hands its pointers straight to the kernels. (In `managed`/`unified`
modes the pointer is valid on both sides — that's the whole point.)

### 7. `cudaMemcpy` direction

`cudaMemcpy(dst, src, n, kind)` — `kind` is
`cudaMemcpyHostToDevice` (in) or `cudaMemcpyDeviceToHost` (out).
Getting the direction or argument order wrong silently corrupts data.

### 8. Missing synchronization before host read

Kernel launches are asynchronous. Before the host reads results in
`managed`/`unified` mode, call `cudaDeviceSynchronize()`. In
`separate` mode `{function}_cuda_device` synchronizes once, after its
last launch, and the `cudaMemcpy` out of `{function}_cuda` or of a
download runs after the kernels launched before it.

### 9. Calling host-only code in a kernel

Inside `__global__`/`__device__` code you may use `printf` and CUDA
math, but NOT `std::vector`, `std::cout`, `new`/`delete` of host
objects, exceptions, or functions not marked `__device__`. Mark shared
helpers `__host__ __device__`.

### 10. Per-call allocation on hot paths (separate mode)

`cudaMalloc`/`cudaFree` and `cudaMemcpy` are expensive, and
`{function}_cuda` runs them on every call. A call inside a loop goes
through `{function}_cuda_device` on buffers the caller keeps; see
[Calls inside a loop](#calls-inside-a-loop--keep-the-data-on-the-device).

### 11. Wrong `-gencode` / architecture

The compiled SM arch must match the actual GPU. Do NOT hardcode
`sm_70`/`sm_80` — detect the compute capability with `nvidia-smi
--query-gpu=compute_cap` and generate the matching `-gencode` (see
build-integration.md). Hardcoded x86-era arch fails on Grace Hopper
(`sm_90`, aarch64).

### 12. External library flags

Do NOT compile third-party/vendored code with `nvcc`, CUDA include
paths, or `-DUSE_CUDA` unless it is genuinely CUDA code. Scope CUDA
flags to the project's own translated `.cu` sources.

### 13. Floating-point precision

GPU floating-point may execute in a different order than the CPU,
producing small numerical differences. This is expected — use
tolerances when comparing:
- Single precision: abs_tol=1e-5, rel_tol=1e-4
- Double precision: abs_tol=1e-12, rel_tol=1e-10

The standalone test reads `ABS_TOL` / `REL_TOL` from the environment;
loosen by 10x at a time for genuine FP-ordering noise only. Do NOT
change the translated math for FP-ordering differences. Note `-use_fast_math`
widens error — avoid it during verification.
