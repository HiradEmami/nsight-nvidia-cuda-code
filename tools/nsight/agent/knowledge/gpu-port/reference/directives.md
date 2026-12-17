# Directive routes: OpenACC and OpenMP offload

The original loops gain directives, and the compiler generates the kernels and the data
movement. Compiled without the offload flag the directives are comments, so one source is both
the CPU and the device configuration. Fortran spells them `!$acc` / `!$omp`; C and C++
`#pragma acc` / `#pragma omp`, with the same clauses. Where the two families differ, both are
given.

## Compilers and flags

| | OpenACC | OpenMP offload |
|---|---|---|
| nvfortran / nvc++ | `-acc -gpu=cc$NSIGHT_CUDA_ARCH` | `-mp=gpu -gpu=cc$NSIGHT_CUDA_ARCH` |
| gfortran / gcc | `-fopenacc -foffload=nvptx-none` | `-fopenmp -foffload=nvptx-none` |
| clang / flang | — | `-fopenmp --offload-arch=sm_$NSIGHT_CUDA_ARCH` |

- GCC offloads only when it was built with an nvptx offload target; `gcc -v` lists
  `OFFLOAD_TARGET_NAMES`. Its offload performance lags nvfortran/nvc++.
- **`-fopenmp` on nvfortran or nvc++, and `-fopenmp` without `-foffload` on GCC, is host
  multithreading only.** The program builds, runs and passes with no offload.
- The offload flags go on the link line too. CMake's `find_package(OpenMP)` and
  `OpenMP::OpenMP_<LANG>` give host OpenMP only; offload flags are added with
  `target_compile_options` and `target_link_options`.
- Memory mode (below) is a flag on nvfortran/nvc++: `-gpu=mem:managed` or `-gpu=mem:unified`
  (`-gpu=managed` / `-gpu=unified` in older HPC SDK releases); none for explicit data.
- `-Minfo=accel` (OpenACC) and `-Minfo=mp` (OpenMP) report, per loop, whether a kernel was
  generated, its schedule (gang/vector, teams/threads), each implicit copy ("Generating
  implicit copy(...)"), and each loop left serial ("Loop carried dependence ..."). Read it for
  every region a cycle adds; it catches most of the traps below at build time.
- Offload flags and the switch go on the project's own sources, not vendored or third-party
  libraries. A routine compiled without the offload flag cannot be called inside a compute
  region.
- Device routines called across files need relocatable device code, which nvfortran and nvc++
  use by default (`-gpu=nordc` turns it off).

## Evidence the directives offloaded

A device-ran marker printed from the routine that holds the directives is host code: it prints
whether or not any directive offloaded, including in a build where the directives compiled as
comments. Evidence comes from the runtime:

- kernel launches in an nsys timeline (`--trace=cuda,openacc` or `--trace=cuda,openmp`);
- OpenACC on the NVIDIA runtime: `NV_ACC_NOTIFY=1` prints each launch, `=2` each transfer, `=3`
  both; `NV_ACC_TIME=1` prints a per-region time and transfer summary;
- a one-time probe evaluated inside the region: `acc_on_device(acc_device_nvidia)` (OpenACC),
  `.not. omp_is_initial_device()` (OpenMP).

**OpenMP falls back to the host silently** when no device is available or the device cannot be
initialized. `OMP_TARGET_OFFLOAD=MANDATORY` makes that an error; the device configuration's
gate and benchmark run with it set.

Evidence that a region offloaded does not say every loop in it did: a loop the compiler could
not parallelize runs as a serial kernel (below), visible in `-Minfo` and as a single-block
launch in the timeline.

## The reference for an in-place directive port

In a device build, the original routine is the port: a test program built with the offload
flag cannot call the CPU form of the same routine. The reference is one of:

- outputs captured from the CPU build (no offload flags) on the same inputs;
- a frozen copy of the original taken from the commit before the port
  (`git show <base>:<file>`), renamed, with no directives, compiled into the test program only
  and never linked into the program.

Never derive the copy from the edited routine: the comparison is then the device against
itself, and passes with a difference of exactly 0.0. A change other than directives —
restructuring a loop, substituting a construct the device cannot run — is an output-preserving
refactor of its own, gated on the CPU build before directives are added.

## Data, by memory mode

| Mode | Flag (nvfortran/nvc++) | What the device reaches | Directives written |
|---|---|---|---|
| managed | `-gpu=mem:managed` | dynamically allocated data (`allocate`, `malloc`, `new`) | compute directives only, plus static data (below) |
| unified | `-gpu=mem:unified` | all host memory | compute directives only |
| explicit | none | what the data directives map | compute and data directives |

Unified needs a platform where the device reads host memory coherently (Grace-based systems, or
HMM on a supported driver); on a discrete GPU without it, the same build faults or every
access crosses to host memory.

**Managed and unified.**

- Data clauses still cost time when no bytes move: every clause on a kernel entry is a lookup
  in the runtime's present table. A per-call data region around a kernel called thousands of
  times costs measurable time. Under these modes the port contains compute directives only; a
  data clause appearing means the strategy changed.
- **Managed memory covers only dynamically allocated data.** Fixed-size module arrays, global
  and `static` arrays, and stack arrays are host memory: each launch that touches one copies it
  implicitly, every time. They get `declare create` / `declare target` with updates (below), or
  become allocatable.
- OpenMP code relying on host addresses being valid in target regions declares
  `requires unified_shared_memory` (`!$omp requires` / `#pragma omp requires`), and the
  directive appears in every compilation unit that has target regions.

**Explicit data.**

- **An array referenced in a compute region with no clause, not already present, is copied in
  and out on every launch** — OpenACC's implicit `copy`, OpenMP's implicit `tofrom`. The answer
  is right and the port is slower than the CPU. `default(present)` (OpenACC) and
  `defaultmap(present)` or `map(present, ...)` (OpenMP 5.1) turn a missing mapping into a
  runtime error instead.
- Data regions go at the widest stable scope — around the time loop, or `enter data` at
  allocation and `exit data` at deallocation — and compute regions inside assert presence.
  `copyin`/`copy` (OpenACC) or `map(to:/tofrom:)` (OpenMP) on a compute construct inside a hot
  loop is a transfer per iteration by construction.

  | | OpenACC | OpenMP |
  |---|---|---|
  | in | `copyin(a)` | `map(to: a)` |
  | out | `copyout(a)` | `map(from: a)` |
  | both | `copy(a)` | `map(tofrom: a)` |
  | device only | `create(a)` | `map(alloc: a)` |
  | already there | `present(a)` | (found automatically; `map(present, alloc: a)` asserts it) |
  | unstructured | `enter data` / `exit data delete(a)` | `target enter data` / `target exit data map(delete: a)` |
  | host ↔ device | `update self(a)` / `update device(a)` | `target update from(a)` / `to(a)` |

- **Host code between kernels reads stale data without an update.** I/O, diagnostics, a halo
  exchange or an unported loop reading a resident array needs `update self` / `target update
  from` first, and host writes need `update device` / `target update to` before the next
  kernel. A missing update is right on the steps where the stale value happens to agree.
- **A whole-array `copyout` of an array the kernel writes only in part** (the interior, not the
  halo) copies the unwritten device elements over valid host values. Copy out the section
  written (`copyout(a(:, i0:i1))`), or use `copy`.
- **Scalars are firstprivate by default** in `parallel` and `target` regions: a scalar written
  in the region and read after it is unchanged on the host unless it is a reduction variable or
  mapped `copy` / `tofrom`. (Under OpenACC `kernels`, scalars default to `copy`.)
- **Module and global variables used in a device routine** are declared for the device in the
  module's specification part or at file scope: `!$acc declare create(v)` /
  `!$omp declare target(v)`. For an allocatable, `allocate` and `deallocate` then create and
  free the device copy too. Their values move with `update`.

**Derived types and structs with allocatable or pointer members.**

- A region that names `state%dx` maps the whole structure, including descriptors and
  components; deep copy of pointer members faults or is slow. Dereference before the region and
  use only the flat names inside — in every memory mode:

  ```fortran
  real, pointer :: dx(:,:)
  dx => state%dx                                   ! before the region
  !$acc parallel loop collapse(2) default(present)  ! dx inside, never state%dx
  ```

  The routine keeps its derived-type arguments; the flat names do not pass on to a device
  routine. In explicit mode, the flat names are what the data directives map.
- Full deep copy exists — manual attach (`enter data copyin(s)` then `enter data copyin(s%dx)`;
  OpenMP `map(to: s, s%dx)`), or nvfortran's `-gpu=deepcopy` for OpenACC — and suits a
  structure mapped once at the widest scope.
- A non-contiguous component (`arr(:)%comp`, a strided section) has no contiguous device image:
  repack it once outside the hot loop, or change the layout. Arrays of derived types, deeply
  nested allocatable components and polymorphic objects used in the loop need a flat entry point
  (`/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md`).
- A new module that `use`s the type's module, when the type is declared in a module that will
  `use` the new one, is a module cycle; the type moves to its own module first.

**Across loop nests.** A nest left on the host between offloaded nests moves its arrays to the
host and back, or migrates their pages under managed memory. Offload a nest that is no faster on
the device when that keeps its arrays resident; a nest that stays on the host is recorded with
the reason, since the region's evidence does not say which nests offloaded.

## Mapping loops

- **`parallel loop` and `target teams distribute parallel do` assert the iterations are
  independent;** a wrong assertion is a race, which can pass a loose tolerance. OpenACC
  `kernels` leaves the decision to the compiler, and a loop it cannot prove independent runs as
  a serial kernel — correct, slow, and visible only in `-Minfo`.
- **Hardware correspondence.** OpenACC `gang` ↔ thread blocks (want several per SM), `worker` ↔
  warps in a block, `vector` ↔ threads in a warp (a multiple of 32; `worker`×`vector` of
  128–256 per block). OpenMP `teams` ↔ blocks, `parallel do` / `parallel for` threads ↔
  threads, `simd` ↔ lanes. The outermost independent loop is `gang` / `teams distribute`; the
  innermost loop over the contiguous index is `vector` / the threads, so neighbouring threads
  touch neighbouring memory (the first index in Fortran, the last in C).

  | Independent parallelism | Mapping |
  |---|---|
  | one wide loop | `gang vector` on it; `collapse` short loops into it first |
  | two or more loops, inner long and contiguous | `gang` outer, `vector` inner |
  | two or more loops, inner short or variable | `gang worker` outer and a small `vector_length`, or `collapse` to lengthen the vector |
  | outer independent, inner carries a dependence | `gang vector` on the outer, inner `seq` (OpenACC) / no directive (OpenMP) |

  Leave counts (`num_gangs`, `vector_length`, `num_teams`, `thread_limit`) to the compiler
  unless a profile shows idle lanes.
- **Skewed extents** — one dimension of 10^4 or more, one of tens. Putting the short loop on
  `vector` wastes most of each warp and serializes the long one. Weigh occupancy (the long
  dimension on `gang vector`, the short loop sequential per thread) against coalescing (the
  contiguous index on the vector). When the short dimension is the contiguous one, a layout
  change may be the real fix.
- **Each nest gets its own region and mapping.** Different nests in one routine usually need
  different mappings; one outer region with everything inside `seq` serializes the parallel
  loops.
- **Column sweeps.** `collapse(2)` over the horizontal loops; the vertical loop with the
  dependency stays sequential in each thread (`!$acc loop seq`; no directive under OpenMP).
  Per-column scratch is `private(work)`, sized to the largest column depth.
- `collapse(n)` needs the n loops perfectly nested with bounds that do not depend on each other.
- **Private data.** An array written per iteration needs `private`; without it the iterations
  share one copy. A scalar temporary is privatized by OpenACC loop rules, but under OpenMP a
  scalar declared outside the construct is shared among a team's threads unless listed in
  `private`; list it. `private` on an OpenACC `parallel` construct is private per gang and
  shared by its vector lanes; put it on the loop at the level that runs in parallel.
- **Reductions.** `reduction(+:s) reduction(max:m)` on the construct, at each loop level that
  reduces across parallel iterations. Fortran operators: `+ * max min iand ior ieor .and. .or.
  .eqv. .neqv.`; C: `+ * max min & | ^ && ||`. The variable holds its initial value before the
  region. Order differs from the sequential loop; the last bits differ.
- **Scattered accumulation** (`a(idx(i)) = a(idx(i)) + v`) inside a parallel loop needs
  `!$acc atomic update` / `!$omp atomic update`; without it, collisions lose updates — rare
  enough on small inputs to pass.

## Device routines

- A routine called inside a compute region carries `!$acc routine seq` / `!$omp declare target`.
  Fortran puts it in the routine's specification part (after the `subroutine` / `function`
  statement, before the declarations end); C puts `#pragma acc routine seq` before the
  definition and declaration, and wraps OpenMP routines in `#pragma omp declare target` …
  `#pragma omp end declare target`. A caller in another file sees it through the module or the
  prototype.
- A callee with loops of its own, reached only from inside a parent's loop nest, becomes a device
  routine, not a region of its own: a compute region cannot launch another.
- The directive is inert without the offload flag, so a rewritten device routine is checked
  against the original on the CPU before any kernel calls it.

## Build systems

- Configure-time dependency scanners (`makedep`, autotools) evaluate `#ifdef` without the device
  define. Directives need no guard — they are inert without the flag — so the switch stays at
  call sites, not around module-level code. Changing offload flags can need the configure or
  dependency cache cleared.
- A module compiles before every file that `use`s it, the test program included.
- Flag spellings between Fortran compilers:

  | gfortran | nvfortran |
  |---|---|
  | `-ffree-form` | `-Mfree` |
  | `-cpp` | `-Mpreprocess` |
  | `-ffixed-line-length-132` | `-Mextend` |
  | `-J <dir>` | `-module <dir>` |

  A Makefile tests the compiler with `$(findstring nvfortran,$(FC))`, not `ifeq`: wrappers and
  full paths break an exact match.
- A Fortran `!$acc data` / `!$omp target data` region and a `parallel` / `target` block construct
  close with their `end` directive; a combined loop construct ends with its loop.

## Numerics

nvfortran and nvc++ contract fused multiply-adds on the device by default; `-gpu=nofma` (and
`-Mnofma` on the host) localizes a difference to contraction but is not the fix. Differences
are judged as in `/usr/local/share/nsight/knowledge/gpu-port/reference/comparison.md`.
