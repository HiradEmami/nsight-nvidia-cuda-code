# Translation Guide — Inline Mode — Fortran + OpenMP offload

**Read this file only when `config.json:translation_mode` is
`"inline"`.** For the default `"sibling"` mode read
[translation-sibling.md](translation-sibling.md) instead — do not mix the two.

Flavor pack: `flavors/fortran/openmp/`. This guide covers **Phase 4**
(per-function translation) for inline mode. Phase 3 device utilities
live in [device-utils-inline.md](device-utils-inline.md). For directive
syntax and pitfalls use [patterns.md](patterns.md); for the
verification protocol use
[verification-guide.md](../../../references/verification-guide.md).

This is **OpenMP target offload**, not host multithreading. Use
`-mp=gpu` on nvfortran (never `-fopenmp`); gfortran uses `-fopenmp
-foffload=nvptx-none`.

## What inline mode is

The GPU version is produced by **editing the original function in
place** instead of writing a separate
`{parent}/openmp/{function}_openmp.f90`. This works because `!$omp`
directives are inert comments without `-mp=gpu`, so one source
serves both the CPU and GPU build paths. A renamed, frozen copy of
the original becomes the CPU reference for the standalone test.

### Inline vs sibling at a glance

| Concern | Sibling (translation-sibling.md) | Inline (this file) |
|---------|--------------------------|--------------------|
| Translated code | new `_openmp` file | original file, edited in place |
| CPU reference | untouched original (in tree) | renamed frozen copy in `openmp/` |
| Test compares | original vs `_openmp` | reference copy vs in-place original |
| Call-site `#ifdef` | selects `_openmp` | usually none (see Phase 4e) |
| Device utilities | renamed `_device` module | annotate originals in place |
| Exec marker | at call site | inside the in-place function |

## Directory layout (inline)

| Artifact | Path |
|----------|------|
| In-place GPU code | original `{parent}/{source}.f90` (edited) |
| CPU reference copy | `{parent}/openmp/{function}_reference.f90` |
| Standalone test | `{parent}/openmp/test/test_{function}/` |

The reference copy is a **test-only** artifact. It must NOT be
linked into the main project — its procedure keeps the original
logic and would collide at link time with the in-place version,
which retains the original name.

---

## Phase 4: Per-Function Translation

## Phase 4a: Build System Exploration

`.nsight-ai-port/build_notes.txt` should exist. If not, generate it
from [build-integration.md](build-integration.md).

Read it before scaffolding so this function's GPU build uses the
project guard and OpenMP GPU flags, not a guessed toolchain.

---

## Phase 4b: Scaffold (reference copy + test)

**Prerequisite — externally callable.** Confirm the target can be
called from a standalone program (via `USE module_name`). If it is
nested inside a `program ... contains` block or relies on
host-associated state, the Phase 2 refactoring was not completed —
STOP and explain the blocker to the user. Do NOT substitute
whole-program verification.

### Steps

1. **Read the function** — signature, `USE` dependencies, input /
   output arrays and shapes, module-level variables used.

2. **Snapshot the pristine original BEFORE any edits.** Copy the
   target function into `{parent}/openmp/{function}_reference.f90`,
   renaming the module to `{module}_reference_mod` and the procedure
   to `{function}_reference`. Take the body from untouched source
   (e.g. `git show HEAD:{file}`). Keep the signature, `use`
   dependencies, and logic identical — only the module / procedure
   names change. Add **no** directives.

   ```fortran
   ! src/physics/openmp/compute_kernel_reference.f90
   module solver_reference_mod
     implicit none
   contains
     subroutine compute_kernel_reference(input, output, nx, ny, nz)
       ! exact copy of the original body — no directives
     end subroutine compute_kernel_reference
   end module solver_reference_mod
   ```

3. **Write the test**
   `{parent}/openmp/test/test_{function}/test_{function}.F90`. Use
   **unit-scale** inputs (physics-appropriate, fast) — do NOT copy
   sizes from the active `config.json:problems[]` entry. Call
   `{function}_reference` for
   the baseline; the `#ifdef {INCLUDE_GUARD}` block (empty now, filled
   in 4d) will call the **in-place** `{function}`:

   ```fortran
   program test_compute_kernel
     use solver_reference_mod   ! frozen CPU baseline
     use solver_mod             ! in-place (GPU) version
     implicit none
     ! Test extents: pick them from the function's own real extents
     ! (rank, aspect ratio, halo width). The values below are only a
     ! placeholder for a 3-D structured field.
     integer, parameter :: nx=100, ny=100, nz=50
     real, allocatable :: input(:,:,:), output(:,:,:)

     allocate(input(nx,ny,nz), output(nx,ny,nz))
     call random_number(input)

     ! Baseline from the frozen reference copy:
     call compute_kernel_reference(input, output, nx, ny, nz)
     ! Smoke fingerprint only — NOT a correctness gate (a bare sum lets
     ! opposite-sign errors cancel; see references/verification-guide.md).
     print *, 'Output mean|v|:', sum(abs(output)) / size(output)

   #ifdef {INCLUDE_GUARD}
     ! GPU comparison block — EMPTY for now (filled in Phase 4d).
   #endif

     print *, 'TEST PASSED'
     deallocate(input, output)
   end program
   ```

4. **Hook the reference file + test into the build as a test-only
   target.** Do NOT add `{function}_reference.f90` to the main
   project sources. Reference in-tree sources via `-I`, no copies.
   The test must compile under both paths.

5. **Write the manifest:**
   ```json
   {"test_executable": "/abs/path/to/test_compute_kernel"}
   ```
   The value is the absolute path of the test binary the
   `USE_OPENMP=1` build produces. The commands of this guide write it
   as `{test_executable}` and run from the source root, the directory
   that holds `.nsight-ai-port/`.

6. **Verify** (`USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh`
   then run the test), **commit**, and update `progress.json` (`phases.scaffold`,
   `test_dir`, `test_executable`).

At this point the in-place function is still the unmodified
original, so reference vs in-place trivially match.

---

## Phase 4c: Accelerate (edit in place)

Edit the original function **in place**, one chunk at a time. See
[patterns.md](patterns.md) for directive guidance.

- **Directives go in bare** (`!$omp ...`) — inert on CPU, active
  under `-mp=gpu`. Do NOT `#ifdef`-guard bare directives in the
  function you are translating. (The one place this guide guards
  directives is the caller's loop in `separate` mode, Phase 4e step 4,
  where they come with statements that replace host statements.) Keep
  every `target teams distribute parallel do` paired with its matching
  `!$omp end ...` directive.
- **Any non-directive change** (construct substitution, manual
  restructuring, `separate`-mode changes that alter host semantics)
  MUST be guarded so the CPU build keeps compiling and producing the
  baseline result:
  ```fortran
  #ifdef {INCLUDE_GUARD}
    ! GPU-adapted statements
  #else
    ! original statements (unchanged)
  #endif
  ```
- **Memory-mode data clauses** — read `config.json:memory_mode`.
  Details in
  [patterns.md](patterns.md#map-clauses--memory-mode-policy):

  | Mode | In the in-place function |
  |------|--------------------------|
  | `managed` / `unified` | Compute directives only — no `target data`, no `map(...)`, no `target update` |
  | `separate` | Compute directives; the `!$omp target data` region goes around the caller's loop in Phase 4e |

  No mode writes `!$omp requires unified_shared_memory`: `nvfortran`
  25.7 aborts the compile of a file that carries it under
  `-gpu=mem:managed` and under `-gpu=mem:separate`
  (`NVFORTRAN-F-1277`). `unified` follows the `managed` rules; no run
  backs it (patterns.md, "What was run").
- **Device callees** rely on the in-place `!$omp declare target`
  added in Phase 3 — no separate device module.

Per chunk: edit → lint → verify CPU build + `USE_OPENMP=1` build +
test → git commit. The lint runs on the original file you edited; no
output means clean:

```bash
# every memory mode
grep -niE '^ *!\$omp.*\brequires\b' src/physics/solver.f90
# managed and unified only
grep -niE '^ *!\$omp.*\b(target +data|target +enter +data|target +exit +data|target +update|map *\()' \
  src/physics/solver.f90
```

Remove every line a command prints, then run it again.

### Derived-type arguments (inline)

The inlined top-level function **keeps its original signature**,
including derived-type dummy arguments. Do NOT rewrite the public
signature to flat arrays.

The "no derived types across the GPU boundary" restriction applies
only **inside** the `!$omp target` compute regions, not at the
function boundary. Before each region, dereference the derived-type
components you need into local plain-array pointers / scalars, and
reference only those flat locals inside the region:

```fortran
subroutine compute_kernel(state, h, is, ie, js, je, nk)
  type(grid_type), intent(in) :: state       ! signature unchanged
  real, intent(inout) :: h(is:ie, js:je, nk)
  real, pointer :: dx(:,:), dy(:,:)
  dx => state%dx                             ! flatten before region
  dy => state%dy
  !$omp target teams distribute parallel do collapse(2)
  do j = js, je
    do i = is, ie
      h(i,j,1) = h(i,j,1) * dx(i,j) / dy(i,j) ! flat locals only
    end do
  end do
  !$omp end target teams distribute parallel do
end subroutine
```

Rules:
- No derived-type variable may be referenced **inside** an `!$omp
  target` region, and none may be passed to an `!$omp declare
  target` device callee — pass the flat locals instead.
- `separate` mode: place the flat locals (not the derived type) in
  the hoisted `!$omp target data` clauses.
- `managed` / `unified` mode: flatten the same way; the region then
  references plain arrays, which is what the memory-mode policy was
  run on.

**STOP and ask the user** only when a needed component genuinely
cannot be flattened to a plain array/scalar before the region —
e.g. an array of derived types, deeply nested allocatable
components, or a polymorphic type that must be touched inside the
loop. Do not restructure these silently or change the public
signature.

---

## Phase 4d: Verify Numerical Correctness

The comparison harness ships with the skill as compilable source.
Do not re-derive it. Copy it **once for the whole port** at the
source root — see
[verification-guide.md](../../../references/verification-guide.md#one-copy-per-port-at-the-source-root):

```bash
mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test"
cp assets/test-harness/compare_field.f90 \
   "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test/"
```

Module `nsight_port_compare`:

| Call | What it does |
|------|--------------|
| `tolerances_for(sample)` | kind-aware defaults, then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `compare_field(candidate, reference, tol [, weight])` | generic over `real32`/`real64` at ranks 1–3 |
| `report_and_gate(result, tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst index; returns `.true.` on pass |

Fill the `#ifdef {INCLUDE_GUARD}` block to call the **in-place**
`{function}` and compare against `{function}_reference`. Allocate a
second output array for the in-place call:

```fortran
#ifdef {INCLUDE_GUARD}
  block
    use nsight_port_compare
    real, allocatable :: output_candidate(:,:,:)
    type(compare_tolerances) :: tol
    type(compare_result) :: res

    allocate(output_candidate, mold=output)
    call compute_kernel(input, output_candidate, nx, ny, nz)
    tol = tolerances_for(output(1,1,1))
    res = compare_field(output_candidate, output, tol)
    if (.not. report_and_gate(res, tol, 'compute_kernel')) stop 1
  end block
#endif
```

One `report_and_gate` per output field. `wmad` is the gate.
`n_exceed` and the worst index make an outlier failure reviewable.

An outlier-only failure (`wmad` passes, `n_exceed` small and
scattered through low-magnitude cells) may be algorithmic numerics.
Review it; you may then raise `REL_FLOOR` or set
`MAX_REL_CHECK=off`, recording the reasoning in `progress.json`.
See
[Reviewing an outlier failure](../../../references/verification-guide.md#reviewing-an-outlier-failure)
for what must never be waived.

`{function}_reference` is a verbatim frozen copy of the original.
It must never receive directives, and must never be regenerated
from the now-modified `{function}` — that would compare the GPU
against itself and pass with a difference of exactly 0.0.

**Verify.** Build, then run the test with the runtime's notify output
on: `NVCOMPILER_ACC_NOTIFY=3` makes the `nvfortran` runtime print one
line per GPU kernel launch and one per data transfer, on stderr. Run
the block from the source root, the directory that holds
`.nsight-ai-port/`, with the path recorded in Phase 4b in place of
`{test_executable}`:

```bash
source .nsight-ai-port/env.sh && \
  USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh
source .nsight-ai-port/env.sh
mkdir -p "${NSIGHT_AI_PORT_BUILD_DIR:?}/gpu"
V="$NSIGHT_AI_PORT_BUILD_DIR/gpu/verify_{function}.txt"
N="$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_{function}.txt"
NVCOMPILER_ACC_NOTIFY=3 "{test_executable}" > "$V" 2> "$N"; echo "exit $?"
grep -E 'VERIFICATION|TEST' "$V"                                 # every label PASSED
grep -ci '^launch CUDA kernel .* function={function} ' "$N"      # launches: 1 or more
grep -cE '^(upload|download) CUDA data .*variable=[^ ]+\(' "$N" || true  # array transfers
```

The run must print `exit 0`, `VERIFICATION PASSED` for every label and
`TEST PASSED`, and a launch count of `1` or more. (The execution marker
is added in Phase 4e and counted there.)

- **Launch count `0`:** the loops ran on the host. The edited file was
  compiled without `-mp=gpu`, or the test called only the reference
  copy: a build-wiring bug, not a numerical one. The comparison still
  passes in that state, so fix the wiring before anything else.
  (Observed on `nvfortran` 25.7: the same test built without `-mp=gpu`
  passed and launched nothing.)
- **Array transfers** counts the `upload` and `download` lines that
  name an array (`variable=u_in(:)`); a scalar or a `descriptor` line
  is not counted.
  - `managed`, `unified`: the count must be `0`. Each counted line
    names the routine, the source line and an array that is not in
    managed memory: a fixed-size array, or one allocated in a file
    compiled without the memory flag
    ([patterns.md](patterns.md#managed-or-unified--compute-directives-only)).
    The result is still right; the array is copied on every call. An
    array the test program declares: make it allocatable, as the
    template's are, and run the block again. Any other array: append
    one line per array to `progress.json:notes`, `transfers:
    {file}:{function}: <array>: <bytes> bytes each call`, and go on.
  - `separate`: no count is required here. The standalone test has no
    data region, so every array the routine references goes up and
    comes back on each call.

Then the sanitizer run, read from its output and never from its exit
code:

```bash
source .nsight-ai-port/env.sh
S="$NSIGHT_AI_PORT_BUILD_DIR/gpu/sanitizer_{function}.txt"
NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer --padding 64 \
  "{test_executable}" > "$S" 2>&1 || true
if ! command -v compute-sanitizer >/dev/null 2>&1; then
  echo "SANITIZER NOT RUN (not installed)"
elif grep -qE '^========= Error: (Failed to initialize|Device not supported)' "$S"; then
  echo "SANITIZER NOT RUN"
elif grep -q '^========= ERROR SUMMARY: 0 errors' "$S"; then
  echo "SANITIZER PASSED"
else
  echo "SANITIZER FOUND ERRORS"
fi
```

The sanitizer check prints one verdict:

- `SANITIZER PASSED`: the tool attached and found no error.
- `SANITIZER FOUND ERRORS`: memory errors; the file lists each with the
  kernel and the `file:line` of the access. Fix them before going on.
- `SANITIZER NOT RUN`: the tool could not attach to the GPU. It still
  runs the program, unchecked, and its closing `ERROR SUMMARY` counts
  its own start-up errors, not memory errors. Append `sanitizer: not
  run: <its first "Error:" line>` to `progress.json:notes` and rely on
  the first run. `SANITIZER NOT RUN (not installed)`: append
  `sanitizer: not run: not installed` instead.

The command is fixed; do not shorten it to a plain `compute-sanitizer`
run of the test. `NVCOMPILER_ACC_POOL_ALLOC=0` turns off the compiler
runtime's memory pool and `--padding 64` adds a 64-byte padding buffer
after each allocation, so that an access past the end of an array is
reported in `separate` and in `managed` builds. `SANITIZER PASSED` does
not cover an access that lands inside another valid allocation.

Observed on inline-mode ports of a 1-D advection kernel made with
this pack (two 256-element `real(8)` arrays; HPC SDK 25.7, Compute
Sanitizer 2025.2.1, WSL 2), in `separate` and in `managed`: on the
correct port the block printed `SANITIZER PASSED`. With the loop bound
of the in-place function raised from `n-1` to `n+63`, the standalone
test still printed `VERIFICATION PASSED` and `TEST PASSED`, a plain
`compute-sanitizer` run of that binary ended `ERROR SUMMARY: 0 errors`
with exit code 0, and the block printed `SANITIZER FOUND ERRORS`. Its
file ended `ERROR SUMMARY: 66 errors`: 64 reports of `Invalid
__global__ read of size 8 bytes`, each naming a line of the loop in
the function's source file, and two of `Program hit CUDA_ERROR_UNKNOWN
(error 999)`.

See the `compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md`, section "memcheck reports 0 errors, data is
still corrupted → memory pool".

Must pass before integration. If the comparison fails: indexing, the
loop bounds of each `target` loop against the original's `do`
statements, a `map(...)` clause or data directive left in a `managed`
or `unified` file (run the lint of Phase 4c again and remove what it
prints), reductions, or GPU rounding (`ABS_TOL`/`REL_TOL`). Git commit.

---

## Phase 4e: Integrate

Because the in-place function serves both build paths, call sites
usually need **no** `#ifdef` dispatch. Integration is mainly:

1. **Exec marker.** Add the one-time marker **inside** the in-place
   function, guarded by the include guard. One marker per function:
   ```fortran
   #ifdef {INCLUDE_GUARD}
     logical, save :: marker_printed = .false.
     ...
     if (.not. marker_printed) then
       print *, 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: compute_kernel'
       marker_printed = .true.
     end if
   #endif
   ```
   Under MPI, add the rank-0 condition described in
   [GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker).
2. **Preprocessing + flags.** The edited `.f90` now contains
   `#ifdef`, so ensure `-Mpreprocess` (nvfortran) / `-cpp`
   (gfortran) is on its CPU compile line. On the GPU path add
   `-D{INCLUDE_GUARD}` and the offload / memory flags.
   nvfortran uses `-mp=gpu`, never `-fopenmp`:

   | `memory_mode` | nvfortran flags |
   |---------------|-----------------|
   | `separate` | `-mp=gpu -gpu=ccNN,mem:separate` |
   | `managed` | `-mp=gpu -gpu=ccNN,mem:managed` |
   | `unified` | `-mp=gpu -gpu=ccNN,mem:unified` (compiles on `nvfortran` 25.7; not run) |

   The flags go on every project source of the GPU path and on the
   link. No mode adds a `!$omp requires` line to the source.

   gfortran: `-fopenmp -foffload=nvptx-none`; not run for this pack,
   and it has no `-gpu=mem:` flag: see "Memory mode" in
   [build-integration.md](build-integration.md#memory-mode) before
   building a `managed` or `unified` port with it. Record the exact
   flags in `.nsight-ai-port/build_notes.txt`. Never pass offload flags
   or `-D{INCLUDE_GUARD}` to external libraries.
3. **No new main-project files** to wire — the reference file is
   test-only; the in-place file is already in the build.
4. **Data region at the caller (`separate` only).** In `managed` and
   `unified` mode the caller gets no directive: skip this step. In
   `separate` mode, when the call site sits inside a loop (a timestep,
   an iteration), apply the three steps at the end of
   [`separate` — explicit data management](patterns.md#separate--explicit-data-management)
   to that loop now: the `!$omp target data` region around the loop,
   and each statement in the loop that touches a mapped array moved to
   the device or bracketed with `target update`, every added line
   inside an `#ifdef {INCLUDE_GUARD}` branch. A host statement left as
   it is inside the region gives a wrong result with exit code 0; the
   GPU run of the dual-path verification is what catches it. A call
   site outside any loop gets no data region.
5. Run the full **dual-path verification** (CPU build+run, GPU
   build+run with the marker check, standalone test) per
   [verification-guide.md](../../../references/verification-guide.md).
   The standalone test must print `VERIFICATION PASSED` for every
   label and `TEST PASSED`, and now the marker once:
   ```bash
   "{test_executable}" | grep -c 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}'   # marker: 1
   ```
   Then run the sanitizer check of Phase 4d again, unless
   `progress.json:notes` already records `sanitizer: not run` for this
   machine; it must print `SANITIZER PASSED`.

Commit and update `progress.json` (`phases.integrate`, `status`,
`commit_hash`, `translated_functions`, `last_working_commit`).

---

## Resuming After Interruption

Read `.nsight-ai-port/progress.json` (and `porting_plan.json`):

1. Find the first function with `status != "completed"`.
2. Check which phases are done for that function.
3. Resume from the next incomplete phase.
4. Confirm a clean CPU build first:
   ```bash
   source .nsight-ai-port/env.sh && \
     bash .nsight-ai-port/build_correctness.sh
   ```
