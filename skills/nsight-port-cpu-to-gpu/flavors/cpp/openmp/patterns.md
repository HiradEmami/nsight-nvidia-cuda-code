# OpenMP Offload Patterns and Pitfalls — C/C++ + OpenMP offload

Flavor pack: `flavors/cpp/openmp/`. Used in translate-function phase
4c and by the Phase 3 device utilities. Read `config.json:memory_mode`
before adding any `map` clause.

This is **OpenMP target offload**: every GPU construct starts with
`#pragma omp target`. Every directive here is compiled by `nvc++
-mp=gpu` (C sources: `nvc -mp=gpu`). Build `-Minfo=mp` into the GPU
flags (see [build-integration.md](build-integration.md)): its per-loop
report is how you confirm what the compiler did with each directive.

In a C project (`config.json:source_dialect` is `c`), the snippets
below take the C forms of
[c-sources.md](../c-sources.md#c-forms-of-c-constructs).

## Core Directives

The examples in this section show compute directives only, as a
`managed` or `unified` build takes them. In `separate` mode every
pointer also needs its `map` clause (see
[Map Clauses](#map-clauses--memory-mode-policy)); without it the build
succeeds and the program aborts at the region.

### Target teams distribute parallel for

The pattern for every offloaded loop nest. It runs the iterations
across teams (thread blocks) and the threads of each team:

```cpp
#pragma omp target teams distribute parallel for collapse(3)
for (int k = 0; k < nz; ++k)
  for (int j = 0; j < ny; ++j)
    for (int i = 0; i < nx; ++i)
      a[(k * ny + j) * nx + i] = b[(k * ny + j) * nx + i] * c[(k * ny + j) * nx + i];
```

- `collapse(N)` merges N tightly nested loops into one iteration space.
  Use it on tightly nested loops with independent iterations and
  rectangular bounds.
- C and C++ are row-major: the **last** index is the contiguous one, so
  the innermost loop runs over it.

`-Minfo=mp` reports an offloaded nest as:

```text
     14, #omp target teams distribute parallel for
         14, Generating "nvkernel__Z4fullPdi_F1L14_7" GPU kernel
         16, Loop parallelized across teams and threads(128), schedule(static)
```

Both lines are required for every nest you offload:

| `-Minfo=mp` shows | Meaning |
|---|---|
| `Generating "nvkernel_..." GPU kernel` and `Loop parallelized across teams and threads` | offloaded and parallel: correct |
| `Generating ... GPU kernel` and no `Loop parallelized` line (a bare `#pragma omp target`) | one GPU thread runs the whole loop: defect |
| `Loop parallelized across threads(128)` with no `teams` (`target parallel for`) | one team, one block: defect |
| `Loop parallelized across teams and threads` with no `Generating ... GPU kernel` line | the file was compiled without `-mp=gpu`; the region runs on the host: wiring defect |

Write the full combined construct `target teams distribute parallel
for` on every loop you offload; the shorter forms above produce the
defects in that table.

### Mapping loop nests to teams and threads

For a non-trivial nest, choose the mapping from the parallelism each
loop exposes. First mark which loops are independent and which carry
a dependence (recurrence or ordered sweep). Then:

| Independent parallelism available | Mapping |
|-----------------------------------|---------|
| One wide loop | the combined construct on it |
| Two or more tightly nested independent loops | the combined construct with `collapse(N)` on the outermost |
| Outer independent, inner carries a dependence | the combined construct on the outer; the inner loop has no directive and runs sequentially in each thread |
| Reductions | `reduction(...)` on the combined construct (see [Reductions](#reductions)) |

```cpp
// e ~ 1e5 (independent), c ~ 30 (small). Row-major x[e * m + c].
// Loop A: independent in both, collapse into one large space.
#pragma omp target teams distribute parallel for collapse(2)
for (int e = 0; e < n; ++e)
  for (int c = 0; c < m; ++c)
    y[e * m + c] = x[e * m + c] * coef[c];

// Loop B: c is a recurrence, so one thread per e, c sequential.
#pragma omp target teams distribute parallel for
for (int e = 0; e < n; ++e) {
  for (int c = 1; c < m; ++c)
    x[e * m + c] = x[e * m + c] - aa[e * m + c] * x[e * m + c - 1];
}
```

Each loop nest gets its own combined construct. Start without `simd`,
`num_teams` or `thread_limit`; the compiler's choice (128 threads per
team) is the baseline.

If a nest exposes too little parallelism as written (the only parallel
loop is short, a loop-carried scalar serializes it, bounds block
`collapse`), that is a Phase 2 refactor, not a directive choice: see
"Refactoring to Expose Parallelism" in
[refactoring.md](refactoring.md) and the language guide it points to.

## Host OpenMP already in the source

A CPU code may already use OpenMP for host threads (`#pragma omp
parallel for`, `-fopenmp` in its build). Two names then exist, and
each governs one thing:

| Name | Defined by | Governs |
|---|---|---|
| `_OPENMP` | the compiler, whenever OpenMP is on (`g++ -fopenmp`, `nvc++ -mp`, `nvc++ -mp=gpu`) | the project's own host OpenMP code (`#include <omp.h>`, `omp_get_num_threads()`); leave those guards as they are |
| `USE_OPENMP` (`config.json:include_guard`) | this port's build, GPU path only | the call-site swap and the test's GPU block; nothing else |

So:

- The CPU path compiles with the project's own compiler and flags,
  `-fopenmp` included when it has it: its host threads and its gold
  output stay as they were.
- The GPU path compiles every project source with `nvc++ -mp=gpu`,
  which replaces the project's `-fopenmp` or `-mp`. It still compiles
  the originals' host `#pragma omp parallel` regions for the CPU's
  cores, so the CPU reference in the standalone test runs threaded on
  the host. (`nvc++ -mp=gpu` followed by a `-mp` from elsewhere, such as
  CMake's `OpenMP::OpenMP_CXX`, still generates GPU code.)
- In the translated copy of a loop, replace the host directive
  (`#pragma omp parallel for`) with the combined target construct. A
  target construct runs from host code outside any host `parallel`
  region.
- Dispatch on `USE_OPENMP` only. `_OPENMP` is defined in a CPU build
  with `-fopenmp` as well, so it cannot tell the two paths apart.

## Containers and class members

A target region needs raw pointers whose extent it knows. A
`std::vector`, any other container, and a member reached through
`this` do not give it that:

| Referenced inside the region | Build | What happens (`separate` and `managed`) |
|---|---|---|
| `v[i]` on a `std::vector<double>& v` | compiles | the program aborts at the region: exit code 134, no message |
| `p_[i]` on a member `double* p_`, with `map(tofrom: p_[0:n_])` | compiles | runs and exits 0 with a **wrong result**: the host array is unchanged |
| `p[i]` on a local `double* p`, with `map(tofrom: p[0:n])` in `separate` | compiles | correct |

So, in every memory mode:

1. Before the region, take each container's `.data()` and its size into
   local variables, and each member you need into a local
   (`double* p = p_; const int n = n_;`).
2. Inside the region, reference only those locals: never the container,
   never `this`, never a member.
3. In `separate` mode, shape every pointer in a `map` clause
   (`map(tofrom: p[0:n])`); in `managed` and `unified` mode add no clause
   (see the policy below).

```cpp
void scale(std::vector<double>& v, double s) {
  double* p = v.data();           // locals, taken before the region
  const int n = static_cast<int>(v.size());
#pragma omp target teams distribute parallel for map(tofrom: p[0:n])  // separate mode
  for (int i = 0; i < n; ++i) p[i] *= s;
}

struct Field {
  double* p_;
  int n_;
  void scale(double s) {
    double* p = p_;               // never p_ or this->p_ in the region
    const int n = n_;
#pragma omp target teams distribute parallel for map(tofrom: p[0:n])
    for (int i = 0; i < n; ++i) p[i] *= s;
  }
};
```

Containers of containers (`std::vector<std::vector<double>>`), objects
with virtual methods, and anything reached through more than one
pointer hop have no flat device image. Flatten them in a Phase 2
refactor; see [refactoring.md](refactoring.md).

## Map Clauses — Memory-Mode Policy

**Read `config.json:memory_mode` before adding any `map` clause.**
Applying another mode's pattern causes silent per-call transfers, a
build error, or an abort.

### `managed` or `unified` — compute directives only

Write no `map(...)`, no `#pragma omp target data`, no `target enter
data` / `target exit data`, no `target update`, and no `#pragma omp
requires`. `nvc++` rejects `requires unified_shared_memory` in a
`managed` build:

```text
NVC++-S-0155-OpenMP unified_shared_memory clause is used in the requires construct but the application is not compiled with -gpu=unified.
```

```cpp
#pragma omp target teams distribute parallel for
for (int i = 0; i < n; ++i) out[i] = 2.0 * in[i];
```

At run time the data is found in managed memory and nothing moves.
That holds only for allocations made in code that `nvc++` compiled with
`-gpu=mem:managed`. A buffer allocated in a translation unit built by
another compiler (`g++`, a prebuilt library) is ordinary host memory,
and a region with no `map` clause that touches it aborts, exit code
134 and no message, as in `separate` mode. That is why the GPU build
compiles every project source with `nvc++`
(see [build-integration.md](build-integration.md)). Check with the
transfer notifier — a managed run prints no `upload` or `download`
line for an array; the only lines it prints are those of reduction
variables ([Reductions](#reductions)):

```bash
NVCOMPILER_ACC_NOTIFY=2 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
```

That holds while the host leaves the data alone between calls, and
only on a platform with concurrent managed access; see
[Calls inside a loop](#calls-inside-a-loop--keep-the-data-on-the-device)
for both.

Lint each translated file after Phase 4c when `memory_mode` is not
`separate` (no output means clean):

```bash
grep -nE '#pragma omp (target data|target enter data|target exit data|target update|requires)|map *\(' \
  src/physics/openmp/compute_kernel_openmp.cpp
```

Or every sibling tree at once:

```bash
find . -path '*/openmp/*_openmp.cpp' -print0 | \
  xargs -0 grep -nE '#pragma omp (target data|target enter data|target exit data|target update|requires)|map *\('
```

`unified` (`-gpu=mem:unified`) needs a platform where the GPU can
reach every host allocation (HMM or Grace Hopper). It was not verified
on the machine this pack was tested on; see
[build-integration.md](build-integration.md#memory-modes).

### `separate` — map every pointer

In `separate` mode each region names every array it touches in a `map`
clause, with its extent. C and C++ sections are **`[start:length]`**,
not `[start:end]`:

| Clause | Direction | Use for |
|--------|-----------|---------|
| `map(to: p[0:n])` | host → device at entry | read-only on the device |
| `map(from: p[0:n])` | device → host at exit | write-only on the device |
| `map(tofrom: p[0:n])` | both | read and written |
| `map(alloc: p[0:n])` | allocate only | device scratch |

```cpp
#pragma omp target teams distribute parallel for map(to: in[0:n]) map(from: out[0:n])
for (int i = 0; i < n; ++i) out[i] = 2.0 * in[i];
```

A pointer with no `map` clause compiles without a warning, and the
program aborts at the region with exit code 134 and no message. When a
GPU test or run ends that way, check the clauses first.

A `map` clause moves data only when the data is not already on the
device. A translated function shaped this way therefore works on its
own (it copies per call, as the standalone test needs) and moves
nothing when a caller has already put the data on the device.

`nvc++` 25.7 accepts the `present` modifier (`map(present, alloc:
p[0:n])`) but does not enforce it: on data that is not on the device
the region runs, exits 0 and leaves the host array unchanged. Write
the plain `map` clauses of the table above.

**Partial writes.** When a region writes only part of an array, map
out only that part, or use `tofrom` so the untouched host values
survive. `map(from: p[0:n])` on a region that writes `p[2..5]`
overwrites the rest of `p` with uninitialised device memory:

```cpp
#pragma omp target teams distribute parallel for map(from: p[2:4])   // writes p[2] .. p[5] only
for (int i = 2; i < 6; ++i) p[i] = 7.0;
```

### Calls inside a loop — keep the data on the device

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8) in a C/C++ caller. Phase 4e runs it when the call to
`{function}_openmp` sits inside a loop (a timestep, an iteration).

First, in `managed` or `unified` mode only, check the platform:

```bash
nvaccelinfo | grep 'Concurrent Managed Memory'
```

`No` (the WSL 2 test machine reports it) means the host and the GPU
cannot use managed memory at the same time, and every target region
pays a fixed cost of milliseconds whatever the host touches: on the
test machine a 1-D advection program (one timestep loop that calls the
kernel on 32768 cells, then copies `u = u_new`) took 113 to 119 s for
32768 steps against 3 s on the CPU, and 114 to 230 s with the device
copy below (two runs), so moving host statements to the device does not
remove the cost. There, skip the steps below, write the deferral line
(see Rules) with the reason `managed memory without concurrent
access`, and tell the user at the continue gate that `separate`
removes the cost
([Changing the memory mode](build-integration.md#changing-the-memory-mode)).

Otherwise (`separate`, or `Yes`), work in the **caller**, on the GPU
branch of the call-site guard:

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, copy, `std::swap` of the
   data, a host loop, I/O, a host library call). In `separate` mode each
   one forces a transfer; in `managed` mode each one migrates the
   array's pages to the host and back. Both happen on every iteration.
2. **Move each such statement to the device**: write it as a target
   loop over raw pointers taken before the loop. A container
   assignment such as `u = u_new` becomes an element copy:
   ```cpp
   #pragma omp target teams distribute parallel for      // managed / unified
   for (int i = 0; i < n; ++i) u_p[i] = un_p[i];
   ```
   In `separate` mode the same loop names its arrays
   `map(tofrom: u_p[0:n], un_p[0:n])`; inside the data region of step 3
   they are on the device and nothing moves.
3. **`separate` only: open one `target data` region around the loop**,
   with every array the loop's GPU code touches, shaped: `tofrom` for an
   array the host reads after the loop, `to` for one only read inside
   it, `alloc` for one written inside the loop before it is read and not
   read after it. When unsure, `tofrom`. The translated function keeps
   its own clauses; inside the region they find the data present and
   move nothing.
4. **A statement that cannot run on the device** (I/O, a host library,
   a diagnostic every N steps) stays on the host. In `separate` mode
   bracket it with `#pragma omp target update from(...)` before and, if
   it writes, `#pragma omp target update to(...)` after, executed only
   on the iterations that run it. In `managed` mode add nothing. If such
   a statement runs on **every** iteration, the data cannot stay on the
   device: leave the loop as it is and record the deferral (below).

That advection program's loop, `separate`, with the CPU branch kept as
written:

```cpp
  double* u_p = u.data();
  double* un_p = u_new.data();
#ifdef USE_OPENMP
#pragma omp target data map(tofrom: u_p[0:n]) map(alloc: un_p[0:n])
#endif
  {
    while (t < t_final) {
      if (t + dt > t_final) dt = t_final - t;
#ifdef USE_OPENMP
      advection_kernel_openmp(u_p, un_p, n, dt, dx, a);
#pragma omp target teams distribute parallel for map(tofrom: u_p[0:n], un_p[0:n])
      for (int i = 0; i < n; ++i) u_p[i] = un_p[i];
#else
      advection_kernel(u.data(), u_new.data(), n, dt, dx, a);
      u = u_new;
#endif
      t = t + dt;
      nsteps = nsteps + 1;
    }
  }
```

`managed` / `unified` with concurrent managed access: the same code
without the `#pragma omp target data` line and without the `map(...)`
clause. That variant was built and verified for correctness on the
test machine, which lacks concurrent managed access; it was not faster
there.

Rules:
- Take the raw pointers before the region and use only them inside it.
  A statement that reallocates a container (`resize`, `push_back`,
  assigning a vector of another size) invalidates them: it stays
  outside the region.
- Inside a `separate` data region the host copy is stale until the
  region ends or a `target update from(...)` runs.
- Check the result with the transfer check on the program
  ([translation.md](translation.md#calls-inside-a-loop-required-before-phasesintegrate)):
  for the arrays, the number of `upload` / `download` lines must not
  grow with the iteration count (`separate`), or must be zero
  (`managed`). A reduction variable's lines grow with it in both modes
  ([Reductions](#reductions)).
- **Deferral.** When the platform check or step 4 leaves the data
  unable to stay on the device, append one line to
  `progress.json:notes`:
  `residency-deferred: {file}:{function}: <host statement, file:line, or "all calls">: <reason>`.
  `{file}:{function}` names the translated function's original
  (`src/physics/solver.cpp:compute_kernel`), never the caller that
  holds the loop. After the platform check the third field is `all
  calls`; after step 4 it names the host statement that stays, with the
  caller's `file:line` (`u = u_new, src/main.cpp:42`), one line per
  statement.
  That line is the next round's planning input: a Phase 2 refactor of
  the caller, or a change of memory mode.

## Reductions

```cpp
double total = 0.0, peak = 0.0;
#pragma omp target teams distribute parallel for reduction(+:total) reduction(max:peak)
for (int i = 0; i < n; ++i) {
  total += a[i];
  peak = std::fmax(peak, a[i]);
}
```

Initialize reduction variables before the loop; the compiler maps them
`tofrom` itself (`-Minfo=mp`: `Generating reduction(+:total)`).
Operators: `+`, `*`, `max`, `min`, `&`, `|`, `^`, `&&`, `||`.
Reductions reassociate on the GPU, so a reduction never agrees bit for
bit with the CPU.

Every launch of a region with a `reduction` clause copies each
reduction variable to the device and back, in every memory mode: the
transfer notifier prints one `upload` and one `download` line per
variable per launch, with its name and size (`variable=total bytes=8`).
Measured with `nvc++` 25.7 on the loop above with a `float` sum added,
called 4 and 8 times in a run: 4 and 8 `upload` lines and as many
`download` lines per variable, with `-gpu=mem:managed` and with
`-gpu=mem:separate`; the `float` printed `bytes=4`. These are not array
transfers: the transfer check in translation.md leaves them out.

## Private variables

Scalars and arrays declared inside the loop body are private to each
iteration. Declare per-iteration scratch there, with a compile-time
bound:

```cpp
#pragma omp target teams distribute parallel for
for (int col = 0; col < ncol; ++col) {
  double work[16];                 // NK_MAX: the largest column depth
  for (int k = 0; k < nk; ++k) work[k] = in[col * nk + k];
  // ... column solve on work ...
}
```

## Declare target (device functions)

A function called from inside a target region must be compiled for the
device. Put it between `#pragma omp declare target` and `#pragma omp
end declare target`, with a definition the calling translation unit
can see (an `inline` function in a header):

```cpp
#pragma omp declare target
inline int periodic_index_device(int i, int n) {
  return ((i % n) + n) % n;
}
#pragma omp end declare target
```

A region that calls a function defined in another translation unit
without the directive compiles, then fails to link:
`nvlink error : Undefined reference to '<mangled name>'`. Where the
device version lives and how it is tested is Phase 3:
[device-utils.md](device-utils.md). Do not make helper functions
separate porting targets.

Standard math functions from `<cmath>` (`std::sin`, `std::fabs`,
`std::fmax`, ...) are available inside regions as they are.

## Ifdef Guard Pattern

Files in `{parent}/openmp/` are GPU-only: the build compiles them only
when `USE_OPENMP=1`. Write directives in them directly, with no
`#ifdef` around them.

`#ifdef {include_guard}` belongs in exactly two places:

1. **Call sites** (Phase 4e), switching between the original and the
   translated function:
   ```cpp
   #ifdef USE_OPENMP
     compute_kernel_openmp(input, output, nx, ny, nz);
   #else
     compute_kernel(input, output, nx, ny, nz);
   #endif
   ```
2. **The standalone test**, around the GPU comparison block and its
   `#include`s (Phase 4b and 4d).

## Common Pitfalls

1. **`-fopenmp` or `-mp` alone.** On `nvc++` both mean host threads
   only (`-mp` defaults to `multicore`): target regions run on the host
   with correct results. GPU code needs `-mp=gpu`.
2. **External library flags.** Pass `-mp=gpu`, `-gpu=...` and
   `-DUSE_OPENMP` to the project's own sources only, never to vendored
   or third-party code.
3. **Containers or `this` in a region.** See
   [Containers and class members](#containers-and-class-members).
4. **`[start:length]`, not `[start:end]`.** `p[i0:i1]` from a Fortran
   habit maps `i1` elements starting at `i0`.
5. **Nested offload.** A target region cannot launch another target
   region. If function A's region calls function B, B becomes a device
   function (`declare target`), not a second translation target with
   its own target construct.
6. **Exactly zero difference.** An elementwise kernel with no reduction
   can match the CPU bit for bit; see
   [A difference of exactly zero deserves a second look](../../../references/verification-guide.md#a-difference-of-exactly-zero-deserves-a-second-look)
   before accepting it.
7. **Floating-point order.** GPU results may differ from the CPU in the
   last bits (FMA contraction, reduction order). The comparison harness
   tolerances cover this; loosen them only for genuine noise.
