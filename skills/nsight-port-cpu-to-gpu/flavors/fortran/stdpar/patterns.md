# `do concurrent` Patterns and Pitfalls — Fortran do concurrent

Flavor pack: `flavors/fortran/stdpar/`. Used in translate-function phase
4c and by the Phase 3 device utilities.

This is **ISO Fortran standard parallelism**: an offloaded loop is a
Fortran 2018 `do concurrent` loop, and `nvfortran -stdpar=gpu` compiles
it for the GPU. The pack writes two OpenACC directives and no other:
`!$acc routine seq` in device utilities
([device-utils.md](device-utils.md)) and `!$acc loop seq` on a plain
`do` loop inside a `do concurrent` body ([Inner loops](#inner-loops)).
`nvfortran -stdpar=gpu` honours both without `-acc`. Every snippet
here was compiled by `nvfortran -O2 -stdpar=gpu -gpu=ccNN,mem:managed
-Minfo=stdpar` (HPC SDK 25.7). The GPU flags carry `-Minfo=stdpar` (see
[build-integration.md](build-integration.md)): its per-loop report is
how you confirm what the compiler did with each loop.

## The loop

Write a loop over independent iterations as `do concurrent` with the
same index range as the original:

```fortran
module scale_mod
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  subroutine scale(a, b, n, s)
    integer, intent(in) :: n
    real(dp), intent(in) :: a(n), s
    real(dp), intent(out) :: b(n)
    integer :: i
    do concurrent (i = 1:n)
      b(i) = s * a(i)
    end do
  end subroutine scale
end module scale_mod
```

`-Minfo=stdpar` reports each loop under the name of the procedure that
holds it, with the line of the `do concurrent` statement (here line 10
of a file that holds only this module):

```text
scale:
     10, Generating NVIDIA GPU code
         10, Loop parallelized across CUDA thread blocks, CUDA threads(128) blockidx%x threadidx%x
     10, Generating implicit copyout(b(:n)) [if not already present]
         Generating implicit copyin(a(:n)) [if not already present]
```

| `-Minfo=stdpar` shows for a loop | Meaning |
|---|---|
| `Generating NVIDIA GPU code` and `Loop parallelized across CUDA thread blocks` | offloaded: correct |
| `Generating Multicore code` and `Loop parallelized across CPU threads` | the file was compiled with `-stdpar=multicore`: wiring defect |
| no line for the procedure | the file was compiled without `-stdpar=gpu`; the loop runs on the host: wiring defect |
| `Generating implicit private(t)` | a scalar assigned in the body is not in a `local(...)` list: write `local(t)` |
| `Generating implicit reduction(+:s)` | an accumulation without `reduce(...)`: write `reduce(+:s)` |
| `Generating reduction(+:s)` (no `implicit`) | the `reduce(+:s)` you wrote: correct |
| `Generating implicit copy...(...) [if not already present]` | printed for every array in every memory mode; it says nothing about transfers. Phase 4d's transfer count does |
| `Loop parallelized across CUDA threads` on a plain `do` inside the body | an inner loop the compiler parallelized: write `!$acc loop seq` above it ([Inner loops](#inner-loops)) |
| `Loop run sequentially` on a plain `do` inside the body | correct for an inner loop |

## Choosing the form

`nvfortran` 25.7 offloads every form in this table (each one run and
compared with the host result):

| Original loop | `do concurrent` form |
|---|---|
| independent iterations, each writes its own element(s) | `do concurrent (i = 1:n)` |
| a neighbour stencil reading `u_in(i-1)`, `u_in(i+1)` ..., writing `u_out(i)`, `u_in` and `u_out` distinct | `do concurrent (i = ...)`, neighbours read from the input array |
| a nest of independent loops over a box | one `do concurrent (k = 1:nz, j = 1:ny, i = 1:nx)`; the compiler collapses it (`auto-collapsed` and `collapse(3)` in the report) |
| a loop that skips some elements with an `if` around the whole body | the mask form `do concurrent (i = 1:n, a(i) > 0.0_dp)` |
| a scalar temporary assigned, then used, in each iteration | `local(t)` |
| a scalar temporary that starts each iteration from its value before the loop | `local_init(t)` (scalars only; a scratch array goes in `local(...)`, see [Per-iteration scratch](#per-iteration-scratch)) |
| an accumulation into one scalar (`+`, `*`, `max`, `min`, `iand`, `ior`, `ieor`, `.and.`, `.or.`) | `reduce(+:s)` (one `reduce` per operator) |
| an element copy `b(i) = a(i)` | `do concurrent (i = ...)` with the assignment |
| an outer independent loop around an inner sequential one | `do concurrent` over the outer index; the inner loop stays a plain `do` with `!$acc loop seq` |

`shared(...)` and `default(none)` are accepted; `default(none)` makes
the compiler reject any variable the specifiers do not list. Write the
index variables' bounds exactly as the original's `do` statement has
them (`0:n-1` for a zero-based array).

A neighbour stencil on a periodic domain, with the wrap-around index
from a device utility (Phase 3) or written in place with `modulo`:

```fortran
module stencil_mod
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  subroutine upwind(u_in, u_out, n, c)
    integer, intent(in) :: n
    real(dp), intent(in) :: u_in(0:n-1), c
    real(dp), intent(out) :: u_out(0:n-1)
    integer :: i, im
    do concurrent (i = 0:n-1) local(im)
      im = modulo(i - 1, n)
      u_out(i) = u_in(i) - c * (u_in(i) - u_in(im))
    end do
  end subroutine upwind
end module stencil_mod
```

### Reductions

```fortran
module reduce_mod
  use iso_fortran_env, only: dp => real64
  implicit none
contains
  function sum_sq(a, n) result(s)
    integer, intent(in) :: n
    real(dp), intent(in) :: a(n)
    real(dp) :: s
    integer :: i
    s = 0.0_dp
    do concurrent (i = 1:n) reduce(+:s)
      s = s + a(i) * a(i)
    end do
  end function sum_sq

  function peak_abs(a, n) result(m)
    integer, intent(in) :: n
    real(dp), intent(in) :: a(n)
    real(dp) :: m
    integer :: i
    m = 0.0_dp
    do concurrent (i = 1:n) reduce(max:m)
      m = max(m, abs(a(i)))
    end do
  end function peak_abs
end module reduce_mod
```

Set the reduction variable's start value before the loop, as the
original does. The GPU sums in a different order than the CPU loop, so
the result never agrees bit for bit with the CPU.

Every execution of a loop with `reduce(...)` copies the reduction
variable to the device and back: the transfer notifier prints one
`upload` and one `download` line of the scalar's size per execution,
under the variable's name (`variable=s bytes=8`). Where the compiler
inlined a function whose result is the reduction variable, the name is
`..inline` (`-Minfo=inline` then prints `sum_sq inlined` and
`Generating reduction(+:..inline)`). Measured with `nvfortran` 25.7,
`-stdpar=gpu`, on `sum_sq` above called 4 and 8 times in a run: 4 and 8
lines each way. These are not array transfers: Phase 4d's transfer
count passes them.

### Inner loops

`nvfortran` 25.7 parallelizes a plain `do` loop inside a `do
concurrent` body across GPU threads when it judges the loop
independent, and it puts no barrier between two such loops. A body
whose second inner loop reads a `local` array element that the first
loop wrote at another index then gives **wrong results** with no
message (measured: a per-column scratch array filled in one loop and
read in reverse in the next). So write `!$acc loop seq` directly above
every plain `do` inside a `do concurrent` body. With it, the report
shows `Loop run sequentially` for that line.

### Per-iteration scratch

Declare a scratch array with a compile-time bound the original already
has (a parameter it declares, or the fixed size of its own scratch
array), list it in `local(...)`, and check the runtime extent against
that bound before the loop:

```fortran
module columns_mod
  use iso_fortran_env, only: dp => real64
  implicit none
  integer, parameter :: NK_MAX = 16      ! the original's own bound on nk
contains
  subroutine columns(a, b, ncol, nk)
    integer, intent(in) :: ncol, nk
    real(dp), intent(in) :: a(nk, ncol)
    real(dp), intent(out) :: b(nk, ncol)
    real(dp) :: work(NK_MAX)
    integer :: col, k
    if (nk > NK_MAX) error stop 'columns: nk exceeds NK_MAX'
    do concurrent (col = 1:ncol) local(work)
      !$acc loop seq
      do k = 1, nk
        work(k) = a(k, col)
      end do
      !$acc loop seq
      do k = 1, nk
        b(k, col) = 0.5_dp * work(nk + 1 - k)
      end do
    end do
  end subroutine columns
end module columns_mod
```

Never list a scratch array in `local_init(...)`: `nvfortran` copies
its host value to the GPU on every execution of the loop (`Generating
implicit copyin(work(:))`, one upload in Phase 4d's count). When each
iteration needs initial values, list the array in `local(...)` and
assign every element at the top of the body, one element per
statement or in a `!$acc loop seq` loop (`work(1) = 1.0_dp; work(2) =
w0`); an array constructor (`work = [1.0_dp, w0]`) also costs a
transfer per execution. Measured with a `real(dp) :: work(3)` on HPC
SDK 25.7, `-gpu=mem:managed`: `local_init(work)` 1 upload,
`local(work)` with an array constructor in the body 1 download,
`local(work)` with element assignments or a `!$acc loop seq` loop 0
transfers; all four printed the expected result.

The `error stop` sits on the host, before the loop: inside the body it
is a compile error (see [Body rules](#body-rules)). An original whose
scratch has no compile-time bound (an automatic or allocatable array
sized by `nk`) is not translated with this pattern; see the list below.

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

The body runs on the GPU. What `nvfortran` 25.7 does with each kind of
statement (`managed` mode):

| In the body | Build | Run |
|---|---|---|
| intrinsics (`modulo`, `abs`, `sqrt`, `exp`, `sin`, `max`, ...) | correct | correct |
| array syntax on a slice (`b(:, j) = 2.0_dp * a(:, j)`, `s(j) = sum(a(:, j))`) | correct | correct |
| a `pure` procedure defined in the same file (same or another module) | correct | correct |
| a `pure` procedure in another file, carrying `!$acc routine seq`, that file compiled with `-stdpar=gpu` | correct | correct; a scalar argument it takes by reference (no `value`) is uploaded on every execution of the loop |
| the same procedure, that file compiled without `-stdpar=gpu` | fails: `nvlink error   : Undefined reference to '<module>_<procedure>_'` at the link, or (seen in a CMake build) `NVFORTRAN-S-1074-Procedure call in Do Concurrent is not supported yet` when the caller is compiled | |
| a `pure` procedure in another file without `!$acc routine seq` | `NVFORTRAN-S-1000-Call in OpenACC region to procedure '<name>' which has no acc routine information` | |
| a procedure that is not `pure` | `NVFORTRAN-S-0488-Subprogram call in DO CONCURRENT is not PURE - <name>` | |
| `stop` or `error stop` | `NVFORTRAN-S-1058-Call to NVHPC runtime function not supported - pgf90_errorstop08a_char` | |
| `print` / `write` | compiles | prints from the GPU; the pack keeps I/O out of the body all the same |
| a derived-type component (`h%v(i)`) | compiles | correct, but the derived-type variable itself is copied to the GPU on every execution of the loop, in `managed` mode too |

So, in every body:

1. Call only intrinsics, `pure` procedures of the translated file, and
   the `_device` procedures of `{parent}/stdpar/device_utils.f90`
   (Phase 3, [device-utils.md](device-utils.md)).
2. Before the loop, point a local `contiguous` pointer at each
   derived-type component the body needs, and copy each scalar
   component into a local; the body references only those locals:
   ```fortran
   module flat_mod
     use iso_fortran_env, only: dp => real64
     implicit none
     type holder_t
       real(dp), allocatable :: v(:)
       integer :: n
     end type holder_t
   contains
     subroutine bump(h)
       type(holder_t), intent(inout), target :: h
       real(dp), pointer, contiguous :: v(:)
       integer :: i, n
       v => h%v                         ! locals, taken before the loop
       n = h%n
       do concurrent (i = 1:n)
         v(i) = v(i) + 1.0_dp
       end do
     end subroutine bump
   end module flat_mod
   ```
   Measured: the flattened loop moves no data in `managed` mode; the same
   loop on `h%v(i)` uploads the derived-type variable four times per
   execution.
3. Keep I/O, `stop`, allocation and checks of the inputs before or after
   the loop, on the host.

Arrays of derived types, polymorphic objects and allocatable components
nested more than one level deep have no flat form. Flatten them in a
Phase 2 refactor; see [refactoring.md](refactoring.md).

## Memory: managed or unified only

`config.json:memory_mode` is `managed` or `unified` for this pack;
`separate` is not available for stdpar. What `nvfortran` 25.7 does with
`-stdpar=gpu -gpu=mem:separate`: it builds, runs, and gives correct
results, because it gives every array a loop touches an implicit copy
in and out; every execution of every loop then copies all its arrays
to the GPU and back, and `do concurrent` has no way to keep them there.
A port that needs data resident in `separate` memory belongs to a
directive target (Fortran + OpenACC or Fortran + OpenMP offload), which
is a new port the user starts. The build patterns in
[build-integration.md](build-integration.md) refuse `separate`.

The code is the same in both modes. `unified` (`-gpu=mem:unified`)
needs a platform where the GPU reaches every host allocation (HMM or
Grace Hopper); it was not verified on the machine this pack was tested
on (see [build-integration.md](build-integration.md#memory-modes)).

### The managed-mode rule

**Data touched in a `do concurrent` body must be heap data allocated in
a unit that the NVHPC compiler built with managed memory in effect.**
Only those allocations (`allocate` of an allocatable or pointer array,
an allocatable component, and an automatic array) are placed in managed
memory. Everything else is ordinary host memory.

What happens to ordinary host memory differs from C++: `nvfortran` does
not fault on it. The loop runs correctly, and the runtime copies each
such array to the GPU before every execution of the loop and back
after it. That is a hidden transfer per array per call, which the rule
exists to avoid.

Observed with NVIDIA HPC SDK 25.7 on the test machine (the loop's unit
and the link always `nvfortran -stdpar=gpu -gpu=mem:managed`; transfers
counted per execution of the loop): "managed memory in effect" means
`-gpu=mem:managed` given to `nvfortran` (or `nvc`), with or without
`-stdpar=gpu`, or `nvfortran -stdpar=gpu` with no `mem:` setting, which
defaulted to managed there.

| The array the body touches | Transfers per execution |
|---|---|
| allocatable or pointer array, `allocate`d in a unit built with managed memory in effect | 0 |
| automatic array of a procedure in such a unit | 0 |
| allocatable component, the derived-type variable flattened before the loop | 0 |
| allocatable, `allocate`d in a unit `nvfortran` built with neither `-stdpar=gpu` nor `-gpu=mem:managed` | 1 upload, 1 download |
| allocatable, `allocate`d in a unit `gfortran` built (a prebuilt library included) | 1 upload, 1 download |
| fixed-size local array (`real(dp) :: a(4096)`) | 1 upload, 1 download |
| `save`d local array, module array of fixed size, `common` block | 1 upload, 1 download |
| allocatable component reached through the derived-type variable in the body | 4 uploads, 1 download |

The GPU build therefore compiles every project source with the NVHPC
compilers and the same `-gpu=cc..,mem:<mode>` flags: Fortran with
`nvfortran -stdpar=gpu`, C with `nvc` (see
[build-integration.md](build-integration.md)).

**Find every array before Phase 4c.** For each array whose storage
reaches the translated procedure's loops from outside them (a dummy
argument, a module variable), follow it back through every call site of
the original (and through the test) to the statement that declares or
allocates its storage, and append one line per procedure to
`progress.json:notes`:

```text
allocations: {file}:{function}: <dummy or module variable>=<heap|fixed|global|external> <file:line>[, ...]
```

A scratch array that the translated procedure declares itself and
lists in `local(...)`, written as in
[Per-iteration scratch](#per-iteration-scratch), is not recorded: each
iteration gets its own copy on the GPU, and Phase 4d's transfer count
has no line for it. This pack never lists an array in `local_init(...)`.

`heap` is an `allocate` or an automatic array in a project source.
`fixed` is a local array with constant bounds, `global` a module array
of fixed size, a `save`d or `common` array, `external` storage a
library allocates. Any `fixed`, `global` or `external` entry stops the
translation: it goes back to planning as a Phase 2 refactor task that
makes the storage allocatable in project code, or, for an `external`
buffer, to the user. Phase 4d's transfer count then confirms the line:
with a correct one it lists no array.

### Calls inside a loop — host statements between calls

This is the pack's rule for the setup guide's "hoisted to the widest
stable scope" (Q8) in a Fortran caller. Phase 4e runs it when the call
to `{function}_stdpar` sits inside a loop (a timestep, an iteration).

First check the platform:

```bash
nvaccelinfo | grep 'Concurrent Managed Memory'
```

`No` means the host and the GPU cannot use managed memory at the same
time: expect every `do concurrent` execution to carry a fixed cost,
whatever the host touches; the round's Phase 5 timing gives its size on
the user's machine. For scale only: on NVIDIA HPC SDK 25.7 under WSL 2
with an RTX 5070 Laptop GPU, which reports `No`, a 1-D advection
program (one timestep loop that calls the kernel on 32768 cells, then
copies `u = u_new`, for 32768 steps) took 128 and 134 s against 1.2 to
1.7 s on the CPU, about 4 ms per execution; see
[build-integration.md](build-integration.md#memory-modes). On `No`,
skip the steps below, write the deferral line (see Rules) with the reason
`managed memory without concurrent access`, and tell the user at the
continue gate, with the round's Phase 5 timing, that:

- every execution of a `do concurrent` loop carries a fixed cost on
  this platform, whatever its size, and the Phase 5 timing shows how
  much;
- this pack has no `separate` mode to fall back on;
- the choices are to accept the cost, to run in `unified` on a platform
  that supports it
  ([Changing the memory mode](build-integration.md#changing-the-memory-mode)),
  or to port to a different target that has a `separate` mode, which is
  a new port the user starts.

`Yes`: work in the **caller**, on the GPU branch of the call-site
guard:

1. **List the host statements inside the loop that touch an array the
   GPU call reads or writes** (assignment, array copy, a host loop, I/O,
   a library call). Each one migrates the array's pages to the host and
   back on every iteration.
2. **Move each such statement to the GPU**: write it as a `do
   concurrent` loop in the caller. A whole-array assignment such as
   `u = u_new` becomes an element copy over the array's bounds.
3. **A statement that cannot run on the GPU** (I/O, a library call, a
   diagnostic every N steps) stays on the host, as written. If such a
   statement runs on **every** iteration, leave the loop as it is and
   record the deferral (below).

The advection program's loop with step 2 applied, the CPU branch kept
as written (`i` is an integer the caller already declares, or one you
add to its declarations):

```fortran
  do while (t < t_final)
     if (t + dt > t_final) dt = t_final - t
#ifdef USE_STDPAR
     call advection_kernel_stdpar(u, u_new, n, dt, dx, a)
     do concurrent (i = 0:n-1)
        u(i) = u_new(i)
     end do
#else
     call advection_kernel(u, u_new, n, dt, dx, a)
     u = u_new
#endif
     t = t + dt
     nsteps = nsteps + 1
  end do
```

Rules:
- The caller's file is compiled with `-stdpar=gpu` on the GPU path, so
  the `do concurrent` in it runs on the GPU there; on the CPU path the
  project's compiler runs it as a plain loop.
- There is no transfer budget to tune: `managed` and `unified` move no
  array explicitly (a `reduce` variable's copies aside,
  [Reductions](#reductions)). Phase 5's timing shows what the host statements cost.
- **Deferral.** When the platform check or step 3 leaves the host
  statements in the loop, append one line to `progress.json:notes`:
  `residency-deferred: {file}:{function}: <host statement, file:line, or "all calls">: <reason>`.
  `{file}:{function}` names the translated procedure's original
  (`src/physics/solver.f90:compute_kernel`), never the caller that
  holds the loop. After the platform check the third field is `all
  calls`; after step 3 it names the host statement that stays, with the
  caller's `file:line` (`u = u_new, src/main.f90:42`), one line per
  statement.
  That line is the next round's planning input: a Phase 2 refactor of
  the caller, or a change of memory mode or target.

## `do concurrent` already in the source

The GPU path compiles every project source with `-stdpar=gpu`, so a
`do concurrent` loop the project already has runs on the GPU there too,
under the rules above; on the CPU path it stays on the host. Before
wiring the build, from the source root:

```bash
grep -rniE --exclude-dir=.git --exclude-dir=.nsight-ai-port '^[[:space:]]*([a-z_][a-z0-9_]*[[:space:]]*:[[:space:]]*)?do[[:space:]]+concurrent' . | head
```

No output: nothing to do. Any output: stop before editing the build,
show the lines to the user and record them in `build_notes.txt`
(`HOST_DO_CONCURRENT:`). Each such loop needs the body and memory rules
of this file on the GPU path: the user decides whether to check them in
a Phase 2 refactor task or to choose another target. A translation
target whose own body has such a loop goes back to planning: on the GPU
path its reference would run on the GPU, and the test would compare the
GPU with itself.

## Ifdef Guard Pattern

Files in `{parent}/stdpar/` other than `device_utils.f90` are GPU-only:
the build compiles them only when `USE_STDPAR=1`. Write the loops in
them directly, with no `#ifdef` around them.

`#ifdef {include_guard}` belongs in exactly two places:

1. **Call sites** (Phase 4e), switching between the original and the
   translated procedure, and around the `use` of the translated module:
   ```fortran
   #ifdef USE_STDPAR
     call compute_kernel_stdpar(input, output, nx, ny, nz)
   #else
     call compute_kernel(input, output, nx, ny, nz)
   #endif
   ```
2. **The standalone tests**, around the GPU block (Phase 4b and 4d, and
   the device-utils test of Phase 3).

Both compilers preprocess a file with `-cpp`: the build patterns put it
on the compile line of every Fortran source on both paths, so an
original `.f90` call site needs no rename. Tests are `.F90`, which both
compilers preprocess by suffix as well.

`gfortran` 13 rejects the locality specifiers (`local`, `local_init`,
`shared`, `default`, `reduce`: `Error: Syntax error in DO statement`).
They are therefore written only where the CPU compiler never reads
them: in the GPU-only translated files, and inside the `#ifdef
USE_STDPAR` branch of a call site or a test. A `do concurrent` the CPU
path compiles (none in this pack's files) uses no specifier.

## Common Pitfalls

1. **`-stdpar` alone, or `-stdpar=multicore`.** `-stdpar` means
   `-stdpar=gpu`; write it in full. `-stdpar=multicore` runs the loops
   on CPU threads with correct results.
2. **External library flags.** Pass `-stdpar=gpu`, `-gpu=...` and
   `-DUSE_STDPAR` to the project's own sources only, never to vendored
   or third-party code.
3. **Non-`pure` calls, calls into another file, `stop` in the body.**
   See [Body rules](#body-rules).
4. **Plain inner loops.** See [Inner loops](#inner-loops).
5. **Fixed-size, global or foreign-heap data.** See
   [The managed-mode rule](#the-managed-mode-rule).
6. **Nested parallelism.** A body does not call another translated
   procedure. If procedure A's loop calls procedure B, B becomes a
   device utility (Phase 3), not a second translation target.
7. **Exactly zero difference.** An elementwise kernel with no reduction
   can match the CPU bit for bit; see
   [A difference of exactly zero deserves a second look](../../../references/verification-guide.md#a-difference-of-exactly-zero-deserves-a-second-look)
   before accepting it.
8. **Floating-point order.** GPU results may differ from the CPU in the
   last bits (FMA contraction, reduction order). The comparison harness
   tolerances cover this; loosen them only for genuine noise.
