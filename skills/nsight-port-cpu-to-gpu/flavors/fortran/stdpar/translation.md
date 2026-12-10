# Translation Guide (Phase 4 — Per-Function) — Fortran do concurrent

Flavor pack: `flavors/fortran/stdpar/`. The `translate-function`
subskill reads this file for **Phase 4** (per-function translation).
Phase 3 device utilities live in [device-utils.md](device-utils.md).

Translated code lives under `{parent}/stdpar/`. GPU builds use
`USE_STDPAR=1`, which the build turns into `nvfortran -stdpar=gpu
-gpu=ccNN,mem:{memory_mode} -DUSE_STDPAR` for every project Fortran
source. See [patterns.md](patterns.md) for the loop forms, the body
rules and the memory rule, and [build-integration.md](build-integration.md)
for the build wiring.

This pack accelerates **Fortran** with `do concurrent` loops, in
`sibling` translation mode only (`config.json:translation_mode` is
always `"sibling"`), with `config.json:memory_mode` `managed` or
`unified`. The steps below are a same-language port (`from_lang ==
to_lang == fortran`); a C/C++ codebase is never offered this pack.

Names used below:

| Name | Meaning |
|------|---------|
| `{parent}` | directory of the original source file, relative to `$NSIGHT_AI_PORT_SOURCE_DIR`. For a file at the source root it is `.`: paths drop the `{parent}/` prefix (`stdpar/{function}_stdpar.f90`), and that one `stdpar/` also holds the port's `stdpar/test/compare_field.f90` |
| `{function}` | the plan entry's procedure name, lower case |
| `{module}` | the module that holds the original `{function}` |
| `USE_STDPAR` in an `#ifdef`, a `-D` define or a build-file variable | `config.json:include_guard`, if the guard-name check in build-integration.md gave it another name; `USE_STDPAR=1` in front of a script never changes |
| `$NSIGHT_AI_PORT_SOURCE_DIR`, `$NSIGHT_AI_PORT_BUILD_DIR` | set by `.nsight-ai-port/env.sh` |
| `$SKILL_DIR` | the directory holding this skill's `SKILL.md` |

Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

## Directory Layout

Each original source file gets a **sibling** `stdpar/` directory in
the **same parent folder** as that source file — not one project-root
`stdpar/`. Nested codebases therefore have many `stdpar/` directories.

**Path rule:** for original `{parent}/{source}.f90` and target
procedure `{function}`:

| Artifact | Path |
|----------|------|
| Translated procedure | `{parent}/stdpar/{function}_stdpar.f90`, module `{function}_stdpar_mod`, procedure `{function}_stdpar` |
| Standalone test source | `{parent}/stdpar/test/test_{function}/test_{function}.F90` |
| Standalone test binary | `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}` (CPU build: `/cpu/`) |
| Device utilities | `{parent}/stdpar/device_utils.f90` (where the host utility lives) |
| Device util test | `{parent}/stdpar/test/test_device_utils/` |
| Comparison harness | `$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test/compare_field.f90` (one per port, copied in Phase 4b) |
| Module files | `$NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/mod/` (one directory per configuration) |

Example: `src/physics/solver.f90` → `src/physics/stdpar/…`

```text
project_root/
├── src/
│   ├── physics/
│   │   ├── solver.f90                      ← original (module solver_mod)
│   │   └── stdpar/                         ← sibling to solver.f90
│   │       ├── compute_kernel_stdpar.f90   ← do concurrent (nvfortran -stdpar=gpu)
│   │       └── test/
│   │           └── test_compute_kernel/
│   │               └── test_compute_kernel.F90
│   └── dynamics/
│       ├── kernel_a.f90
│       └── stdpar/
│           ├── kernel_a_stdpar.f90
│           └── test/test_kernel_a/
├── utils/
│   ├── kernel_utils.f90
│   └── stdpar/
│       ├── device_utils.f90                ← Phase 3 (host utils here)
│       └── test/test_device_utils/
├── stdpar/test/compare_field.f90           ← Phase 4b, one per port
└── Makefile
```

A source file at the root (`{parent}` is `.`), for example `solver.f90`
called from `main.f90`, shares the root `stdpar/` with the harness:

```text
project_root/
├── solver.f90                              ← original
├── main.f90                                ← call site: use compute_kernel_stdpar_mod under #ifdef
├── stdpar/
│   ├── compute_kernel_stdpar.f90
│   ├── device_utils.f90                    ← when solver.f90 holds host utils
│   └── test/
│       ├── compare_field.f90               ← one per port
│       ├── test_compute_kernel/test_compute_kernel.F90
│       └── test_device_utils/test_device_utils.F90
└── Makefile
```

Key points:
- **`stdpar/` is per source directory**, not one global tree.
- **One translated procedure per `{function}_stdpar.f90`**, in its own
  module `{function}_stdpar_mod` — do not combine several procedures
  into one file.
- Every module of the port compiles into the configuration's module
  directory, so module names must be unique across the project; the
  `_stdpar_mod` suffix and the device-utils naming rule make them so.
- A file in `src/dynamics/stdpar/` may `use` the device-utils module of
  `utils/stdpar/`; the build lists the object dependency.
- Original source files are never modified, except the call site and
  its enclosing loop during integration (Phase 4e).

---

## Phase 4: Per-Function Translation

## Phase 4a: Build System Exploration

Wire the GPU build once, the first time a phase needs a `USE_STDPAR=1`
build (Phase 3 when the plan has device utilities, otherwise here).
The build file tells whether that has happened; `build_notes.txt` does
not, since setup writes it before any wiring. From the source root,
with the project's top-level build file:

```bash
cat Makefile CMakeLists.txt 2>/dev/null | grep -q -e '-stdpar=gpu' && echo wired || echo "not wired"
```

`not wired`: follow [build-integration.md](build-integration.md) from
"Build Notes to Capture" through "Correctness and performance scripts",
with `STDPAR_SRCS` and `TESTS` empty, and commit that change on its own
once the CPU build and run pass. `wired`: read
`.nsight-ai-port/build_notes.txt`.

This procedure's files are added to the build in Phase 4b, step 6,
once they exist (see
[Adding a translated function](build-integration.md#adding-a-translated-function)).

## Phase 4b: Scaffold Test Harness

**Subagent opportunity.** Clear input (signature + dependencies) and a
clear success criterion (the test builds and runs using the original
code).

### Prerequisite: procedure must be externally callable

Confirm the target can be called from a standalone test program: a
module procedure, public, in a file that holds no `program` unit. If
it is an internal procedure (`contains` of a `program` or of another
procedure), relies on host-associated variables, or sits in a module
in the same file as the `program`, the Phase 2 refactoring was not
done — go back and do it first (see `flavors/fortran/refactoring.md`:
"When to Refactor" case 5 for an internal procedure, case 8 for a
module in the same file as the `program`).

**If you discover at this point that the procedure cannot be tested
in isolation, STOP and explain the blocker to the user. Do NOT
substitute whole-program verification or skip the per-function test.**
Wait for the user to accept a deviation before proceeding differently.

### Prerequisite: pick a guard-free CPU reference symbol

The test compares the GPU against a CPU implementation, so that CPU
symbol must **still be CPU** in a `USE_STDPAR=1` build. Use the
original `{function}`: integration puts the guard at its **call site**,
so its body stays CPU.

Confirm it: the reference procedure's body must contain **no**
`#ifdef USE_STDPAR` and no `do concurrent` (on the GPU path that loop
would run on the GPU; see
[do concurrent already in the source](patterns.md#do-concurrent-already-in-the-source)).
If integration would have to put a guard inside it, split the body out
into a `_host` procedure first — otherwise the test compares the GPU
against itself, passes with a difference of exactly 0.0, and verifies
nothing.

### Steps

1. **Read the procedure.** Its interface, the modules it `use`s, its
   input and output arrays with their bounds and kinds, and any module
   variables it reads or writes.

2. **Record where each array lives**: the `allocations:` line of
   [The managed-mode rule](patterns.md#the-managed-mode-rule), for the
   arrays that reach the loops from outside the procedure (dummy
   arguments, module variables). A scratch array the translated
   procedure declares and lists in `local(...)`, written as in
   [Per-iteration scratch](patterns.md#per-iteration-scratch), is not
   recorded; this pack never lists an array in `local_init(...)`. A
   `fixed`, `global` or `external` entry stops here and goes back to
   planning.

3. **Create the test directory:**
   ```bash
   # Example: target in src/physics/solver.f90
   mkdir -p src/physics/stdpar/test/test_{function}
   ```

4. **Write the test program** in the original language (see
   [Test `main` must be in the original language](../../../references/verification-guide.md#test-main-must-be-in-the-original-language)),
   which here is Fortran:
   `src/physics/stdpar/test/test_{function}/test_{function}.F90`

   ```fortran
   program test_compute_kernel
     use iso_fortran_env, only: dp => real64
     use solver_mod, only: compute_kernel   ! the ORIGINAL procedure
     implicit none
     ! Test extents: pick them from the procedure's own real extents
     ! (rank, aspect ratio, halo width). The values below are only a
     ! placeholder for a 3-D structured field.
     integer, parameter :: nx = 100, ny = 100, nz = 50
     ! One input, shared by both paths. Two outputs, named for their role
     ! in the comparison — the harness takes (candidate, reference).
     ! Allocatable: heap data the GPU reaches in managed mode.
     real(dp), allocatable :: input(:,:,:), output_reference(:,:,:)
     integer :: i, j, k

     allocate(input(nx, ny, nz), output_reference(nx, ny, nz))
     do k = 1, nz
       do j = 1, ny
         do i = 1, nx
           input(i, j, k) = sin(0.001_dp * real(i + nx * (j + ny * k), dp))
         end do
       end do
     end do

     ! Call the ORIGINAL procedure — it produces the reference
     call compute_kernel(input, output_reference, nx, ny, nz)

     ! Smoke fingerprint only — NOT a correctness gate. Never gate on a
     ! bare sum: opposite-sign errors cancel and a near-zero mean makes
     ! the sum ill-conditioned (see references/verification-guide.md).
     print *, 'Output mean|v|:', sum(abs(output_reference)) / size(output_reference)
     print *, 'Output peak|v|:', maxval(abs(output_reference))

   #ifdef USE_STDPAR
     ! GPU comparison block — EMPTY for now. Phase 4d fills it in.
   #endif

     write (*, '(a)') 'TEST PASSED'
   end program test_compute_kernel
   ```

   Rules for the test:
   - Use **realistic** input sizes and values for **unit** testing —
     fast, deterministic. Do **not** copy grid sizes, timestep counts,
     or case parameters from the active `config.json:problems[]` entry.
   - Call the **guard-free CPU reference symbol** chosen above, never
     the translated one and never a dispatcher.
   - Make every array the translated procedure touches `allocatable` in
     the test, never a fixed-size local array.
   - The `#ifdef USE_STDPAR` block must be present but empty.
   - Must exit 0 and print `TEST PASSED` on a line of its own, with
     `write (*, '(a)')`.
   - Must not copy source files — the build compiles the originals
     in-tree.

5. **Create the placeholder translated file** in the same
   `{parent}/stdpar/` as the original. The translated procedure takes
   **the same dummy arguments as the original**, with the same types,
   kinds, intents and bounds, so the call-site swap in Phase 4e cannot
   reorder or drop an argument:
   ```fortran
   ! src/physics/stdpar/compute_kernel_stdpar.f90  (nvfortran -stdpar=gpu)
   module compute_kernel_stdpar_mod
     use iso_fortran_env, only: dp => real64
     implicit none
     private
     public :: compute_kernel_stdpar
   contains
     subroutine compute_kernel_stdpar(input, output, nx, ny, nz)
       integer, intent(in) :: nx, ny, nz
       real(dp), intent(in) :: input(nx, ny, nz)
       real(dp), intent(out) :: output(nx, ny, nz)
       ! Phase 4c: execution marker, then the do concurrent loops
       output = 0.0_dp
     end subroutine compute_kernel_stdpar
   end module compute_kernel_stdpar_mod
   ```
   Copy the kind parameters and derived types the original's interface
   uses from the same modules the original `use`s.

6. **Hook both into the build:** the test links the comparison
   harness, a Fortran module the build compiles once per configuration,
   so copy it first, once for the whole port, at the source root rather
   than beside each original (see
   [verification-guide.md](../../../references/verification-guide.md#one-copy-per-port-at-the-source-root)).
   Skip the copy if the file is already there:
   ```bash
   source .nsight-ai-port/env.sh
   mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test"
   cp "$SKILL_DIR/assets/test-harness/compare_field.f90" \
      "$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test/"
   ```
   Then add `{function}_stdpar.f90` to the GPU-only sources, the test
   to the test list, and the module dependencies, as
   [Adding a translated function](build-integration.md#adding-a-translated-function)
   shows. The test target builds in both configurations; it must build
   with `USE_STDPAR=1` even though its `#ifdef` block is empty.

7. **Verify** (GPU build, then the test binary from the GPU tree):
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
   source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Both must exit 0, and the test must print `TEST PASSED`.

8. **Git commit** the new directory, the harness, the build file, and
   the port state:
   ```bash
   git add -- src/physics/stdpar stdpar/test/compare_field.f90 Makefile .nsight-ai-port
   git commit -m "scaffold: test harness for compute_kernel"
   ```
   Name your project's build file in place of `Makefile`
   (`CMakeLists.txt`) and its `stdpar/` directory in place of
   `src/physics/stdpar`.

9. **Update progress.json:** set this procedure's `phases.scaffold:
   true`, `test_dir` to the test directory, and `test_executable` to the
   absolute path of the GPU test binary
   (`$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`, expanded).

## Phase 4c: Write the `do concurrent` Loops

See [patterns.md](patterns.md) for the loop forms, the body rules and
pitfalls.

Work only in this procedure's `{parent}/stdpar/{function}_stdpar.f90`.
Each procedure has its own translated file — do **not** combine
procedures or modify the original source file.

### Execution marker (mandatory)

Open `{function}_stdpar` with a one-time marker, so Phase 4d and 4e can
prove the translated procedure was called rather than the original
(that its loops ran on the GPU is the launch count of Phase 4d's
verify). It belongs in the translated body, never at the call site —
see
[GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
for the rank-0 form under MPI. Write it with `write (*, '(a)')`, so the
line starts in column 1 and the anchored count in Phase 4d matches it:

```fortran
    logical, save :: marker_printed = .false.
    ! ... after the declarations, first executable statements:
    if (.not. marker_printed) then
      write (*, '(a)') 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}'
      marker_printed = .true.
    end if
```

### NVTX range

If the original `{function}` opens a `function:` NVTX range, open the
same range, with the same string, in `{function}_stdpar` right after
the marker, and close it before every exit of the procedure. After
integration the GPU path no longer calls the original, and Phase 5
finds the procedure in the GPU profile by that range:

```fortran
    use nvtx_markers_mod, only: nvtx_range_push, nvtx_range_pop
    ! ... after the marker:
    call nvtx_range_push("function:src/physics/solver.f90:compute_kernel")
    ! ... the loops ...
    call nvtx_range_pop()
```

The `use` goes in the module's specification part, above `implicit
none`; the module is the project's wrapper from `flavors/fortran/nvtx.md`.

### Memory mode

`managed` and `unified` take the same code: no allocation, copy or
memory call is added for the GPU. The arrays must satisfy
[The managed-mode rule](patterns.md#the-managed-mode-rule); the
`allocations:` line of Phase 4b says they do, and Phase 4d's transfer
count confirms it.

### Flat locals before the loop

The translated procedure keeps the original's dummy arguments. Before
the first `do concurrent`, point a `contiguous` pointer at each
derived-type component the loops need and copy each scalar component
into a local; the loop bodies reference only those locals. See
[Body rules](patterns.md#body-rules).

### Honest execution scope

The default is to offload every loop nest in the target procedure.
Leaving one on the host is legitimate for a nest with too little work
to pay for a launch, one that is genuinely serial, or one
[patterns.md does not translate](patterns.md#loops-this-pack-does-not-translate).
Leaving a nest on the host silently is not.

Before setting `phases.accelerate`, append one line for the procedure
to `progress.json:notes`:

```text
loop-coverage: {file}:{function}: offloaded <file:line-line>[, ...]; host <file:line-line> (<reason>)[, ...] | host none
```

In this format `|` means "or" and is never written: the line ends with
`host <file:line-line> (<reason>)` entries when a nest stays on the
host, and with `host none` otherwise, for example
`loop-coverage: solver.f90:compute_kernel: offloaded stdpar/compute_kernel_stdpar.f90:12-20; host none`.
The `<file:line-line>` ranges are lines of the translated file,
`{parent}/stdpar/{function}_stdpar.f90`, never of the original. The
execution marker says only that the translated body ran; the line
carries the detail.

### No `#ifdef` in translated files

Files in `{parent}/stdpar/` are compiled only on the GPU path (the
device utilities and tests aside). Write the loops and device-utility
calls directly, with no `#ifdef USE_STDPAR` around them. The guard
belongs at the call site (Phase 4e) and in the tests.

### Per-chunk workflow

1. **Identify the loop nest** from the plan's `accelerator_chunks`
   list (one loop nest, or a group of related nests, per chunk).

2. **Use device utilities.** If a loop body calls a helper prepared in
   Phase 3, `use` that parent's device-utils module in the translated
   module (the name rule is in [device-utils.md](device-utils.md)) and
   call the `_device` version. If a needed helper is missing, add it to
   the right `{parent}/stdpar/device_utils.f90` now and re-run that
   directory's device-utils test before continuing.

3. **Copy the loop nest from the original and rewrite it in the form**
   [Choosing the form](patterns.md#choosing-the-form) names for it. For
   a 3-D nest:
   ```fortran
       do concurrent (k = 1:nz, j = 1:ny, i = 1:nx)
         output(i, j, k) = 2.0_dp * input(i, j, k)
       end do
   ```
   with every plain `do` that stays inside the body preceded by `!$acc
   loop seq` ([Inner loops](patterns.md#inner-loops)).

4. **Read the `-Minfo=stdpar` report** for this file. Rebuild it and
   print the report for this procedure:
   ```bash
   touch src/physics/stdpar/compute_kernel_stdpar.f90
   source .nsight-ai-port/env.sh
   M="$NSIGHT_AI_PORT_BUILD_DIR/gpu/minfo_{function}.txt"
   USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh > "$M" 2>&1; echo "exit $?"
   awk '/^[^ ]/ {f = ($0 == "{function}_stdpar:")} f' "$M"
   ```
   naming this procedure's file in place of
   `src/physics/stdpar/compute_kernel_stdpar.f90`. The report must show
   one `Loop parallelized across CUDA thread blocks` line per `do
   concurrent` in the procedure, no `Generating implicit private` or
   `Generating implicit reduction` line, and `Loop run sequentially` for
   every plain `do` inside a body. Anything else is a defect (table in
   [patterns.md](patterns.md#the-loop)): fix it before running anything.

5. **Verify after each chunk:**
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
   source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Must pass before the next chunk.

6. **On failure** (see [Fault Tolerance](../../../SKILL.md#fault-tolerance)):
   - Read the build or run error.
   - Common issues: `NVFORTRAN-S-1000-Call in OpenACC region to
     procedure ... which has no acc routine information` (a helper from
     another file: make it a device utility); `NVFORTRAN-S-0488-...
     is not PURE` (a non-`pure` call in the body); `nvlink error   :
     Undefined reference` at the link, or `NVFORTRAN-S-1074-Procedure
     call in Do Concurrent is not supported yet` at the caller's compile
     (a device-utils file compiled without `-stdpar=gpu`);
     `NVFORTRAN-S-1058-Call to NVHPC runtime function not supported`
     (`stop` or `error stop` in the body);
     `NVFORTRAN-F-0004-Corrupt or Old Module file` (a `.mod` written
     by another compiler found before the configuration's own: see
     [Make Patterns](build-integration.md#make-patterns)); wrong values
     from a body with inner loops (a plain `do` without `!$acc loop
     seq`).
   - If stuck, ask the user for help.

7. **Git commit after each successful chunk:**
   ```bash
   git add -- src/physics/stdpar .nsight-ai-port
   git commit -m "stdpar: do concurrent in compute_kernel (chunk N/M)"
   ```

## Phase 4d: Verify Numerical Correctness

The comparison harness ships with the skill as compilable source, and
Phase 4b step 6 copied it to `stdpar/test/compare_field.f90`. Do not
re-derive it inline. The build compiles it once per configuration and
links it into every procedure's test (see
[Adding a translated function](build-integration.md#adding-a-translated-function)).
It defines module `nsight_port_compare`, whose contract is:

| Call | What it does |
|------|--------------|
| `tolerances_for(sample)` | kind-aware defaults, then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `compare_field(candidate, reference, tol [, weight])` | generic over `real32`/`real64` at ranks 1–3; `weight` is the cell volume or area on a non-uniform mesh, omitted on a uniform one |
| `report_and_gate(result, tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst element's subscripts; returns `.true.` on pass |

Fill in the empty `#ifdef USE_STDPAR` block in the test with a `block`
that `use`s both modules, so the CPU build of the test never needs
them:

```fortran
#ifdef USE_STDPAR
  block
    use nsight_port_compare
    use compute_kernel_stdpar_mod, only: compute_kernel_stdpar
    real(dp), allocatable :: output_candidate(:,:,:)
    type(compare_tolerances) :: tol
    type(compare_result) :: res

    allocate(output_candidate, mold=output_reference)
    ! Identical inputs to both paths: `input` is passed unchanged, so the
    ! reference call above must not have modified it. If it does, keep a
    ! pristine copy before that call and pass the copy here.
    call compute_kernel_stdpar(input, output_candidate, nx, ny, nz)

    ! `output_reference` came from the guard-free CPU reference.
    tol = tolerances_for(output_reference(1, 1, 1))
    res = compare_field(output_candidate, output_reference, tol)
    if (.not. report_and_gate(res, tol, 'compute_kernel')) error stop 1
  end block
#endif
```

Compare **every** output the procedure produces — one
`report_and_gate` call per output field. A procedure whose behaviour
branches on an input (a sign, a flag, a mode) gets one comparison per
branch: call the original and the translated procedure once more with
an input that takes the other branch. Labels:

| Comparison | Label |
|------------|-------|
| the first output, default input | `{function}` |
| another output field | `{function}:{output}` — the dummy argument's name |
| another branch | `{function}:{case}` — the input that selects it, e.g. `advection_kernel:a<0` |
| another output on another branch | `{function}:{output}:{case}` |

The harness prints `VERIFICATION PASSED: <label>` per comparison;
`VERIFICATION PASSED: {function}` is the line later phases look for.

`wmad` is the gate. An outlier-only failure (`wmad` passes, `n_exceed`
small and scattered in low-magnitude cells) may be algorithmic numerics
rather than a bug: read
[Reviewing an outlier failure](../../../references/verification-guide.md#reviewing-an-outlier-failure)
before raising `REL_FLOOR` or setting `MAX_REL_CHECK=off`, and record
the reasoning in `progress.json`.

**Verify.** Run the test with the accelerator runtime's notify output
on, which reports every GPU kernel launch and every data transfer on
stderr, then count:

```bash
source .nsight-ai-port/env.sh && \
  USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
source .nsight-ai-port/env.sh
V="$NSIGHT_AI_PORT_BUILD_DIR/gpu/verify_{function}.txt"
N="$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_{function}.txt"
NVCOMPILER_ACC_NOTIFY=3 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$V" 2> "$N"; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' "$V"                                    # marker: 1
grep -cE '^launch CUDA kernel +file=[^ ]*/{function}_stdpar\.f90 function={function}_stdpar line=' "$N"   # launches: 1 or more
grep -E '^(upload|download) CUDA data' "$N" | sed -E 's/^(upload|download).* variable=([^ ]+) bytes=([0-9]+).*/\1 \2 \3/' | sort | uniq -c   # transfers: none but reduce variables
grep -E 'VERIFICATION|TEST' "$V"                                                               # every label PASSED
```

The first run must print `exit 0`, the marker count `1` (under MPI, see
below), a launch count of `1` or more, no transfer line but those of
`reduce` variables (**Transfer count** below), `VERIFICATION PASSED`
for every label and `TEST PASSED`.

- **Launch count.** It counts the kernels launched from this
  procedure's translated file, by file and procedure name, and is the
  proof that the loops ran on the GPU: a translated file compiled
  without `-stdpar=gpu` (by `gfortran`, by `nvfortran` without the
  flag, or with `-stdpar=multicore`) computes the same numbers on the
  host, prints the marker and passes the comparison, and launches
  nothing. A count of `0` is a build-wiring bug (the translated `.f90`
  missing from the GPU source list, or `-stdpar=gpu` missing from its
  compile line), not a numerical one. Fix the wiring before touching
  the math.
- **Transfer count.** Each line is a count, a direction, a variable and
  its size in bytes (`4 upload s 8`). In `managed` and `unified` mode a
  correct port moves no array. The lines of a `reduce` variable pass:
  as many `upload` as `download` lines, of one scalar's size, under the
  variable's name or under `..inline`
  ([Reductions](patterns.md#reductions)). Every other line fails, and
  the same variable's `upload` or `download` line in the notify file
  names the file, procedure and line of the loop that copied it. An
  array there is not managed: fixed-size, global, foreign-heap data, or
  a derived-type variable used in the body
  ([The managed-mode rule](patterns.md#the-managed-mode-rule)). Fix the
  storage (back to planning) or flatten the derived type, then run the
  block again. A scalar there (`4` or `8` bytes) that is no `reduce`
  variable is one the body passes to a device utility by reference:
  give that utility's scalar `intent(in)` arguments `value`
  ([device-utils.md](device-utils.md), Step 3).
- **Marker count above `1`**, in a single-process run: the translated
  body's `save` flag is missing; fix the marker. Under MPI, the
  verification guide's
  [GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
  decides: with the rank-0 form the count is `1`; when the translated
  body has no access to a rank it prints unconditionally, and the
  expected count is the number of ranks the run started. Record which
  case applies in `progress.json:notes` (`marker: one line per rank, N
  ranks`) and expect that count here and in Phase 4e.

Then the sanitizer run, read from its output and never from its exit
code:

```bash
source .nsight-ai-port/env.sh
S="$NSIGHT_AI_PORT_BUILD_DIR/gpu/sanitizer_{function}.txt"
NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer --padding 64 \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$S" 2>&1 || true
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
  `file:line` of the loop. Fix them before going on.
- `SANITIZER NOT RUN`: the tool could not attach to the GPU. It still
  runs the program, unchecked, and its closing `ERROR SUMMARY` counts
  its own start-up errors, not memory errors. Append `sanitizer: not
  run: <its first "Error:" line>` to `progress.json:notes` and rely on
  the first run. `SANITIZER NOT RUN (not installed)`: append
  `sanitizer: not run: not installed` instead.

The command turns the compiler runtime's memory pool off and pads every
allocation, so that an overrun past the end of an array is reported on
a `managed` build; `SANITIZER PASSED` does not cover an access that lands inside
another valid allocation. See the `compute-sanitizer-diagnose-cuda-bugs`
skill's `references/toolchains.md`, section "memcheck reports 0 errors,
data is still corrupted → memory pool".

If numerical differences exceed tolerance:
  - Check the index ranges of each `do concurrent` against the
    original's `do` statements (lower bounds such as `0:n-1`).
  - Check that every scalar assigned in a body is in `local(...)`, and
    every accumulation in `reduce(...)` with the original's start
    value.
  - Check that every plain `do` inside a body has `!$acc loop seq`.
  - Confirm `-gpu=fastmath` is not in the verification build.

**This phase must pass before integration.**

Git commit:
```bash
git add -- src/physics/stdpar .nsight-ai-port
git commit -m "verify: numerical correctness for compute_kernel"
```

## Phase 4e: Integrate

See [verification-guide.md](../../../references/verification-guide.md)
for the dual-path verification protocol and
[build-integration.md](build-integration.md) for the build wiring.

### Call-site dispatch

At the call site in the original code (not the translated file), the
`use` of the translated module goes with the program unit's other `use`
statements, and the swap passes the same arguments to both branches:

```fortran
#ifdef USE_STDPAR
  use compute_kernel_stdpar_mod, only: compute_kernel_stdpar
#endif
  implicit none

  ! ... existing code ...

#ifdef USE_STDPAR
  call compute_kernel_stdpar(input, output, nx, ny, nz)
#else
  call compute_kernel(input, output, nx, ny, nz)
#endif
```

The `#` of each preprocessor line stands in column 1.

### Build system updates

The GPU wiring from Phase 4a already compiles every project Fortran
source with `-cpp -stdpar=gpu -DUSE_STDPAR` on the GPU path and every
Fortran source with `-cpp` on the CPU path, and links with `nvfortran
-stdpar=gpu`. One change remains: the file holding the call site now
`use`s `{function}_stdpar_mod` on the GPU path, so add its object
dependency on the translated object
([Adding a translated function](build-integration.md#adding-a-translated-function),
step 4). Confirm with the checks in
[Verify the build did what you asked](build-integration.md#verify-the-build-did-what-you-asked).

### Calls inside a loop (required before `phases.integrate`)

If the call site sits inside a loop:

1. Finish the plain call-site swap first: the dual-path verification
   and the commit below, without the `progress.json` update.
2. Apply [Calls inside a loop](patterns.md#calls-inside-a-loop--host-statements-between-calls)
   to that loop.
3. Unless that rule deferred the loop: run the dual-path verification
   again, then commit the caller and the port state:
   ```bash
   git add -- src/main.f90 .nsight-ai-port
   git commit -m "integrate: move compute_kernel's loop statements to the GPU"
   ```
   naming the caller's file in place of `src/main.f90`.
   Deferred: commit the `residency-deferred:` line with
   `git add -- .nsight-ai-port` and
   `git commit -m "integrate: defer compute_kernel's loop statements"`.
4. Then the `progress.json` update below, with this commit's SHA.

A call site outside any loop skips this section.

### Dual-path verification

All steps must pass:

```bash
# 1. CPU build (no USE_STDPAR)
source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh

# 2. CPU run
source .nsight-ai-port/env.sh && bash .nsight-ai-port/run_correctness.sh

# 3. GPU build
source .nsight-ai-port/env.sh && \
  USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh

# 4. GPU run with notify output — marker from the program's stdout
#    (run_stdout.txt, as the run script writes it), launches and
#    transfers from the runtime's stderr
source .nsight-ai-port/env.sh
N="$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_run.txt"
USE_STDPAR=1 NVCOMPILER_ACC_NOTIFY=3 bash .nsight-ai-port/run_correctness.sh 2> "$N"; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' run_stdout.txt                            # marker: 1
grep -cE '^launch CUDA kernel +file=[^ ]*/{function}_stdpar\.f90 function={function}_stdpar line=' "$N"   # launches: 1 or more
grep -E '^(upload|download) CUDA data' "$N" | sed -E 's/^(upload|download).* variable=([^ ]+) bytes=([0-9]+).*/\1 \2 \3/' | sort | uniq -c   # transfers: none but reduce variables

# 5. Standalone test
source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
```

Then the sanitizer check of Phase 4d, unless `progress.json:notes`
already records `sanitizer: not run` for this machine.

Step 4 must print `exit 0` (the run script's gold comparison passed), a
marker count of `1` (under MPI, the count Phase 4d expects), a launch
count of `1` or more and no transfer line but those of `reduce`
variables (Phase 4d's **Transfer count**). Marker `0`: the GPU
path did not execute: `-DUSE_STDPAR` did not reach the file with the
call site, or the run script ran the CPU binary (see the verification
guide). Marker above `1`: see Phase 4d. Marker `1` with launches `0`:
the translated procedure ran on the host; see the launch-count bullet
of Phase 4d. An array in the transfer list: a `do concurrent` touched
an array the program allocates outside managed memory; its `upload`
lines in the notify file name
the loop, and the array goes back to planning as a Phase 2 refactor
task (record it in `progress.json:notes` as `transfers:
{file}:{function}: <array>: <reason>` until then).

### Commit and update progress

```bash
git add -- src/physics/solver.f90 .nsight-ai-port
git commit -m "integrate: compute_kernel with stdpar dispatch"
```

Name the file you edited at the call site in place of
`src/physics/solver.f90`, and the build file when step 4 of
[Adding a translated function](build-integration.md#adding-a-translated-function)
changed it.

If the call site sits inside a loop, continue with step 2 of
[Calls inside a loop](#calls-inside-a-loop-required-before-phasesintegrate)
now; update `progress.json` after its commit.

Update `progress.json`:
- Set procedure's `phases.integrate: true`
- Set procedure's `status: "completed"`
- Set procedure's `commit_hash` to `git rev-parse HEAD`
- Add `"file:function"` to `translated_functions` array
- Update `last_working_commit` to the same SHA

## Resuming After Interruption

If a session is interrupted, check `.nsight-ai-port/progress.json`:

1. Read `progress.json` and `porting_plan.json`.
2. Find the first procedure with `status != "completed"`.
3. Check which phases are done for that procedure.
4. Resume from the next incomplete phase.
5. Verify the codebase is in a consistent state:
   ```bash
   source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh
   ```
