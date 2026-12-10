# OpenMP Offload Patterns and Pitfalls — Fortran + OpenMP

Flavor pack: `flavors/fortran/openmp/`. Used in translate-function
phase 4c. Read `config.json:memory_mode` before adding `map` clauses.

This is **OpenMP target offload** (GPU), not host multithreading.
Every GPU construct begins with `!$omp target`. The directive model
mirrors OpenACC closely — `target teams distribute parallel do` is the
analog of `acc parallel loop`, and `map(...)` clauses are the analog of
`copyin`/`copyout`/`copy`.

## Core Directives

### Target Teams Distribute Parallel Do

The most common pattern — offload a loop nest to the GPU and
parallelize it across teams and threads:

```fortran
!$omp target teams distribute parallel do collapse(3)
do k = 1, nz
  do j = 1, ny
    do i = 1, nx
      a(i,j,k) = b(i,j,k) * c(i,j,k)
    end do
  end do
end do
!$omp end target teams distribute parallel do
```

- `target` — move execution to the device.
- `teams` — create a league of teams (like CUDA blocks / OpenACC
  gangs).
- `distribute` — spread loop iterations across teams.
- `parallel do` — run a team's iterations on its threads.
- `collapse(N)` merges N tightly nested loops for more parallelism —
  same meaning as OpenACC. Use on independent, tightly nested loops.
- Add `simd` (`... parallel do simd`) to request vectorization of the
  innermost loop; start without it and add only if it helps.

**Always write the matching `!$omp end target teams distribute
parallel do`** in the same edit (Fortran block form requires it).

### Splitting the combined construct

When teams need to share work other than a single loop, split the
construct:

```fortran
!$omp target teams
  !$omp distribute parallel do collapse(2)
  do j = 1, ny
    do i = 1, nx
      a(i,j) = b(i,j) + c(i,j)
    end do
  end do
  !$omp end distribute parallel do
!$omp end target teams
```

Prefer the combined `target teams distribute parallel do` form unless
you specifically need multiple distributed loops inside one `target
teams` region.

### Map Clauses — Memory-Mode Policy

**Read `config.json:memory_mode` before adding any `map` clause.** This
section is the pack's one statement of what each mode writes; the other
files of the pack point here.

| `memory_mode` | nvfortran flags | In the translated routine | At the caller |
|---------------|-----------------|---------------------------|---------------|
| `separate` | `-mp=gpu -gpu=ccNN,mem:separate` | compute directives | one `!$omp target data` region around the loop that calls it ([below](#separate--explicit-data-management)) |
| `managed` | `-mp=gpu -gpu=ccNN,mem:managed` | compute directives only | nothing |
| `unified` | `-mp=gpu -gpu=ccNN,mem:unified` | compute directives only | nothing |

**No mode writes `!$omp requires unified_shared_memory`.** `nvfortran`
25.7 stops the compile of a file that carries the line unless the flag
is `-gpu=mem:unified`. With `mem:managed`, with `mem:separate` and with
no `-gpu=mem` option it printed this and built nothing:

```text
NVFORTRAN-F-1277-OpenMP unified_shared_memory clause is used in the requires construct but the application is not compiled with -gpu=unified.
```

The same file without the line built in all three modes, so one source
serves every mode.

**What was run.** Every statement in this section that says "observed"
comes from `nvfortran` 25.7-0 (NVIDIA HPC SDK 25.7) on an RTX 5070
Laptop GPU (compute capability 12.0) under WSL 2, in `separate` and in
`managed`, with the transfers read from the runtime's
`NVCOMPILER_ACC_NOTIFY=3` output (one line per kernel launch and per
data transfer). Other compiler versions were not run. **No run backs
any statement about `unified`:** the test machine has no unified
memory, and a program built with `-gpu=mem:unified` stops there at
start-up with `Accelerator Fatal Error: The application was compiled
with -gpu=unified, but this platform does not support Unified Memory.`
For `unified` only the compile was observed: the same source built with
`-gpu=mem:unified`, with and without the `requires` line.

Without a `map` clause, an array referenced in a `target` region is
mapped `tofrom` when it is not on the device already: in `separate`
mode **doing nothing still copies**, on every call.

#### `managed` or `unified` — compute directives only

When `memory_mode` is `managed` or `unified`, write none of these, in
the translated routine or at the caller:

- `!$omp target data` / `!$omp end target data`
- `!$omp target enter data` / `!$omp target exit data`
- `map(...)` on any `target` construct
- `!$omp target update`
- `!$omp requires` (no mode writes it, see above)

Write **compute directives only**:

```fortran
!$omp target teams distribute parallel do collapse(3)
do k = 1, nz
  do j = 1, ny
    do i = 1, nx
      c(i,j,k) = a(i,j,k) + b(i,j,k)
    end do
  end do
end do
!$omp end target teams distribute parallel do
```

Observed in `managed` (`unified`: not run):

- **Nothing moves for an array in managed memory.** A region with no
  `map` clause that references an allocatable array, a pointer array
  allocated with `allocate`, or an automatic array (`real(8) ::
  tmp(n)` in a subroutine) printed no `upload` or `download` line, and
  the result was right.
- **A fixed-size array is not in managed memory.** `real(8) :: w(3)`
  local to the routine, `real(8) :: f(1000)` in the main program and a
  fixed-size module array were each copied to the device before the
  region and back after it, on every call. The result was right.
- **Neither is an array allocated in a file compiled without the
  flag.** With the main program compiled by plain `nvfortran -O2` and
  only the kernel's file by `-mp=gpu -gpu=cc120,mem:managed`, the main
  program's allocatable array was copied both ways on every call. So
  the GPU path compiles **every** project source with the same
  `-mp=gpu -gpu=ccNN,mem:<mode>` flags
  ([build-integration.md](build-integration.md#memory-mode)).
- **Small transfers that stay:** a `reduction` scalar moves (8 bytes
  each way), and a module allocatable that the region references by
  name uploads its descriptor (`variable=descriptor`, 128 bytes for a
  rank-1 array) on each call; its data does not move.
- **A data region adds nothing.** `!$omp target data map(tofrom: u,
  u_new)` around three calls moved no data, and the result was right
  with and without it.
- **`!$omp target update` stops the program.** `!$omp target update
  from(u_new)` on a managed array ended the run on the test machine
  with `Accelerator Fatal Error: call to cuMemPrefetchAsync returned
  error 101 (CUDA_ERROR_INVALID_DEVICE): Invalid device`.

**Anti-patterns (never in `managed` or `unified` mode):**

```fortran
! BAD — data region on a kernel: moves nothing in managed memory
!$omp target data map(to: uh, hin) map(tofrom: h)
!$omp target teams distribute parallel do
  ...
!$omp end target teams distribute parallel do
!$omp end target data

! BAD — explicit map(from:) of a prognostic field
!$omp target teams distribute parallel do map(from: h)
```

After Phase 4c, lint each translated file; no output means clean. In
sibling mode that is each `{parent}/openmp/*_openmp.f90`; in inline
mode, the original file you edited:

```bash
# every memory mode
grep -niE '^ *!\$omp.*\brequires\b' \
  src/physics/openmp/compute_kernel_openmp.f90
# managed and unified only
grep -niE '^ *!\$omp.*\b(target +data|target +enter +data|target +exit +data|target +update|map *\()' \
  src/physics/openmp/compute_kernel_openmp.f90
```

Sibling mode, every tree at once (same two rules):

```bash
find . -path '*/openmp/*_openmp.f90' -print0 | \
  xargs -0 grep -niE '^ *!\$omp.*\brequires\b'
find . -path '*/openmp/*_openmp.f90' -print0 | \
  xargs -0 grep -niE '^ *!\$omp.*\b(target +data|target +enter +data|target +exit +data|target +update|map *\()'
```

Remove every line a command prints, then run it again. Phase 4d then
checks at run time that no array moves (its array-transfer count).

#### `separate` — explicit data management

When `memory_mode` is `separate`, the translated routine carries
compute directives and the **caller** owns residency: one `!$omp target
data` region around the loop that calls the routine, not around every
kernel inside it. Phase 4e writes that region; the routine needs no
change for it.

```fortran
! GOOD — hoisted outside the per-timestep kernel calls
!$omp target data map(to: grid_metrics) map(tofrom: state)
  do step = 1, nsteps
    call kernel_a(state, ...)   ! state already on device
    call kernel_b(state, ...)
  end do
!$omp end target data

subroutine kernel_a(state, ...)
  !$omp target teams distribute parallel do
  ! state is found in the device data environment automatically
  ...
  !$omp end target teams distribute parallel do
end subroutine
```

| Clause | Direction | When to use (separate mode) |
|--------|-----------|----------------------------|
| `map(to:x)` | CPU → GPU | Read-only on GPU |
| `map(from:x)` | GPU → CPU | Write-only on GPU |
| `map(tofrom:x)` | Both ways | Read-write on GPU (the implicit default) |
| `map(alloc:x)` | Allocate only | Temporary GPU scratch |

Observed in `separate`:

- **Without a data region the routine is right and copies on every
  call.** Three calls of a routine with two 8000-byte array arguments
  and no `map` clause uploaded and downloaded both arrays three times,
  the `intent(in)` one included. That is how the standalone test runs.
- **Inside a data region the routine copies nothing.** With `!$omp
  target data map(tofrom: u, u_new)` around the three calls, the arrays
  went up once at the region's start and came back once at its end.
- **`map(present, alloc: x)` does not compile.** `nvfortran` 25.7
  rejects the `present` modifier (`map(present, alloc: x)`,
  `map(present, to: x)`) with `NVFORTRAN-S-0034-Syntax error at or
  near :`. Write no `present` modifier; an array inside a data region
  needs no clause on the kernel.
- **A host statement inside the region sees stale data.** Between the
  region's start and its end the host copy of a mapped array is not
  updated by the device, and the device copy is not updated by the
  host. With `u = u_new` left as a host statement between the calls,
  three steps of `u_new = u + 1` ended with `u = 0.0`, its initial
  value, instead of `3.0`, and the program exited 0.

So, for the caller's loop (Phase 4e, "Data region at the caller"):

1. Put `!$omp target data map(tofrom: ...)` before the loop and `!$omp
   end target data` after it, naming every array the routine's `target`
   regions reference. `tofrom` is right for each of them; it costs one
   copy at each end of the region.
2. For each statement inside the loop that reads or writes one of those
   arrays, other than the call itself:
   - an assignment or a loop over the arrays becomes a `target` loop
     (observed: right result, each array uploaded once and downloaded
     once for the three calls):
     ```fortran
     !$omp target teams distribute parallel do
     do i = 0, n-1
       u(i) = u_new(i)              ! was: u = u_new
     end do
     !$omp end target teams distribute parallel do
     ```
   - a statement that cannot run on the device (I/O, a call into a
     library) keeps its place, with `!$omp target update from(x)`
     before it for each mapped array it reads and `!$omp target update
     to(x)` after it for each mapped array it writes (observed: right
     result; each directive copies the whole array each time it runs).
3. Write every line these steps add inside an `#ifdef {INCLUDE_GUARD}`
   branch, and leave each original statement in the `#else` branch, so
   the CPU build compiles the code it compiled before. The `#` of each
   preprocessor line stands in column 1. Sibling mode:
   ```fortran
   #ifdef USE_OPENMP
     !$omp target data map(tofrom: u, u_new)
   #endif
     do step = 1, nsteps
   #ifdef USE_OPENMP
       call advance_openmp(u, u_new, n)
       !$omp target teams distribute parallel do
       do i = 0, n-1
         u(i) = u_new(i)
       end do
       !$omp end target teams distribute parallel do
   #else
       call advance(u, u_new, n)
       u = u_new
   #endif
     end do
   #ifdef USE_OPENMP
     !$omp end target data
   #endif
   ```
   The loop index (`i` here) is an integer the caller declares. In
   inline mode the call has one name on both paths and stays outside
   the guard; the guarded lines are the data region and each rewritten
   statement.

**Never** put `map(to:)`/`map(tofrom:)` on a `target teams distribute
parallel do` that is called inside a hot loop — that is a per-iteration
transfer by construction.

### Column Algorithms (vertical sweeps)

For tridiagonal / column-wise algorithms where an outer loop over
`(j,i)` wraps a sequential inner `k` sweep:

```fortran
!$omp target teams distribute parallel do collapse(2) private(work)
do j = js, je
  do i = is, ie
    do k = 1, nk            ! plain inner loop — sequential per thread
      work(k) = ...
      ! tridiagonal solve using work(1:nk)
    end do
  end do
end do
!$omp end target teams distribute parallel do
```

- `collapse(2)` over `(j,i)` for GPU parallelism.
- The inner `k` loop has no directive — it runs sequentially within
  each thread (the analog of OpenACC `!$acc loop seq`).
- `private(work)` for per-column scratch; size the array to the maximum
  column depth (e.g. `work(nk_max)`).

### Reductions

```fortran
!$omp target teams distribute parallel do reduction(+:total) &
!$omp& reduction(max:maxv)
do i = 1, n
  total = total + a(i)
  maxv = max(maxv, a(i))
end do
!$omp end target teams distribute parallel do
```

Supported reduction operators: `+`, `*`, `max`, `min`, `.and.`,
`.or.`, `iand`, `ior`. Initialize reduction variables **before** the
region. Use `&` continuation for long directive lines.

### Private Variables

Scalar temporaries used inside a loop are usually privatized
automatically. If values are wrong or the compiler warns:

```fortran
!$omp target teams distribute parallel do private(temp, scratch)
do i = 1, n
  temp = a(i) * 2.0
  b(i) = temp + 1.0
end do
!$omp end target teams distribute parallel do
```

Arrays used as scratch inside the loop need explicit `private`.

### Declare Target (device routines)

Utility functions called from GPU kernels (index calculators, math
helpers, boundary functions) need `!$omp declare target` so they can
run on-device. This is the OpenMP analog of OpenACC `!$acc routine
seq`:

```fortran
function periodic_index_device(i, N) result(idx)
  !$omp declare target
  integer, intent(in) :: i, N
  integer :: idx
  idx = modulo(i, N)
end function
```

**Placement:** first line inside the routine body, after the
`function`/`subroutine` statement, before `implicit none` and
declarations. A module-level `!$omp declare target(name)` listing
form also exists; the inside-the-routine form is the most robust.

Where the annotated routine lives is Phase 3 — read exactly one
guide from [device-utils.md](device-utils.md) per
`translation_mode`. Do **not** make utility functions separate
porting targets.

## Ifdef Guard Pattern

**Where `#ifdef` guards go — and where they don't:**

Translated files in `{parent}/openmp/` are **pure GPU code** — they are
only compiled when GPU flags are active.

**Do NOT wrap `!$omp target` directives in `#ifdef {INCLUDE_GUARD}`
inside `{parent}/openmp/` files.** That guard is redundant (the file is
never built without `-mp=gpu`) and is a common mistake. Write
directives directly:

```fortran
! In src/physics/openmp/solver_openmp.f90 (GPU-only file):
!$omp target teams distribute parallel do collapse(2)
do j = 1, ny
  do i = 1, nx
    a(i,j) = b(i,j) + c(i,j)
  end do
end do
!$omp end target teams distribute parallel do
```

`#ifdef` guards belong in **two places only**:

1. **Call sites** (integration, Phase 4e) — switching between the
   original and translated function:
   ```fortran
   #ifdef USE_OPENMP
     call compute_kernel_openmp(args)
   #else
     call compute_kernel(args)
   #endif
   ```
2. **Test harnesses** (`.F90` files) — optionally running the GPU
   comparison block.

### Build-system exception (makedep)

Some build systems (e.g. FMS `makedep`) scan `#ifdef` at configure time
**without** `-DUSE_OPENMP`. Module-level `#ifdef` guards can break
dependency generation. If `.nsight-ai-port/build_notes.txt` documents this, keep
`!$omp` directives unconditional in source files compiled with
`-mp=gpu`, and restrict CPU/GPU dispatch to call sites only.

## Common Pitfalls

### 1. Unpaired directives

Every `!$omp target data` needs `!$omp end target data`. The block form
of `!$omp target teams distribute parallel do` needs its matching
`!$omp end target teams distribute parallel do`. **Always write both
the open and close directive in the same edit.**

### 2. Implicit tofrom mapping (the OpenMP default)

Arrays referenced inside a `target` region are implicitly mapped
`tofrom` if not otherwise specified. In `separate` mode that means a
naive kernel silently copies arrays in **and** out on every call: put
the `target data` region around the caller's loop (Phase 4e). In
`managed` mode an array in managed memory does not move and needs
nothing; a fixed-size array is still copied on every call. See
[Map Clauses — Memory-Mode Policy](#map-clauses--memory-mode-policy).

### 3. External library flags

**Never** pass `-mp=gpu`, `-gpu=...`, or `-DUSE_OPENMP` to external
library compilations. Offload flags must be scoped to the project's own
source code only.

Bad: `$(FC) -mp=gpu -c external_lib/solver.f90`
Good: `$(FC) -c external_lib/solver.f90` (no GPU flags)

### 4. Module compile order

Fortran modules must be compiled before files that `USE` them. When
adding `USE translated_mod` to a file, ensure the Makefile compiles the
translated module first. The translated file in `{parent}/openmp/`
defines a module the test program `USE`s — build order must reflect it.

### 5. Array indexing

Fortran arrays are 1-based by default. OpenMP preserves this. Do not
shift to 0-based indexing. When comparing CPU vs GPU results, use the
same index ranges.

### 6. Compiler-specific flags

nvfortran uses different flags than gfortran:

| gfortran | nvfortran | Purpose |
|----------|-----------|---------|
| `-ffree-form` | `-Mfree` | Free-format source |
| `-fpp` / `-cpp` | `-Mpreprocess` | Preprocessing |
| `-ffixed-line-length-none` | `-Mextend` | Long lines |
| `-fopenmp -foffload=nvptx-none` | `-mp=gpu` | **OpenMP GPU offload** |

**Never use `-fopenmp` with nvfortran for GPU offload — use
`-mp=gpu`.** `-fopenmp` on nvfortran enables host multithreading only,
not device offload. Use `findstring` in Makefiles for compiler
detection, not `ifeq ($(FC),nvfortran)`:

```makefile
ifneq (,$(findstring nvfortran,$(FC)))
  FFLAGS += -mp=gpu -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
endif
```

`GPU_CC` and `MEMORY_MODE` are the build file's variables from
[build-integration.md](build-integration.md#makefile-patterns).

### 7. `default(none)` requires explicit data-sharing

If a `target` directive uses `default(none)`, every variable must be
listed in a data-sharing or `map` clause or the compile fails. This is
strict but catches accidental host-variable capture. Either list all
variables explicitly or omit `default(none)`.

### 8. Data already on GPU (separate mode)

When `memory_mode` is `separate` and a kernel is nested inside a
hoisted `target data` region, the arrays are found automatically in the
device data environment — do not re-`map` them, and do not write the
`present` modifier: `nvfortran` 25.7 rejects `map(present, alloc: x)`
as a syntax error. In `managed`/`unified` mode, omit data regions
entirely.

### 9. Derived types on the GPU boundary

**Do NOT reference derived types inside an `!$omp target` region.**
OpenMP must map the whole structure (including allocatable components
and pointers), causing mapping overhead and deep-copy faults.
Dereference the components you need into flat local pointers or scalars
*before* the region, and use only those inside it.

The restriction is on the **region**, not the signature, and that holds
in both `translation_mode`s: the translated routine keeps its original
arguments, derived-type dummies and all. Only the flat locals may be
referenced inside the region.

```fortran
real, pointer :: dx(:,:)
dx => grid%dx                  ! before the region
!$omp target teams distribute parallel do
! ... dx(i,j) only, never grid%dx ...
```

For the sibling-mode entry point and dispatcher, see "GPU entry points
and derived types" in
[translation-sibling.md](translation-sibling.md); for inline mode, see
"Derived-type arguments (inline)" in
[translation-inline.md](translation-inline.md). A Phase 2 decoupling
refactor is the remedy only when a component cannot be flattened at
all — see refactoring.md.

### 10. Allocatable arrays in modules (separate mode)

When `memory_mode` is `separate`, module-level allocatable arrays need
explicit mapping at hoisted scope:

```fortran
!$omp target enter data map(to: module_array)
! ... use module_array in kernels (found in device data env) ...
!$omp target exit data map(delete: module_array)
```

Observed in `separate` on `nvfortran` 25.7: with the `enter data`
directive a module allocatable was uploaded once for three calls of a
kernel that references it by name; without it, it was uploaded and
downloaded on each call.

In `managed`/`unified` mode, do not add enter/exit data: a module
allocatable is in managed memory and its data does not move (observed
in `managed`; `unified` not run).

### 11. Floating-point precision

GPU floating-point operations may execute in a different order than the
CPU, producing small numerical differences. This is expected. Use
tolerances when comparing:
- Single precision: abs_tol=1e-5, rel_tol=1e-4
- Double precision: abs_tol=1e-12, rel_tol=1e-10

### 12. Nested offload / declare target

A `target` region **cannot launch another `target` region**. If a
kernel calls a routine that itself contains compute, mark the callee
`!$omp declare target` (it runs as a device routine), do not give it
its own `target` region. Never translate both a caller and a callee
with independent `target` regions if the caller invokes the callee.

### 13. Teams / threads / SIMD tuning

For fine-tuning (usually not needed initially):

```fortran
!$omp target teams distribute parallel do simd &
!$omp& num_teams(256) thread_limit(128)
```

- `teams` ↔ CUDA blocks / OpenACC gangs
- `parallel do` threads ↔ OpenACC workers/vectors
- `simd` ↔ vector lanes

Start with plain `!$omp target teams distribute parallel do` and let
the compiler choose `num_teams` / `thread_limit`.
