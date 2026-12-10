# Translation Guide (Phase 4 — Per-Function) — C++ standard parallelism

Flavor pack: `flavors/cpp/stdpar/`. The `translate-function` subskill
reads this file for **Phase 4** (per-function translation). Phase 3
device utilities live in [device-utils.md](device-utils.md).

Translated code lives under `{parent}/stdpar/`. GPU builds use
`USE_STDPAR=1`, which the build turns into `nvc++ -stdpar=gpu`,
`-gpu=ccNN,mem:{memory_mode}` and `-DUSE_STDPAR` (and `-std=c++20` for
the files under `stdpar/`). See
[patterns.md](patterns.md) for the algorithms, the lambda rules and
the memory rule, and [build-integration.md](build-integration.md) for
the build wiring.

This pack accelerates **C++** with ISO C++ parallel algorithms
(`std::execution::par_unseq`), in `sibling` translation mode only
(`config.json:translation_mode` is always `"sibling"`), with
`config.json:memory_mode` `managed` or `unified`. The steps below are a
same-language port (`from_lang == to_lang == cpp`); a Fortran codebase
is never offered this pack.

Names used below:

| Name | Meaning |
|------|---------|
| `{parent}` | directory of the original source file, relative to `$NSIGHT_AI_PORT_SOURCE_DIR`. For a file at the source root it is `.`: paths drop the `{parent}/` prefix (`stdpar/{function}_stdpar.cpp`), `-I{parent}` is `-I.`, and that one `stdpar/` also holds the port's `stdpar/test/compare_field.hpp` |
| `{function}` | the plan entry's function name |
| `USE_STDPAR` in an `#ifdef`, a `-D` define or a build-file variable | `config.json:include_guard`, if the guard-name check in build-integration.md gave it another name; `USE_STDPAR=1` in front of a script never changes |
| `$NSIGHT_AI_PORT_SOURCE_DIR`, `$NSIGHT_AI_PORT_BUILD_DIR` | set by `.nsight-ai-port/env.sh` |
| `$SKILL_DIR` | the directory holding this skill's `SKILL.md` |

Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

## Directory Layout

Each original source file gets a **sibling** `stdpar/` directory in
the **same parent folder** as that source file — not one project-root
`stdpar/`. Nested codebases therefore have many `stdpar/` directories.

**Path rule:** for original `{parent}/{source}.cpp` and target
function `{function}`:

| Artifact | Path |
|----------|------|
| Translated function | `{parent}/stdpar/{function}_stdpar.cpp` |
| Its declaration | `{parent}/stdpar/{function}_stdpar.hpp` |
| Standalone test source | `{parent}/stdpar/test/test_{function}/test_{function}.cpp` |
| Standalone test binary | `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}` (CPU build: `/cpu/`) |
| Device utilities | `{parent}/stdpar/device_utils.hpp` (where the host utility lives) |
| Device util test | `{parent}/stdpar/test/test_device_utils/` |
| Comparison harness | `$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test/compare_field.hpp` (one per port) |

Example: `src/physics/solver.cpp` → `src/physics/stdpar/…`

```text
project_root/
├── src/
│   ├── physics/
│   │   ├── solver.cpp                      ← original
│   │   ├── solver.hpp                      ← declares the original
│   │   └── stdpar/                         ← sibling to solver.cpp
│   │       ├── compute_kernel_stdpar.cpp   ← parallel algorithms (nvc++ -stdpar=gpu)
│   │       ├── compute_kernel_stdpar.hpp   ← declaration
│   │       └── test/
│   │           └── test_compute_kernel/
│   │               └── test_compute_kernel.cpp
│   └── dynamics/
│       ├── kernel_a.cpp
│       └── stdpar/
│           ├── kernel_a_stdpar.cpp
│           ├── kernel_a_stdpar.hpp
│           └── test/test_kernel_a/
├── utils/
│   ├── kernel_utils.cpp
│   └── stdpar/
│       ├── device_utils.hpp                ← Phase 3 (host utils here)
│       └── test/test_device_utils/
├── stdpar/test/compare_field.hpp           ← Phase 4d, one per port
└── Makefile
```

A source file at the root (`{parent}` is `.`), for example `solver.cpp`
called from `main.cpp`, shares the root `stdpar/` with the harness:

```text
project_root/
├── solver.cpp                              ← original
├── solver.hpp
├── main.cpp                                ← call site: #include "stdpar/compute_kernel_stdpar.hpp"
├── stdpar/
│   ├── compute_kernel_stdpar.cpp
│   ├── compute_kernel_stdpar.hpp
│   ├── device_utils.hpp                    ← when solver.cpp holds host utils
│   └── test/
│       ├── compare_field.hpp               ← one per port
│       ├── test_compute_kernel/test_compute_kernel.cpp
│       └── test_device_utils/test_device_utils.cpp
└── Makefile                                ← INCLUDES := -I. -Istdpar -Istdpar/test
```

Key points:
- **`stdpar/` is per source directory**, not one global tree.
- **One translated function per `{function}_stdpar.{cpp,hpp}` pair** —
  do not combine several functions into one file.
- The `.hpp` holds only the declaration, in plain C++ that any
  standard compiles; the `.cpp` holds the parallel algorithms. A call
  site includes only the `.hpp`, under the guard.
- A file in `src/dynamics/stdpar/` may include a `device_utils.hpp`
  from `utils/stdpar/`; put both directories on the include path.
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

This function's files are added to the build in Phase 4b, step 6,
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
symbol must **still be CPU** in a `USE_STDPAR=1` build. Use the
original `{function}`: integration puts the guard at its **call site**,
so its body stays CPU.

Confirm it: the reference function's body must contain **no**
`#ifdef USE_STDPAR` and no `std::execution::par` or `par_unseq`
(on the GPU path that call would run on the GPU; see
[Parallel algorithms already in the source](patterns.md#parallel-algorithms-already-in-the-source)).
If integration would have to put a guard inside it, split the body out
into a `_host` symbol first — otherwise the test compares the GPU
against itself, passes with a difference of exactly 0.0, and verifies
nothing.

### Steps

1. **Read the function.** Its signature, `#include` dependencies,
   input and output arrays with their extents and layout, and any
   global or member state it reads.

2. **Record where each array is allocated**: the `allocations:` line
   of [The managed-mode rule](patterns.md#the-managed-mode-rule). A
   `stack`, `global` or `external` entry stops here and goes back to
   planning.

3. **Create the test directory:**
   ```bash
   # Example: target in src/physics/solver.cpp
   mkdir -p src/physics/stdpar/test/test_{function}
   ```

4. **Write the test program** in the original language (see
   [Test `main` must be in the original language](../../../references/verification-guide.md#test-main-must-be-in-the-original-language)),
   which here is C++ (C in a C project: [c-sources.md](../c-sources.md)):
   `src/physics/stdpar/test/test_{function}/test_{function}.cpp`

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
     // std::vector: heap data the GPU can reach in managed mode.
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

   #ifdef USE_STDPAR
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
   - Hold every array the translated function touches in a
     `std::vector` (heap data in a `-stdpar` unit on the GPU path),
     never in a stack array or a `static`.
   - The `#ifdef USE_STDPAR` block must be present but empty.
   - Must exit 0 and print a recognizable success line.
   - Must not copy source files — the build compiles the originals
     in-tree.
   - Write `#include`s by file name; the build puts the directories
     that hold them on the include path.

5. **Create the placeholder translated files** in the same
   `{parent}/stdpar/` as the original. The translated function takes
   **the same parameters as the original**, so the call-site swap in
   Phase 4e cannot reorder or drop an argument:
   ```cpp
   // src/physics/stdpar/compute_kernel_stdpar.hpp
   #pragma once
   void compute_kernel_stdpar(const double* input, double* output,
                              int nx, int ny, int nz);
   ```
   ```cpp
   // src/physics/stdpar/compute_kernel_stdpar.cpp  (nvc++ -std=c++20 -stdpar=gpu)
   #include "compute_kernel_stdpar.hpp"

   void compute_kernel_stdpar(const double* input, double* output,
                              int nx, int ny, int nz) {
     // Phase 4c: execution marker, then the parallel algorithms
   }
   ```
   Name convention: `{parent}/stdpar/{function}_stdpar.{cpp,hpp}`.

6. **Hook both into the build:** add `{function}_stdpar.cpp` to the
   GPU-only sources and the test to the test list, as
   [Adding a translated function](build-integration.md#adding-a-translated-function)
   shows. The test target builds in both configurations; it must build
   with `USE_STDPAR=1` even though its `#ifdef` block is empty.

7. **Verify** (GPU build, then the test binary from the GPU tree):
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
   "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Both must exit 0, and the test must print `TEST PASSED`.

8. **Git commit** the new directory, the build file, and the port state:
   ```bash
   git add -- src/physics/stdpar Makefile .nsight-ai-port
   git commit -m "scaffold: test harness for compute_kernel"
   ```
   Name your project's build file in place of `Makefile`
   (`CMakeLists.txt`) and its `stdpar/` directory in place of
   `src/physics/stdpar`.

9. **Update progress.json:** set this function's `phases.scaffold:
   true`, `test_dir` to the test directory, and `test_executable` to the
   absolute path of the GPU test binary
   (`$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`, expanded).

## Phase 4c: Write the Parallel Algorithms

See [patterns.md](patterns.md) for the index loop, the choice of
algorithm, the lambda rules and pitfalls.

Work only in this function's `{parent}/stdpar/{function}_stdpar.cpp`.
Each function has its own translated file — do **not** combine
functions or modify the original source file.

### Execution marker (mandatory)

Open `{function}_stdpar` with a one-time marker, so Phase 4d and 4e can
prove the translated function was called rather than the original
(that its algorithms ran on the GPU is the launch count of Phase 4d's
verify). It belongs in the translated body, never at the call site —
see
[GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
for the rank-0 form under MPI.

```cpp
#include <cstdio>
// ... first statements of {function}_stdpar:
static bool marker_printed = false;
if (!marker_printed) {
  std::printf("NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}\n");
  marker_printed = true;
}
```

### NVTX range

If the original `{function}` opens a `function:` NVTX range, open the
same range, with the same string, in `{function}_stdpar` right after
the marker. After integration the GPU path no longer calls the
original, and Phase 5 finds the function in the GPU profile by that
range:

```cpp
#include <nvtx3/nvtx3.hpp>
// ... after the marker:
nvtx3::scoped_range fn{"function:src/physics/solver.cpp:compute_kernel"};
```

### Memory mode

`managed` and `unified` take the same code: no allocation, copy or
memory call is added for the GPU. The arrays must satisfy
[The managed-mode rule](patterns.md#the-managed-mode-rule); the
`allocations:` line of Phase 4b says they do.

### Flat locals before the call

The translated function keeps the original's parameters. Before the
first algorithm call, take every container's `.data()` and size and
every member you need into local variables; the lambdas capture only
those, with `[=]`. See [Lambda rules](patterns.md#lambda-rules).

### Honest execution scope

The default is to offload every loop nest in the target function.
Leaving one on the host is legitimate for a nest with too little work
to pay for a launch, one that is genuinely serial, or one
[patterns.md does not translate](patterns.md#loops-this-pack-does-not-translate).
Leaving a nest on the host silently is not.

Before setting `phases.accelerate`, append one line for the function
to `progress.json:notes`:

```text
loop-coverage: {file}:{function}: offloaded <file:line-line>[, ...]; host <file:line-line> (<reason>)[, ...] | host none
```

In this format `|` means "or" and is never written: the line ends with
`host <file:line-line> (<reason>)` entries when a nest stays on the
host, and with `host none` otherwise, for example
`loop-coverage: solver.cpp:compute_kernel: offloaded stdpar/compute_kernel_stdpar.cpp:12-20; host none`.
The `<file:line-line>` ranges are lines of the translated file,
`{parent}/stdpar/{function}_stdpar.cpp`, never of the original. The
execution marker says only that the translated body ran; the line
carries the detail.

### No `#ifdef` in translated files

Files in `{parent}/stdpar/` are compiled only on the GPU path. Write
the parallel algorithms and device-utility calls directly, with no
`#ifdef USE_STDPAR` around them. The guard belongs at the call site
(Phase 4e) and in the tests.

### Per-chunk workflow

1. **Identify the loop nest** from the plan's `accelerator_chunks`
   list (one loop nest, or a group of related nests, per chunk).

2. **Use device utilities.** If a loop body calls a helper prepared in
   Phase 3, `#include "device_utils.hpp"` at the top of the translated
   file and call the `_device` version. If a needed helper is missing,
   add it to the right `{parent}/stdpar/device_utils.hpp` now and re-run
   that directory's device-utils test before continuing.

3. **Copy the loop nest from the original and rewrite it as the
   algorithm** [Choosing the algorithm](patterns.md#choosing-the-algorithm)
   names for it. For a 3-D nest:
   ```cpp
   const int nxyz = nx * ny * nz;
   auto cells = std::views::iota(0, nxyz);
   std::for_each(std::execution::par_unseq, cells.begin(), cells.end(),
                 [=](int c) { output[c] = 2.0 * input[c]; });
   ```
   with `#include <algorithm>`, `<execution>` and `<ranges>` at the top
   of the file.

4. **Read the `-Minfo=stdpar` report** for this file. Rebuild it and
   print the report for this function:
   ```bash
   touch src/physics/stdpar/compute_kernel_stdpar.cpp
   source .nsight-ai-port/env.sh
   M="$NSIGHT_AI_PORT_BUILD_DIR/gpu/minfo_{function}.txt"
   USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh > "$M" 2>&1; echo "exit $?"
   awk '/^[^ ]/ {f = (index($0, "{function}_stdpar(") == 1)} f' "$M"
   ```
   naming this function's file in place of
   `src/physics/stdpar/compute_kernel_stdpar.cpp`. The report must show
   one `parallelized on GPU` line per algorithm call in the file and no
   `runs sequentially on CPU` line. Anything else is a defect (table in
   [patterns.md](patterns.md#the-index-loop)): fix it before running
   anything. A build warning `captures local object ... by reference`
   is a defect too ([Lambda rules](patterns.md#lambda-rules)).

5. **Verify after each chunk:**
   ```bash
   source .nsight-ai-port/env.sh && \
     USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
   "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
   ```
   Must pass before the next chunk.

6. **On failure** (see [Fault Tolerance](../../../SKILL.md#fault-tolerance)):
   - Read the build or run error.
   - Common issues: `terminate called after throwing an instance of
     'thrust::...::system::system_error'` and a crash (a `[&]` capture,
     a container, `this` or a member in a lambda, a function pointer or
     virtual call, or an array on the stack, global, or allocated
     in a unit built without managed memory in effect); `Undefined reference to '<mangled
     name>'` at link (a helper defined in another file: make it an
     `inline` device utility); a `std::views` error (the file was not
     compiled with `-std=c++20`).
   - If stuck, ask the user for help.

7. **Git commit after each successful chunk:**
   ```bash
   git add -- src/physics/stdpar .nsight-ai-port
   git commit -m "stdpar: parallel algorithms in compute_kernel (chunk N/M)"
   ```

## Phase 4d: Verify Numerical Correctness

The comparison harness ships with the skill as compilable source. Do
not re-derive it inline. Copy the C++ header **once for the whole
port**, at the source root rather than beside each original — see
[verification-guide.md](../../../references/verification-guide.md#one-copy-per-port-at-the-source-root).
Skip the copy if the file is already there:

```bash
mkdir -p "$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test"
cp "$SKILL_DIR/assets/test-harness/compare_field.hpp" \
   "$NSIGHT_AI_PORT_SOURCE_DIR/stdpar/test/"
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
#ifdef USE_STDPAR
#include "compare_field.hpp"
#include "compute_kernel_stdpar.hpp"
#endif
```

Then fill in the empty `#ifdef USE_STDPAR` block in `main()`:

```cpp
#ifdef USE_STDPAR
  // Identical inputs to both paths: `input` is passed unchanged, so the
  // reference call above must not have modified it. If it does, keep a
  // pristine copy before that call and pass the copy here.
  std::vector<double> output_candidate(output_reference.size(), 0.0);
  compute_kernel_stdpar(input.data(), output_candidate.data(), nx, ny, nz);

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

**Verify.** Run the test under `nsys`, which records the CUDA calls the
run makes, then count its kernel launches:

```bash
source .nsight-ai-port/env.sh && \
  USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
V="$NSIGHT_AI_PORT_BUILD_DIR/gpu/verify_{function}.txt"
R="$NSIGHT_AI_PORT_BUILD_DIR/gpu/launches_{function}"
nsys profile --trace=cuda --sample=none --cpuctxsw=none -f true -o "$R" \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" > "$V" 2>&1; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' "$V"      # marker: 1
nsys stats --force-export=true --report cuda_api_sum --format csv "$R.nsys-rep" 2>/dev/null | \
  awk -F, '$NF ~ /^cu(da)?LaunchKernel/ {n += $3} END {print n + 0}'   # launches: 1 or more
grep -E 'VERIFICATION|TEST' "$V"                               # every label PASSED
```

`nsys profile` returns the test's own exit code. The launch count sums
the `cudaLaunchKernel` / `cuLaunchKernel` calls of the run; it works
where `nsys` records no kernel activity (WSL 2), since it reads the CUDA
API calls.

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

The first run must print `exit 0`, the marker count `1` (under MPI, see
below), a launch count
of `1` or more, `VERIFICATION PASSED` for every label and `TEST PASSED`.

- A marker count above `1`, in a single-process run: the translated
  body's `static` flag is missing; fix the marker. Under MPI, the
  verification guide's
  [GPU Execution Marker](../../../references/verification-guide.md#gpu-execution-marker)
  decides: with the rank-0 form the count is `1`; when the translated
  body has no access to a rank it prints unconditionally, and the
  expected count is the number of ranks the run started. Record which
  case applies in `progress.json:notes` (`marker: one line per rank, N
  ranks`) and expect that count here and in Phase 4e.
- A launch count of `0`: run the verify block once more. `nsys` under
  WSL 2 now and then records no CUDA calls for a run (1 run in 12 to 24
  on the test machine). A second `0` fails the phase. The launch count
  is the proof that the algorithms ran on the GPU: a translated file compiled without
  `-stdpar=gpu` (by `g++`, by `nvc++` without the flag, or with
  `-stdpar=multicore`) computes the same numbers on the host, prints the
  marker and passes the comparison. It is a build-wiring bug (the
  translated `.cpp` missing from the GPU source list, or `-stdpar=gpu`
  missing from its compile line), not a numerical one. Fix the wiring
  before touching the math.

The sanitizer check prints one verdict:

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
a `managed` build; `SANITIZER PASSED` does not cover an access that lands inside
another valid allocation. See the `compute-sanitizer-diagnose-cuda-bugs`
skill's `references/toolchains.md`, section "memcheck reports 0 errors,
data is still corrupted → memory pool".

If numerical differences exceed tolerance:
  - Check index flattening (row-major; a transpose shows up as large,
    structured differences).
  - Check that every lambda captures by value and reads only the locals
    taken before the call.
  - Check reduction initial values and operators, and that
    per-iteration scratch is declared inside the lambda.
  - Confirm `-gpu=fastmath` is not in the verification build.

**This phase must pass before integration.**

Git commit:
```bash
git add -- stdpar/test src/physics/stdpar .nsight-ai-port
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
#ifdef USE_STDPAR
#include "stdpar/compute_kernel_stdpar.hpp"
#endif

  // ... existing code ...

#ifdef USE_STDPAR
  compute_kernel_stdpar(input, output, nx, ny, nz);
#else
  compute_kernel(input, output, nx, ny, nz);
#endif
```

The include path `stdpar/...` is relative to the file holding the call
site, which sits in `{parent}`.

### Build system updates

The GPU wiring from Phase 4a already compiles every project source with
`-stdpar=gpu` and `-DUSE_STDPAR` on the GPU path and drives the link
with `nvc++`, so the guarded call site needs no further build change.
Confirm with the checks in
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
   git add -- src/physics/solver.cpp .nsight-ai-port
   git commit -m "integrate: move compute_kernel's loop statements to the GPU"
   ```
   naming the caller's file in place of `src/physics/solver.cpp`.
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

# 4. GPU run under nsys — marker from the program's stdout (run_stdout.txt,
#    as the run script writes it), launches from the CUDA calls
source .nsight-ai-port/env.sh
R="$NSIGHT_AI_PORT_BUILD_DIR/gpu/launches_run"
USE_STDPAR=1 nsys profile --trace=cuda --sample=none --cpuctxsw=none -f true -o "$R" \
  bash .nsight-ai-port/run_correctness.sh > "$NSIGHT_AI_PORT_BUILD_DIR/gpu/nsys_run.txt" 2>&1; echo "exit $?"
grep -cx 'NSIGHT_AI_PORT_FRAMEWORK_EXEC: {function}' run_stdout.txt    # marker: 1
nsys stats --force-export=true --report cuda_api_sum --format csv "$R.nsys-rep" 2>/dev/null | \
  awk -F, '$NF ~ /^cu(da)?LaunchKernel/ {n += $3} END {print n + 0}'   # launches: 1 or more

# 5. Standalone test
"$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}"
```

Then the sanitizer check of Phase 4d, unless `progress.json:notes`
already records `sanitizer: not run` for this machine.

Step 4 must print `exit 0` (the run script's gold comparison passed), a
marker count of `1` (under MPI, the count Phase 4d expects) and a
launch count of `1` or more. Marker `0`: the
GPU path did not execute: `-DUSE_STDPAR` did not reach the file with
the call site, or the run script ran the CPU binary (see the
verification guide). Marker above `1`: see Phase 4d. Marker `1` with
launches `0`: run step 4 once more (see the launch-count paragraph of
Phase 4d); a second `0` means the translated function ran on the host.

### Commit and update progress

```bash
git add -- src/physics/solver.cpp .nsight-ai-port
git commit -m "integrate: compute_kernel with stdpar dispatch"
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
