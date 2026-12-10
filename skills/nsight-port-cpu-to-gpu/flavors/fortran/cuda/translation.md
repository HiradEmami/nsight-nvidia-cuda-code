# Translation Guide (Phase 4 — Per-Function) — Fortran + CUDA Fortran

Flavor pack: `flavors/fortran/cuda/`. The `translate-function`
subskill reads this file for **Phase 4** (per-function translation).
Phase 3 device utilities live in [device-utils.md](device-utils.md).

Translated code lives in `.cuf` files under `{parent}/cuda/`. GPU builds
use `USE_CUDA=1`, which the build turns into `nvfortran -cpp -cuda
-gpu=ccNN,mem:{memory_mode} -DUSE_CUDA` for every project Fortran
source. See [patterns.md](patterns.md) for the kernel, launch, data and
memory rules, and [build-integration.md](build-integration.md) for the
build wiring.

This pack writes **CUDA Fortran**: explicit `attributes(global)`
kernels, written in Fortran and launched with `<<<grid, block>>>`, in
`sibling` translation mode only (`config.json:translation_mode` is
always `"sibling"`), with `config.json:memory_mode` `separate` or
`managed` (`unified` builds but was not verified; see
[build-integration.md](build-integration.md#memory-modes)). The steps
below are a same-language port (`from_lang == to_lang == fortran`); a
C/C++ codebase is never offered this pack.

Names used below:

| Name | Meaning |
|------|---------|
| `{parent}` | directory of the original source file, relative to `$NSIGHT_AI_PORT_SOURCE_DIR`. For a file at the source root it is `.`: paths drop the `{parent}/` prefix (`cuda/{function}_cuda.cuf`), and that one `cuda/` also holds the port's `cuda/test/compare_field.f90` |
| `{function}` | the plan entry's procedure name, lower case |
| `{module}` | the module that holds the original `{function}` |
| `USE_CUDA` in an `#ifdef`, a `-D` define or a build-file variable | `config.json:include_guard`, if the guard-name check in build-integration.md gave it another name; `USE_CUDA=1` in front of a script never changes |
| `$NSIGHT_AI_PORT_SOURCE_DIR`, `$NSIGHT_AI_PORT_BUILD_DIR` | set by `.nsight-ai-port/env.sh` |
| `$SKILL_DIR` | the directory holding this skill's `SKILL.md` |

Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

## Directory Layout

Each original source file gets a **sibling** `cuda/` directory in the
**same parent folder** as that source file — not one project-root
`cuda/`. Nested codebases therefore have many `cuda/` directories.

**Path rule:** for original `{parent}/{source}.f90` and target
procedure `{function}`:

| Artifact | Path |
|----------|------|
| Translated procedure | `{parent}/cuda/{function}_cuda.cuf`: module `{function}_cuda_mod`, generic `{function}_cuda`, specifics `{function}_cuda_host` and `{function}_cuda_device`, kernels `{function}_k1`, `{function}_k2`, ... |
| Standalone test source | `{parent}/cuda/test/test_{function}/test_{function}.F90` |
| Standalone test binary | `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}` (CPU build: `/cpu/`) |
| Device utilities | `{parent}/cuda/device_utils.cuf` (where the host utility lives) |
| Device util test | `{parent}/cuda/test/test_device_utils/test_device_utils.cuf` (GPU path only) |
| Comparison harness | `$NSIGHT_AI_PORT_SOURCE_DIR/cuda/test/compare_field.f90` (one per port, copied in Phase 4b) |
| Module files | `$NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/mod/` (one directory per configuration) |

Example: `src/physics/solver.f90` → `src/physics/cuda/…`

```text
project_root/
├── src/
│   ├── physics/
│   │   ├── solver.f90                      ← original (module solver_mod)
│   │   └── cuda/                           ← sibling to solver.f90
│   │       ├── compute_kernel_cuda.cuf     ← kernels + host procedures (nvfortran -cuda)
│   │       └── test/
│   │           └── test_compute_kernel/
│   │               └── test_compute_kernel.F90
│   └── main.f90                            ← call site
├── utils/
│   ├── kernel_utils.f90
│   └── cuda/
│       ├── device_utils.cuf                ← Phase 3 (host utils here)
│       └── test/test_device_utils/test_device_utils.cuf
├── cuda/test/compare_field.f90             ← Phase 4b, one per port
└── Makefile
```

A source file at the root (`{parent}` is `.`), for example `solver.f90`
called from `main.f90`, shares the root `cuda/` with the harness:

```text
project_root/
├── solver.f90                              ← original
├── main.f90                                ← call site: use compute_kernel_cuda_mod under #ifdef
├── cuda/
│   ├── compute_kernel_cuda.cuf
│   ├── device_utils.cuf                    ← when solver.f90 holds host utils
│   └── test/
│       ├── compare_field.f90               ← one per port
│       ├── test_compute_kernel/test_compute_kernel.F90
│       └── test_device_utils/test_device_utils.cuf
└── Makefile
```

Key points:
- **`cuda/` is per source directory**, not one global tree.
- **One translated procedure per `{function}_cuda.cuf`**, in its own
  module `{function}_cuda_mod`, which holds that procedure's kernels
  and its two host procedures. Do not combine several translated
  procedures into one file.
- `.cuf` files are compiled **only on the GPU path**: the CPU path's
  compiler (`gfortran`) cannot compile CUDA Fortran. The test `.F90`
  and the harness build on both paths.
- Every module of the port compiles into the configuration's module
  directory, so module names must be unique across the project; the
  `_cuda_mod` suffix and the device-utils naming rule make them so.
- Original source files are never modified, except the call site and
  its enclosing loop during integration (Phase 4e).

---

## Phase 4: Per-Function Translation

## Phase 4a: Build System Exploration

Wire the GPU build once, the first time a phase needs a `USE_CUDA=1`
build (Phase 3 when the plan has device utilities, otherwise here).
The build file tells whether that has happened; `build_notes.txt` does
not, since setup writes it before any wiring. From the source root,
with the project's top-level build file, look for this pack's compiler
flag (never for `USE_CUDA`, which the C/C++ + CUDA pack uses too):

```bash
cat Makefile CMakeLists.txt 2>/dev/null | grep -qE -e '-cuda([^[:alnum:]_=]|$)' && echo wired || echo "not wired"
```

`not wired`: follow [build-integration.md](build-integration.md) from
"Build Notes to Capture" through "Correctness and performance scripts",
with `CUDA_SRCS`, `CUDA_TESTS` and `TESTS` empty, and commit that change
on its own once the CPU build and run pass. `wired`: read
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
symbol must **still be CPU** in a `USE_CUDA=1` build. Use the original
`{function}`: integration puts the guard at its **call site**, so its
body stays CPU. Confirm it: the reference procedure's body contains
**no** `#ifdef USE_CUDA`. If integration would have to put a guard
inside it, split the body out into a `_host` procedure first —
otherwise the test compares the GPU against itself.

### Steps

1. **Read the procedure and fix the interface of `{function}_cuda`.**
   Read its interface, the modules it `use`s, its input and output
   arrays with their bounds and kinds, and any module variables it
   reads or writes. Then decide the dummy arguments of both specifics,
   once; the placeholder (step 5), the test (Phase 4d) and the call
   site (Phase 4e) all use this list:
   - the original's dummy arguments, in order, with the same types,
     kinds, intents and bounds (the device specific adds `device` to
     every array dummy), so the call-site swap cannot reorder or drop
     an argument;
   - except a derived-type dummy: in its place, the components the
     loops use, array components as array dummies and scalar
     components as scalar dummies, in the order the loops first use
     them;
   - plus each module variable the loops read or write: an extra dummy
     after the original's dummies, which the call site passes.

   Why the two exceptions: the generic chooses a specific by the
   `device` attribute of its array actual arguments
   ([The generic](patterns.md#the-generic)), and a kernel takes arrays
   and scalars. This deviates from the shared
   [`../refactoring.md`](../refactoring.md) "Decoupled GPU Entry Point
   (Derived Types)", which
   keeps the original signature whenever the type can be flattened
   inside: in this pack every derived-type dummy is flattened at the
   call site ([refactoring.md](refactoring.md)).

2. **Create the test directory:**
   ```bash
   # Example: target in src/physics/solver.f90
   mkdir -p src/physics/cuda/test/test_{function}
   ```

3. **Write the test program** in the original language (see
   [Test `main` must be in the original language](../../../references/verification-guide.md#test-main-must-be-in-the-original-language)),
   which here is Fortran:
   `src/physics/cuda/test/test_{function}/test_{function}.F90`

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
     ! Allocatable: the only storage a `managed` build hands to the GPU
     ! without a copy (patterns.md, Data).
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

   #ifdef USE_CUDA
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
   - Set array values with `do` loops, as the template does. In a
     `managed` build a whole-array assignment (`a = b`, `a = 0.0_dp`)
     runs on the GPU as a copy or a launch of its own
     ([Data](patterns.md#data-what-each-kind-of-array-does)), which the
     counts of Phase 4d would then include.
   - The `#ifdef USE_CUDA` block must be present but empty.
   - Must exit 0 and print `TEST PASSED` on a line of its own, with
     `write (*, '(a)')`.
   - Must not copy source files — the build compiles the originals
     in-tree.

4. **Record where each array lives**: the `allocations:` line of
   [Data: what each kind of array does](patterns.md#data-what-each-kind-of-array-does),
   for every array the procedure's loops touch that reaches them from
   outside the procedure, at every call of the original in the project
   and in the test just written. The second table there says, per
   entry and memory mode, whether to go on, go back to planning or stop
   and tell the user; act on it now.

5. **Create the placeholder translated file** in the same
   `{parent}/cuda/` as the original: the module with its generic
   interface and the two host procedures, both taking the dummy
   arguments step 1 fixed:
   ```fortran
   ! src/physics/cuda/compute_kernel_cuda.cuf  (nvfortran -cpp -cuda)
   module compute_kernel_cuda_mod
     use cudafor
     use iso_fortran_env, only: dp => real64
     implicit none
     private
     public :: compute_kernel_cuda
     ! One name for both kinds of actual argument: host arrays select the
     ! host specific, device arrays (and, in a managed build, allocatable
     ! host arrays) the device specific. patterns.md, "The generic".
     interface compute_kernel_cuda
       module procedure compute_kernel_cuda_host, compute_kernel_cuda_device
     end interface compute_kernel_cuda
   contains
     subroutine compute_kernel_cuda_device(input, output, nx, ny, nz)
       integer, intent(in) :: nx, ny, nz
       real(dp), device, intent(in) :: input(nx, ny, nz)
       real(dp), device, intent(out) :: output(nx, ny, nz)
       ! Phase 4c: execution marker, kernel launches, checks
     end subroutine compute_kernel_cuda_device

     subroutine compute_kernel_cuda_host(input, output, nx, ny, nz)
       integer, intent(in) :: nx, ny, nz
       real(dp), intent(in) :: input(nx, ny, nz)
       real(dp), intent(out) :: output(nx, ny, nz)
       real(dp), device, allocatable :: input_d(:,:,:), output_d(:,:,:)
       allocate(input_d(nx, ny, nz), output_d(nx, ny, nz))
       input_d = input                       ! host to device
       call compute_kernel_cuda_device(input_d, output_d, nx, ny, nz)
       output = output_d                     ! device to host
     end subroutine compute_kernel_cuda_host
   end module compute_kernel_cuda_mod
   ```
   The host specific is complete as written: one `allocate` of a device
   copy per array dummy, with the dummy's bounds; a copy in
   (`x_d = x`) for every `intent(in)` and `intent(inout)` array and for
   an `intent(out)` array the kernels do not write in full; the call;
   a copy out (`x = x_d`) for every `intent(out)` and `intent(inout)`
   array. The device copies are deallocated on return. Copy the kind
   parameters and derived types the original's interface uses from the
   same modules the original `use`s.

6. **Hook both into the build:** the test links the comparison
   harness, a Fortran module the build compiles once per configuration,
   so copy it first, once for the whole port, at the source root rather
   than beside each original (see
   [verification-guide.md](../../../references/verification-guide.md#one-copy-per-port-at-the-source-root)).
   Skip the copy if the file is already there:
   ```bash
   source .nsight-ai-port/env.sh
   mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/cuda/test"
   cp "$SKILL_DIR/assets/test-harness/compare_field.f90" \
      "$NSIGHT_AI_PORT_SOURCE_DIR/cuda/test/"
   ```
   Then add `{function}_cuda.cuf` to the GPU-only sources, the test to
   the test list, and the module dependencies, as
   [Adding a translated function](build-integration.md#adding-a-translated-function)
   shows. The test target builds in both configurations; it must build
   with `USE_CUDA=1` even though its `#ifdef` block is empty.

7. **Verify** (GPU build, then the test binary from the GPU tree):
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh
   source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Both must exit 0, and the test must print `TEST PASSED`.

8. **Git commit** the new directory, the harness, the build file, and
   the port state:
   ```bash
   git add -- src/physics/cuda cuda/test/compare_field.f90 Makefile .nsight-ai-port
   git commit -m "scaffold: test harness for compute_kernel"
   ```
   Name your project's build file in place of `Makefile`
   (`CMakeLists.txt`) and its `cuda/` directory in place of
   `src/physics/cuda`.

9. **Update progress.json:** set this procedure's `phases.scaffold:
   true`, `test_dir` to the test directory, and `test_executable` to the
   absolute path of the GPU test binary
   (`$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`, expanded).

## Phase 4c: Write the Kernels

See [patterns.md](patterns.md) for the kernel, launch and body rules.
Work only in this procedure's `{parent}/cuda/{function}_cuda.cuf`; do
**not** combine procedures or modify the original source file.

### Where each part goes

| Part | Procedure |
|------|-----------|
| one `attributes(global)` kernel per offloaded loop nest, `{function}_k1`, `{function}_k2`, ... in source order | module procedures of `{function}_cuda_mod`, above the host procedures |
| execution marker, NVTX range, every launch, `check_launch` after each launch, one `check_sync` before returning, host code between the loops | `{function}_cuda_device` |
| allocation of device copies, copies in and out | `{function}_cuda_host` only, as Phase 4b step 5 wrote it |
| `check_launch` and `check_sync` | private module procedures, copied from [Launch and checks](patterns.md#launch-and-checks) |

`{function}_cuda_device` is the procedure every path runs: the host
specific calls it, and so do a caller that keeps its data on the device
and a `managed` build. So the marker and the range go there, once.

### Execution marker (mandatory)

Open `{function}_cuda_device` with a one-time marker, so Phase 4d and
4e can prove the translated procedure was called rather than the
original (that its kernels ran on the GPU is the launch count of Phase
4d). See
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
same range, with the same string, in `{function}_cuda_device` right
after the marker, and close it after `check_sync`, before every exit of
the procedure. After integration the GPU path no longer calls the
original, and Phase 5 finds the procedure in the GPU profile by that
range:

```fortran
    use nvtx_markers_mod, only: nvtx_range_push, nvtx_range_pop
    ! ... after the marker:
    call nvtx_range_push("function:src/physics/solver.f90:compute_kernel")
    ! ... the launches, check_launch after each, then check_sync ...
    call nvtx_range_pop()
```

The `use` goes in the module's specification part, above `implicit
none`; the module is the project's wrapper from `flavors/fortran/nvtx.md`.

### Memory mode

`separate` and `managed` take the same `.cuf` file; only the build's
`-gpu=mem:` value differs. In `separate` a host array selects the host
specific, which copies; in `managed` an allocatable host array selects
the device specific and nothing is copied. Which storage does what is
[Data: what each kind of array does](patterns.md#data-what-each-kind-of-array-does);
Phase 4d's transfer count confirms it.

### Derived-type arguments

The kernels take the components Phase 4b step 1 put in the interface
in place of a derived-type dummy; the interface does not change here.
The call-site form is in [refactoring.md](refactoring.md),
"Decoupled GPU entry point".

### Honest execution scope

The default is to offload every loop nest in the target procedure.
Leaving one on the host is legitimate for a nest with too little work
to pay for a launch, one that is genuinely serial, or one
[patterns.md does not translate](patterns.md#loops-this-pack-does-not-translate).
A host loop in `{function}_cuda_device` cannot touch a `device` array
element by element; it works on host copies the procedure makes, which
the transfer count shows. Leaving a nest on the host silently is not
allowed.

Before setting `phases.accelerate`, append one line for the procedure
to `progress.json:notes`:

```text
loop-coverage: {file}:{function}: kernel <file:line-line>[, ...]; host <file:line-line> (<reason>)[, ...] | host none
```

In this format `|` means "or" and is never written: the line ends with
`host <file:line-line> (<reason>)` entries when a nest stays on the
host, and with `host none` otherwise, for example
`loop-coverage: solver.f90:compute_kernel: kernel cuda/compute_kernel_cuda.cuf:12-20; host none`.
The `<file:line-line>` ranges are lines of the translated file,
`{parent}/cuda/{function}_cuda.cuf` (the kernel's or the host loop's
body), never of the original. The execution marker says only that the
translated procedure ran; the line carries the detail.

### No `#ifdef` in translated files

Files in `{parent}/cuda/` other than the tests are compiled only on the
GPU path. Write CUDA Fortran in them directly, with no `#ifdef USE_CUDA`
around it. The guard belongs at the call site (Phase 4e) and in the
`.F90` tests.

### Per-chunk workflow

1. **Identify the loop nest** from the plan's `accelerator_chunks`
   list (one loop nest, or a group of related nests, per chunk).

2. **Use device utilities.** If a loop body calls a helper prepared in
   Phase 3, `use` that parent's device-utils module in the translated
   module (the name rule is in [device-utils.md](device-utils.md)) and
   call the `_device` version. If a needed helper is missing, add it to
   the right `{parent}/cuda/device_utils.cuf` now and re-run that
   directory's device-utils test before continuing.

3. **Write the kernel and its launch** in the form
   [Choosing the form](patterns.md#choosing-the-form) names for the
   nest. For a 3-D nest:
   ```fortran
     attributes(global) subroutine compute_kernel_k1(input, output, nx, ny, nz)
       integer, value :: nx, ny, nz
       real(dp), intent(in) :: input(nx, ny, nz)
       real(dp), intent(out) :: output(nx, ny, nz)
       integer :: i, j, k
       i = (blockIdx%x - 1) * blockDim%x + threadIdx%x
       j = (blockIdx%y - 1) * blockDim%y + threadIdx%y
       k = (blockIdx%z - 1) * blockDim%z + threadIdx%z
       if (i <= nx .and. j <= ny .and. k <= nz) then
         output(i, j, k) = 2.0_dp * input(i, j, k)
       end if
     end subroutine compute_kernel_k1
   ```
   and in `compute_kernel_cuda_device`, after the marker:
   ```fortran
       type(dim3) :: grid, tblock
       ! ...
       tblock = dim3(32, 4, 2)
       grid = dim3((nx + 31) / 32, (ny + 3) / 4, (nz + 1) / 2)
       call compute_kernel_k1<<<grid, tblock>>>(input, output, nx, ny, nz)
       call check_launch('compute_kernel_k1')
       call check_sync('compute_kernel_cuda')
   ```

4. **Build and read the compiler's messages** for this file. An
   `NVFORTRAN-S-` line is a defect;
   [Kernel rules](patterns.md#kernel-rules) lists each message this
   pack's rules prevent and what it means.

5. **Verify after each chunk:**
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh
   source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Must pass before the next chunk.

6. **On failure** (see [Fault Tolerance](../../../SKILL.md#fault-tolerance)):
   - Read the build or run error.
   - Common issues: `NVFORTRAN-S-0528-Argument number N to <kernel>:
     device attribute mismatch` (a scalar kernel argument without
     `value`, or a host array passed to a kernel); `NVFORTRAN-S-1253-Calls
     from device code to a host subroutine/function are not allowed`
     (a helper without `attributes(device)`: make it a device utility);
     `NVFORTRAN-S-0450-Argument number N to <kernel>: kind mismatch`;
     `CUDA launch failed: ...: invalid configuration argument` (a block
     with more than 1024 threads); `CUDA kernel failed: ...: an illegal
     memory access was encountered` (an index outside the array, a
     missing bounds test in the kernel, or a `managed` build handed
     memory it did not allocate: see
     [Data](patterns.md#data-what-each-kind-of-array-does));
     `NVFORTRAN-F-0004-Corrupt or Old Module file` (a `.mod` written by
     another compiler found before the configuration's own: see
     [Make Patterns](build-integration.md#make-patterns)).
   - If stuck, ask the user for help.

7. **Git commit after each successful chunk:**
   ```bash
   git add -- src/physics/cuda .nsight-ai-port
   git commit -m "cuda: kernels in compute_kernel (chunk N/M)"
   ```

## Phase 4d: Verify Numerical Correctness

The comparison harness ships with the skill as compilable source, and
Phase 4b step 6 copied it to `cuda/test/compare_field.f90`. Do not
re-derive it inline. The build compiles it once per configuration and
links it into every procedure's test. It defines module
`nsight_port_compare`, whose contract is:

| Call | What it does |
|------|--------------|
| `tolerances_for(sample)` | kind-aware defaults, then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `compare_field(candidate, reference, tol [, weight])` | generic over `real32`/`real64` at ranks 1–3; `weight` is the cell volume or area on a non-uniform mesh, omitted on a uniform one |
| `report_and_gate(result, tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst element's subscripts; returns `.true.` on pass |

Fill in the empty `#ifdef USE_CUDA` block in the test with a `block`
that `use`s both modules, so the CPU build of the test never needs
them. The candidate is called with the test's host allocatables, in
both memory modes: `separate` selects the host specific, which copies;
`managed` selects the device specific.

```fortran
#ifdef USE_CUDA
  block
    use nsight_port_compare
    use compute_kernel_cuda_mod, only: compute_kernel_cuda
    real(dp), allocatable :: output_candidate(:,:,:)
    type(compare_tolerances) :: tol
    type(compare_result) :: res

    allocate(output_candidate, mold=output_reference)
    ! Identical inputs to both paths: `input` is passed unchanged, so the
    ! reference call above must not have modified it. If it does, keep a
    ! pristine copy before that call and pass the copy here.
    call compute_kernel_cuda(input, output_candidate, nx, ny, nz)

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

**Verify.** Run the test, then run it again under Nsight Systems with
CUDA API tracing, which records every kernel launch and every
host-device copy the program asks the CUDA runtime for, and count:

```bash
source .nsight-ai-port/env.sh && \
  USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh
source .nsight-ai-port/env.sh
VERIFY_TIMEOUT=$(sed -nE 's/.*"verify_timeout": *([0-9]+).*/\1/p' .nsight-ai-port/config.json)
VERIFY_TIMEOUT=${VERIFY_TIMEOUT:-600}                                              # seconds
V="$NSIGHT_AI_PORT_BUILD_DIR/gpu/verify_{function}.txt"
P="$NSIGHT_AI_PORT_BUILD_DIR/gpu/proof_{function}"
"$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$V" 2>&1; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' "$V"                          # marker: 1
grep -E 'VERIFICATION|TEST|CUDA' "$V"                                              # every label PASSED, no CUDA line
timeout "$VERIFY_TIMEOUT" nsys profile --trace=cuda --force-overwrite=true -o "$P" \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$P.log" 2>&1; echo "nsys exit $?"
nsys stats --report cuda_api_sum --format csv --force-export=true "$P.nsys-rep" > "$P.csv" 2>&1
awk -F, '$9 ~ /^cu(da)?LaunchKernel/ {n += $3} END {print "launches: " n+0}' "$P.csv"    # N x (K + R)
awk -F, '$9 ~ /^cu(da)?Memcpy/ {n += $3} END {print "transfers: " n+0}' "$P.csv"        # separate: N x (C + 2R); managed: N x 2R + S
```

Work out the expected counts first, from the test and the translated
file:

| Symbol | What to count |
|--------|---------------|
| `N` | calls of `{function}_cuda` the test makes |
| `K` | kernel launches (`call ...<<<...>>>`) plus `!$cuf kernel do` loops without a reduction (a device-to-device copy loop, for example) that `{function}_cuda_device` runs per call |
| `R` | `!$cuf kernel do` loops with a reduction (a scalar that accumulates across iterations, [Reductions](patterns.md#reductions)) that `{function}_cuda_device` runs per call |
| `C` | array assignments between a host and a device array (`x_d = x`, `x = x_d`) `{function}_cuda_host` runs per call |
| `S` | `allocate` statements of allocatable module arrays the test runs; in `managed` each adds one `cudaMemcpyToSymbol` ([Data](patterns.md#data-what-each-kind-of-array-does)); `0` when the test allocates no module array |

| Count | `separate` | `managed` |
|-------|------------|-----------|
| launches | `N × (K + R)` | `N × (K + R)` |
| transfers | `N × (C + 2R)` | `N × 2R + S` |

Each `!$cuf kernel do` reduction loop is one launch and two copies in
both modes (measured: [Reductions](patterns.md#reductions)); a
`!$cuf kernel do` loop without a reduction is one launch and no copy in
both modes (measured: a device-to-device copy loop inside the
translated procedure, 1 launch, 0 copies); in
`managed` the test's allocatable arrays select the device specific, so
the host specific's `C` copies do not run.

The first run must print `exit 0`, the marker count `1` (under MPI, see
below), `VERIFICATION PASSED` for every label, `TEST PASSED` and no
line starting `CUDA`; the capture `nsys exit 0` and both expected
counts.

- **Launch count.** The test launches nothing but the translated
  procedure's kernels, so the count is the proof that the loops ran on
  the GPU: a translated procedure whose loops stayed host loops prints
  the marker, passes the comparison (often with a difference of
  exactly 0.0) and launches nothing. A lower count means a loop was
  left on the host or a launch sits on a branch the test never takes:
  fix the translation before touching the math. A higher count in a
  `managed` build means a whole-array assignment in the test: write it
  as a `do` loop.
- **Transfer count above the expected one, `managed`:** an actual
  argument in the test that the table in
  [Data](patterns.md#data-what-each-kind-of-array-does) marks as
  selecting the host specific (not allocatable where the test calls
  `{function}_cuda`), or a whole-array assignment in the test: make the
  test's array allocatable or the assignment a `do` loop, then run the
  block again.
- **Transfer count off, `separate`:** recount `C` from the host
  specific as written in Phase 4b step 5.
- **`launches: 0` and `transfers: 0` together, or `nsys exit` not `0`:**
  look at `$P.log`. When it says the report holds no CUDA trace data,
  the capture failed (it happens now and then on WSL 2): run the
  capture and the two counts again. Any other message is a broken run:
  read it. **`nsys exit 124`** is `timeout` stopping the capture after
  `verify_timeout` seconds (`config.json`, default 600): the counts are
  not valid. A run that is slow under tracing but still progressing:
  raise `verify_timeout` and capture again; a run that hangs: see
  [Test hangs](../../../references/verification-guide.md#test-hangs).
- **Marker count above `1`**, in a single-process run: the `save` flag
  is missing; fix the marker. Under MPI, the verification guide's
  [GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
  decides: with the rank-0 form the count is `1`; when the translated
  body has no access to a rank it prints unconditionally, and the
  expected count is the number of ranks the run started. Record which
  case applies in `progress.json:notes` (`marker: one line per rank, N
  ranks`) and expect that count here and in Phase 4e.
- **A line starting `CUDA`** (`CUDA launch failed: ...` or `CUDA kernel
  failed: ...`) is `check_launch` or `check_sync` stopping the program:
  a launch or a kernel failed, and the output would otherwise have
  been left unwritten.

Then the sanitizer run, read from its output and never from its exit
code:

```bash
source .nsight-ai-port/env.sh
S="$NSIGHT_AI_PORT_BUILD_DIR/gpu/sanitizer_{function}.txt"
NVCOMPILER_ACC_POOL_ALLOC=0 timeout 300 compute-sanitizer --language fortran --padding 64 \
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
  kernel, the `file:line` and the thread and block (1-based, from
  `--language fortran`). Fix them before going on. A file with no
  `ERROR SUMMARY` line at all (the run was stopped by `timeout`) gets
  this verdict too: read the file.
- `SANITIZER NOT RUN`: the tool could not attach to the GPU. It still
  runs the program, unchecked, and its closing `ERROR SUMMARY` counts
  its own start-up errors, not memory errors. Append `sanitizer: not
  run: <its first "Error:" line>` to `progress.json:notes` and rely on
  the first run. `SANITIZER NOT RUN (not installed)`: append
  `sanitizer: not run: not installed` instead.

The command is fixed. `NVCOMPILER_ACC_POOL_ALLOC=0` turns off the
runtime's pool for managed allocatables: with it set, a kernel writing
64 elements past the end of a 1000-element array was reported in both
memory modes; without it, a `managed` build reported `0 errors`.
`--padding 64` puts a guard after every allocation, so an overrun into
a neighbouring array is reported too. The same command ends with
`ERROR SUMMARY: 0 errors` on a correct port. One gap stays: a device
array is allocated in whole blocks (an 8000-byte array as 8192 bytes),
and in `separate` mode an access inside that rounding, the first 24
elements past the end here, is not reported. See the
`compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md`, sections "Run" (`--language fortran`) and
"memcheck reports 0 errors, data is still corrupted → memory pool".

If numerical differences exceed tolerance:
  - Check the index computed from `blockIdx`, `blockDim` and
    `threadIdx` against the original's `do` statements (lower bounds
    such as `0:n-1`), and the bounds test in the kernel.
  - Check that the host specific copies in every array the kernels
    read, including an `intent(out)` array they write only in part.
  - Check that every scalar the kernel reads is passed as an argument
    with `value`.
  - Confirm `-gpu=fastmath` is not in the verification build.

**This phase must pass before integration.**

Git commit:
```bash
git add -- src/physics/cuda .nsight-ai-port
git commit -m "verify: numerical correctness for compute_kernel"
```

## Phase 4e: Integrate

See [verification-guide.md](../../../references/verification-guide.md)
for the dual-path verification protocol and
[build-integration.md](build-integration.md) for the build wiring.

### Call-site dispatch

At the call site in the original code (not the translated file), the
`use` of the translated module goes with the program unit's other `use`
statements, and the swap passes the original's arguments to the CPU
branch and the dummy list Phase 4b step 1 fixed to the GPU branch: the
same arguments in the same order, except a derived-type argument,
replaced by the components the loops use (call-site form in
[refactoring.md](refactoring.md), "Decoupled GPU entry point"), and
the module variables the loops use, passed after them:

```fortran
#ifdef USE_CUDA
  use compute_kernel_cuda_mod, only: compute_kernel_cuda
#endif
  implicit none

  ! ... existing code ...

#ifdef USE_CUDA
  call compute_kernel_cuda(input, output, nx, ny, nz)
#else
  call compute_kernel(input, output, nx, ny, nz)
#endif
```

The `#` of each preprocessor line stands in column 1.

### Build system updates

The GPU wiring from Phase 4a already compiles every project Fortran
source with `-cpp -cuda -gpu=...,mem:<mode> -DUSE_CUDA` on the GPU path
and every Fortran source with `-cpp` on the CPU path, and links with
`nvfortran -cuda`. One change remains: the file holding the call site
now `use`s `{function}_cuda_mod` on the GPU path, so add its object
dependency on the translated object
([Adding a translated function](build-integration.md#adding-a-translated-function),
step 4). Confirm with the checks in
[Verify the build did what you asked](build-integration.md#verify-the-build-did-what-you-asked).

### Calls inside a loop (required before `phases.integrate`)

If the call site sits inside a loop:

1. Finish the plain call-site swap first: the dual-path verification
   and the commit below, without the `progress.json` update.
2. Apply [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
   to that loop.
3. Unless that rule deferred the loop: run the dual-path verification
   again, then commit the caller and the port state:
   ```bash
   git add -- src/main.f90 .nsight-ai-port
   git commit -m "integrate: keep compute_kernel's data on the device"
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
# 1. CPU build (no USE_CUDA)
source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh

# 2. CPU run
source .nsight-ai-port/env.sh && bash .nsight-ai-port/run_correctness.sh

# 3. GPU build
source .nsight-ai-port/env.sh && \
  USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh

# 4. GPU run: exit code and marker from the run script's own output
#    (run_stdout.txt), then launches and transfers from a capture of
#    the same run
source .nsight-ai-port/env.sh
VERIFY_TIMEOUT=$(sed -nE 's/.*"verify_timeout": *([0-9]+).*/\1/p' .nsight-ai-port/config.json)
VERIFY_TIMEOUT=${VERIFY_TIMEOUT:-600}                                              # seconds
P="$NSIGHT_AI_PORT_BUILD_DIR/gpu/proof_run"
USE_CUDA=1 bash .nsight-ai-port/run_correctness.sh; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' run_stdout.txt                # marker: 1
USE_CUDA=1 timeout "$VERIFY_TIMEOUT" nsys profile --trace=cuda --force-overwrite=true -o "$P" \
  bash .nsight-ai-port/run_correctness.sh > "$P.log" 2>&1; echo "nsys exit $?"
nsys stats --report cuda_api_sum --format csv --force-export=true "$P.nsys-rep" > "$P.csv" 2>&1
awk -F, '$9 ~ /^cu(da)?LaunchKernel/ {n += $3} END {print "launches: " n+0}' "$P.csv"    # M x (K + R) or more
awk -F, '$9 ~ /^cu(da)?Memcpy/ {n += $3} END {print "transfers: " n+0}' "$P.csv"        # see the table below

# 5. Standalone test
source .nsight-ai-port/env.sh && "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
```

Then the sanitizer check of Phase 4d, unless `progress.json:notes`
already records `sanitizer: not run` for this machine.

Step 4 must print `exit 0` (the run script's gold comparison passed), a
marker count of `1` (under MPI, the count Phase 4d expects), `nsys exit
0`, a launch count of `M × (K + R)` or more, and the transfer count
below. `K`, `R` and `C` are Phase 4d's; `M` is the number of times the
run calls `{function}_cuda` (the loop's iteration count, for a call
inside a loop); the run's other launches (the caller's `!$cuf kernel
do` loops, a `managed` build's array assignments) add to the launch
count.

| Mode and caller | Transfers |
|-----------------|-----------|
| `managed` | `M × 2R + A`: `A` is the number of times the run executes a whole-array assignment between allocatable arrays (`u = u_new` in the loop: once per iteration) anywhere in the program, plus one per `allocate` of an allocatable module array ([Data](patterns.md#data-what-each-kind-of-array-does)) |
| `separate`, call outside any loop | `M × (C + 2R)` |
| `separate`, call inside a loop, data kept on the device | `D + M × 2R`: `D` is the number of copies the caller's own code runs (each `x_d = x` and `x = x_d` before and after the loop, plus each bracket of step 4 of [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device) times the iterations that run it). The check tells this apart from copying on every call only when `M × C` is larger than `D`; when it is not, run the capture below |
| `separate`, call inside a loop, `residency-deferred:` recorded | `M × (C + 2R)` |

When the row "data kept on the device" applies and `M × C` is not
larger than `D`, capture the active problem's performance run instead
(its `M` is that run's iteration count), from the source root:

```bash
source .nsight-ai-port/env.sh && \
  USE_CUDA=1 bash .nsight-ai-port/build_performance.sh
source .nsight-ai-port/env.sh
VERIFY_TIMEOUT=$(sed -nE 's/.*"verify_timeout": *([0-9]+).*/\1/p' .nsight-ai-port/config.json)
VERIFY_TIMEOUT=${VERIFY_TIMEOUT:-600}                                              # seconds
P="$NSIGHT_AI_PORT_BUILD_DIR/gpu/proof_perf"
USE_CUDA=1 timeout "$VERIFY_TIMEOUT" nsys profile --trace=cuda --force-overwrite=true -o "$P" \
  bash .nsight-ai-port/run_performance.sh > "$P.log" 2>&1; echo "nsys exit $?"
nsys stats --report cuda_api_sum --format csv --force-export=true "$P.nsys-rep" > "$P.csv" 2>&1
awk -F, '$9 ~ /^cu(da)?Memcpy/ {n += $3} END {print "transfers: " n+0}' "$P.csv"        # D + M x 2R
```

If that run's `M × C` is still not larger than `D`, the count cannot
tell the two apart: say so to the user at the continue gate, with both
numbers, and go on.

Marker `0`: the GPU path did not execute: `-DUSE_CUDA` did not reach
the file with the call site, or the run script ran the CPU binary (see
the verification guide). Marker `1` with launches `0`: the translated
procedure ran its loops on the host; see the launch-count bullet of
Phase 4d. A transfer count above its row: an array moves on every
call (in `separate` with the data kept on the device, a count of
`D + M × (C + 2R)` means the call still selects the host specific: an
actual argument is not the caller's `_d` array; measured 515 = 3 + 256
× 2); [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
says which host statement moves it. Both counts `0`, or `nsys exit` not
`0`: see the capture bullet of Phase 4d.

### Commit and update progress

```bash
git add -- src/physics/solver.f90 .nsight-ai-port
git commit -m "integrate: compute_kernel with CUDA Fortran dispatch"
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
