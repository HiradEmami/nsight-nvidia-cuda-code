# Device Utilities (Phase 3) — Fortran do concurrent

Flavor pack: `flavors/fortran/stdpar/`. The `translate-utility` subskill
reads this file for **Phase 3**. Per-function translation (Phase 4)
lives in [translation.md](translation.md); the directory layout, the
`{parent}/stdpar/` path rules and the names `{parent}`,
`$NSIGHT_AI_PORT_SOURCE_DIR` and `$NSIGHT_AI_PORT_BUILD_DIR` are
defined there. Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

**Skip if** `porting_plan.json` has no `device_utilities`.

## Purpose

A `do concurrent` body can call a procedure from another file only when
that procedure is `pure`, carries `!$acc routine seq`, and its file is
compiled with `-stdpar=gpu`; without the directive the build stops with
`NVFORTRAN-S-1000-Call in OpenACC region to procedure '<name>' which
has no acc routine information` (see
[Body rules](patterns.md#body-rules)). This includes:

- **Small helpers** — index calculations, math helpers, boundary
  functions.
- **Nested compute callees** — procedures with their own loops that
  are reached only from inside a parent target's loop. These become
  device procedures called from the body, not separate `do concurrent`
  targets.

Instead of annotating the originals, create device versions in **one
module per parent directory**, test them against the originals, and
let the translated files `use` that parent's module.

## Step 1: Read the plan

Read `device_utilities` from `porting_plan.json`. Each entry has
`original_file`, `original_module`, `function`, `device_name`
(convention `{function}_device`), and `used_by`.

## Step 2: Wire the GPU build

This phase needs the first `USE_STDPAR=1` build. If the check in
[Phase 4a](translation.md#phase-4a-build-system-exploration) prints
`not wired`, wire the GPU path now: follow
[build-integration.md](build-integration.md) from "Build Notes to
Capture" through "Correctness and performance scripts", with
`STDPAR_SRCS` and `TESTS` empty, and commit that change on its own once
the CPU build and run pass. Step 5 adds this phase's file and test.

## Step 3: Write `{parent}/stdpar/device_utils.f90`

Group utilities by the **parent directory of `original_file`**. For
each distinct parent directory create `{parent}/stdpar/device_utils.f90`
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
! src/utils/stdpar/device_utils.f90
module src_utils_device_utils_mod
  implicit none
contains

  pure integer function periodic_index_device(i, n) result(idx)
    !$acc routine seq
    integer, value, intent(in) :: i, n
    idx = modulo(i, n)
  end function periodic_index_device

  ! ... more device utilities as needed ...

end module src_utils_device_utils_mod
```

Rules:
- Every procedure is `pure`, and `!$acc routine seq` is its first line
  after the `function` or `subroutine` statement, before the
  declarations. No `#ifdef` around it: `gfortran` and `nvfortran`
  without `-stdpar` read it as a comment.
- Plain standard Fortran otherwise: the CPU build compiles this file
  too, for the test below.
- Interfaces match the originals (same dummy arguments, types, kinds,
  intents); only the name changes, plus one attribute: every scalar
  `intent(in)` dummy argument also takes `value`. A scalar passed by
  reference from a loop body is copied to the GPU on every execution of
  the loop (measured: a 4-byte `upload` per loop, which Phase 4d's
  transfer count reports); passed by value it is not. Callers do not
  change.
- The body is the original's body, within the
  [Body rules](patterns.md#body-rules): no I/O, `stop` or allocation. A
  helper that calls another helper calls that helper's `_device`
  version, which is in this module too. If the original uses module
  constants or kinds, `use` those modules here.

## Step 4: Write the test

Create `{parent}/stdpar/test/test_device_utils/test_device_utils.F90`
(one per `{parent}/stdpar/` that has utilities). With several parents,
each test takes the name `test_device_utils_{parent_id}` everywhere the
example below and Steps 5 and 6 write `test_device_utils`: its
directory, its source file, its `program` name and its binary. It
compares each device version with the original over a range of inputs. Built with
`USE_STDPAR=1`, the device versions run inside a `do concurrent` on the
GPU; built for the CPU, the same calls run in a plain loop:

```fortran
program test_device_utils
  use kernel_utils_mod, only: periodic_index                 ! host versions
  use src_utils_device_utils_mod, only: periodic_index_device ! device versions
  implicit none
  integer, parameter :: n = 256, lo = -10, m = n + 20        ! i runs over [lo, lo + m)
  integer, allocatable :: device_result(:)                   ! heap: the GPU reaches it
  integer :: k, failures

  allocate(device_result(0:m-1))
#ifdef USE_STDPAR
  do concurrent (k = 0:m-1)
    device_result(k) = periodic_index_device(lo + k, n)
  end do
#else
  do k = 0, m - 1
    device_result(k) = periodic_index_device(lo + k, n)
  end do
#endif

  failures = 0
  do k = 0, m - 1
    if (periodic_index(lo + k, n) /= device_result(k)) then
      print *, 'MISMATCH periodic_index: i=', lo + k, ' host=', &
               periodic_index(lo + k, n), ' device=', device_result(k)
      failures = failures + 1
    end if
  end do
  ! ... repeat for each device utility ...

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

Add `{parent}/stdpar/device_utils.f90` to `SRCS` (both paths compile
it) and the test as a standalone test
([Adding a translated function](build-integration.md#adding-a-translated-function)),
with `test_device_utils` (or `test_device_utils_{parent_id}`) as its
name and no harness: Make leaves
`$(HARNESS_OBJ)` out of its link rule, CMake links it without
`compare_field`. Make: add the dependency lines, the test object on the
device-utils object and on the object of the module holding the host
versions.

## Step 6: Verify

```bash
source .nsight-ai-port/env.sh && \
  USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
source .nsight-ai-port/env.sh
T=test_device_utils        # with several parents: test_device_utils_{parent_id}
N="$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_$T.txt"
NVCOMPILER_ACC_NOTIFY=1 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/$T" 2> "$N"; echo "exit $?"
grep -cE "^launch CUDA kernel +file=[^ ]*/$T\.F90 function=$T line=" "$N"   # launches: 1 or more
```

The test must print `DEVICE UTILS TEST PASSED` and `exit 0`, and the
launch count must be `1` or more. A launch count of `0` means the loop
ran on the host and compared the host procedure with itself: the test
was compiled without `-stdpar=gpu` or without `-DUSE_STDPAR` (see the
launch-count bullet of Phase 4d in [translation.md](translation.md)).
Build the CPU configuration too
(`source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh`)
and run `"$NSIGHT_AI_PORT_BUILD_DIR/cpu/test_device_utils"` (or
`test_device_utils_{parent_id}`): it must pass as well.

## Step 7: Commit and update progress

```bash
git add -- src/utils/stdpar Makefile .nsight-ai-port
git commit -m "device utils: shared device procedures + tests"
```

Name your `{parent}/stdpar` directory and build file in place of
`src/utils/stdpar` and `Makefile`.

**Subagent opportunity.** Clear input (list of procedures) and clear
success criterion (test passes).
