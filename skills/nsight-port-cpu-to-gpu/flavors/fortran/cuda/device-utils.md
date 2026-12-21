# Device Utilities (Phase 3) — Fortran + CUDA Fortran

Flavor pack: `flavors/fortran/cuda/`. The `translate-utility` subskill
reads this file for **Phase 3**. Per-function translation (Phase 4)
lives in [translation.md](translation.md); the directory layout, the
`{parent}/cuda/` path rules and the names `{parent}`,
`$NSIGHT_AI_PORT_SOURCE_DIR` and `$NSIGHT_AI_PORT_BUILD_DIR` are
defined there. Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

**Skip if** `porting_plan.json` has no `device_utilities`.

## Purpose

A kernel can call only a procedure with `attributes(device)`; a call to
any other procedure stops the build with `NVFORTRAN-S-1253-Calls from
device code to a host subroutine/function are not allowed` (see
[Body rules](patterns.md#body-rules)). This includes:

- **Small helpers** — index calculations, math helpers, boundary
  functions.
- **Nested compute callees** — procedures with their own loops that
  are reached only from inside a parent target's loop. These become
  device procedures called from the kernel, not separate translation
  targets.

Instead of annotating the originals, create device versions in **one
module per parent directory**, test them against the originals, and
let the translated files `use` that parent's module.

## Step 1: Read the plan

Read `device_utilities` from `porting_plan.json`. Each entry has
`original_file`, `original_module`, `function`, `device_name`
(convention `{function}_device`), and `used_by`.

## Step 2: Wire the GPU build

This phase needs the first `USE_CUDA=1` build. If the check in
[Phase 4a](translation.md#phase-4a-build-system-exploration) prints
`not wired`, wire the GPU path now: follow
[build-integration.md](build-integration.md) from "Build Notes to
Capture" through "Correctness and performance scripts", with
`CUDA_SRCS`, `CUDA_TESTS` and `TESTS` empty, and commit that change on
its own once the CPU build and run pass. Step 5 adds this phase's files.

## Step 3: Write `{parent}/cuda/device_utils.cuf`

Group utilities by the **parent directory of `original_file`**. For
each distinct parent directory create `{parent}/cuda/device_utils.cuf`
holding every device procedure whose host version lives under
`{parent}/`, in one module named `{parent_id}_device_utils_mod`.

Build `{parent_id}` from `{parent}` relative to the source root:

1. Map every character that is not `A–Z`, `a–z` or `0–9` to `_`.
2. Collapse repeated `_` and strip leading and trailing `_`.
3. If the result is empty (`{parent}` is `.`), use `root`; if it starts
   with a digit, prefix `p`.
4. Truncate from the **right** so the module name is at most 63
   characters; never cut `_device_utils_mod`.

Examples: `src/physics` → `src_physics_device_utils_mod`; `.` →
`root_device_utils_mod`.

```fortran
! src/utils/cuda/device_utils.cuf  (nvfortran -cpp -cuda, GPU path only)
module src_utils_device_utils_mod
  implicit none
contains

  attributes(device) pure integer function periodic_index_device(i, n) result(idx)
    integer, value, intent(in) :: i, n
    idx = modulo(i, n)
  end function periodic_index_device

  ! ... more device utilities as needed ...

end module src_utils_device_utils_mod
```

Rules:
- Every procedure has `attributes(device)` and is `pure`.
- Interfaces match the originals (same dummy arguments, types, kinds,
  intents); only the name changes, plus one attribute: every scalar
  dummy argument takes `value`, which a scalar passed from a kernel
  needs.
- The body is the original's body, within the
  [Body rules](patterns.md#body-rules): no I/O, `stop` or allocation. A
  helper that calls another helper calls that helper's `_device`
  version, which is in this module too. If the original uses module
  constants or kinds, `use` those modules here.
- The file is GPU-only, like every `.cuf`: the CPU build never compiles
  it, and only translated files and this phase's test `use` it.

## Step 4: Write the test

Create `{parent}/cuda/test/test_device_utils/test_device_utils.cuf`
(one per `{parent}/cuda/` that has utilities). With several parents,
each test takes the name `test_device_utils_{parent_id}` everywhere the
example below and Steps 5 and 6 write `test_device_utils`: its
directory, its source file, its kernel module's name prefix, its
`program` name and its binary. The test is a `.cuf` file built on the
GPU path only: a kernel calls each device version over a range of
inputs, and the program compares the results with the originals:

```fortran
module test_device_utils_kernels_mod
  use cudafor
  use src_utils_device_utils_mod, only: periodic_index_device ! device versions
  implicit none
contains
  attributes(global) subroutine periodic_index_k(res, lo, m, n)
    integer, value :: lo, m, n
    integer, intent(out) :: res(0:m-1)
    integer :: k
    k = (blockIdx%x - 1) * blockDim%x + threadIdx%x - 1
    if (k <= m - 1) then
      res(k) = periodic_index_device(lo + k, n)
    end if
  end subroutine periodic_index_k
end module test_device_utils_kernels_mod

program test_device_utils
  use cudafor
  use kernel_utils_mod, only: periodic_index                 ! host versions
  use test_device_utils_kernels_mod, only: periodic_index_k
  implicit none
  integer, parameter :: n = 256, lo = -10, m = n + 20        ! i runs over [lo, lo + m)
  integer, device, allocatable :: res_d(:)
  integer, allocatable :: device_result(:)
  integer :: k, failures, istat

  allocate(res_d(0:m-1), device_result(0:m-1))
  call periodic_index_k<<<(m + 255) / 256, 256>>>(res_d, lo, m, n)
  istat = cudaGetLastError()
  if (istat == cudaSuccess) istat = cudaDeviceSynchronize()
  if (istat /= cudaSuccess) then
    write (*, '(a)') 'CUDA kernel failed: ' // trim(cudaGetErrorString(istat))
    error stop 1
  end if
  device_result = res_d

  failures = 0
  do k = 0, m - 1
    if (periodic_index(lo + k, n) /= device_result(k)) then
      print *, 'MISMATCH periodic_index: i=', lo + k, ' host=', &
               periodic_index(lo + k, n), ' device=', device_result(k)
      failures = failures + 1
    end if
  end do
  ! ... repeat for each device utility: one kernel each in the module above ...

  if (failures > 0) then
    print *, 'DEVICE UTILS TEST FAILED:', failures, 'mismatches'
    error stop 1
  end if
  write (*, '(a)') 'DEVICE UTILS TEST PASSED'
end program test_device_utils
```

For floating-point utilities, compare with the kernel tolerances
(double: 1e-12 abs / 1e-10 rel; single: 1e-5 / 1e-4).

## Step 5: Hook into the build system

Add `{parent}/cuda/device_utils.cuf` and the test's `.cuf` as
[Adding a translated function](build-integration.md#adding-a-translated-function)
says for device utilities: both are GPU-only, the test goes to
`CUDA_TESTS` with no harness, its link rule in the Makefile's GPU dependency block (CMake: inside
the `if(USE_CUDA)` block that sets `CUDA_SRCS`, without
`compare_field`). Make: add the dependency lines, the test
object on the device-utils object and on the object of the module
holding the host versions.

## Step 6: Verify

```bash
source .nsight-ai-port/env.sh && \
  USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh
source .nsight-ai-port/env.sh
VERIFY_TIMEOUT=$(sed -nE 's/.*"verify_timeout": *([0-9]+).*/\1/p' .nsight-ai-port/config.json)
VERIFY_TIMEOUT=${VERIFY_TIMEOUT:-600}                                              # seconds
T=test_device_utils        # with several parents: test_device_utils_{parent_id}
P="$NSIGHT_AI_PORT_BUILD_DIR/gpu/proof_$T"
"$NSIGHT_AI_PORT_BUILD_DIR/gpu/$T"; echo "exit $?"
timeout "$VERIFY_TIMEOUT" nsys profile --trace=cuda --force-overwrite=true -o "$P" \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/$T" > "$P.log" 2>&1; echo "nsys exit $?"
nsys stats --report cuda_api_sum --format csv --force-export=true "$P.nsys-rep" > "$P.csv" 2>&1
awk -F, '$9 ~ /^cu(da)?LaunchKernel/ {n += $3} END {print "launches: " n+0}' "$P.csv"    # one per kernel of the test
```

The test must print `DEVICE UTILS TEST PASSED` and `exit 0`, and the
launch count must equal the number of kernels the test launches. A
count of `0` with `nsys exit 0`, or `nsys exit 124`: see the capture bullet of Phase 4d in
[translation.md](translation.md). The CPU configuration builds no
device-utils test; build it once anyway
(`source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh`)
to confirm the CPU path still builds.

## Step 7: Commit and update progress

```bash
git add -- src/utils/cuda Makefile .nsight-ai-port
git commit -m "device utils: shared device procedures + tests"
```

Name your `{parent}/cuda` directory and build file in place of
`src/utils/cuda` and `Makefile`.

**Subagent opportunity.** Clear input (list of procedures) and clear
success criterion (test passes).
