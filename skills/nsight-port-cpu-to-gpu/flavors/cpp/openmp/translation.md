# Translation Guide (Phase 4 — Per-Function) — C/C++ + OpenMP offload

Flavor pack: `flavors/cpp/openmp/`. The `translate-function` subskill
reads this file for **Phase 4** (per-function translation). Phase 3
device utilities live in [device-utils.md](device-utils.md).

Translated code lives under `{parent}/openmp/`. GPU builds use
`USE_OPENMP=1`, which the build turns into `nvc++ -mp=gpu`,
`-gpu=ccNN,mem:{memory_mode}` and `-DUSE_OPENMP`. See
[patterns.md](patterns.md) for directives and the memory-mode policy,
and [build-integration.md](build-integration.md) for the build wiring.

This pack accelerates **C and C++** with OpenMP target offload
directives (`#pragma omp target ...`), in
`sibling` translation mode only (`config.json:translation_mode` is
always `"sibling"`). The steps below are a same-language port
(`from_lang == to_lang == cpp`); a Fortran codebase is never offered
this pack. In a C project (`config.json:source_dialect` is `c`), read
[C sources](#c-sources) first: it gives the C form of every file,
snippet and command below.

Names used below:

| Name | Meaning |
|------|---------|
| `{parent}` | directory of the original source file, relative to `$NSIGHT_AI_PORT_SOURCE_DIR`. For a file at the source root it is `.`: paths drop the `{parent}/` prefix (`openmp/{function}_openmp.cpp`), `-I{parent}` is `-I.`, and that one `openmp/` also holds the port's `openmp/test/compare_field.hpp` |
| `{function}` | the plan entry's function name |
| `USE_OPENMP` in an `#ifdef`, a `-D` define or a build-file variable | `config.json:include_guard`, if the guard-name check in build-integration.md gave it another name; `USE_OPENMP=1` in front of a script never changes |
| `$NSIGHT_AI_PORT_SOURCE_DIR`, `$NSIGHT_AI_PORT_BUILD_DIR` | set by `.nsight-ai-port/env.sh` |
| `$SKILL_DIR` | the directory holding this skill's `SKILL.md` |

Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

## Directory Layout

Each original source file gets a **sibling** `openmp/` directory in
the **same parent folder** as that source file — not one project-root
`openmp/`. Nested codebases therefore have many `openmp/`
directories.

**Path rule:** for original `{parent}/{source}.cpp` and target
function `{function}`:

| Artifact | Path |
|----------|------|
| Translated function | `{parent}/openmp/{function}_openmp.cpp` |
| Its declaration | `{parent}/openmp/{function}_openmp.hpp` |
| Standalone test source | `{parent}/openmp/test/test_{function}/test_{function}.cpp` |
| Standalone test binary | `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}` (CPU build: `/cpu/`) |
| Device utilities | `{parent}/openmp/device_utils.hpp` (where the host utility lives) |
| Device util test | `{parent}/openmp/test/test_device_utils/` |
| Comparison harness | `$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test/compare_field.hpp` (one per port) |

Example: `src/physics/solver.cpp` → `src/physics/openmp/…`

```text
project_root/
├── src/
│   ├── physics/
│   │   ├── solver.cpp                      ← original
│   │   ├── solver.hpp                      ← declares the original
│   │   └── openmp/                        ← sibling to solver.cpp
│   │       ├── compute_kernel_openmp.cpp  ← directives (nvc++ -mp=gpu)
│   │       ├── compute_kernel_openmp.hpp  ← declaration
│   │       └── test/
│   │           └── test_compute_kernel/
│   │               └── test_compute_kernel.cpp
│   └── dynamics/
│       ├── kernel_a.cpp
│       └── openmp/
│           ├── kernel_a_openmp.cpp
│           ├── kernel_a_openmp.hpp
│           └── test/test_kernel_a/
├── utils/
│   ├── kernel_utils.cpp
│   └── openmp/
│       ├── device_utils.hpp                ← Phase 3 (host utils here)
│       └── test/test_device_utils/
├── openmp/test/compare_field.hpp          ← Phase 4d, one per port
└── Makefile
```

A source file at the root (`{parent}` is `.`), for example `solver.cpp`
called from `main.cpp`, shares the root `openmp/` with the harness:

```text
project_root/
├── solver.cpp                              ← original
├── solver.hpp
├── main.cpp                                ← call site: #include "openmp/compute_kernel_openmp.hpp"
├── openmp/
│   ├── compute_kernel_openmp.cpp
│   ├── compute_kernel_openmp.hpp
│   ├── device_utils.hpp                    ← when solver.cpp holds host utils
│   └── test/
│       ├── compare_field.hpp               ← one per port
│       ├── test_compute_kernel/test_compute_kernel.cpp
│       └── test_device_utils/test_device_utils.cpp
└── Makefile                                ← INCLUDES := -I. -Iopenmp -Iopenmp/test
```

Key points:
- **`openmp/` is per source directory**, not one global tree.
- **One translated function per `{function}_openmp.{cpp,hpp}` pair** —
  do not combine several functions into one file.
- The `.hpp` holds only the declaration; the `.cpp` holds the
  directives. A call site includes only the `.hpp`, under the guard.
- A file in `src/dynamics/openmp/` may include a `device_utils.hpp`
  from `utils/openmp/`; put both directories on the include path.
- Original source files are never modified, except the call site and
  its enclosing loop during integration (Phase 4e).

---

## Phase 4: Per-Function Translation

## Phase 4a: Build System Exploration

Wire the GPU build once, the first time a phase needs a `USE_OPENMP=1`
build (Phase 3 when the plan has device utilities, otherwise here).
The build file tells whether that has happened; `build_notes.txt` does
not, since setup writes it before any wiring. From the source root,
with the project's top-level build file:

```bash
cat Makefile CMakeLists.txt 2>/dev/null | grep -q -e '-mp=gpu' && echo wired || echo "not wired"
```

`not wired`: follow [build-integration.md](build-integration.md) from
"Build Notes to Capture" through "Correctness and performance scripts",
with `OMP_SRCS` and `TESTS` empty, and commit that change on its own
once the CPU build and run pass. `wired`: read
`.nsight-ai-port/build_notes.txt`.

This function's files are added to the build in Phase 4b, step 5,
once they exist (see
[Adding a translated function](build-integration.md#adding-a-translated-function)).

## Phase 4b: Scaffold Test Harness

**Subagent opportunity.** Clear input (signature + dependencies) and a
clear success criterion (the test builds and runs using the original
code).

### Prerequisite: function must be externally callable

Confirm the target can be called from a standalone program: declared
in a header, with external linkage. If it is `static`, a private
method, defined in the same file as `main()` with no header, or relies
on file-local state, the Phase 2 refactoring was not done — go back and
do it first (see `flavors/cpp/refactoring.md`; a target in the same
file as `main()` is its "When to Refactor" case 7).

**If you discover at this point that the function cannot be tested in
isolation, STOP and explain the blocker to the user. Do NOT substitute
whole-program verification or skip the per-function test.** Wait for
the user to accept a deviation before proceeding differently.

### Prerequisite: pick a guard-free CPU reference symbol

The test compares the GPU against a CPU implementation, so that CPU
symbol must **still be CPU** in a `USE_OPENMP=1` build. Use the
original `{function}`: integration puts the guard at its **call site**,
so its body stays CPU.

Confirm it: the reference function's body must contain **no**
`#ifdef USE_OPENMP` and no `#pragma omp target`. If integration would
have to put a guard inside it, split the body out into a `_host` symbol
first — otherwise the test compares the GPU against itself, passes with
a difference of exactly 0.0, and verifies nothing. Host OpenMP
directives already in the original (`#pragma omp parallel for`) stay:
they run on the host in both builds (see
[Host OpenMP already in the source](patterns.md#host-openmp-already-in-the-source)).

### Steps

1. **Read the function.** Its signature, `#include` dependencies,
   input and output arrays with their extents and layout, and any
   global or member state it reads.

2. **Create the test directory:**
   ```bash
   # Example: target in src/physics/solver.cpp
   mkdir -p src/physics/openmp/test/test_{function}
   ```

3. **Write the test program** in the original language (see
   [Test `main` must be in the original language](../../../references/verification-guide.md#test-main-must-be-in-the-original-language)),
   which here is C++ (C in a C project: [C sources](#c-sources)):
   `src/physics/openmp/test/test_{function}/test_{function}.cpp`

   ```cpp
   #include <cmath>
   #include <cstdio>
   #include <vector>
   #include "solver.hpp"          // declares the ORIGINAL function

   int main() {
     // Test extents: pick them from the function's own real extents
     // (rank, aspect ratio, halo width). The values below are only a
     // placeholder for a 3-D structured field.
     const int nx = 100, ny = 100, nz = 50;
     // One input, shared by both paths. Two outputs, named for their role
     // in the comparison — the harness takes (candidate, reference).
     std::vector<double> input((size_t)nx * ny * nz);
     std::vector<double> output_reference((size_t)nx * ny * nz);
     for (size_t n = 0; n < input.size(); ++n)
       input[n] = std::sin(0.001 * (double)n);   // realistic values here

     // Call the ORIGINAL function — it produces the reference
     compute_kernel(input.data(), output_reference.data(), nx, ny, nz);

     // Smoke fingerprint only — NOT a correctness gate. Never gate on a
     // bare sum: opposite-sign errors cancel and a near-zero mean makes
     // the sum ill-conditioned (see references/verification-guide.md).
     double mean_abs = 0.0, peak = 0.0;
     for (double v : output_reference) {
       mean_abs += std::fabs(v);
       peak = std::fmax(peak, std::fabs(v));
     }
     mean_abs /= (double)output_reference.size();
     std::printf("Output mean|v| %g  peak|v| %g\n", mean_abs, peak);

   #ifdef USE_OPENMP
     // GPU comparison block — EMPTY for now. Phase 4d fills it in.
   #endif

     std::printf("TEST PASSED\n");
     return 0;
   }
   ```

   Rules for the test:
   - Use **realistic** input sizes and values for **unit** testing —
     fast, deterministic. Do **not** copy grid sizes, timestep counts,
     or case parameters from the active `config.json:problems[]` entry.
   - Call the **guard-free CPU reference symbol** chosen above, never
     the translated one and never a dispatcher.
   - The `#ifdef USE_OPENMP` block must be present but empty.
   - Must exit 0 and print a recognizable success line.
   - Must not copy source files — the build compiles the originals
     in-tree.
   - Write `#include`s by file name; the build puts the directories
     that hold them on the include path.

4. **Create the placeholder translated files** in the same
   `{parent}/openmp/` as the original. The translated function takes
   **the same parameters as the original**, so the call-site swap in
   Phase 4e cannot reorder or drop an argument:
   ```cpp
   // src/physics/openmp/compute_kernel_openmp.hpp
   #pragma once
   void compute_kernel_openmp(const double* input, double* output,
                               int nx, int ny, int nz);
   ```
   ```cpp
   // src/physics/openmp/compute_kernel_openmp.cpp  (nvc++ -mp=gpu)
   #include "compute_kernel_openmp.hpp"

   void compute_kernel_openmp(const double* input, double* output,
                               int nx, int ny, int nz) {
     // Phase 4c: execution marker, then the loop nest with directives
   }
   ```
   Name convention: `{parent}/openmp/{function}_openmp.{cpp,hpp}`.

5. **Hook both into the build:** add `{function}_openmp.cpp` to the
   GPU-only sources and the test to the test list, as
   [Adding a translated function](build-integration.md#adding-a-translated-function)
   shows. The test target builds in both configurations; it must build
   with `USE_OPENMP=1` even though its `#ifdef` block is empty.

6. **Verify** (GPU build, then the test binary from the GPU tree):
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh
   "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Both must exit 0, and the test must print `TEST PASSED`.

7. **Git commit** the new directory, the build file, and the port state:
   ```bash
   git add -- src/physics/openmp Makefile .nsight-ai-port
   git commit -m "scaffold: test harness for compute_kernel"
   ```
   Name your project's build file in place of `Makefile`
   (`CMakeLists.txt`) and its `openmp/` directory in place of
   `src/physics/openmp`.

8. **Update progress.json:** set this function's `phases.scaffold:
   true`, `test_dir` to the test directory, and `test_executable` to the
   absolute path of the GPU test binary
   (`$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`, expanded).

## Phase 4c: Add OpenMP Directives

See [patterns.md](patterns.md) for directives, loop mapping, the
memory-mode policy, and pitfalls.

Work only in this function's `{parent}/openmp/{function}_openmp.cpp`.
Each function has its own translated file — do **not** combine
functions or modify the original source file.

### Execution marker (mandatory)

Open `{function}_openmp` with a one-time marker, so Phase 4d and 4e can
prove the translated function was called rather than the original
(that its regions ran on the GPU is the `launch CUDA kernel` line of
Phase 4d's verify). It belongs in the
translated body, never at the call site — see
[GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
for the rank-0 form under MPI.

```cpp
#include <cstdio>
// ... first statements of {function}_openmp:
static bool marker_printed = false;
if (!marker_printed) {
  std::printf("NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}\n");
  marker_printed = true;
}
```

### NVTX range

If the original `{function}` opens a `function:` NVTX range, open the
same range, with the same string, in `{function}_openmp` right after
the marker. After integration the GPU path no longer calls the
original, and Phase 5 finds the function in the GPU profile by that
range:

```cpp
#include <nvtx3/nvtx3.hpp>
// ... after the marker:
nvtx3::scoped_range fn{"function:src/physics/solver.cpp:compute_kernel"};
```

### Memory mode (mandatory)

Read `config.json:memory_mode` before adding directives and follow
the policy in patterns.md:

| Mode | Directive style |
|------|-----------------|
| `managed` / `unified` | compute directives only — no `map`, no `target data` / `target enter data` / `target update`, no `#pragma omp requires` |
| `separate` | every pointer shaped in a `map` clause on the target construct (`map(to: p[0:n])`, `map(from: ...)`, `map(tofrom: ...)`); a caller's loop keeps the data resident in Phase 4e |

### Flat locals before the region

The translated function keeps the original's parameters. Before the
first target region, take every container's `.data()` and size and
every member you need into local variables; inside the region use only
those locals. See
[Containers and class members](patterns.md#containers-and-class-members).

### Loop mapping

For a non-trivial loop nest, choose the mapping per nest from the
parallelism each loop exposes ("Mapping loop nests to teams and
threads" in patterns.md) rather than one combined construct on the
outer loop by habit. If a nest cannot be mapped well as written, stop and raise
a Phase 2 refactor task (see [refactoring.md](refactoring.md)).

### Honest execution scope

The default is to offload every loop nest in the target function.
Leaving one on the host is legitimate for a nest with too little work
to pay for a launch, one that is genuinely serial, or one whose data
would force a transfer costing more than the kernel saves — judged
across the function's data flow, since a host nest between two
offloaded ones drags the data back and forth. Leaving a nest on the
host silently is not.

Before setting `phases.accelerate`, append one line for the function
to `progress.json:notes`:

```text
loop-coverage: {file}:{function}: offloaded <file:line-line>[, ...]; host <file:line-line> (<reason>)[, ...] | host none
```

In this format `|` means "or" and is never written: the line ends with
`host <file:line-line> (<reason>)` entries when a nest stays on the
host, and with `host none` otherwise, for example
`loop-coverage: solver.cpp:compute_kernel: offloaded openmp/compute_kernel_openmp.cpp:12-20; host none`.
The `<file:line-line>` ranges are lines of the translated file,
`{parent}/openmp/{function}_openmp.cpp`, never of the original. The
execution marker says only that the translated body ran; the line
carries the detail.

### No `#ifdef` in translated files

Files in `{parent}/openmp/` are compiled only on the GPU path. Write
`#pragma omp target` directives and device-utility calls directly, with no
`#ifdef USE_OPENMP` around them. The guard belongs at the call site
(Phase 4e) and in the test.

### Per-chunk workflow

1. **Identify the target construct** from the plan's
   `accelerator_chunks` list (one loop nest, or a group of related
   nests, per chunk).

2. **Use device utilities.** If a loop body calls a helper prepared in
   Phase 3, `#include "device_utils.hpp"` at the top of the translated
   file and call the `_device` version. If a needed helper is missing,
   add it to the right `{parent}/openmp/device_utils.hpp` now and re-run
   that directory's device-utils test before continuing.

3. **Copy the loop nest from the original and add directives** per
   memory mode. `separate`:
   ```cpp
   const size_t n = (size_t)nx * ny * nz;   // extent for the clauses
   #pragma omp target teams distribute parallel for collapse(3) map(to: input[0:n]) map(from: output[0:n])
   for (int k = 0; k < nz; ++k)
     for (int j = 0; j < ny; ++j)
       for (int i = 0; i < nx; ++i) {
         const size_t c = ((size_t)k * ny + j) * nx + i;
         output[c] = 2.0 * input[c];
       }
   ```
   `managed` / `unified`: the same loop with `#pragma omp target teams
   distribute parallel for collapse(3)` and no clause. A host directive
   the original had on that loop (`#pragma omp parallel for`) is
   replaced by the target construct, not kept beside it.

4. **Read the `-Minfo=mp` report** for this file in the build
   output. Every offloaded nest must show both `Generating
   "nvkernel_..." GPU kernel` and `Loop parallelized across teams and
   threads`. Any other combination is a defect (table in
   [patterns.md](patterns.md#target-teams-distribute-parallel-for)):
   fix it before running anything.

5. **Lint** (when `memory_mode` is not `separate`): the `map` grep in
   patterns.md must print nothing for this file.

6. **Verify after each chunk:**
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh
   "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Must pass before the next chunk.

7. **On failure** (see [Fault Tolerance](../../../SKILL.md#fault-tolerance)):
   - Read the build or run error.
   - Common issues: a container or member referenced inside the region,
     a pointer with no `map` clause in `separate` mode (the test aborts
     with exit code 134 and no message), a `map` clause or `#pragma omp
     requires` in `managed` / `unified` mode, `[start:end]` written where
     C++ needs `[start:length]`, a helper called without `#pragma omp
     declare target`, a missing `reduction`.
   - If stuck, ask the user for help.

8. **Git commit after each successful chunk:**
   ```bash
   git add -- src/physics/openmp .nsight-ai-port
   git commit -m "openmp: add directives to compute_kernel (chunk N/M)"
   ```

## Phase 4d: Verify Numerical Correctness

The comparison harness ships with the skill as compilable source. Do
not re-derive it inline. Copy the C++ header (in a C project, the C
header of [C sources](#c-sources)) **once for the whole port**, at the
source root rather than beside each original — see
[verification-guide.md](../../../references/verification-guide.md#one-copy-per-port-at-the-source-root).
Skip the copy if the file is already there:

```bash
mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test"
cp "$SKILL_DIR/assets/test-harness/compare_field.hpp" \
   "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test/"
```

Its directory is already on the test's include path (see
[Adding a translated function](build-integration.md#adding-a-translated-function)).
It defines namespace `nsight_ai_port`, whose contract is:

| Call | What it does |
|------|--------------|
| `tolerances_for<T>()` | element-type defaults, then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `compare_field(candidate, reference, n, tol [, weights])` | templated on the element type; `weights` is the cell volume or area on a non-uniform mesh, `nullptr` on a uniform one |
| `report_and_gate(result, tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst flat index; returns `true` on pass |

Add the two headers at file scope, after the test's other `#include`s,
under their own guard:

```cpp
#ifdef USE_OPENMP
#include "compare_field.hpp"
#include "compute_kernel_openmp.hpp"
#endif
```

Then fill in the empty `#ifdef USE_OPENMP` block in `main()`:

```cpp
#ifdef USE_OPENMP
  // Identical inputs to both paths: `input` is passed unchanged, so the
  // reference call above must not have modified it. If it does, keep a
  // pristine copy before that call and pass the copy here.
  std::vector<double> output_candidate(output_reference.size(), 0.0);
  compute_kernel_openmp(input.data(), output_candidate.data(), nx, ny, nz);

  // `output_reference` came from the guard-free CPU reference.
  const auto tol = nsight_ai_port::tolerances_for<double>();
  if (!nsight_ai_port::report_and_gate(
          nsight_ai_port::compare_field(output_candidate.data(),
                                        output_reference.data(),
                                        output_reference.size(), tol),
          tol, "compute_kernel")) {
    return 1;
  }
#endif
```

Compare **every** output the function produces — one `report_and_gate`
call per output field. A function whose behaviour branches on an input
(a sign, a flag, a mode) gets one comparison per branch: call the
original and the translated function once more with an input that
takes the other branch. Labels:

| Comparison | Label |
|------------|-------|
| the first output, default input | `{function}` |
| another output field | `{function}:{output}` — the parameter's name |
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

**Verify:**
```bash
source .nsight-ai-port/env.sh && \
  USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh
V="$NSIGHT_AI_PORT_BUILD_DIR/gpu/verify_{function}.txt"
OMP_TARGET_OFFLOAD=MANDATORY NVCOMPILER_ACC_NOTIFY=1 \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$V" 2>&1; echo "exit $?"
grep -c 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' "$V"         # marker: 1
grep -c 'launch CUDA kernel file=.*/{function}_openmp.cpp' "$V"  # launches: 1 or more
grep -E 'VERIFICATION|TEST' "$V"                                 # every label PASSED
```

`NVCOMPILER_ACC_NOTIFY=1` makes the `nvc++` runtime print one `launch
CUDA kernel file=... function=... kernelname=nvkernel_...` line per
target region it launches on the GPU; it reports OpenMP target regions
as well as OpenACC ones. `OMP_TARGET_OFFLOAD=MANDATORY` overrides an
`OMP_TARGET_OFFLOAD=DISABLED` inherited from the shell, which runs
every target region on the host.

Then the sanitizer run, read from its output and never from its exit
code (it exits 0 even when it could not check anything):

```bash
source .nsight-ai-port/env.sh
NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer --padding 64 \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" \
  > "$NSIGHT_AI_PORT_BUILD_DIR/gpu/sanitizer_{function}.txt" 2>&1 || true
S="$NSIGHT_AI_PORT_BUILD_DIR/gpu/sanitizer_{function}.txt"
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

The first run must print `exit 0`, the marker count `1`, a launch
count of `1` or more, `VERIFICATION PASSED` for every label and
`TEST PASSED`. A launch count of `0` fails the phase. The launch line is
the proof that the region ran on the GPU: a target
region that falls back to the host (a file built with `-mp` or
`-fopenmp` instead of `-mp=gpu`, or offload disabled) computes the same
numbers, prints the marker and passes the comparison. No `launch CUDA
kernel` line means the GPU path was compiled out, never called, or ran
on the host — a build-wiring bug (usually the test built without
`-DUSE_OPENMP`, the translated `.cpp` missing from the GPU source list,
or `-mp=gpu` missing from its compile line), not a numerical one. Fix
the wiring before touching the math.

The check prints one verdict:

- `SANITIZER PASSED`: the tool attached and found no error.
- `SANITIZER FOUND ERRORS`: memory errors; the file lists them. Fix
  them before going on.
- `SANITIZER NOT RUN`: the tool could not attach to the GPU. It still
  runs the program, unchecked, and its closing `ERROR SUMMARY` counts
  its own start-up errors, not memory errors. Append `sanitizer: not
  run: <its first "Error:" line>` to `progress.json:notes` and rely on
  the first run. `SANITIZER NOT RUN (not installed)`: append
  `sanitizer: not run: not installed` instead.

The command turns the compiler runtime's memory pool off and pads every
allocation, so that an overrun past the end of an array is reported on
`separate` and `managed` builds; `SANITIZER PASSED` does not cover an access that lands inside
another valid allocation. See the `compute-sanitizer-diagnose-cuda-bugs`
skill's `references/toolchains.md`, section "memcheck reports 0 errors,
data is still corrupted → memory pool".

If numerical differences exceed tolerance:
  - Check index flattening (row-major; a transpose shows up as large,
    structured differences).
  - If `memory_mode` is `separate`: check that each array has the right
    `map` type and the right `[start:length]` section (`map(to:)` on an
    output leaves the host output untouched).
  - Check for a member or container referenced inside a region (a
    member in a `map` clause runs and leaves the host array unchanged).
  - Check reduction initial values and that per-iteration scratch is
    declared inside the loop body.
  - Confirm `-gpu=fastmath` is not in the verification build.

**This phase must pass before integration.**

Git commit:
```bash
git add -- openmp/test src/physics/openmp .nsight-ai-port
git commit -m "verify: numerical correctness for compute_kernel"
```

## Phase 4e: Integrate

See [verification-guide.md](../../../references/verification-guide.md)
for the dual-path verification protocol and
[build-integration.md](build-integration.md) for the build wiring.

### Call-site dispatch

At the call site in the original code (not the translated file), the
swap passes the same arguments to both branches:

```cpp
#ifdef USE_OPENMP
#include "openmp/compute_kernel_openmp.hpp"
#endif

  // ... existing code ...

#ifdef USE_OPENMP
  compute_kernel_openmp(input, output, nx, ny, nz);
#else
  compute_kernel(input, output, nx, ny, nz);
#endif
```

The include path `openmp/...` is relative to the file holding the call
site, which sits in `{parent}`.

### Build system updates

The GPU wiring from Phase 4a already compiles every project source with
`-DUSE_OPENMP` on the GPU path and drives the link with `nvc++`, so
the guarded call site needs no further build change. Confirm with the
checks in
[Verify the build did what you asked](build-integration.md#verify-the-build-did-what-you-asked).

### Calls inside a loop (required before `phases.integrate`)

If the call site sits inside a loop:

1. Finish the plain call-site swap first: the dual-path verification
   and the commit below, without the `progress.json` update.
2. Apply [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
   to that loop.
3. Run the dual-path verification again, then the transfer check on the
   GPU program:
   ```bash
   source .nsight-ai-port/env.sh
   N="$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_program.txt"
   OMP_TARGET_OFFLOAD=MANDATORY NVCOMPILER_ACC_NOTIFY=3 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/myproj" > "$N" 2>&1
   grep -cE 'upload|download' "$N"         # transfers
   grep -c 'launch CUDA kernel' "$N"       # launches: 1 or more
   ```
   with the project's program and arguments, as `run_correctness.sh`
   runs it, in place of `myproj` (`NVCOMPILER_ACC_NOTIFY=3` prints both
   launches and transfers). A launch count of `0` fails the check:
   the regions ran on the host, and a host run moves nothing.
   Transfers, `managed` / `unified`: `0`. `separate`: a count that does
   not grow with the iteration count; run it again on a shorter case to
   confirm, when the program has one.
4. Commit the caller and the port state:
   ```bash
   git add -- src/physics/solver.cpp .nsight-ai-port
   git commit -m "integrate: keep compute_kernel data on the device across its loop"
   ```
   naming the caller's file in place of `src/physics/solver.cpp`.
5. Then the `progress.json` update below, with this commit's SHA.

When patterns.md's platform check or its step 4 defers the loop, the
`residency-deferred:` line in `progress.json:notes` replaces steps 2 to
4, and the function still completes. A call site outside any loop skips this section.

### Dual-path verification

All steps must pass:

```bash
# 1. CPU build (no USE_OPENMP)
source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh

# 2. CPU run
source .nsight-ai-port/env.sh && bash .nsight-ai-port/run_correctness.sh

# 3. GPU build
source .nsight-ai-port/env.sh && \
  USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh

# 4. GPU run — marker and launch lines, from the program's stdout
#    (run_stdout.txt, as the run script writes it) and the script's output
source .nsight-ai-port/env.sh && \
  OMP_TARGET_OFFLOAD=MANDATORY NVCOMPILER_ACC_NOTIFY=1 USE_OPENMP=1 \
  bash .nsight-ai-port/run_correctness.sh > "$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_run.txt" 2>&1; echo "exit $?"
cat run_stdout.txt "$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_run.txt" | \
  grep -c 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}'               # marker: 1
cat run_stdout.txt "$NSIGHT_AI_PORT_BUILD_DIR/gpu/notify_run.txt" | \
  grep -c 'launch CUDA kernel file=.*/{function}_openmp.cpp'        # launches: 1 or more

# 5. Standalone test
"$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
```

Then the sanitizer check of Phase 4d, unless `progress.json:notes`
already records `sanitizer: not run` for this machine.

Step 4 must print `exit 0` (the run script's gold comparison passed), a
marker count of `1` and a launch count of `1` or more. Marker
`0`: the GPU path did not execute: `-DUSE_OPENMP` did not reach the
file with the call site, or the run script ran the CPU binary (see the
verification guide). Marker `1` with launches `0`: the translated
function ran on the host; see the launch-line paragraph of Phase 4d.

### Commit and update progress

```bash
git add -- src/physics/solver.cpp .nsight-ai-port
git commit -m "integrate: compute_kernel with OpenMP dispatch"
```

Name the file you edited at the call site in place of
`src/physics/solver.cpp`.

If the call site sits inside a loop, continue with step 2 of
[Calls inside a loop](#calls-inside-a-loop-required-before-phasesintegrate)
now; update `progress.json` after its commit.

Update `progress.json`:
- Set function's `phases.integrate: true`
- Set function's `status: "completed"`
- Set function's `commit_hash` to `git rev-parse HEAD`
- Add `"file:function"` to `translated_functions` array
- Update `last_working_commit` to the same SHA

## Resuming After Interruption

If a session is interrupted, check `.nsight-ai-port/progress.json`:

1. Read `progress.json` and `porting_plan.json`.
2. Find the first function with `status != "completed"`.
3. Check which phases are done for that function.
4. Resume from the next incomplete phase.
5. Verify the codebase is in a consistent state:
   ```bash
   source .nsight-ai-port/env.sh && bash .nsight-ai-port/build_correctness.sh
   ```

## C sources

This section applies when `config.json:source_dialect` is `c`: a C
project (Q1b in
[setup-guide.md](../../../references/setup-guide.md#q1b-detect-source-language--from_lang-source_dialect)).
Every phase above runs as written, in C, with the changes below. The
build side is the section
[C sources](build-integration.md#c-sources) of build-integration.md.

### Files

Every `.cpp` in a path or file name this pack gives for a file of the
port (the original, the translated function, its declaration, the
tests, the device utilities, the harness) reads `.c`, and every `.hpp`
reads `.h`, in the commands and grep patterns that name them too:

| Artifact | Path |
|----------|------|
| Translated function | `{parent}/openmp/{function}_openmp.c` |
| Its declaration | `{parent}/openmp/{function}_openmp.h` |
| Standalone test source | `{parent}/openmp/test/test_{function}/test_{function}.c` |
| Device utilities | `{parent}/openmp/device_utils.h` |
| Device util test | `{parent}/openmp/test/test_device_utils/test_device_utils.c` |
| Comparison harness | `$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test/compare_field.h` (one per port) |

The build files are the exception: what changes in them is in
build-integration.md.

### Language

Every file the port writes is C99, the test `main` among them: a C++
test would not exercise the C build the project ships (see
[A C project](../../../references/verification-guide.md#a-c-project-source_dialect-c)).
`nvc -mp=gpu` compiles the translated file. It takes the original's
parameters with `restrict` on each pointer parameter, in its
declaration and its definition; leave `restrict` off two pointer
parameters through which a call site passes the same or overlapping
arrays (a C99 rule: no run here covers an aliasing call). No references, templates, classes, namespaces, overloads or
default arguments.

The C form of each C++ construct in this pack's snippets:

| C++ in a snippet | C |
|------------------|---|
| `#include <cstdio>`, `<cmath>`, `<vector>` | `#include <stdio.h>`, `<math.h>`, `<stdlib.h>` |
| `std::printf`, `std::sin`, `std::fabs`, `std::fmax` | `printf`, `sin`, `fabs`, `fmax` |
| `int main()` | `int main(void)` |
| `std::vector<T> v(m);`, then `v.data()` | `T *v = malloc((size_t)m * sizeof *v);` with a `NULL` check that returns `1`, then `v`; `free(v)` before the function's last `return` |
| `static bool marker_printed = false;`, `marker_printed = true;` | `static int marker_printed = 0;`, `marker_printed = 1;` |
| an `inline` device utility | a `static inline` one (run with `nvc` and `gcc`; a plain C99 `inline` definition, not run, can leave an undefined reference) |
| `#include <nvtx3/nvtx3.hpp>` and `nvtx3::scoped_range fn{"<name>"};` | `#include <nvtx3/nvToolsExt.h>` and `nvtxRangePushA("<name>");`, with `nvtxRangePop();` before every `return` of the function and at its end |
| a container assignment `u = u_new;` (patterns.md) | its C form, `memcpy(u, u_new, n * sizeof *u);`: the same host statement |
| a member `p_` or `this` inside a region (patterns.md) | a struct field (`s->p`, `s.p`): the same rule, a local taken before the region |

### Phase 4b in C

The test program of step 3:

```c
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include "solver.h"          /* declares the ORIGINAL function */

int main(void) {
  /* Test extents: pick them from the function's own real extents
     (rank, aspect ratio, halo width). The values below are only a
     placeholder for a 3-D structured field. */
  const int nx = 100, ny = 100, nz = 50;
  const size_t n = (size_t)nx * ny * nz;
  /* One input, shared by both paths. Two outputs, named for their role
     in the comparison: the harness takes (candidate, reference). */
  double *input = malloc(n * sizeof *input);
  double *output_reference = malloc(n * sizeof *output_reference);
  double mean_abs = 0.0, peak = 0.0;
  if (input == NULL || output_reference == NULL) return 1;
  for (size_t i = 0; i < n; ++i)
    input[i] = sin(0.001 * (double)i);   /* realistic values here */

  /* Call the ORIGINAL function: it produces the reference */
  compute_kernel(input, output_reference, nx, ny, nz);

  /* Smoke fingerprint only, NOT a correctness gate. Never gate on a
     bare sum (see references/verification-guide.md). */
  for (size_t i = 0; i < n; ++i) {
    mean_abs += fabs(output_reference[i]);
    peak = fmax(peak, fabs(output_reference[i]));
  }
  mean_abs /= (double)n;
  printf("Output mean|v| %g  peak|v| %g\n", mean_abs, peak);

#ifdef USE_OPENMP
  /* GPU comparison block: EMPTY for now. Phase 4d fills it in. */
#endif

  free(output_reference);
  free(input);
  printf("TEST PASSED\n");
  return 0;
}
```

The placeholder files of step 4:

```c
/* src/physics/openmp/compute_kernel_openmp.h */
#pragma once
void compute_kernel_openmp(const double *restrict input,
                           double *restrict output, int nx, int ny, int nz);
```

```c
/* src/physics/openmp/compute_kernel_openmp.c  (nvc -mp=gpu) */
#include "compute_kernel_openmp.h"

void compute_kernel_openmp(const double *restrict input,
                           double *restrict output, int nx, int ny, int nz) {
  /* Phase 4c: execution marker, then the loop nest with directives */
}
```

### Phase 4c in C

The marker opens `{function}_openmp`:

```c
#include <stdio.h>
/* ... first statements of {function}_openmp: */
static int marker_printed = 0;
if (!marker_printed) {
  printf("NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}\n");
  marker_printed = 1;
}
```

The `function:` NVTX range follows it and is closed before every
`return` and at the end of the function:

```c
#include <nvtx3/nvToolsExt.h>
/* ... after the marker: */
nvtxRangePushA("function:src/physics/solver.c:compute_kernel");
/* ... the loop nests ... */
nvtxRangePop();
```

### Phase 4d in C

Copy the C harness, once for the whole port; skip the copy if the file
is already there:

```bash
mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test"
cp "$SKILL_DIR/assets/test-harness/compare_field.h" \
   "$NSIGHT_AI_PORT_SOURCE_DIR/openmp/test/"
```

Its contract, the C form of the C++ one above:

| Call | What it does |
|------|--------------|
| `nsight_ai_port_tolerances_for(sizeof(double))` | element-size defaults (`sizeof(float)` for a `float` field), then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `nsight_ai_port_compare_field_f64(candidate, reference, n, &tol, weights)` | a `double` field (`nsight_ai_port_compare_field_f32`: a `float` one); `weights` is the cell volume or area on a non-uniform mesh, `NULL` on a uniform one |
| `nsight_ai_port_report_and_gate(&result, &tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst flat index; returns `1` on pass, `0` on failure |

The two headers, at file scope after the test's other `#include`s:

```c
#ifdef USE_OPENMP
#include "compare_field.h"
#include "compute_kernel_openmp.h"
#endif
```

The block in `main()`, before the `free` calls:

```c
#ifdef USE_OPENMP
  {
    /* Identical inputs to both paths: `input` is passed unchanged, so the
       reference call above must not have modified it. If it does, keep a
       pristine copy before that call and pass the copy here. */
    double *output_candidate = calloc(n, sizeof *output_candidate);
    const nsight_ai_port_tolerances tol =
        nsight_ai_port_tolerances_for(sizeof(double));
    nsight_ai_port_compare_result result;
    if (output_candidate == NULL) return 1;
    compute_kernel_openmp(input, output_candidate, nx, ny, nz);

    /* `output_reference` came from the guard-free CPU reference. */
    result = nsight_ai_port_compare_field_f64(output_candidate,
                                              output_reference, n, &tol, NULL);
    if (!nsight_ai_port_report_and_gate(&result, &tol, "compute_kernel"))
      return 1;
    free(output_candidate);
  }
#endif
```

Each further comparison (another output, another branch) is one more
`nsight_ai_port_compare_field_f64` and
`nsight_ai_port_report_and_gate` pair, labelled by the label table
above.

### Phase 4e in C

The call-site swap is the one above, with the C header:
`#include "openmp/compute_kernel_openmp.h"` under `#ifdef USE_OPENMP`.
