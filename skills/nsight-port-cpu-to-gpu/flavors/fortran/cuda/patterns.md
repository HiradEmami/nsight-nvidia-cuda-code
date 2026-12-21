# CUDA Fortran Patterns and Pitfalls — Fortran + CUDA Fortran

Flavor pack: `flavors/fortran/cuda/`. Used in translate-function phase
4c and by the Phase 3 device utilities.

This is **CUDA Fortran**: a kernel is a Fortran subroutine with
`attributes(global)`, launched from host code with
`call name<<<grid, block>>>(...)`; a procedure called from a kernel has
`attributes(device)`; an array in GPU memory has the `device`
attribute. `nvfortran -cuda` compiles it. Every snippet here was
compiled with `nvfortran -O2 -cpp -cuda -gpu=cc120` (HPC SDK 25.7) and
run; every compiler message quoted is that compiler's.

## The file

Each translated procedure is one `.cuf` file,
`{parent}/cuda/{function}_cuda.cuf`, holding one module,
`{function}_cuda_mod`, which holds:

- the kernels, `{function}_k1`, `{function}_k2`, ... (private);
- `{function}_cuda_device`: the host procedure that launches them on
  `device` arrays (private);
- `{function}_cuda_host`: the host procedure that copies host arrays to
  the device, calls `{function}_cuda_device`, and copies the results
  back (private);
- the public generic interface `{function}_cuda` over the two;
- the private `check_launch` and `check_sync` procedures.

How `nvfortran` 25.7 treats the file:

| Case | Result |
|---|---|
| `.cuf` compiled with `-cpp -cuda` | CUDA Fortran, preprocessed |
| `.cuf` compiled without `-cpp`, file holds a `#` line | `NVFORTRAN-S-0021-Label field of continuation line is not blank` on each `#` line: `.cuf` is not preprocessed by suffix (`nvfortran -help=suffix`: `.cuf  CUDA Fortran: compile, assemble, link`) |
| `.CUF` compiled without `-cpp` | preprocessed by suffix |
| `.cuf` compiled without `-cuda` | compiles; the link without `-cuda` then stops with `undefined reference to '__pgiLaunchKernelFromStub'` |
| `.cuf` given to `gfortran -c` | `gfortran: warning: o_scratch.cuf: linker input file unused because linking not done`, and no object |

So the pack writes the suffix in lower case, `.cuf`, and puts `-cpp`
and `-cuda` on every compile and `-cuda` on the link: preprocessing
then never depends on the suffix's case, which a case-insensitive file
system can change. The CPU path never compiles a `.cuf` file; the build
lists them as GPU-only sources
([build-integration.md](build-integration.md)).

## The generic

`{function}_cuda` resolves on the `device` attribute of its actual
arguments, as each is **declared in the scope that makes the call**.
Measured with `nvfortran` 25.7, a caller compiled with
`-cuda -gpu=cc120,mem:<mode>`:

| Actual array arguments, as declared where `{function}_cuda` is called | `mem:separate` | `mem:managed` |
|---|---|---|
| `device` arrays | `{function}_cuda_device` | `{function}_cuda_device` |
| allocatable arrays (local, module, an `allocatable` dummy, or an allocatable component) | `{function}_cuda_host`: copies | `{function}_cuda_device`: no copy (a module array: one `cudaMemcpyToSymbol` at its `allocate`; see [Data](#data-what-each-kind-of-array-does)) |
| a non-allocatable dummy (`x(:)`, `x(n)`) of the calling procedure, even when its actual further up is allocatable | `{function}_cuda_host`: copies | `{function}_cuda_host`: copies |
| automatic, fixed-size, `save`d or pointer arrays | `{function}_cuda_host`: copies | `{function}_cuda_host`: copies |

The same `.cuf` therefore serves both memory modes, the standalone
test and a caller that keeps its data on the device; the call never
names a specific. The pass-through row was measured with `main`
allocating `u` and calling `sub(u)`, which calls `{function}_cuda(x)`:
with `real(dp), intent(inout) :: x(:)` or `x(n)` in `sub`, 2 copies per
call in `managed`; with `real(dp), allocatable, intent(inout) :: x(:)`,
0 copies.

## Kernel rules

A kernel is a module procedure of `{function}_cuda_mod` (`attributes(global)`
on a `subroutine`), launched only from `{function}_cuda_device`, the
host procedure in the same module. Its dummy arguments:

- every scalar: `value` (`integer, value :: n`, `real(dp), value :: c`);
- every array: explicit shape, with the original's bounds written from
  `value` scalars (`real(dp), intent(in) :: u_in(0:n-1)`); a kernel's
  array dummies are on the device without a `device` attribute;
- the original's kinds, unchanged.

What `nvfortran` 25.7 says when one is broken:

| Broken | Message |
|---|---|
| a scalar dummy without `value`, launched with a host scalar | `NVFORTRAN-S-0528-Argument number 2 to kern: device attribute mismatch` |
| a host (not `device`) array passed in a launch | `NVFORTRAN-S-0528-Argument number 1 to kern: device attribute mismatch` |
| an actual of another kind | `NVFORTRAN-S-0450-Argument number 1 to kern: kind mismatch` |
| a call to a procedure without `attributes(device)` | `NVFORTRAN-S-1253-Calls from device code to a host subroutine/function are not allowed - twice.` |
| `device` or `<<<` in a file compiled without `-cuda` | `NVFORTRAN-S-0034-Syntax error at or near device` |
| more than 1024 threads in a block | at run time: `cudaGetLastError` returns 9, `invalid configuration argument` |

## Choosing the form

| Original loop | CUDA Fortran |
|---|---|
| independent iterations, each writes its own element(s) | an explicit kernel, one thread per iteration |
| a neighbour stencil reading `u_in(i-1)`, `u_in(i+1)` ..., writing `u_out(i)`, `u_in` and `u_out` distinct | an explicit kernel; neighbours read from the input array |
| a nest of 2 or 3 independent loops over a box | one explicit kernel over a 2-D or 3-D grid |
| a nest of more than 3 independent loops | one explicit kernel over the 3 innermost loops; the outer loops stay plain `do` loops inside the kernel |
| a scalar temporary assigned, then used, in each iteration | a local scalar of the kernel |
| a scratch array per iteration | a local array of the kernel, see [Per-iteration scratch](#per-iteration-scratch) |
| an accumulation into a scalar (`+`, `max`, `min`, ...) | a `!$cuf kernel do` loop, see [Reductions](#reductions) |
| an outer independent loop around an inner sequential one | an explicit kernel over the outer index; the inner loop stays a plain `do` in the kernel |

The pack writes the kernel-loop directive `!$cuf kernel do` in exactly
two places: a loop with a reduction into a scalar, and a host statement
moved to the device in the caller's loop
([Calls inside a loop](#calls-inside-a-loop--keep-the-data-on-the-device)).
Every other loop becomes an explicit `attributes(global)` kernel.

### Index and launch configuration

One thread per iteration. Fortran is column-major: the **first** index
is the contiguous one, so the first (innermost) loop index maps to `x`.
For a loop `do i = lo, hi`, the thread's index and its bounds test:

```fortran
    i = lo + (blockIdx%x - 1) * blockDim%x + threadIdx%x - 1
    if (i <= hi) then
      ! the original loop body for this i
    end if
```

Every kernel tests every index it computes: the last block runs past
`hi` whenever the trip count is not a multiple of the block size.

The launch configuration is fixed; `T = hi - lo + 1` is the trip count
of each mapped loop:

| Nest | `tblock` | `grid` |
|---|---|---|
| 1-D | `256` | `(T + 255) / 256` |
| 2-D (`i` fastest, then `j`) | `dim3(32, 8, 1)` | `dim3((Ti + 31) / 32, (Tj + 7) / 8, 1)` |
| 3-D (`i`, `j`, `k`) | `dim3(32, 4, 2)` | `dim3((Ti + 31) / 32, (Tj + 3) / 4, (Tk + 1) / 2)` |

`grid%y` and `grid%z` may not exceed 65535: a `Tj` above 524280 (2-D)
or 262140 (3-D), or a `Tk` above 131070, is a nest this pack does not
translate as written (go back to planning).

A 2-D nest, both trip counts not multiples of the block, run and
compared with the host result (`nx = 103`, `ny = 37`):

```fortran
module scale2_cuda_mod
  use cudafor
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  attributes(global) subroutine scale2_k1(a, b, nx, ny)
    integer, value :: nx, ny
    real(dp), intent(in) :: a(nx, ny)
    real(dp), intent(out) :: b(nx, ny)
    integer :: i, j
    i = (blockIdx%x - 1) * blockDim%x + threadIdx%x
    j = (blockIdx%y - 1) * blockDim%y + threadIdx%y
    if (i <= nx .and. j <= ny) then
      b(i, j) = 2.0_dp * a(i, j) + j
    end if
  end subroutine scale2_k1

  subroutine scale2_launch(a, b, nx, ny)
    integer, intent(in) :: nx, ny
    real(dp), device, intent(in) :: a(nx, ny)
    real(dp), device, intent(out) :: b(nx, ny)
    type(dim3) :: grid, tblock
    tblock = dim3(32, 8, 1)
    grid = dim3((nx + 31) / 32, (ny + 7) / 8, 1)
    call scale2_k1<<<grid, tblock>>>(a, b, nx, ny)
  end subroutine scale2_launch
end module scale2_cuda_mod
```

A neighbour stencil on a periodic domain, zero-based, whose original
loop computes the wrap-around index with the intrinsic `modulo`. An
intrinsic stays as written in the kernel; a project procedure the loop
calls (the advection fixture's `periodic_index`) is a device utility
from the plan's `device_utilities` instead, called by its `_device`
name ([Body rules](#body-rules)):

```fortran
module upwind_cuda_mod
  use cudafor
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  attributes(global) subroutine upwind_k1(u_in, u_out, n, c)
    integer, value :: n
    real(dp), value :: c
    real(dp), intent(in) :: u_in(0:n-1)
    real(dp), intent(out) :: u_out(0:n-1)
    integer :: i, im
    i = (blockIdx%x - 1) * blockDim%x + threadIdx%x - 1
    if (i <= n - 1) then
      im = modulo(i - 1, n)
      u_out(i) = u_in(i) - c * (u_in(i) - u_in(im))
    end if
  end subroutine upwind_k1
end module upwind_cuda_mod
```

### Launch and checks

A launch returns before the kernel finishes (measured: a kernel that
ran 0.137 s returned from its launch after 0.0014 s), and a failed
launch or a failed kernel changes nothing visible: the output array
keeps whatever it held. So `{function}_cuda_device` calls
`check_launch` after **every** launch and `check_sync` once, after the
last launch and before it returns. `check_sync` also makes the results
complete before any host code reads them or stops a timer. Copy both
into every translated module, below the host procedures:

```fortran
  subroutine check_launch(label)
    character(*), intent(in) :: label
    integer :: istat
    istat = cudaGetLastError()
    if (istat /= cudaSuccess) then
      write (*, '(a)') 'CUDA launch failed: ' // label // ': ' // trim(cudaGetErrorString(istat))
      error stop 1
    end if
  end subroutine check_launch

  subroutine check_sync(label)
    character(*), intent(in) :: label
    integer :: istat
    istat = cudaDeviceSynchronize()
    if (istat /= cudaSuccess) then
      write (*, '(a)') 'CUDA kernel failed: ' // label // ': ' // trim(cudaGetErrorString(istat))
      error stop 1
    end if
  end subroutine check_sync
```

`cudaGetLastError` reports a launch that never started (a block of
2048 threads: `invalid configuration argument`); `cudaDeviceSynchronize`
reports a kernel that failed while running (an index far outside its
array: `an illegal memory access was encountered`, while
`cudaGetLastError` right after that launch still returned `no error`).
The module `use`s `cudafor` for both and for `dim3`.

### Reductions

A loop that accumulates into a scalar becomes a `!$cuf kernel do` loop
in `{function}_cuda_device`, over its `device` dummies. The compiler
generates the kernel and the reduction (`-Minfo=accel` reports
`CUDA kernel generated` and `Generating implicit reduction(+:total)`),
and the scalar holds the result when the loop ends:

```fortran
module stats_cuda_mod
  use cudafor
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  subroutine stats_cuda_device(a, n, total, peak)
    integer, intent(in) :: n
    real(dp), device, intent(in) :: a(n)
    real(dp), intent(out) :: total, peak
    integer :: i
    total = 0.0_dp
    peak = 0.0_dp
    !$cuf kernel do <<<*, *>>>
    do i = 1, n
      total = total + a(i)
      peak = max(peak, abs(a(i)))
    end do
  end subroutine stats_cuda_device
end module stats_cuda_mod
```

Set the start value before the loop, as the original does. The GPU sums
in another order than the CPU loop, so a sum may differ from the CPU in
the last bits. Each such loop, whatever the number of scalars it
reduces, is one launch and two `cudaMemcpy` calls, in both memory modes
(measured, `nvfortran` 25.7: one loop 1 launch and 2 copies, two loops
2 launches and 4 copies, on top of the procedure's own launches and
copies). The counts of Phase 4d and 4e include them. Call
`check_launch` after it like after any launch.

### Per-iteration scratch

Declare a scratch array in the kernel with a compile-time bound the
original already has (a parameter it declares, or the fixed size of its
own scratch array), and check the runtime extent against that bound in
`{function}_cuda_device`, before the launch. Each thread gets its own
copy:

```fortran
module columns_cuda_mod
  use cudafor
  use iso_fortran_env, only: dp => real64
  implicit none
  integer, parameter :: NK_MAX = 16      ! the original's own bound on nk
contains
  attributes(global) subroutine columns_k1(a, b, ncol, nk)
    integer, value :: ncol, nk
    real(dp), intent(in) :: a(nk, ncol)
    real(dp), intent(out) :: b(nk, ncol)
    real(dp) :: work(NK_MAX)
    integer :: col, k
    col = (blockIdx%x - 1) * blockDim%x + threadIdx%x
    if (col <= ncol) then
      do k = 1, nk
        work(k) = a(k, col)
      end do
      do k = 1, nk
        b(k, col) = 0.5_dp * work(nk + 1 - k)
      end do
    end if
  end subroutine columns_k1
end module columns_cuda_mod
```

with `if (nk > NK_MAX) error stop 'columns: nk exceeds NK_MAX'` in the
host procedure before the launch. An original whose scratch has no
compile-time bound (an automatic or allocatable array sized by `nk`) is
not translated with this pattern; see the list below.

### Loops this pack does not translate

Each of these goes back to planning as a Phase 2 refactor task (see
[refactoring.md](refactoring.md)) or stays on the host, recorded in the
loop-coverage line (translation.md, Phase 4c):

- a loop-carried dependence (`x(i)` uses `x(i-1)` written by the
  previous iteration);
- an in-place stencil: the loop reads neighbours of the array it writes;
- several iterations writing the same element (a histogram, a
  scatter-add);
- an early exit (`exit`, `return`, `goto` out of the loop, `cycle` of
  an outer loop);
- I/O, `stop` / `error stop`, an allocation, or scratch with no
  compile-time bound inside the body;
- any call the body rules below do not allow.

## Body rules

Inside a kernel, call only:

- intrinsics (`modulo`, `abs`, `sin`, `sqrt`, `exp`, `max`, ...):
  measured correct;
- `attributes(device)` procedures: of `{function}_cuda_mod`, of another
  module in the same file, or the `_device` procedures of a
  `{parent}/cuda/device_utils.cuf` (Phase 3,
  [device-utils.md](device-utils.md)). A device procedure in another
  file links because `nvfortran -cuda` generates relocatable device
  code by default; with `-gpu=nordc` the build stops with `ptxas fatal
  : Unresolved extern function 'f_util_mod_wrap_device_'`. The build
  patterns never write `nordc`.

Keep I/O, `stop`, allocation and checks of the inputs in the host
procedure, before or after the launch. A procedure the kernel would
call that is not a device procedure becomes one in Phase 3.

## Data: what each kind of array does

`config.json:memory_mode` is `separate` or `managed` (`unified`: see
[Memory modes](build-integration.md#memory-modes)). The translated code
is the same in both; what moves is decided by each actual array
argument as it is declared at the call of `{function}_cuda`
([The generic](#the-generic)), and, in `managed`, by where its memory
was allocated. Measured with `nvfortran` 25.7, one call of a
translated procedure with two array arguments, transfers counted as
`cudaMemcpy` calls by `nsys profile --trace=cuda`:

| Actual argument at the call (kind in the `allocations:` line) | `separate` | `managed` |
|---|---|---|
| allocatable in the calling scope: local, or an `allocatable` dummy (`allocatable`) | host specific: 2 copies, correct | device specific: 0 copies, correct |
| allocatable module array (`allocatable`) | host specific: 2 copies, correct | device specific: 0 copies per call, correct; its `allocate` adds one `cudaMemcpyToSymbol`, which the transfer counts of Phase 4d and 4e include (measured: two module arrays, 2 at their `allocate`, the same 2 after one call or two) |
| allocatable component (`h%a`) (`component`) | host specific: 2 copies, correct | device specific: 0 copies, correct |
| non-allocatable dummy of the calling procedure (`x(:)`, `x(n)`), whatever its actual further up (`passthrough`) | host specific: 2 copies, correct | host specific: 2 copies, correct |
| automatic array (`automatic`) | host specific: 2 copies, correct | host specific: 2 copies, correct |
| fixed-size local or module array (`fixed`), `save`d local (`save`) | host specific: 2 copies, correct | host specific: 2 copies, correct |
| pointer array (`pointer`) | host specific: 2 copies, correct | host specific: 2 copies, correct |
| allocatable whose `allocate` runs in a unit compiled without `-cuda -gpu=mem:managed`: a library, a file outside the build's flags (`external`) | host specific: 2 copies, correct | device specific on memory that is not managed: `CUDA kernel failed: ...: an illegal memory access was encountered` |
| a `device` array (the caller keeps its data on the device) | device specific: 0 copies | device specific: 0 copies |

So in `managed` mode every array a translated procedure receives must
be allocatable where `{function}_cuda` is called and allocated in a
project source (which the GPU build compiles with
`-cuda -gpu=...,mem:managed`); any other storage is copied on every
call. The pack never writes the `managed` attribute:
`-gpu=mem:managed` already places every allocatable of the GPU build in
managed memory, and the attribute would stop the CPU build, whose
compiler does not know it.

**The `allocations:` line.** For each array that reaches the
translated procedure's loops from outside it (a dummy argument, or a
module variable taken as an extra dummy: see
[translation.md](translation.md#phase-4b-scaffold-test-harness),
Phase 4b step 1), look at every call of the original `{function}` in
the project and in the test: the actual argument there, as declared in
that calling scope, gives the kind in the table's first column; for
`allocatable` and `component`, also follow it back to its `allocate`
to rule out `external`. Append one line per procedure to
`progress.json:notes`, one entry per array and call:

```text
allocations: {file}:{function}: <dummy>=<allocatable|component|passthrough|automatic|fixed|save|pointer|external> <file:line of the call>[, ...]
```

What each entry does (one rule, used by Phase 4b step 4):

| Kind | `separate` | `managed` |
|---|---|---|
| `allocatable`, `component` | go on | go on |
| `passthrough` | go on | back to planning: a Phase 2 refactor task that declares the calling procedure's dummy `allocatable`, by intent and with the conditions on its other callers in [refactoring.md](refactoring.md#pass-through-dummies) (an `intent(out)` dummy becomes `intent(inout)`). Measured: with that change, 0 copies per call |
| `automatic`, `fixed`, `save`, `pointer` | go on | back to planning: a Phase 2 refactor task that makes the storage allocatable ([refactoring.md](refactoring.md)) |
| `external` | go on | stop and tell the user: the library's allocation is not managed |

Phase 4d's transfer count then confirms the line.

**What an array assignment costs.** Between host and `device` arrays
(`x_d = x`, `x = x_d`) it is one `cudaMemcpy`, synchronous: the host
waits for it, and it waits for earlier kernels. Between two `device`
arrays (`u_d = u_new_d`) it is also one `cudaMemcpy`, run on the GPU;
the pack writes that copy as a `!$cuf kernel do` loop instead, so that
the transfer count stays a count of host-device copies. In a `managed`
build, `nvfortran -cuda` also moves whole-array assignments of
allocatable arrays in host code to the GPU, translated or not
(measured): `u = u_new` is one `cudaMemcpy`, and `v = 2.0_dp` one
kernel launch, each time it runs. An element-by-element `do` loop stays
on the host.

### Calls inside a loop — keep the data on the device

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8) in a Fortran caller. Phase 4e runs it when the call
to `{function}_cuda` sits inside a loop (a timestep, an iteration).

**`managed` mode: first check the platform:**

```bash
nvaccelinfo | grep 'Concurrent Managed Memory'
```

`No` means the host and the GPU cannot use managed memory at the same
time: expect every launch to carry a fixed cost, and the host must not
touch a managed array while a kernel runs (measured: a host read of a
managed array right after a launch, before `cudaDeviceSynchronize`,
killed the program with a segmentation fault; `check_sync` prevents
that). The round's Phase 5 timing gives the cost on the user's machine;
for scale only, see the measurements in
[build-integration.md](build-integration.md#memory-modes). On `No`,
skip the steps below, write the deferral line (see Rules) with the
reason `managed memory without concurrent access`, and tell the user
that every launch carries a fixed cost on this platform and that
`separate` removes it
([Changing the memory mode](build-integration.md#changing-the-memory-mode)):
during a round, at the round's continue gate, with the round's Phase 5
timing; after a switch of a finished port by "Changing the memory
mode", in the report of its step 8, with the timed performance run.

On `No` the loop also stays as the plain swap because moving its host
statements to the device does not work there: the advection caller with
`u = u_new` written as a `!$cuf kernel do` loop over the managed arrays
stopped with a segmentation fault on such a platform (measured).

`managed` with `Yes`: work in the caller as below, steps 1, 2 and 4,
with the original arrays in place of the `_d` copies: a host statement
moved to the device is a `!$cuf kernel do` loop over the original
(allocatable, managed) arrays. Step 3 does not apply; in its place,
after the loop and before the host reads an array, call
`cudaDeviceSynchronize()` (`use cudafor` under the guard). This branch
was not run: the test machine reports `No`; no run backs this rule.

**`separate` mode:** work in the **caller**, on the GPU branch of the
call-site guard. The caller owns device copies of the arrays and passes
them, which selects the device specific: no copy per call.

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, array copy, a host loop, I/O,
   a library call). Each one would need the array on the host.
2. **Move each such statement to the device**: write it as a
   `!$cuf kernel do <<<*, *>>>` loop over the `_d` arrays. A
   whole-array assignment such as `u = u_new` becomes an element copy
   over the array's bounds.
3. **Give the caller the device copies**, under `#ifdef USE_CUDA`: one
   `real(<kind>), device, allocatable :: <array>_d(:)` per array the
   loop's GPU code touches (one `:` per dimension of the host array:
   `(:,:)` for a 2-D array, `(:,:,:)` for 3-D), declared with the caller's other
   declarations; before the loop, `allocate` each with the host array's
   bounds and copy in (`u_d = u`) every array the loop reads before
   writing; after the loop, copy out (`u = u_d`) every array the host
   reads after the loop (when unsure, every one).
4. **A statement that cannot run on the device** (I/O, a library call,
   a diagnostic every N steps) stays on the host, as written, bracketed
   on the iterations that run it by `x = x_d` before it and, if it
   writes `x`, `x_d = x` after it. If such a statement runs on **every**
   iteration, the data cannot stay on the device: leave the loop as the
   plain call-site swap and record the deferral (below).

The 1-D advection program's loop, `separate`, the CPU branch kept as
written (`i` is an integer the caller already declares, or one you add
to its declarations; `u_d` and `u_new_d` are declared with the other
declarations, under the same guard):

```fortran
#ifdef USE_CUDA
  allocate(u_d(0:n-1), u_new_d(0:n-1))
  u_d = u
#endif
  do while (t < t_final)
     if (t + dt > t_final) dt = t_final - t
#ifdef USE_CUDA
     call advection_kernel_cuda(u_d, u_new_d, n, dt, dx, a)
     !$cuf kernel do <<<*, *>>>
     do i = 0, n-1
        u_d(i) = u_new_d(i)
     end do
#else
     call advection_kernel(u, u_new, n, dt, dx, a)
     u = u_new
#endif
     t = t + dt
     nsteps = nsteps + 1
  end do
#ifdef USE_CUDA
  u = u_d
  u_new = u_new_d
#endif
```

Rules:
- The caller's file is compiled with `-cuda` on the GPU path, so the
  `device` declarations and the `!$cuf kernel do` loop are CUDA Fortran
  there; on the CPU path they are under `#ifdef USE_CUDA` and never
  compiled.
- Inside the loop the host copies are stale until the copy out after
  the loop (or a step 4 bracket).
- Check the result with the transfer count of Phase 4e: in `separate`
  it is the table's `D + M × 2R` row, read on a run whose `M × C`
  exceeds `D` (a port that still copies on every call prints
  `D + M × (C + 2R)` there: measured 515 = 3 + 256 × 2, against 3 for
  the port that keeps its data on the device); in
  `managed` it counts only the whole-array assignments the loop still
  runs on the host (the table's `managed` row).
- **Deferral.** When the platform check or step 4 leaves the loop as
  the plain swap, append one line to `progress.json:notes`:
  `residency-deferred: {file}:{function}: <host statement, file:line, or "all calls">: <reason>`.
  `{file}:{function}` names the translated procedure's original
  (`src/physics/solver.f90:compute_kernel`), never the caller that
  holds the loop. After the platform check the third field is `all
  calls`; after step 4 it names the host statement that stays, with the
  caller's `file:line` (`call write_output(u), src/main.f90:42`), one
  line per statement.
  That line is the next round's planning input: a Phase 2 refactor of
  the caller, or a change of memory mode.

## CUDA Fortran already in the source

The GPU path compiles every project Fortran source with `-cuda`. Before
wiring the build, from the source root:

```bash
grep -rliE --exclude-dir=.git --exclude-dir=.nsight-ai-port --include='*.[fF]*' --include='*.[cC][uU][fF]' \
  -e 'attributes *\( *(global|device|host)' -e '!\$cuf' \
  -e '^[[:space:]]*[a-z][^!:]*, *device *(,[^:]*)?::' .
```

It lists every file with a kernel or device procedure, a `!$cuf`
directive, or a declaration with the `device` attribute, whatever the
type (`real`, `integer`, `logical`, `complex`, `character`,
`type(...)`, `double precision`, `double complex`, with or without a
kind, `real*8`) and wherever `device` stands among the attributes
(`real(8), allocatable, device :: a(:)`); the attribute statement
`attributes(device) :: a` is caught by the first pattern. A variable
named `device` (`integer :: device, n`) is not a match: `device`
stands after `::` there. No output: nothing to do. Any
output: stop before editing the build,
show the files to the user and record them in `build_notes.txt`
(`HOST_CUDA_FORTRAN:`). A project that already holds CUDA Fortran is
built by `nvfortran` already; its own kernels and the port's must not
share names, and the user decides whether the port goes on with this
target.

## Ifdef Guard Pattern

`.cuf` files are GPU-only: the build compiles them only when
`USE_CUDA=1`. Write CUDA Fortran in them directly, with no `#ifdef`.

`#ifdef {include_guard}` belongs in exactly two places:

1. **Call sites** (Phase 4e), switching between the original and the
   translated procedure, around the `use` of the translated module, and
   around a caller's device copies:
   ```fortran
   #ifdef USE_CUDA
     call compute_kernel_cuda(input, output, nx, ny, nz)
   #else
     call compute_kernel(input, output, nx, ny, nz)
   #endif
   ```
2. **The standalone `.F90` tests**, around the GPU block (Phase 4b and
   4d).

Both compilers preprocess a file with `-cpp`: the build patterns put it
on the compile line of every Fortran source on both paths, so an
original `.f90` call site needs no rename. Tests are `.F90`, which both
compilers also preprocess by suffix.

## Common Pitfalls

1. **A scalar kernel argument without `value`.** See
   [Kernel rules](#kernel-rules).
2. **A missing bounds test in a kernel.** The last block runs past the
   trip count.
3. **A launch without `check_launch`, or a return without
   `check_sync`.** A failed launch leaves the output unwritten and the
   test compares stale data. See [Launch and checks](#launch-and-checks).
4. **The first index on `y`.** Fortran's first index is contiguous: map
   it to `x`, or neighbouring threads read memory far apart (correct,
   slow).
5. **Storage that copies.** See
   [Data](#data-what-each-kind-of-array-does).
6. **Nested parallelism.** A kernel does not launch another kernel. If
   procedure A's loop calls procedure B, B becomes a device utility
   (Phase 3), not a second translation target.
7. **External library flags.** Pass `-cuda`, `-gpu=...` and
   `-DUSE_CUDA` to the project's own sources only, never to vendored or
   third-party code.
8. **Exactly zero difference.** An elementwise kernel with no reduction
   can match the CPU bit for bit; see
   [A difference of exactly zero deserves a second look](../../../references/verification-guide.md#a-difference-of-exactly-zero-deserves-a-second-look)
   before accepting it, and Phase 4d's launch count, which tells a GPU
   result from a host one.
9. **Floating-point order.** GPU results may differ from the CPU in the
   last bits (FMA contraction, reduction order). The comparison harness
   tolerances cover this; loosen them only for genuine noise.
