# Device code for moved compute

## Mapping a region to threads

- One thread per grid point (or per column, when the work has a vertical dependency) of the
  compute range, with a bounds check against the compute extents.
- A routine called inside the kernel becomes a `__device__` function with the same arguments;
  its callees too.
- Device arrays are allocated once (device or managed memory) and kept across calls, not
  allocated per call (`/usr/local/share/nsight/knowledge/gpu-port/residency.md`, and "Device memory
  for host-owned arrays" below).
- The kernel launch is checked for errors and synchronized before the host reads results.
- The device path prints a one-time marker from inside the device implementation (or an nsys
  timeline shows the launch), so a run can show the device code actually executed.

## File layout

Device code (`__global__`, `<<<>>>`, `dim3`, CUDA runtime types) lives in `.cu` files compiled by
`nvcc`. The header the calling code includes is plain C/C++ declaring `extern "C"` entry points
with ordinary types, so non-CUDA compilers can include it. One moved
region per `.cu`/header pair keeps rebuilds small and diffs readable.

## Launch configuration

```cpp
__global__ void region_kernel(float* a, const float* b,
                              int i0, int i1, int k0, int k1, int j0, int j1,
                              int is, int ie, int ks, int ke, int js, int je) {
  int i = is + blockIdx.x * blockDim.x + threadIdx.x;
  int j = js + blockIdx.y * blockDim.y + threadIdx.y;
  if (i > ie || j > je) return;                       // compute-range bounds check
  const size_t ni = i1 - i0 + 1, nk = k1 - k0 + 1;
  for (int k = ks; k <= ke; ++k) {                    // per-column loop
    size_t idx = (i - i0) + ni * ((k - k0) + nk * (size_t)(j - j0));
    a[idx] = ...;
  }
}

dim3 block(32, 4);
dim3 grid((ie - is + 1 + block.x - 1) / block.x, (je - js + 1 + block.y - 1) / block.y);
region_kernel<<<grid, block>>>(...);
```

- The array's contiguous index on `threadIdx.x` so a warp reads consecutive memory: `i` here,
  the first index of a column-major array; the last index of a row-major one.
- Block size a multiple of 32; 128–256 threads per block is a good start.
- `size_t` for flattened offsets: `int` overflows past about 2.1 billion elements.
- A 3-D independent nest can put `k` on the grid too (`blockIdx.z`); a nest with a vertical
  dependency keeps `k` as a loop inside the thread.

## Column work

A thread per `(i, j)` column running the vertical loop sequentially is the natural mapping for
column physics (sedimentation sweeps, implicit vertical diffusion, column-integral
diagnostics). Per-column temporaries:

- small and fixed vertical extent — thread-local arrays (`float tmp[KMAX]`, with `KMAX` checked
  against the run's vertical extent at launch);
- larger or variable — a device scratch array indexed by column, allocated once.

Register pressure from many per-column temporaries lowers occupancy; that is a tuning concern
once the code is correct (the cuda domain).

## Helpers called inside kernels

A routine called per point becomes `__host__ __device__ inline` (callable from host test code
too) or `__device__`, in a header included by the `.cu` files that use it. Plain `sqrtf`,
`expf`, `powf` are the correct-first choice; intrinsics such as `__expf` trade accuracy for
speed and belong to tuning.

## Errors and synchronization

```cpp
#define CUDA_CHECK(x) do { cudaError_t e = (x); if (e != cudaSuccess) { \
  fprintf(stderr, "CUDA %s at %s:%d\n", cudaGetErrorString(e), __FILE__, __LINE__); abort(); } } while (0)

for (int step = 0; step < nsteps; ++step) {
  region_kernel<<<grid, block>>>(...);
  CUDA_CHECK(cudaGetLastError());        // launch errors, without waiting
}
CUDA_CHECK(cudaDeviceSynchronize());     // execution errors; once, before the host reads
```

A synchronize after every launch adds the idle gaps a port's timeline counts as cost; it is a
debug aid that places an execution error at its launch. An explicit `cudaMemcpy` to the host
already waits for the work before it on its stream.

## Device memory for host-owned arrays

Three ways to make arrays the host program owns visible to kernels:

| Approach | Allocation | Transfers | Needs |
|---|---|---|---|
| Managed memory | `cudaMallocManaged`, bound to the host program's array | none written; pages migrate on demand | any CUDA GPU |
| System-coherent memory | the host language's ordinary allocation | none | a platform where the device can access host memory coherently (e.g. Grace-based systems, or HMM on supported drivers) |
| Explicit device memory | `cudaMalloc` | `cudaMemcpy`, at the widest stable scope | any CUDA GPU |

**Managed memory** comes from the managed allocator (`cudaMallocManaged`), so an array a kernel
touches is allocated through it rather than by the host language's ordinary allocation; the
source language's domain has the shim that does this. A managed build that gives correct
results is not proof the managed allocation is in use; the allocation path being compiled in
is.

**System-coherent memory** changes no allocations, and the same code faults on a discrete GPU
without coherence. Whether the platform provides it is a property of the hardware and driver
(`nvidia-smi -q` addressing mode, the platform's documentation); assume it only when confirmed.

**Explicit device memory** suits arrays that live on the device for the whole run: allocate and
copy in once at initialization, copy out only what the host reads, keep device pointers in a
module or a context struct across calls. Allocating and copying inside a routine called every
step is the residency cost `/usr/local/share/nsight/knowledge/gpu-port/residency.md` describes.

In the first two approaches the translated code contains no `cudaMalloc`/`cudaMemcpy`; one
appearing there means the approach changed.

Managed memory is the usual start: it works on every CUDA GPU, discrete ones included, and needs
no transfers written. Explicit device memory follows evidence — page migration measured in the
timeline, buffers the program already manages explicitly, allocation sites that cannot be
changed — and a later cycle can move an array from one approach to the other.

## Reductions

- `atomicAdd` into a zero-initialized result — simple, order-nondeterministic in floating point.
- CUB (`cub::DeviceReduce`) or Thrust for large reductions — fast and deterministic per run.
- A block-level shared-memory or warp-shuffle reduction when neither fits.

A reduction's result differs from the original's sequential sum in the last bits; a run-to-run
difference in a result that uses atomics is expected and is not a race.

## Pitfalls

- A host pointer reaching a kernel (an array never made device-accessible).
- Allocating or copying inside a routine called every step.
- Reading results on the host before synchronizing.
- Kernel launch errors unchecked — the next CUDA call reports them, far from the cause.
- `-arch`/`-gencode` not matching the GPU — launch failure or a first-run JIT.
- `--use_fast_math` in a build being compared for correctness.
