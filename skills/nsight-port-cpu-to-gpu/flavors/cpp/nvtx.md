# NVTX Instrumentation — C/C++

Language docs: `flavors/cpp/`. Nsys Round 0 uses this for marker
placement on **C++ that actually runs** (`config.json:from_lang`).
Header-only `nvtx3` is the default how. If `framework` is `kokkos`,
also read [kokkos/nvtx.md](kokkos/nvtx.md) for Kokkos Tools /
`Kokkos::Profiling`.

CUDA kernel names appear in the nsys timeline automatically once
kernels exist; NVTX ranges add the named host-phase / function
structure needed to plan a port.

## Two sources of timeline structure

1. **Kernel names (automatic).** Every `__global__` kernel shows up in
   nsys under its symbol name — give kernels descriptive names so the
   timeline is readable (`compute_flux_kernel`, not `k1`).
2. **NVTX ranges (you add these).** Wrap host phases and functions in
   NVTX ranges using the naming grammar below so planning can map hot
   ranges to translation targets.

## NVTX in C++ — header-only `nvtx3` (preferred)

Modern CUDA ships the header-only **NVTX v3 C++ API**. It needs no
extra link library and gives RAII scoped ranges. It does need the
compiler to find `nvtx3/nvtx3.hpp`: `nvcc` searches the CUDA include
directory itself, but `g++`, and `nvc++` on HPC SDK 25.7, do not (see
[Finding the NVTX 3 headers](#finding-the-nvtx-3-headers)).

```cpp
#include <nvtx3/nvtx3.hpp>

void timestep() {
  nvtx3::scoped_range r{"phase:compute:dynamics"};   // pop happens at scope exit
  // ... work ...
}
```

For a one-off named range use the macro form:
```cpp
NVTX3_FUNC_RANGE();                  // range named after the function
```

Prefer the header-only C++ API in C++ files. A C file uses the C API
of the same header-only NVTX 3, `nvtx3/nvToolsExt.h`
([C sources](#c-sources-configjsonsource_dialect-is-c)). Neither needs a
link library;
[Linking](#linking-only-if-not-using-the-header-only-api) applies only
to an NVTX that is not the header-only `nvtx3`.

### Finding the NVTX 3 headers

Before the first NVTX edit, probe each compiler the port will use. Set
`COMPILERS` to the project's CPU compiler and the GPU path's compiler
(`nvc++` or `nvcc`); the line below is the `g++` + `nvc++` case:

```bash
COMPILERS="g++ nvc++"
printf '#include <nvtx3/nvtx3.hpp>\nint main() {}\n' > /tmp/nvtx_probe.cpp
for c in $COMPILERS; do
  if ! command -v "$c" >/dev/null 2>&1; then
    echo "$c: PROBE ERROR: compiler not found"; continue
  fi
  if out=$("$c" ${NSIGHT_AI_PORT_NVTX_INC:+-I"$NSIGHT_AI_PORT_NVTX_INC"} \
             -c /tmp/nvtx_probe.cpp -o /dev/null 2>&1); then
    echo "$c: found"
  elif printf '%s\n' "$out" | grep -q 'nvtx3/nvtx3.hpp'; then
    echo "$c: needs -I"
  else
    echo "$c: PROBE ERROR:"; printf '%s\n' "$out"
  fi
done
```

Each compiler prints one line. `found`: it reaches the header.
`needs -I`: it ran and could not open the header. `PROBE ERROR`: the
probe itself failed (compiler missing, command rejected); fix that and
probe again before reading the answer.

If any prints `needs -I`, find the directory that holds
`nvtx3/nvtx3.hpp` next to the GPU compiler's CUDA headers:

```bash
GPU_BIN=$(dirname "$(command -v nvc++ || command -v nvcc)")
for d in "$GPU_BIN"/../../cuda/*/include "$GPU_BIN"/../include; do
  if [ -f "$d/nvtx3/nvtx3.hpp" ]; then (cd "$d" && pwd); break; fi
done
```

Record the printed directory once, as a static path in
`.nsight-ai-port/env.sh`:

```bash
export NSIGHT_AI_PORT_NVTX_INC="<the printed directory>"
```

then `source .nsight-ai-port/env.sh` and run the probe again: every
compiler must now print `found`. Add `-I$NSIGHT_AI_PORT_NVTX_INC` to
the compile flags of both build paths (`$(NSIGHT_AI_PORT_NVTX_INC)` in Make,
`$ENV{NSIGHT_AI_PORT_NVTX_INC}` in CMake), only when it is set. The
build patterns of the C/C++ packs built by `nvc++` already carry that line. If no
directory prints, use the C API fallback below.

### Manual push/pop (C API fallback)

```cpp
#include <nvtx3/nvToolsExt.h>
nvtxRangePushA("iter:timestep");
// ... work ...
nvtxRangePop();
```

Always pair push/pop (treat like `{ }`). A thin RAII helper keeps them
balanced:

```cpp
struct NvtxRange {
  explicit NvtxRange(const char* name) { nvtxRangePushA(name); }
  ~NvtxRange() { nvtxRangePop(); }
};
#define ACC_RANGE(name) NvtxRange acc_range__##__LINE__(name)
```

### C sources (`config.json:source_dialect` is `c`)

A C file can use neither the C++ API nor the RAII helper above. It uses
the C API of the same header-only NVTX 3: `#include
<nvtx3/nvToolsExt.h>`, `nvtxRangePushA("<name>")` to open a range and
`nvtxRangePop()` to close it, before every `return` inside the range
and at its end. It needs no link library: on HPC SDK 25.7 a C program
built with this API by `gcc` and by `nvc`, with no NVTX library on the
link line, built and ran. Every C++ example in this file, above and
below, takes this form
(`nvtx3::scoped_range it{"iter:timestep"};` becomes
`nvtxRangePushA("iter:timestep");` with its `nvtxRangePop();` where the
C++ scope ends). The probe, for a C project, with `COMPILERS` set to
the project's C compiler and the GPU path's (the line below is the
`gcc` + `nvc` case):

```bash
COMPILERS="gcc nvc"
printf '#include <nvtx3/nvToolsExt.h>\nint main(void) { return 0; }\n' > /tmp/nvtx_probe.c
for c in $COMPILERS; do
  if ! command -v "$c" >/dev/null 2>&1; then
    echo "$c: PROBE ERROR: compiler not found"; continue
  fi
  if out=$("$c" ${NSIGHT_AI_PORT_NVTX_INC:+-I"$NSIGHT_AI_PORT_NVTX_INC"} \
             -c /tmp/nvtx_probe.c -o /dev/null 2>&1); then
    echo "$c: found"
  elif printf '%s\n' "$out" | grep -q 'nvtx3/nvToolsExt.h'; then
    echo "$c: needs -I"
  else
    echo "$c: PROBE ERROR:"; printf '%s\n' "$out"
  fi
done
```

Its answers mean what they mean for the C++ probe, and `needs -I` is
handled the same way: the directory search above finds
`nvtx3/nvtx3.hpp`, and `nvtx3/nvToolsExt.h` sits beside it.

### Linking (only if NOT using the header-only API)

CUDA 13+ / recent HPC SDK builds often **omit** `libnvToolsExt`.
Prefer **`libnvtx3interop`**; keep `-lnvToolsExt` as a legacy
fallback. Discover the library directory at setup time and **always
append `|| true`** to `-print-file-name` (it may exit non-zero under
`set -e`):

```bash
CXX_COMP="${CXX:-g++}"
# Search the directory above nvcc's bin, then one level higher unless that
# is "/". "|| true": find exits 1 on any unreadable directory, which under
# set -e and pipefail would end the script here.
find_sdk_lib() {   # find_sdk_lib <compiler-bin-dir> <library-file-name>
  local up1 up2 hit
  up1=$(cd "$1/.." 2>/dev/null && pwd) || return 0
  hit=$(find "$up1" -maxdepth 6 -name "$2" \( -type f -o -type l \) 2>/dev/null | head -1 || true)
  up2=$(dirname "$up1")
  if [ -z "$hit" ] && [ "$up2" != / ]; then
    hit=$(find "$up2" -maxdepth 6 -name "$2" \( -type f -o -type l \) 2>/dev/null | head -1 || true)
  fi
  printf '%s\n' "$hit"
}
NVTX_LINK=-lnvtx3interop
NVTX_LIB=$("$CXX_COMP" -print-file-name=libnvtx3interop.so 2>/dev/null || true)
if [ ! -f "$NVTX_LIB" ]; then
  NVCC_PATH=$(command -v nvcc || true)
  if [ -n "$NVCC_PATH" ]; then
    NVTX_LIB=$(find_sdk_lib "$(dirname "$NVCC_PATH")" libnvtx3interop.so)
  fi
fi
if [ ! -f "$NVTX_LIB" ]; then
  echo "libnvtx3interop.so not found; try -lnvToolsExt" >&2
  exit 1
fi
NVTX_LIBDIR="${NVTX_LIB%/*}"
# Link line: -L"$NVTX_LIBDIR" $NVTX_LINK -Wl,-rpath,"$NVTX_LIBDIR"
```

Record `$NVTX_LINK` and `$NVTX_LIBDIR` in
`.nsight-ai-port/build_notes.txt`. With the header-only `nvtx3` API you
usually need none of this. **Never** hardcode machine-specific
absolute SDK paths in a performance build script.

Run `scripts/profile-check.sh {to_lang}-{framework}` during setup —
it prints NVTX link hints. NVTX ranges work on the **CPU** path too,
so add them before any GPU translation.

## Mandatory Naming Grammar

Use **only** these prefixes for NVTX range names (and as the basis for
kernel names where practical). Names are stable before any porting plan
exists — do not use `port:` (that implied post-plan tagging).

| Prefix | Use | Example |
|--------|-----|---------|
| `iter:` | The repeating unit of work — **the** measurement window | `iter:timestep` |
| `phase:compute:` | Major section that looks like compute | `phase:compute:dynamics` |
| `phase:host:` | Likely host-only (MPI, I/O, init) — a hint, not a plan veto | `phase:host:mpi_halo`, `phase:host:io` |
| `function:` | A specific source function (`file:function`) | `function:src/kernels.cpp:kernel_a` |
| `block:` | Optional sub-region inside a function (e.g. one kernel) | `block:kernel_a_ij_loop` |

Rules:

1. **`function:`** — wrap every function you suspect is hot in an NVTX
   range using `file:function` matching source layout (same strings
   `porting_plan.json` will use later).
2. **`block:`** — optional; use when a function has several kernels and
   you want a per-kernel breakdown. Nest inside the matching
   `function:` range.
3. **`iter:`** — one push/pop per iteration of the outermost repeating
   unit of work. This is the range the profiler uses as its measurement
   window, so emit exactly **one** `iter:` name per program. If the
   program has no repeating unit (a single-shot pipeline), omit `iter:`
   entirely — the window then falls back to the `phase:compute:` span.
4. **`phase:compute:` vs `phase:host:`** — every phase MUST declare its
   class. `host` typically means MPI, I/O,
   allocation, init, teardown. The class still drives the default
   profiling window, so an unclassified or misclassified phase can
   corrupt the measurement: a host phase treated as compute can
   swallow the entire window and report 0% GPU activity.

Example:

```cpp
for (int iter = 0; iter < niter; ++iter) {
  nvtx3::scoped_range it{"iter:timestep"};
  {
    nvtx3::scoped_range ph{"phase:compute:dynamics"};
    kernel_a(...);
  }
  {
    nvtx3::scoped_range ph{"phase:host:halo_exchange"};
    exchange_halos(...);        // excluded from the window automatically
  }
}
```

Inside `kernel_a`:

```cpp
void kernel_a(...) {
  nvtx3::scoped_range fn{"function:src/kernels.cpp:kernel_a"};
  // launch CUDA kernel(s) ...
}
```

Before **planning from an nsys trace**, every translation target you
propose must have a matching `function:<file>:<function>` range in the
profile window (or add/refine ranges and re-profile first).

## Git Hygiene

Commit NVTX instrumentation separately from GPU translation:

```bash
git commit -m "nvtx: mark problem compute path for profiling"
```

Do not strip all markers until this problem's porting effort is done.
NVTX ranges cost effectively nothing when no profiler is attached, so
they are safe to keep through the porting effort.
