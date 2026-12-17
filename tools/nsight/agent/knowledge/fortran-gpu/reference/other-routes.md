# Other routes from Fortran to the GPU

CUDA C++ through C interoperability is one route. Others keep the code in Fortran; which are
available depends on the compilers in the job environment (`nvfortran` provides all of them;
`gfortran` provides OpenACC and OpenMP offload only where it was built with an nvptx offload
target).

| Route | Code stays | Compiler | Notes |
|---|---|---|---|
| OpenACC directives | Fortran | `nvfortran -acc` | `!$acc parallel loop` / `kernels` around loop nests; `!$acc data` regions or managed memory (`-gpu=mem:managed`) for residency; `!$acc routine seq` for routines called inside loops; `/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md` |
| OpenMP target offload | Fortran | `nvfortran -mp=gpu` | `!$omp target teams distribute parallel do`; `target data` regions for residency; `/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md` |
| `do concurrent` (standard parallelism) | Fortran | `nvfortran -stdpar=gpu` | loops written as `do concurrent` run on the device with managed memory; least code change, least control |
| CUDA Fortran | Fortran with CUDA extensions | `nvfortran -cuda` | `attributes(global)` kernels and `device` arrays in Fortran; CUDA's control without leaving Fortran |
| CUDA C++ via `bind(C)` | C++ for the moved region | any Fortran compiler + `nvcc` | the route `/usr/local/share/nsight/knowledge/fortran-gpu/reference/translation.md` describes |

Facts that hold across routes:

- Residency decides whether a partial port pays
  (`/usr/local/share/nsight/knowledge/gpu-port/residency.md` applies unchanged):
  directive data regions and managed memory are the directive-route equivalents of keeping
  device arrays across calls.
- Directive and `do concurrent` ports keep one source for CPU and device; the compiler switch
  selects. The original is still the reference, and a build without the offload flags is the
  CPU configuration.
- A Fortran-side route changes the compiler for the whole program; the original program's
  numerical results under the new compiler are the baseline the port is compared with, which
  may differ from the original compiler's results at roundoff level.
- Directive placement on a loop nest whose parallel dimension is short or whose iterations are
  dependent maps poorly regardless of route; the preparatory transforms in
  `/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md` apply.
