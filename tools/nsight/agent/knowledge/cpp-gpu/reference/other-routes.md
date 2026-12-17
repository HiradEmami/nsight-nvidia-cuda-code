# Other routes from C and C++ to the GPU

CUDA C++ in `.cu` files is one route. Which others are available depends on the compilers in the
environment and on what the project already uses.

| Route | Code | Compiler | Notes |
|---|---|---|---|
| OpenMP target offload | pragmas on the loops | `nvc++ -mp=gpu`; clang with an offload target; GCC built with nvptx offload | `#pragma omp target teams distribute parallel for`; `target data` regions for residency; `/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md` |
| OpenACC | pragmas on the loops | `nvc++ -acc` | `#pragma acc parallel loop`; `acc data` regions or managed memory (`-gpu=mem:managed`) for residency; `/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md` |
| C++ standard parallelism | `std::for_each`, `std::transform_reduce` ... with `std::execution::par_unseq` | `nvc++ -stdpar=gpu` | heap memory allocated in code `nvc++` compiled is made device-accessible; stack and global memory, and memory from other compilers' objects, are not (unless the GPU reads host memory); lambdas capture by value |
| Thrust / CUB | algorithms over device memory | `nvcc` | `thrust::transform`, `reduce`, `sort`, `scan` replace whole loops; device memory through `thrust::device_vector` or raw pointers |
| A portability layer (Kokkos, RAJA, SYCL, a project's own) | the layer's parallel constructs | the layer's backends | when the project already uses one, the port goes through its device backend and memory spaces, not around them — in place where its operations take the program's data, otherwise as new code beside the original (`/usr/local/share/nsight/knowledge/gpu-port/strategies.md`); Kokkos in `/usr/local/share/nsight/knowledge/cpp-gpu/reference/kokkos.md` |

Facts that hold across routes:

- Residency decides whether a partial port pays
  (`/usr/local/share/nsight/knowledge/gpu-port/residency.md` applies unchanged): data regions,
  managed memory and a layer's device memory spaces are how each route keeps arrays on the
  device across calls.
- A route that changes the compiler for the whole program makes the original program's results
  under the new compiler the baseline the port is compared with; they may differ from the
  original compiler's at roundoff.
- A pragma or algorithm on a loop nest whose parallel dimension is short or whose iterations
  are dependent maps poorly regardless of route; the preparatory transforms in
  `/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md` apply.
