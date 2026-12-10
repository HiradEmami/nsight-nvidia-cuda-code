# Standard Parallelism Patterns and Pitfalls — C++ standard parallelism

Flavor pack: `flavors/cpp/stdpar/`. Used in translate-function phase
4c and by the Phase 3 device utilities.

This is **ISO C++ standard parallelism**: an offloaded loop becomes a
C++ parallel algorithm called with the `std::execution::par_unseq`
policy, and `nvc++ -stdpar=gpu` compiles that call for the GPU. There
are no directives, no data clauses and no CUDA. Every snippet here is
C++20, compiled by `nvc++ -std=c++20 -stdpar=gpu
-gpu=ccNN,mem:managed`. Build `-Minfo=stdpar` into the GPU flags (see
[build-integration.md](build-integration.md)): its per-call report is
how you confirm what the compiler did with each algorithm.

## The index loop

Write a loop over `i = 0 .. n-1` as `std::for_each` over
`std::views::iota`, with a lambda that takes the index:

```cpp
#include <algorithm>
#include <execution>
#include <ranges>

void scale(const double* in, double* out, int n, double s) {
  auto idx = std::views::iota(0, n);
  std::for_each(std::execution::par_unseq, idx.begin(), idx.end(),
                [=](int i) { out[i] = s * in[i]; });
}
```

- `std::views::iota` is C++20 (`<ranges>`); the GPU path compiles the
  files under `stdpar/` with `-std=c++20`. Under `-std=c++17` `nvc++` stops with `name followed by
  "::" must be a class or namespace name`.
- Both bounds have the same type. For an extent of `std::size_t n`,
  write `std::views::iota(std::size_t{0}, n)` and take `std::size_t i`.
- The CPU compiler never compiles this code: files in
  `{parent}/stdpar/` are built on the GPU path only, and the test's GPU
  block sits under `#ifdef USE_STDPAR` (see
  [Ifdef Guard Pattern](#ifdef-guard-pattern)). The CPU path keeps the
  original loop and the project's own compiler and standard.

`-Minfo=stdpar` reports an offloaded call under the name of the
function that holds it:

```text
scale(double const*, double*, int, double):
      7, stdpar: Generating NVIDIA GPU code
          7, std::for_each with std::execution::par_unseq policy parallelized on GPU
```

| `-Minfo=stdpar` shows for a call | Meaning |
|---|---|
| `Generating NVIDIA GPU code` and `... parallelized on GPU` | offloaded: correct |
| `Generating Singlecore code` and `... runs sequentially on CPU` | the call has the `seq` policy or none: defect, write `par_unseq` |
| `Generating Multicore code` and `... parallelized on CPU` | the file was compiled with `-stdpar=multicore`: wiring defect |
| no `stdpar:` line for the file | the file was compiled without `-stdpar=gpu`; it runs on the host: wiring defect |

A container whose iterators are not random access (`std::list`,
`std::map`) stops the build with `This configuration of the compiler
only supports random access iterators and raw pointers in parallel
algorithms.` Iterate over an index or a raw pointer range instead.

## Choosing the algorithm

| Original loop | Algorithm |
|---|---|
| independent iterations, each writes its own element(s) | `std::for_each` over `iota(0, n)` |
| a neighbour stencil: reads `in[i-1]`, `in[i+1]` ..., writes `out[i]`, `in` and `out` distinct | `std::for_each` over `iota(0, n)`, reading neighbours from the input pointer |
| a nest of independent loops over a rectangular box | one `std::for_each` over `iota(0, nx * ny * nz)`, the indices recovered from the flat one |
| an accumulation into one scalar (`+=`, max, min) | `std::transform_reduce` over `iota(0, n)` |
| an element copy `b[i] = a[i]` | `std::copy` over the raw pointer range |
| an outer independent loop around an inner sequential one | `std::for_each` over the outer index; the inner loop stays a plain `for` in the lambda |

A three-dimensional nest, row-major (`i` contiguous):

```cpp
#include <algorithm>
#include <execution>
#include <ranges>

void triple(const double* b, double* a, int nx, int ny, int nz) {
  auto idx = std::views::iota(0, nx * ny * nz);
  std::for_each(std::execution::par_unseq, idx.begin(), idx.end(), [=](int c) {
    const int i = c % nx;
    const int j = (c / nx) % ny;
    const int k = c / (nx * ny);
    a[(k * ny + j) * nx + i] = 3.0 * b[(k * ny + j) * nx + i];
  });
}
```

### Reductions

```cpp
#include <cmath>
#include <execution>
#include <functional>
#include <numeric>
#include <ranges>

double sum_sq(const double* a, int n) {
  auto idx = std::views::iota(0, n);
  return std::transform_reduce(std::execution::par_unseq, idx.begin(), idx.end(),
                               0.0, std::plus<>{}, [=](int i) { return a[i] * a[i]; });
}

double peak_abs(const double* a, int n) {
  auto idx = std::views::iota(0, n);
  return std::transform_reduce(std::execution::par_unseq, idx.begin(), idx.end(),
                               0.0, [](double x, double y) { return std::fmax(x, y); },
                               [=](int i) { return std::fabs(a[i]); });
}
```

One `transform_reduce` per scalar result. The reduction runs in a
different order than the CPU loop, so it never agrees bit for bit with
the CPU.

### Per-iteration scratch

Declare it inside the lambda, sized by a compile-time bound that the
original already has (a constant it declares, or the fixed size of its
own scratch array), and check the runtime extent against that bound on
the host, before the algorithm call:

```cpp
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <execution>
#include <ranges>

constexpr int NK_MAX = 16;            // the original's own bound on nk

void columns(const double* in, double* out, int ncol, int nk) {
  if (nk > NK_MAX) {                  // host check, before the call
    std::fprintf(stderr, "columns: nk=%d exceeds NK_MAX=%d\n", nk, NK_MAX);
    std::abort();
  }
  auto cols = std::views::iota(0, ncol);
  std::for_each(std::execution::par_unseq, cols.begin(), cols.end(), [=](int col) {
    double work[NK_MAX];
    for (int k = 0; k < nk; ++k) work[k] = in[col * nk + k];
    for (int k = 0; k < nk; ++k) out[col * nk + k] = 0.5 * work[k];
  });
}
```

An original whose scratch has no compile-time bound (a `std::vector`
or a variable-length array sized by `nk`) is not translated with this
pattern; see the list below.

### Loops this pack does not translate

Each of these goes back to planning as a Phase 2 refactor task (see
[refactoring.md](refactoring.md)) or stays on the host, recorded in the
loop-coverage line (translation.md, Phase 4c):

- a loop-carried dependence (`x[i]` uses `x[i-1]` written by the
  previous iteration);
- an in-place stencil: the loop reads neighbours of the array it writes;
- several iterations writing the same element (a histogram, a
  scatter-add);
- an early exit (`break`, `return`, `goto` out of the loop);
- I/O, a host library call, or an allocation inside the loop body
  (scratch sized at run time with no compile-time bound included);
- any call the lambda rules below forbid.

## Lambda rules

The lambda body runs on the GPU. These are the rules for what it
captures and calls, each with what `nvc++` 25.7 does when it is broken
(`managed` mode):

| In the lambda | Build | Run |
|---|---|---|
| `[=]` capturing raw pointers and scalars | correct | correct |
| `[&]` | compiles, warning `captures local object "k" by reference, will likely cause an illegal memory access when run on the device` | `terminate called after throwing an instance of 'thrust::...::system::system_error'` and a crash |
| a container captured by value (`[=]` over a `std::vector`) | compiles | same crash |
| `this`, or a member (`p_[i]`) of an object on the stack | compiles | same crash |
| a call through a function pointer | compiles | same crash |
| a virtual call | compiles | same crash |
| `throw` | compiles | correct while nothing throws; a throw on the GPU gives the same crash |
| a function defined in another translation unit | link fails: `Undefined reference to '<mangled name>'` | |
| an `inline` function from a header, a function defined in the same file, `std::sin`, `std::fabs`, `std::fmax` | correct | correct |

So, in every lambda:

1. Before the call, take each container's `.data()` and its size into
   local variables, and each member you need into a local
   (`double* p = p_; const int n = n_;`).
2. Capture with `[=]`, and reference only those locals: never a
   container, never `this`, never a member.
3. Call only functions whose definition the file sees: `inline`
   functions from `{parent}/stdpar/device_utils.hpp` (Phase 3,
   [device-utils.md](device-utils.md)) and `<cmath>`. No function
   pointers, no virtual calls, no `throw`: check inputs before the
   algorithm call.

```cpp
#include <algorithm>
#include <execution>
#include <ranges>
#include <vector>

void scale_vec(std::vector<double>& v, double s) {
  double* p = v.data();               // locals, taken before the call
  const int n = static_cast<int>(v.size());
  auto idx = std::views::iota(0, n);
  std::for_each(std::execution::par_unseq, idx.begin(), idx.end(),
                [=](int i) { p[i] *= s; });
}

struct Field {
  double* p_;
  int n_;
  void scale(double s) {
    double* p = p_;                   // never p_ or this->p_ in the lambda
    const int n = n_;
    auto idx = std::views::iota(0, n);
    std::for_each(std::execution::par_unseq, idx.begin(), idx.end(),
                  [=](int i) { p[i] *= s; });
  }
};
```

Containers of containers (`std::vector<std::vector<double>>`), objects
with virtual methods, and anything reached through more than one
pointer hop have no flat form for the lambda. Flatten them in a Phase 2
refactor; see [refactoring.md](refactoring.md).

## Memory: managed or unified only

`config.json:memory_mode` is `managed` or `unified` for this pack;
`separate` is not available for stdpar. `nvc++` builds `-stdpar=gpu
-gpu=mem:separate` without a word, and the first algorithm call stops
the program with `what():  parallel_for: failed to synchronize:
cudaErrorIllegalAddress: an illegal memory access was encountered`.
The build patterns in [build-integration.md](build-integration.md)
refuse it.

The code is the same in both modes. `unified` (`-gpu=mem:unified`)
needs a platform where the GPU reaches every host allocation (HMM or
Grace Hopper); it was not verified on the machine this pack was tested
on (see [build-integration.md](build-integration.md#memory-modes)).

### The managed-mode rule

**Data touched in a parallel algorithm body must be heap data
allocated in a translation unit that the NVHPC compiler built with
managed memory in effect.** Only those allocations (`new`, `malloc`,
`std::vector`, `std::make_unique`) are placed in managed memory.
Everything else is ordinary host memory, and the GPU faults on it.

Observed with NVIDIA HPC SDK 25.7 on the test machine (the unit that
allocates compiled as in the first column; the lambda's unit and the
link always `nvc++ -stdpar=gpu -gpu=mem:managed`): "managed memory in
effect" means `-gpu=mem:managed` given to `nvc++` or `nvc`, with or
without `-stdpar=gpu`, or `nvc++ -stdpar=gpu` with no `mem:` setting,
which defaulted to managed there.

| The array the lambda touches | Run |
|---|---|
| heap, allocated in a unit `nvc++ -stdpar=gpu -gpu=mem:managed` compiled (any `-std=`, C++17 included) | correct |
| heap, allocated in a unit `nvc++ -stdpar=gpu` compiled with no `mem:` setting | correct |
| heap, allocated in a unit `nvc++ -gpu=mem:managed` compiled, without `-stdpar` | correct |
| heap, allocated in a C unit `nvc -gpu=mem:managed` compiled (`nvc` has no `-stdpar`) | correct |
| heap, allocated in a unit compiled by `nvc++` or `nvc` with neither `-stdpar=gpu` nor `-gpu=mem:managed` | `terminate called after throwing an instance of 'thrust::...::system::system_error'` and a crash |
| heap, allocated in a unit compiled by `g++` or `gcc` (a prebuilt library included) | same crash |
| on the stack (`double s[4096];`, `std::array`) | same crash |
| global or `static` (`static double g[4096];`) | same crash |

The GPU build therefore compiles every project source with the NVHPC
compiler and the same `-gpu=cc..,mem:<mode>` flags: C++ with `nvc++
-stdpar=gpu`, C with `nvc` (see
[build-integration.md](build-integration.md)).

**Find every allocation before Phase 4c.** For each pointer the
translated function's lambdas touch, follow it back through every call
site of the original (and through the test) to the statement that
allocates its storage, and append one line per function to
`progress.json:notes`:

```text
allocations: {file}:{function}: <parameter>=<heap|stack|global|external> <file:line>[, ...]
```

`heap` is a `new`, `malloc`, `std::vector` or `std::make_unique` in a
project source. Any `stack`, `global` or `external` entry stops the
translation: it goes back to planning as a Phase 2 refactor task that
moves the storage to the heap in project code (a `std::vector` in
place of the array), or, for an `external` buffer, to the user.

### Calls inside a loop — host statements between calls

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8) in a C++ caller. Phase 4e runs it when the call to
`{function}_stdpar` sits inside a loop (a timestep, an iteration).

First check the platform:

```bash
nvaccelinfo | grep 'Concurrent Managed Memory'
```

`No` means the host and the GPU cannot use managed memory at the same
time: expect every parallel algorithm call to carry a fixed cost,
whatever the host touches; the round's Phase 5 timing gives its size on
the user's machine. For scale only: on NVIDIA HPC SDK 25.7 under WSL 2
with an RTX 5070 Laptop GPU, which reports `No`, a 1-D advection
program (one timestep loop that calls the kernel on 32768 cells, then
copies `u = u_new`) took 114 to 122 s for 32768 steps against 3.3 s on
the CPU, about 3.5 ms per call; with the copy moved to the GPU (step 2
below) it took 277 s, since that adds a second call per step. On `No`,
skip the steps below, write the deferral line (see Rules) with the reason `managed
memory without concurrent access`, and tell the user at the continue
gate, with the round's Phase 5 timing, that:

- every call of a parallel algorithm carries a fixed cost on this
  platform, whatever its size, and the Phase 5 timing shows how much;
- this pack has no `separate` mode to fall back on;
- the choices are to accept the cost, to run in `unified` on a platform
  that supports it
  ([Changing the memory mode](build-integration.md#changing-the-memory-mode)),
  or to port to a different target that has a `separate` mode, which is
  a new port the user starts.

`Yes`: work in the **caller**, on the GPU branch of the call-site
guard:

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, copy, `std::swap` of the
   data, a host loop, I/O, a host library call). Each one migrates the
   array's pages to the host and back on every iteration.
2. **Move each such statement to the GPU**: write it as a parallel
   algorithm over raw pointers taken before the loop. A container
   assignment such as `u = u_new` becomes an element copy:
   ```cpp
   std::copy(std::execution::par_unseq, un_p, un_p + n, u_p);
   ```
3. **A statement that cannot run on the GPU** (I/O, a host library, a
   diagnostic every N steps) stays on the host, as written. If such a
   statement runs on **every** iteration, leave the loop as it is and
   record the deferral (below).

The advection program's loop with step 2 applied, the CPU branch kept
as written:

```cpp
  double* u_p = u.data();
  double* un_p = u_new.data();
  while (t < t_final) {
    if (t + dt > t_final) dt = t_final - t;
#ifdef USE_STDPAR
    advection_kernel_stdpar(u_p, un_p, n, dt, dx, a);
    std::copy(std::execution::par_unseq, un_p, un_p + n, u_p);
#else
    advection_kernel(u.data(), u_new.data(), n, dt, dx, a);
    u = u_new;
#endif
    t = t + dt;
    nsteps = nsteps + 1;
  }
```

The file holding it includes `<algorithm>` and `<execution>` under the
same `#ifdef USE_STDPAR` as the translated header.

Rules:
- Take the raw pointers before the loop and use only them on the GPU
  branch. A statement that reallocates a container (`resize`,
  `push_back`, assigning a vector of another size) invalidates them: it
  stays outside the loop.
- There is no transfer check: `managed` and `unified` move no data
  explicitly, so there is nothing to count. Phase 5's timing shows what
  the host statements cost.
- **Deferral.** When the platform check or step 3 leaves the host
  statements in the loop, append one line to `progress.json:notes`:
  `residency-deferred: {file}:{function}: <host statement, file:line, or "all calls">: <reason>`.
  `{file}:{function}` names the translated function's original
  (`src/physics/solver.cpp:compute_kernel`), never the caller that
  holds the loop. After the platform check the third field is `all
  calls`; after step 3 it names the host statement that stays, with the
  caller's `file:line` (`u = u_new, src/main.cpp:42`), one line per
  statement.
  That line is the next round's planning input: a Phase 2 refactor of
  the caller, or a change of memory mode or target.

## Parallel algorithms already in the source

The GPU path compiles every project source with `-stdpar=gpu`, so a
call the project already makes with `std::execution::par` or
`par_unseq` runs on the GPU there too, under the rules above; a call
with `seq` or no policy stays on the CPU. Before wiring the build, from
the source root:

```bash
grep -rn --exclude-dir=.git --exclude-dir=.nsight-ai-port 'std::execution::par' . | head
```

No output: nothing to do. Any output: stop before editing the build,
show the lines to the user and record them in `build_notes.txt`
(`HOST_STDPAR:`). Each such call needs the lambda and memory rules of
this file on the GPU path: the user decides whether to check them in a
Phase 2 refactor task or to choose another target. A translation
target whose own body makes such a call goes back to planning: on the
GPU path its reference would run on the GPU, and the test would compare
the GPU with itself.

## Ifdef Guard Pattern

Files in `{parent}/stdpar/` are GPU-only: the build compiles them only
when `USE_STDPAR=1`. Write the algorithms in them directly, with no
`#ifdef` around them.

`#ifdef {include_guard}` belongs in exactly two places:

1. **Call sites** (Phase 4e), switching between the original and the
   translated function:
   ```cpp
   #ifdef USE_STDPAR
     compute_kernel_stdpar(input, output, nx, ny, nz);
   #else
     compute_kernel(input, output, nx, ny, nz);
   #endif
   ```
2. **The standalone tests**, around the GPU block and its `#include`s
   (Phase 4b and 4d, and the device-utils test of Phase 3).

## Common Pitfalls

1. **`-stdpar` alone, or `-stdpar=multicore`.** `-stdpar` means
   `-stdpar=gpu`; write it in full. `-stdpar=multicore` runs the
   algorithms on CPU threads with correct results.
2. **External library flags.** Pass `-stdpar=gpu`, `-gpu=...`,
   `-std=c++20` and `-DUSE_STDPAR` to the project's own sources only,
   never to vendored or third-party code.
3. **`[&]`, containers or `this` in a lambda.** See
   [Lambda rules](#lambda-rules).
4. **Stack, global or foreign-heap data.** See
   [The managed-mode rule](#the-managed-mode-rule).
5. **Nested parallelism.** A lambda does not call another parallel
   algorithm. If function A's loop calls function B, B becomes a device
   utility (`inline`, Phase 3), not a second translation target.
6. **Exactly zero difference.** An elementwise kernel with no reduction
   can match the CPU bit for bit; see
   [A difference of exactly zero deserves a second look](../../../references/verification-guide.md#a-difference-of-exactly-zero-deserves-a-second-look)
   before accepting it.
7. **Floating-point order.** GPU results may differ from the CPU in the
   last bits (FMA contraction, reduction order). The comparison harness
   tolerances cover this; loosen them only for genuine noise.
