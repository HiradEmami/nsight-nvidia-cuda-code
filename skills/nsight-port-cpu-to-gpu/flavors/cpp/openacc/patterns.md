# OpenACC Patterns and Pitfalls — C/C++ + OpenACC

Flavor pack: `flavors/cpp/openacc/`. Used in translate-function phase
4c and by the Phase 3 device utilities. Read `config.json:memory_mode`
before adding any data clause.

Every directive here is compiled by `nvc++ -acc=gpu` (C sources:
`nvc -acc=gpu`). Build `-Minfo=accel` into the GPU flags (see
[build-integration.md](build-integration.md)): its per-loop report is
how you confirm what the compiler did with each directive.

In a C project (`config.json:source_dialect` is `c`), the snippets
below take the C forms of
[c-sources.md](../c-sources.md#c-forms-of-c-constructs).

## Core Directives

The examples in this section show compute directives only, as a
`managed` or `unified` build takes them. In `separate` mode every
pointer also needs its data clause (see
[Data Clauses](#data-clauses--memory-mode-policy)); without it the build
stops with `Accelerator restriction: size of the GPU copy of ... is
unknown`.

### Parallel loop

The most common pattern. `parallel loop` asserts that the iterations
are independent and runs them on the GPU:

```cpp
#pragma acc parallel loop collapse(3)
for (int k = 0; k < nz; ++k)
  for (int j = 0; j < ny; ++j)
    for (int i = 0; i < nx; ++i)
      a[(k * ny + j) * nx + i] = b[(k * ny + j) * nx + i] * c[(k * ny + j) * nx + i];
```

- `collapse(N)` merges N tightly nested loops into one iteration space.
  Use it on tightly nested loops with independent iterations and
  rectangular bounds.
- C and C++ are row-major: the **last** index is the contiguous one, so
  the innermost loop runs over it and carries `vector`.

### Mapping loop nests to gang / worker / vector

For a non-trivial nest, choose the mapping from the parallelism each
loop exposes rather than leaving everything to the compiler. The
levels map to hardware:

| Level | Hardware | Wants |
|-------|----------|-------|
| `gang` | thread blocks across the grid | many (≥ SM count × several) to fill all SMs |
| `worker` | warps within a block | optional middle tier |
| `vector` | SIMT lanes | a full warp (32); `worker` × `vector` ≈ 128–256 per block |

First mark which loops are independent and which carry a dependence
(recurrence or ordered sweep). Dependent loops get `seq`; reductions get
`reduction(...)`. Then distribute the levels over the independent loops
(OpenACC rule: outermost parallel loop `gang`, innermost `vector`,
`worker` between, `seq` at any level):

| Independent parallelism available | Mapping |
|-----------------------------------|---------|
| One wide loop (or short siblings you can collapse) | `gang vector` on it |
| Two or more loops; the inner one long and contiguous | `gang` on the outer, `vector` on the inner (stride-1 lanes coalesce) |
| Two or more loops; the inner one short or runtime-variable | `gang worker` on the outer and a small `vector_length` on the inner, or `collapse` to lengthen the vector |
| Outer independent, inner carries a dependence | `gang vector` on the outer; `loop seq` on the inner |

```cpp
// e ~ 1e5 (independent), c ~ 30 (small). Row-major x[e * m + c].
// Loop A: independent in both, collapse into one large space.
#pragma acc parallel loop collapse(2)
for (int e = 0; e < n; ++e)
  for (int c = 0; c < m; ++c)
    y[e * m + c] = x[e * m + c] * coef[c];

// Loop B: c is a recurrence, so one thread per e, c sequential.
#pragma acc parallel loop gang vector
for (int e = 0; e < n; ++e) {
#pragma acc loop seq
  for (int c = 1; c < m; ++c)
    x[e * m + c] = x[e * m + c] - aa[e * m + c] * x[e * m + c - 1];
}
```

Each loop nest gets its own `parallel loop`. Wrapping several nests in
one outer parallel loop with `seq` inside serializes the loops that are
actually parallel.

If a nest exposes too little parallelism as written (the only parallel
loop is short, a loop-carried scalar serializes it, bounds block
`collapse`), that is a Phase 2 refactor, not a directive choice: see
"Refactoring to Expose Parallelism" in
[refactoring.md](refactoring.md) and the language guide it points to.

### `kernels` serializes a loop it cannot prove independent

`kernels` asks the compiler to find the parallelism itself. With plain
pointer arguments it usually cannot rule out aliasing, and then it
generates a **serial** kernel: one GPU thread runs the whole loop.
`-Minfo=accel` reports it:

```text
Complex loop carried dependence of a-> prevents parallelization
Accelerator serial kernel generated
```

Use `parallel loop` for every loop you know is independent. Treat
`Accelerator serial kernel generated` in the build output as a defect
to fix before verifying.

## Containers and class members

A compute region needs raw pointers whose extent it knows. A
`std::vector`, any other container, and a member reached through
`this` do not give it that:

| Referenced inside the region | `separate` build | What happens |
|---|---|---|
| `v[i]` on a `std::vector<double>& v` | compiles | the vector object is copied, its heap buffer is not: `CUDA_ERROR_ILLEGAL_ADDRESS` at run time |
| `p_[i]` on a member `double* p_` | compiles | `this` is copied, `p_` is not: `Accelerator restriction: size of the GPU copy of p_ is unknown`, then `CUDA_ERROR_ILLEGAL_ADDRESS` |
| `p[i]` on a local `double* p` with its size in a clause | compiles | correct |

So, in every memory mode:

1. Before the region, take each container's `.data()` and its size into
   local variables, and each member you need into a local
   (`double* p = p_; const int n = n_;`).
2. Inside the region, reference only those locals: never the container,
   never `this`, never a member.
3. In `separate` mode, shape every pointer in a data clause
   (`copy(p[0:n])`); in `managed` and `unified` mode add no clause (see
   the policy below).

```cpp
void scale(std::vector<double>& v, double s) {
  double* p = v.data();           // locals, taken before the region
  const int n = static_cast<int>(v.size());
#pragma acc parallel loop copy(p[0:n])     // separate mode: shaped
  for (int i = 0; i < n; ++i) p[i] *= s;
}

struct Field {
  double* p_;
  int n_;
  void scale(double s) {
    double* p = p_;               // never p_ or this->p_ in the region
    const int n = n_;
#pragma acc parallel loop copy(p[0:n])
    for (int i = 0; i < n; ++i) p[i] *= s;
  }
};
```

A `managed` build hides the container mistake when the container's
buffer happens to come from managed memory, so the locals rule holds
there too: the same code must stay correct in a `separate` build.

Containers of containers (`std::vector<std::vector<double>>`), objects
with virtual methods, and anything reached through more than one
pointer hop have no flat device image. Flatten them in a Phase 2
refactor; see [refactoring.md](refactoring.md).

## Data Clauses — Memory-Mode Policy

**Read `config.json:memory_mode` before adding any data clause.**
Applying another mode's pattern causes silent per-call transfers or
crashes.

### `managed` or `unified` — compute directives only

Write no `#pragma acc data`, no `enter data` / `exit data`, no
`copyin` / `copyout` / `copy` / `create`, and no `update`. The compiler
still reports `Generating implicit copyin(...) [if not already
present]` for the region; at run time the data is found in managed
memory and nothing moves.

```cpp
#pragma acc parallel loop
for (int i = 0; i < n; ++i) out[i] = 2.0 * in[i];
```

That holds only for allocations made in code that `nvc++` compiled with
`-gpu=mem:managed`. A buffer allocated in a translation unit built by
another compiler (`g++`, a prebuilt library) is ordinary host memory:
the region still runs, correctly, but copies the buffer in and out on
**every** call. That is why the GPU build compiles every project
source with `nvc++` (see
[build-integration.md](build-integration.md)). Check with the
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
grep -nE '#pragma acc (data|enter data|exit data|update)|(copy|copyin|copyout|create)\(' \
  src/physics/openacc/compute_kernel_openacc.cpp
```

Or every sibling tree at once:

```bash
find . -path '*/openacc/*_openacc.cpp' -print0 | \
  xargs -0 grep -nE '#pragma acc (data|enter data|exit data|update)|(copy|copyin|copyout|create)\('
```

`unified` (`-gpu=mem:unified`) needs a platform where the GPU can
reach every host allocation (HMM or Grace Hopper). It was not verified
on the machine this pack was tested on; see
[build-integration.md](build-integration.md#memory-modes).

### `separate` — shape every pointer

In `separate` mode each region names every array it touches in a data
clause, with its extent. C and C++ sections are **`[start:length]`**,
not `[start:end]`:

| Clause | Direction | Use for |
|--------|-----------|---------|
| `copyin(p[0:n])` | host → device at entry | read-only on the device |
| `copyout(p[0:n])` | device → host at exit | write-only on the device |
| `copy(p[0:n])` | both | read and written |
| `create(p[0:n])` | allocate only | device scratch |
| `present(p[0:n])` | none; must already be there | inside a caller's data region |

```cpp
#pragma acc parallel loop copyin(in[0:n]) copyout(out[0:n])
for (int i = 0; i < n; ++i) out[i] = 2.0 * in[i];
```

A pointer whose extent the compiler cannot infer from the loop is a
**compile error** in `separate` mode (`Accelerator restriction: size of
the GPU copy of in is unknown`); add the clause it names.

`copyin`, `copyout`, `copy` and `create` act only when the data is not
already on the device. A translated function shaped this way therefore
works on its own (it copies per call, as the standalone test needs) and
moves nothing when a caller has already put the data on the device.

**Partial writes.** When a region writes only part of an array, copy
out only that part, or use `copy` so the untouched host values
survive. `copyout(p[0:n])` on a region that writes `p[2..5]` overwrites
the rest of `p` with uninitialised device memory:

```cpp
#pragma acc parallel loop copyout(p[2:4])   // writes p[2] .. p[5] only
for (int i = 2; i < 6; ++i) p[i] = 7.0;
```

### Calls inside a loop — keep the data on the device

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8) in a C/C++ caller. Phase 4e runs it when the call to
`{function}_openacc` sits inside a loop (a timestep, an iteration).

First, in `managed` or `unified` mode only, check the platform:

```bash
nvaccelinfo | grep 'Concurrent Managed Memory'
```

`No` (the WSL 2 test machine reports it) means the host and the GPU
cannot use managed memory at the same time, and every compute region
pays a fixed cost whatever the host touches: on the test machine about
4 ms per region at any array size, so a 1-D advection program (one
timestep loop that calls the kernel on 32768 cells, then copies
`u = u_new`) took 130 s for 32768 steps against 3 s on the CPU, and the
device copy below doubled the regions and the time. There, skip the
steps below, write the deferral line (see Rules) with the reason
`managed memory without concurrent access`, and tell the user at the
continue gate that `separate` removes the cost
([Changing the memory mode](build-integration.md#changing-the-memory-mode)).

Otherwise (`separate`, or `Yes`), work in the **caller**, on the GPU
branch of the call-site guard:

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, copy, `std::swap` of the
   data, a host loop, I/O, a host library call). In `separate` mode each
   one forces a transfer; in `managed` mode each one migrates the
   array's pages to the host and back. Both happen on every iteration.
2. **Move each such statement to the device**: write it as a
   `parallel loop` over raw pointers taken before the loop. A container
   assignment such as `u = u_new` becomes an element copy:
   ```cpp
   #pragma acc parallel loop                 // managed / unified
   for (int i = 0; i < n; ++i) u_p[i] = un_p[i];
   ```
   In `separate` mode the same loop names its arrays
   `present(u_p[0:n], un_p[0:n])`.
3. **`separate` only: open one data region around the loop**, with
   every array the loop's GPU code touches, shaped:
   `copy` for an array the host reads after the loop, `copyin` for one
   only read inside it, `create` for one written inside the loop before
   it is read and not read after it. When unsure, `copy`. The translated
   function keeps its own clauses; inside the region they find the data
   present and move nothing.
4. **A statement that cannot run on the device** (I/O, a host library,
   a diagnostic every N steps) stays on the host. In `separate` mode
   bracket it with `#pragma acc update self(...)` before and, if it
   writes, `#pragma acc update device(...)` after, executed only on the
   iterations that run it. In `managed` mode add nothing. If such a
   statement runs on **every** iteration, the data cannot stay on the
   device: leave the loop as it is and record the deferral (below).

That advection program's loop, `separate`, with the CPU branch kept as
written:

```cpp
  double* u_p = u.data();
  double* un_p = u_new.data();
#ifdef USE_OPENACC
#pragma acc data copy(u_p[0:n]) create(un_p[0:n])
#endif
  {
    while (t < t_final) {
      if (t + dt > t_final) dt = t_final - t;
#ifdef USE_OPENACC
      advection_kernel_openacc(u_p, un_p, n, dt, dx, a);
#pragma acc parallel loop present(u_p[0:n], un_p[0:n])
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
without the `#pragma acc data` line and without the `present(...)`
clause. That variant was built and verified for correctness on the test
machine, which lacks concurrent managed access; its speed-up there was
not measurable.

Rules:
- Take the raw pointers before the region and use only them inside it.
  A statement that reallocates a container (`resize`, `push_back`,
  assigning a vector of another size) invalidates them: it stays
  outside the region.
- Inside a `separate` data region the host copy is stale until the
  region ends or an `update self` runs.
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
#pragma acc parallel loop reduction(+:total) reduction(max:peak)
for (int i = 0; i < n; ++i) {
  total += a[i];
  peak = std::fmax(peak, a[i]);
}
```

Initialize reduction variables before the loop. Operators: `+`, `*`,
`max`, `min`, `&`, `|`, `^`, `&&`, `||`. Reductions reassociate on the
GPU, so a reduction never agrees bit for bit with the CPU.

Every launch of a loop with a `reduction` clause copies each reduction
variable to the device and back, in every memory mode: the transfer
notifier prints one `upload` and one `download` line per variable per
launch, with its name and size (`variable=total bytes=8`). Measured
with `nvc++` 25.7 on the loop above with a `float` sum added, called 4
and 8 times in a run: 4 and 8 `upload` lines and as many `download`
lines per variable, with `-gpu=mem:managed` and with
`-gpu=mem:separate`; the `float` printed `bytes=4`. These are not array
transfers: the transfer check in translation.md leaves them out.

## Private variables

Scalars declared inside the loop body are private to each iteration.
A scratch array used by each iteration needs `private`:

```cpp
#pragma acc parallel loop private(work[0:nk])
for (int col = 0; col < ncol; ++col) {
  for (int k = 0; k < nk; ++k) work[k] = in[col * nk + k];
  // ... column solve on work ...
}
```

## Routine directive

A function called from inside a compute region must be compiled for the
device. Put `#pragma acc routine seq` on the line before the function,
and give it a definition the calling translation unit can see (an
`inline` function in a header):

```cpp
#pragma acc routine seq
inline int periodic_index_device(int i, int n) {
  return ((i % n) + n) % n;
}
```

`seq` means one GPU thread runs the call; it is the usual choice for
helpers. A region that calls a function defined in another translation
unit without the directive compiles, then fails to link:
`nvlink error : Undefined reference to '<mangled name>'`. Where the
device version lives
and how it is tested is Phase 3:
[device-utils.md](device-utils.md). Do not make helper functions
separate porting targets.

Standard math functions from `<cmath>` (`std::sin`, `std::fabs`,
`std::fmax`, ...) are available inside regions as they are.

## Ifdef Guard Pattern

Files in `{parent}/openacc/` are GPU-only: the build compiles them only
when `USE_OPENACC=1`. Write directives in them directly, with no
`#ifdef` around them.

`#ifdef {include_guard}` belongs in exactly two places:

1. **Call sites** (Phase 4e), switching between the original and the
   translated function:
   ```cpp
   #ifdef USE_OPENACC
     compute_kernel_openacc(input, output, nx, ny, nz);
   #else
     compute_kernel(input, output, nx, ny, nz);
   #endif
   ```
2. **The standalone test**, around the GPU comparison block and its
   `#include`s (Phase 4b and 4d).

## Common Pitfalls

1. **External library flags.** Pass `-acc=gpu`, `-gpu=...` and
   `-DUSE_OPENACC` to the project's own sources only, never to vendored
   or third-party code.
2. **Containers or `this` in a region.** See
   [Containers and class members](#containers-and-class-members).
3. **`[start:length]`, not `[start:end]`.** `p[i0:i1]` from a Fortran
   habit copies `i1` elements starting at `i0`.
4. **Nested parallelism.** A region cannot launch another region. If
   function A's region calls function B, B becomes a device routine
   (`#pragma acc routine seq`), not a second translation target with
   its own `parallel loop`.
5. **Exactly zero difference.** An elementwise kernel with no reduction
   can match the CPU bit for bit; see
   [A difference of exactly zero deserves a second look](../../../references/verification-guide.md#a-difference-of-exactly-zero-deserves-a-second-look)
   before accepting it.
6. **Floating-point order.** GPU results may differ from the CPU in the
   last bits (FMA contraction, reduction order). The comparison harness
   tolerances cover this; loosen them only for genuine noise.
