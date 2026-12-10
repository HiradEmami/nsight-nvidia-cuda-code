# Device Utilities (Phase 3) — C++ standard parallelism

Flavor pack: `flavors/cpp/stdpar/`. The `translate-utility` subskill
reads this file for **Phase 3**. Per-function translation (Phase 4)
lives in [translation.md](translation.md); the directory layout, the
`{parent}/stdpar/` path rules and the names `{parent}`,
`$NSIGHT_AI_PORT_SOURCE_DIR` and `$NSIGHT_AI_PORT_BUILD_DIR` are
defined there. Run every command from `$NSIGHT_AI_PORT_SOURCE_DIR`.

**Skip if** `porting_plan.json` has no `device_utilities`.

## Purpose

A lambda in a parallel algorithm can call only functions whose
definition its file sees; a call to a function defined in another file
fails at link with `Undefined reference to '<mangled name>'` (see
[Lambda rules](patterns.md#lambda-rules)). This includes:

- **Small helpers** — index calculations, math helpers, boundary
  functions.
- **Nested compute callees** — functions with their own loops that are
  reached only from inside a parent target's loop. These become device
  functions called from the lambda, not separate parallel algorithms.

Instead of moving the originals, create device versions in **one
header per parent directory**, test them against the originals, and
let the translated files include that parent's header. `nvc++
-stdpar=gpu` compiles an `inline` function the lambda calls for the
GPU by itself: no annotation, no attribute.

## Step 1: Read the plan

Read `device_utilities` from `porting_plan.json`. Each entry has
`original_file`, `original_module`, `function`, `device_name`
(convention `{function}_device`), and `used_by`.

## Step 2: Wire the GPU build

This phase needs the first `USE_STDPAR=1` build. If the check in
[Phase 4a](translation.md#phase-4a-build-system-exploration) prints
`not wired`, wire the GPU path now: follow [build-integration.md](build-integration.md) from
"Build Notes to Capture" through "Correctness and performance scripts",
with `STDPAR_SRCS` and `TESTS` empty, and commit that change on its own
once the CPU build and run pass. Step 5 adds this phase's test.

## Step 3: Write `{parent}/stdpar/device_utils.hpp`

Group utilities by the **parent directory of `original_file`**. For
each distinct parent directory create
`{parent}/stdpar/device_utils.hpp` holding every device function whose
host version lives under `{parent}/`, as `inline` functions:

```cpp
// src/utils/stdpar/device_utils.hpp
#pragma once

inline int periodic_index_device(int i, int n) {
  return ((i % n) + n) % n;
}

// ... more device utilities as needed ...
```

Rules:
- `inline` and header-only, so every translated `.cpp` that includes
  the header sees the definition the GPU code needs; the header needs
  no `.o` of its own.
- Plain C++ that the project's own standard compiles: the CPU build of
  the test below includes it too. No `#ifdef`.
- Signatures match the originals exactly; only the name changes.
- The body is the original's body, within the
  [Lambda rules](patterns.md#lambda-rules): no function pointers,
  virtual calls, `throw`, I/O or allocation. A helper that calls
  another helper calls that helper's `_device` version, which is in
  this header too.

## Step 4: Write the test

Create `{parent}/stdpar/test/test_device_utils/test_device_utils.cpp`
(one per `{parent}/stdpar/` that has utilities). It compares each
device version with the original over a range of inputs. Built with
`USE_STDPAR=1`, the device versions run inside a parallel algorithm on
the GPU; built for the CPU, the same calls run in a plain loop, so the
CPU compiler never sees a parallel algorithm:

```cpp
#include <cstdio>
#include <vector>
#include "kernel_utils.hpp"        // host versions
#include "device_utils.hpp"        // device versions
#ifdef USE_STDPAR
#include <algorithm>
#include <execution>
#include <ranges>
#endif

int main() {
  int failures = 0;
  const int N = 256, lo = -10, m = N + 20;   // i runs over [lo, lo + m)
  std::vector<int> device_result(m);         // heap: the GPU reaches it
  int* d = device_result.data();
#ifdef USE_STDPAR
  auto ks = std::views::iota(0, m);
  std::for_each(std::execution::par_unseq, ks.begin(), ks.end(),
                [=](int k) { d[k] = periodic_index_device(lo + k, N); });
#else
  for (int k = 0; k < m; ++k) d[k] = periodic_index_device(lo + k, N);
#endif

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

For floating-point utilities, compare with the kernel tolerances
(double: 1e-12 abs / 1e-10 rel; single: 1e-5 / 1e-4).

## Step 5: Hook into the build system

Add the test as a standalone test
([Adding a translated function](build-integration.md#adding-a-translated-function)),
with `test_device_utils` as its name, and make sure `INCLUDES` has
`-I{parent}` (the host header) and `-I{parent}/stdpar` (the device
header). With several parents, name each test
`test_device_utils_{parent_id}`, where `{parent_id}` is `{parent}` with
`/` replaced by `_`.

## Step 6: Verify

```bash
source .nsight-ai-port/env.sh && \
  USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh
R="$NSIGHT_AI_PORT_BUILD_DIR/gpu/launches_device_utils"
nsys profile --trace=cuda --sample=none --cpuctxsw=none -f true -o "$R" \
  "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_device_utils"; echo "exit $?"
nsys stats --force-export=true --report cuda_api_sum --format csv "$R.nsys-rep" 2>/dev/null | \
  awk -F, '$NF ~ /^cu(da)?LaunchKernel/ {n += $3} END {print n + 0}'   # launches: 1 or more
```

The test must print `DEVICE UTILS TEST PASSED` and `exit 0`, and the
launch count must be `1` or more. A launch count of `0`: run the block
once more; a second `0` means the loop ran on the host and compared
the host function with itself (see the launch-count paragraph of
Phase 4d in [translation.md](translation.md)).

## Step 7: Commit and update progress

```bash
git add -- src/utils/stdpar Makefile .nsight-ai-port
git commit -m "device utils: shared device functions + tests"
```

Name your `{parent}/stdpar` directory and build file in place of
`src/utils/stdpar` and `Makefile`.

**Subagent opportunity.** Clear input (list of functions) and clear
success criterion (test passes).
