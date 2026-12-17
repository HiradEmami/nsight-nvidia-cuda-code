# Kokkos

Kokkos is a C++ library: loops become `Kokkos::parallel_for` / `parallel_reduce` /
`parallel_scan` over a lambda, arrays become `Kokkos::View`s, and the backend chosen when Kokkos
was built (CUDA, HIP, SYCL, OpenMP, Serial) runs them. Every kernel is three choices: the
execution space, the memory space (part of the View's type), and the policy. The target is
Kokkos 4 with C++17; Kokkos 5 requires C++20. The project, its tests and in-tree dependencies
compile at one C++ standard.

## Evidence the backend ran on the device

A marker printed from the routine that launches the kernels is host code, and a Kokkos built
with only the Serial or OpenMP backend compiles the same source, runs every `KOKKOS_LAMBDA` on
the host, gives correct results and prints the marker.

- The marker prints `Kokkos::DefaultExecutionSpace::name()` (`"Cuda"` on the device), or the
  program calls `Kokkos::print_configuration(std::cout)` once.
- A compile-time guard in the port: `#ifndef KOKKOS_ENABLE_CUDA` / `#error` / `#endif`.
- Kernel launches in an nsys timeline remain the runtime evidence. No launches at all means the
  device path was compiled out or never called — a build or wiring defect, not a numerical one.

## Initialization

- Kokkos is initialized before the first View or kernel and finalized after the last, once, by
  the program's entry point: `Kokkos::ScopeGuard guard(argc, argv);` at the top of `main`. A
  routine never initializes Kokkos itself; doing it per call is slow and fails on the second
  call, since Kokkos cannot be re-initialized after finalize.
- `Kokkos::initialize(argc, argv)` consumes the `--kokkos-*` arguments.
- Every View is destroyed before finalize. A global or `static` View, or one held by an object
  that outlives the guard, aborts at exit ("deallocated after Kokkos::finalize").
- With MPI: `MPI_Init` before Kokkos is initialized, `Kokkos::finalize` before `MPI_Finalize`.
  Ranks on a multi-GPU node each need their own device — `--kokkos-map-device-id-by=mpi_rank`,
  or `CUDA_VISIBLE_DEVICES` per rank. Ranks sharing GPU 0 run correctly and slowly;
  `Kokkos::print_configuration` or `nvidia-smi` during the run shows the mapping.
- **A program whose `main` is Fortran** initializes Kokkos through an `extern "C"` init and
  finalize pair called from the Fortran program, or lazily
  (`if (!Kokkos::is_initialized()) Kokkos::initialize();`) with an explicit finalize before the
  program ends.
- A test program puts every View and kernel inside the guard's scope.

## Policies

- `parallel_for("label", n, KOKKOS_LAMBDA(const int i) { ... })` — a 1-D range. The label names
  the kernel in tools; name it for what it computes.
- `MDRangePolicy<Kokkos::Rank<3>>({0,0,0}, {n0,n1,n2})` replaces a tightly nested loop (the
  `collapse` analogue); upper bounds are exclusive.
- `TeamPolicy<>(league, Kokkos::AUTO)` with `TeamThreadRange` and `ThreadVectorRange` inside is
  hierarchical parallelism (blocks, warps, lanes). Start with a range or MDRange policy; use
  teams when a kernel needs team scratch or nested parallelism.
- A kernel cannot launch another. A helper with loops of its own, reached only from inside a
  kernel, becomes a `KOKKOS_INLINE_FUNCTION`, or its loops become nested team ranges.
- **Column sweeps:** an `MDRangePolicy<Rank<2>>` over the horizontal indices, the dependent
  vertical loop sequential inside the lambda, per-column scratch a local array sized to the
  largest column depth (checked against the depth at launch) or team scratch.

## Layout and iteration order

- **A View's default layout follows its memory space:** `LayoutLeft` (column-major, first index
  contiguous) for CUDA device and shared Views, `LayoutRight` (row-major) for host Views.
- **A View wrapping an existing buffer states the buffer's layout.**
  - A C/C++ row-major buffer `p[(k*ny + j)*nx + i]`:
    `View<double***, Kokkos::LayoutRight, Kokkos::MemoryTraits<Kokkos::Unmanaged>> a(p, nz, ny, nx)`,
    indexed `a(k,j,i)`.
  - A Fortran column-major buffer: `LayoutLeft`, indices in Fortran order, `a(i,k,j)`, 0-based.
    A non-1 lower bound is an explicit offset, or `Kokkos::Experimental::OffsetView`.
- **An elementwise kernel hides a wrong layout:** `out(i,j) = f(in(i,j))` transposes both
  arrays the same way and gives the right answer. Stencils, arrays of different shapes and host
  reads of the result expose it. A focused test of a purely elementwise region does not check
  the layout.
- **An MDRange iterates in the execution space's default order:** on CUDA, the first index is
  fastest (`Iterate::Left`). A `LayoutRight` View under a default `MDRangePolicy<Rank<3>>` puts
  neighbouring threads on the slowest memory dimension — correct, every access strided. Match
  them: `MDRangePolicy<Rank<3, Iterate::Right, Iterate::Right>>` for `LayoutRight`, or
  `LayoutLeft` Views with the contiguous index first. Confirm against the installed Kokkos's
  headers when it matters.
- A View the port allocates itself takes the default device layout, contiguous index first.
  Index Views as `v(i,j)`, never `v[i][j]`. A View is a reference-counted handle: capturing it by
  value in a lambda is cheap and correct.

## Memory spaces

| Mode | Views | Copies |
|---|---|---|
| managed | `View<..., Kokkos::SharedSpace>` (Kokkos 4; `Kokkos::has_shared_space` says whether the build has it), or an unmanaged `SharedSpace` View over a buffer from `cudaMallocManaged` | none; host reads after a fence |
| system-coherent | unmanaged Views over the caller's host pointers | none |
| explicit | device View plus `create_mirror_view` | `deep_copy` in once and out once, outside the time loop |

- In managed and coherent modes a `deep_copy` or mirror in the port means the wrong View type was
  chosen.
- `create_mirror_view` returns the same View, allocating nothing, when the source is already
  host-accessible, so one mirror-and-copy path serves both managed and explicit builds;
  `create_mirror` always allocates.
- `deep_copy(dst, src)` copies `src` into `dst`; reversed arguments corrupt data silently.
  Without an execution-space argument it fences, so a `deep_copy` in a loop is also a
  synchronization point.
- A memory space stated on an unmanaged View is not checked against the pointer: a host pointer
  wrapped as `SharedSpace` compiles, and on a coherent system runs on host memory without an
  error.
- `View<double*>("x", n)` fills the View with zeros in a kernel launch. Where every element is
  written before it is read, `Kokkos::view_alloc(Kokkos::WithoutInitializing, "x")` skips it —
  once results match. A View allocated in a routine called every step costs an allocation and a
  fill per call; Views live at the widest stable scope.
- The ported entry point takes raw pointers and extents (the call site passes `.data()`) and
  builds unmanaged Views inside, by the memory mode.

## Device functions and lambdas

- `KOKKOS_LAMBDA` is `[=] __host__ __device__` on CUDA; `KOKKOS_INLINE_FUNCTION`, before the
  return type in a header, makes a helper callable in kernels.
- Device code uses `Kokkos::sqrt`, `Kokkos::exp`, `Kokkos::abs`, `Kokkos::max` and
  `Kokkos::printf` (4.2+), and no `std::` containers, iostreams, exceptions or unannotated
  functions (`/usr/local/share/nsight/knowledge/cpp-gpu/reference/device-code.md`).
- **`KOKKOS_LAMBDA` in a member function captures `this`**, and member access dereferences a
  host pointer on the device — a fault on a discrete GPU, a silently slow host read on a
  coherent one. Copy members into locals and capture those; `KOKKOS_CLASS_LAMBDA` copies the
  whole object and suits only a device-safe object. nvcc rejects a device lambda defined in a
  `private` or `protected` member function; kernels go in free functions.
- A `KOKKOS_INLINE_FUNCTION` helper called from host test code tests its host compile, not
  device math; launching it in a `parallel_for` into a View tests the device.

## Reductions, scans, fences

- `parallel_reduce("sum", n, KOKKOS_LAMBDA(int i, double& l) { l += a(i); }, total)`; other
  operators through reducers (`Kokkos::Max<double>(m)`, `Min`, `Prod`, `MinLoc`, `MaxLoc`,
  `LAnd`, `LOr`, ...); several results through several reducer arguments.
- **The result variable is overwritten, not accumulated into:** `total = prior;` followed by a
  reduce into `total` drops `prior`.
- A reduction into a scalar is complete when the call returns; one into a View is not until a
  fence.
- `parallel_scan("prefix", n, KOKKOS_LAMBDA(int i, double& partial, const bool final) {
  partial += a(i); if (final) out(i) = partial; })`.
- Launches are asynchronous. `Kokkos::fence()` before host code reads a View a kernel wrote
  (`SharedSpace` included) and before reading a timer: a timer around `parallel_for` without a
  fence measures the launch, not the work.
- Team scratch: `policy.set_scratch_size(0, Kokkos::PerTeam(bytes))`, then a View over
  `team.team_scratch(0)` inside the kernel; `team.team_barrier()` between threads writing it and
  threads reading what others wrote. Level 0 is on-chip and small, level 1 larger and in
  device memory.

## Building

- CMake: `find_package(Kokkos REQUIRED)`, `target_link_libraries(t PRIVATE Kokkos::kokkos)` on the
  targets that use it, `Kokkos_ROOT` at the install. `Kokkos::kokkos` carries
  `--extended-lambda` and the architecture flags; when the install was built with
  `nvcc_wrapper`, Kokkos routes the targets that link it through it, and other targets keep
  their own compiler.
- **A downstream build inherits the installed Kokkos's backends, GPU architecture and C++
  standard** (`KokkosCore_config.h`, `Kokkos::print_configuration`); changing them means
  rebuilding Kokkos. The architecture is chosen when Kokkos is configured
  (`Kokkos_ARCH_HOPPER90`, `Kokkos_ARCH_AMPERE80`, ...) from `$NSIGHT_CUDA_ARCH` (`90`, `80`,
  ...).
- Without CMake: compile with `nvcc_wrapper` (or `nvc++`), `-std=c++17 --extended-lambda`, an
  `-arch` matching the Kokkos build, Kokkos's include and library paths, and link
  `-lkokkoscore -lkokkoscontainers` (plus `-lkokkossimd -ldl` where the install has them),
  `-lcudart -lcuda`, with an rpath. Without `-arch`, `nvcc_wrapper` compiles user lambdas for its
  own default architecture and the first run JIT-compiles them.
- Vendored and third-party libraries build without Kokkos includes, `nvcc_wrapper` or device
  flags, before the code that uses Kokkos.
- An in-place Kokkos port puts initialization in the program's entry point and `nvcc_wrapper` on
  every translation unit that includes a header with Kokkos code.

## Profiling

- With the Kokkos Tools NVTX connector loaded (`KOKKOS_TOOLS_LIBS=<path>/kp_nvtx_connector.so`,
  or `--kokkos-tools-libs=`), each kernel label is an NVTX range in nsys. Without it, the
  timeline shows Kokkos's template instantiations
  (`Kokkos::Impl::cuda_parallel_launch_*<...>`), not the labels.
- `Kokkos::Profiling::pushRegion("phase")` / `popRegion()` mark host phases for whichever tool
  is loaded, with no NVTX link.
