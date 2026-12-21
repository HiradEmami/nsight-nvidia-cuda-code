# Device Utilities (Phase 3) — C/C++ + OpenMP offload

Flavor pack: `flavors/cpp/openmp/`. The `translate-utility` subskill
reads this file for **Phase 3**. Per-function translation (Phase 4)
lives in [translation.md](translation.md); the directory layout, the
`{parent}/openmp/` path rules and the names `{parent}`,
`$NSIGHT_AI_PORT_SOURCE_DIR` and `$NSIGHT_AI_PORT_BUILD_DIR` are
defined there. Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.
In a C project (`config.json:source_dialect` is `c`), the header is
`device_utils.h` with `static inline` functions and the test is C: see
[C sources](translation.md#c-sources).

**Skip if** `porting_plan.json` has no `device_utilities`.

## Purpose

Functions called from inside a translation target's target regions
must be compiled for the device. This includes:

- **Small helpers** — index calculations, math helpers, boundary
  functions.
- **Nested compute callees** — functions with their own loops that are
  reached only from inside a parent target's loop nest. These become
  device functions, not separate kernel launches.

Instead of annotating the originals in place, create device versions in
**one header per parent directory**, test them against the originals,
and let the translated files include that parent's header.

## Step 1: Read the plan

Read `device_utilities` from `porting_plan.json`. Each entry has
`original_file`, `original_module`, `function`, `device_name`
(convention `{function}_device`), and `used_by`.

## Step 2: Wire the GPU build

This phase needs the first `USE_OPENMP=1` build. If the check in
[Phase 4a](translation.md#phase-4a-build-system-exploration) prints
`not wired`, wire the GPU path now: follow [build-integration.md](build-integration.md) from
"Build Notes to Capture" through "Correctness and performance scripts",
with `OMP_SRCS` and `TESTS` empty, and commit that change on its own once
the CPU build and run pass. Step 5 adds this phase's test.

## Step 3: Write `{parent}/openmp/device_utils.hpp`

Group utilities by the **parent directory of `original_file`**. For
each distinct parent directory create
`{parent}/openmp/device_utils.hpp` holding every device function whose
host version lives under `{parent}/`, as `inline` functions between
`#pragma omp declare target` and `#pragma omp end declare target`:

```cpp
// src/utils/openmp/device_utils.hpp
#pragma once

#pragma omp declare target
inline int periodic_index_device(int i, int n) {
  return ((i % n) + n) % n;
}

// ... more device utilities as needed, inside the same block ...
#pragma omp end declare target
```

Rules:
- One `declare target` block per header, holding every function of it.
- `inline` and header-only, so every translated `.cpp` that includes
  the header sees the definition the device code needs; the header needs
  no `.o` of its own.
- Not guarded by `#ifdef`: a compiler without OpenMP ignores the
  directives, and the test below includes the header in both builds.
- Signatures match the originals exactly; only the name changes.
- The body is the original's body. A helper that calls another helper
  calls that helper's `_device` version, which is in this header too.

## Step 4: Write the test

Create `{parent}/openmp/test/test_device_utils/test_device_utils.cpp`
(one per `{parent}/openmp/` that has utilities). It compares each
device version with the original over a range of inputs. Built with
`USE_OPENMP=1`, the loop marked `target teams distribute parallel for`
runs on the GPU; built for the CPU, the same loop runs on the host
(`g++` ignores the directive, `g++ -fopenmp` runs the region on the
host), so the test needs no `#ifdef`:

```cpp
#include <cstdio>
#include <vector>
#include "kernel_utils.hpp"        // host versions
#include "device_utils.hpp"        // device versions

int main() {
  int failures = 0;
  const int N = 256, lo = -10, m = N + 20;   // i runs over [lo, lo + m)
  std::vector<int> device_result(m);
  int* d = device_result.data();
#pragma omp target teams distribute parallel for map(from: d[0:m])
  for (int k = 0; k < m; ++k) d[k] = periodic_index_device(lo + k, N);

  for (int k = 0; k < m; ++k) {
    const int host_result = periodic_index(lo + k, N);
    if (host_result != d[k]) {
      std::printf("MISMATCH periodic_index: i=%d host=%d device=%d\n",
                  lo + k, host_result, d[k]);
      ++failures;
    }
  }
  // ... repeat for each device utility ...

  if (failures > 0) {
    std::printf("DEVICE UTILS TEST FAILED: %d mismatches\n", failures);
    return 1;
  }
  std::printf("DEVICE UTILS TEST PASSED\n");
  return 0;
}
```

A CPU build with `g++ -Wall` and no `-fopenmp` warns `ignoring
'#pragma omp declare' [-Wunknown-pragmas]`; the warning is expected.
The `map(from: ...)` clause is right in every memory mode here, and the
one exception to the managed-mode rule of no `map` clauses: the test
owns `device_result`, and a clause on data that is already in managed
memory moves nothing. The `map` lint of patterns.md covers
`*_openmp.cpp` files only, so it does not flag this test. For floating-point utilities, compare with the kernel
tolerances (double: 1e-12 abs / 1e-10 rel; single: 1e-5 / 1e-4).

## Step 5: Hook into the build system

Add the test as a standalone test
([Adding a translated function](build-integration.md#adding-a-translated-function)),
with `test_device_utils` as its name, and make sure `INCLUDES` has
`-I{parent}` (the host header) and `-I{parent}/openmp` (the device
header). With several parents, name each test
`test_device_utils_{parent_id}`, where `{parent_id}` is `{parent}` with
`/` replaced by `_`.

## Step 6: Verify

```bash
source .nsight-ai-port/env.sh && \
  USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh
OMP_TARGET_OFFLOAD=MANDATORY NVCOMPILER_ACC_NOTIFY=1 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_device_utils"
```

Both must exit 0, and the test must print `DEVICE UTILS TEST PASSED`
and one `launch CUDA kernel` line per target loop. Without the launch
lines the loops ran on the host and compared the host function with
itself; see Phase 4d in [translation.md](translation.md).

## Step 7: Commit and update progress

```bash
git add -- src/utils/openmp Makefile .nsight-ai-port
git commit -m "device utils: shared device functions + tests"
```

Name your `{parent}/openmp` directory and build file in place of
`src/utils/openmp` and `Makefile`.

**Subagent opportunity.** Clear input (list of functions) and clear
success criterion (test passes).
