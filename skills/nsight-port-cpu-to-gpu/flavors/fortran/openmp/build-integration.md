# Build Integration — Best Practices (Fortran + OpenMP offload)

General guidance for embedding GPU paths into **existing** build
systems. Adapt to CMake, Make, or scripts — do not assume one layout.

This is **OpenMP target offload**. The enabling flag is `-mp=gpu`
(nvfortran) — **never `-fopenmp`**, which on nvfortran only enables host
multithreading.

The `-mp` and `-gpu` flags below were taken from `nvfortran -help -mp`
and `nvfortran -help -gpu` of NVIDIA HPC SDK 25.7. On another SDK
version, confirm each with the same two commands.

Verified on NVIDIA HPC SDK 25.7 (`nvfortran` 25.7-0, CUDA 12.9) under
WSL 2 with `memory_mode` `separate` and `managed`, in sibling and in
inline translation mode, on a 1-D advection program: the standalone
test passed, the GPU run printed the marker, and the sanitizer command
of Phase 4d (Compute Sanitizer 2025.2.1) ended `ERROR SUMMARY: 0
errors` on the port and reported a planted 64-element overrun. Every
GPU build carried the flags of the Makefile pattern below; the pattern
as written, `nvfortran` on both paths, was run on the sibling ports.
`unified` was not run (programs built with it stop at start-up on that
machine); neither was a gfortran offload build.

## Principles

1. **Dual path** — CPU build unchanged; GPU path behind include guard
   (e.g. `USE_OPENMP`).
2. **Scope offload flags** — apply `-mp=gpu`, `-gpu=…`, `-DUSE_OPENMP`
   only to **project** sources, not vendored/third-party trees.
3. **Same compiler family** — CPU and GPU Fortran should use the same
   vendor (e.g. nvfortran for both) when the project already uses it.
4. **The build system owns compiler choice** — pin compilers in the
   Makefile/CMakeLists with `:=`, and let exactly one environment
   variable (`USE_OPENMP`) select CPU vs GPU.
5. **Per-configuration object trees** — CPU and GPU objects (and `.mod`
   files) go to separate directories, so incremental builds stay correct
   and unconditional cleaning is never needed.
6. **New subdirs** — translated sources live in new `{parent}/openmp/`
   directories; update archive/link rules (globs often miss subdirs).

## Compiler Flags

### nvfortran (recommended)

| Purpose | Flag |
|---------|------|
| OpenMP GPU offload | `-mp=gpu` |
| Target architecture | `-gpu=ccNN` (e.g. `cc80`, `cc90`) |
| Separate memory | `-gpu=ccNN,mem:separate` |
| Managed memory | `-gpu=ccNN,mem:managed` |
| Unified memory | `-gpu=ccNN,mem:unified` |
| Free-format | `-Mfree` |
| Preprocess | `-Mpreprocess` |
| Long lines | `-Mextend` |

**Never** use `-fopenmp` with nvfortran for offload — it enables host
multithreading only.

### gfortran (fallback)

| Purpose | Flag |
|---------|------|
| OpenMP + GPU offload | `-fopenmp -foffload=nvptx-none` |
| Preprocess | `-cpp` |

gfortran offload maturity lags nvfortran for HPC codes; prefer
nvfortran when available. No gfortran offload build was run for this
pack: the test machine's gfortran 13.3 has no nvptx offload compiler
(a `target` region failed to link there with `could not find
accel/nvptx-none/mkoffload`). The `-gpu=mem:` memory modes are
nvfortran options; see [Memory mode](#memory-mode) for a gfortran
port.

## Build notes to capture (`.nsight-ai-port/build_notes.txt`)

- Exact GPU compiler + flags, with `MEMORY_MODE` copied from
  `config.json:memory_mode` (`-gpu=ccNN,mem:<mode>`)
- The include guard symbol (default `USE_OPENMP`)
- How each `{parent}/openmp/` subdir is compiled and archived
- Whether the project uses configure-time `#ifdef` scanning (makedep,
  autotools) that may break on module-level guards
- The **ambient** `FC`/`CC` values inherited from the shell (or "unset"),
  and who owns compiler choice (Makefile `:=` / CMake / wrapper script)
- The CPU and GPU build tree paths — they must differ

## Makefile Patterns

`USE_OPENMP` is the **single** environment switch; the Makefile owns
compiler paths and flags. Pin them with `:=` so a stale ambient `FC`
cannot redirect the build, and give each configuration its own object and
module tree. The precedence table, the per-configuration tree rule, and
the "never clean unconditionally" policy are in
[verification-guide.md](../../../references/verification-guide.md#the-build-system-owns-compiler-choice)
— read them once; they apply to every flavor.

```makefile
# The ONE variable that must come from the environment. `?=` on purpose.
USE_OPENMP ?= 0
# config.json:memory_mode, copied here: separate | managed | unified
MEMORY_MODE := separate

# Owned by the Makefile — `:=`, never `?=`. Same vendor on both paths.
FC     := nvfortran

ifeq ($(USE_OPENMP),1)
  CONFIG := gpu
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
              2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  FFLAGS := -O2 -Mpreprocess -mp=gpu -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE) -DUSE_OPENMP
else
  CONFIG := cpu
  FFLAGS := -O2 -Mpreprocess
endif

# Separate object AND module dirs: stale .mod files are the classic
# reason a Fortran incremental build goes wrong.
OBJDIR := $(NSIGHT_AI_PORT_BUILD_DIR)/$(CONFIG)/obj
MODDIR := $(NSIGHT_AI_PORT_BUILD_DIR)/$(CONFIG)/mod

$(OBJDIR)/%.o: %.f90
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) -module $(MODDIR) -I$(MODDIR) -c $< -o $@
```

- Set the `MEMORY_MODE :=` line to `config.json:memory_mode`. The one
  `FFLAGS` line then carries `mem:<mode>` to every compile and to the
  link (see [Memory mode](#memory-mode) below).
- `-Mpreprocess` (or `-cpp`) stays on **both** paths: the CPU build must
  still process the `#ifdef` at the dispatch site.
- Export variables to sub-makes when the tree uses recursive Make.
- When you must branch on the compiler in use, match with `findstring`
  rather than a brittle exact-match `ifeq ($(FC),…)`:
  ```makefile
  ifneq (,$(findstring nvfortran,$(FC)))
    FFLAGS += -mp=gpu -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  endif
  ```
- After the first build of each configuration, confirm which compiler ran
  and that `-DUSE_OPENMP` reached it (`make -n | grep`). Exit code 0 is
  not proof.

## CMake Patterns

- Use `find_package(OpenMP)` and link `OpenMP::OpenMP_Fortran`, but add
  the **offload** flags explicitly — `find_package` alone enables host
  OpenMP, not device offload:
  ```cmake
  target_compile_options(myproj PRIVATE
    $<$<COMPILE_LANGUAGE:Fortran>:-mp=gpu;-gpu=cc80,mem:separate>)
  target_link_options(myproj PRIVATE -mp=gpu -gpu=cc80,mem:separate)
  target_compile_definitions(myproj PRIVATE USE_OPENMP)
  ```
  with the detected compute capability in place of `80` and
  `config.json:memory_mode` in place of `separate`. The Make pattern
  above was run for this pack; this CMake fragment was not.
- Apply options to **project** targets only, never to imported/vendored
  targets.
- Prefer `cmake --build .` without pinning a single target — agents may
  add test targets.

## Correctness and performance build scripts

- Apply this wiring to **both** build scripts. The performance build may
  differ from the correctness build (e.g. grid size baked in at compile
  time), so keep them as separate files even if identical today.
- Source `.nsight-ai-port/env.sh` for static paths (SDK root, library
  dirs). Compiler *choice* belongs in the Makefile, not in `env.sh`.
- Support `USE_OPENMP=1` (or project guard) as the GPU toggle — this is
  the one switch the environment supplies.
- Use separate build directories per configuration
  (`$NSIGHT_AI_PORT_BUILD_DIR/cpu`, `$NSIGHT_AI_PORT_BUILD_DIR/gpu`); with
  CMake pass them via `-B`, never sharing one binary dir.
- Do not add `make clean`. With separate trees it buys nothing and costs a
  full rebuild every round — see
  [never clean unconditionally](../../../references/verification-guide.md#never-clean-unconditionally).
- Document required env vars, and the **ambient** `FC`/`CC` values you
  found, in `.nsight-ai-port/build_notes.txt`.

## Memory mode

`MEMORY_MODE` in the build file must equal `config.json:memory_mode`.
What the source carries in each mode is the table in
[patterns.md](patterns.md#map-clauses--memory-mode-policy); the flags
are:

| `memory_mode` | `-gpu=` | Source | Run on `nvfortran` 25.7 (WSL 2) |
|---------------|---------|--------|---------------------------------|
| `separate` | `ccNN,mem:separate` | compute directives; `!$omp target data` around the caller's loop | yes |
| `managed` | `ccNN,mem:managed` | compute directives only | yes |
| `unified` | `ccNN,mem:unified` | compute directives only | no: it compiles; on the test machine the program stops at start-up |

- **No source carries `!$omp requires unified_shared_memory`**, in any
  mode: `nvfortran` 25.7 aborts the compile of such a file with
  `NVFORTRAN-F-1277` under `mem:separate`, under `mem:managed` and
  with no `-gpu=mem` option.
- **Write the mode out, also for `separate`.** `-gpu=ccNN` with no
  `mem:` option moved the same data as `-gpu=ccNN,mem:separate` on
  `nvfortran` 25.7; the explicit form keeps the mode visible on every
  compile line.
- **Same flags on every project source of the GPU path, and on the
  link.** In `managed` mode an array is in managed memory only when the
  file that allocates it was compiled with `-gpu=mem:managed`: with the
  main program compiled without the flag, its allocatable array was
  copied to the device and back on every call (`nvfortran` 25.7).
- **`unified`** needs a platform where the GPU reaches every host
  allocation (a coherent platform such as GH200, or HMM). No run backs
  it for this pack: where the platform lacks unified memory, a
  `-gpu=mem:unified` program stops at start-up with `Accelerator Fatal
  Error: The application was compiled with -gpu=unified, but this
  platform does not support Unified Memory.` When that happens, record
  it in `build_notes.txt` and ask the user for another mode.
- **gfortran** has none of these flags, and no gfortran build was run
  for this pack. When the GPU path must be built by gfortran, record
  that in `build_notes.txt` and ask the user before building a
  `managed` or `unified` port with it.

## Verification Hooks

- CPU path: default build + run (existing behavior).
- GPU path: same scripts with guard enabled + standalone tests under
  test dirs created by translate subskill.

## NVTX (Nsys Orchestrator)

- Add NVTX wrapper module to the link line; discover library path
  (see `flavors/fortran/nvtx.md`) — do not hardcode SDK paths.
- NVTX build should work on **CPU** path first (no offload required).

## Anti-Patterns

- Using `-fopenmp` with nvfortran for GPU offload (use `-mp=gpu`).
- Passing `-mp=gpu` / `-gpu=…` to external library builds.
- Renaming all `.f90` → `.F90` project-wide — prefer `-Mpreprocess`
  on CPU flags where `#ifdef` appears in sources (see `translation.md`).
- Mixing memory-mode flags (`mem:managed`) with explicit `map`
  clauses — pick one strategy per `memory_mode`.
- A `!$omp requires unified_shared_memory` line in any file: `nvfortran`
  25.7 builds it only with `-gpu=mem:unified`.
- A `MEMORY_MODE` in the build file that differs from
  `config.json:memory_mode`.
- `?=` for compiler variables, which lets a stale ambient `FC` silently
  take over the build.
- CPU and GPU builds sharing one object/`.mod` tree or one CMake binary
  dir.
- Rebuilding correctness by prefixing a long list of variables on each
  command instead of writing the decision into the build files.
- Reporting a build as successful on exit code alone, without confirming
  the guard reached the compiler.
- Nested wrapper scripts the agent cannot easily debug.
