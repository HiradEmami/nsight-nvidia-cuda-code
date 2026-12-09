# Build Integration — C/C++ + OpenACC

How to add an OpenACC GPU path to an **existing** C or C++ build.
Wire it **once**, the first time a phase needs a `USE_OPENACC=1` build:
Phase 3 when the round's plan has device utilities, otherwise Phase 4a.
Work through this file from [Build Notes to Capture](#build-notes-to-capture)
to [Correctness and performance scripts](#correctness-and-performance-scripts)
in order; every later function only needs
[Adding a translated function](#adding-a-translated-function).

Every flag below was taken from `nvc++ -help -acc` and `nvc++ -help -gpu`
of NVIDIA HPC SDK 25.7 and built on it. On another SDK version, confirm
each with the same two commands.

## Principles

1. **Dual path** — the CPU build keeps the project's own compiler and
   flags; the GPU path sits behind the include guard (`USE_OPENACC`).
2. **One switch** — `USE_OPENACC` is the only variable that comes from
   the environment. The Makefile or CMakeLists pins everything else:
   `:=` in Make, see
   [The build system owns compiler choice](../../../references/verification-guide.md#the-build-system-owns-compiler-choice).
3. **`nvc++` builds the whole GPU path** — on the GPU path `nvc++`
   compiles every project source (originals, translated files, tests)
   and drives the link. `-gpu=mem:managed` places only allocations made
   in code `nvc++` compiled in managed memory, and the OpenACC runtime is
   linked only by an `nvc++ -acc=gpu` link. C sources use `nvc` with the
   same flags.
4. **Scope accelerator flags** — `-acc=gpu`, `-gpu=...` and
   `-DUSE_OPENACC` reach project sources only, never vendored or
   third-party code. `nvc++` objects link with `g++`-built libraries
   (both use GCC's `libstdc++`), so those stay as they are.
5. **Per-configuration trees** — CPU objects and binaries go to
   `$NSIGHT_AI_PORT_BUILD_DIR/cpu/`, GPU ones to
   `$NSIGHT_AI_PORT_BUILD_DIR/gpu/`. Never clean unconditionally; see
   [Per-configuration build trees](../../../references/verification-guide.md#per-configuration-build-trees).
6. **New subdirectories** — translated sources live in
   `{parent}/openacc/`; list them explicitly, since globs such as
   `src/*.cpp` miss them.

## Build Notes to Capture

Record in `.nsight-ai-port/build_notes.txt` before editing the build:

```text
INCLUDE_GUARD: USE_OPENACC (or config.json:include_guard)
NVCXX: <command -v nvc++>, version=<first line of nvc++ --version>
CPU_CXX: <the project's compiler and flags, unchanged on the CPU path>
CXX_STD: c++17
GPU_CC: <compute_cap from nvidia-smi, dot removed, e.g. 12.0 -> 120>
MEMORY_MODE: <config.json:memory_mode> -> -gpu=cc<GPU_CC>,mem:<mode>
GPU_FLAGS: -acc=gpu -gpu=cc<GPU_CC>,mem:<mode> -Minfo=accel -DUSE_OPENACC
BUILD_SYSTEM: make | cmake; how sources, tests and externals are listed
AMBIENT_CC / AMBIENT_CXX: <values inherited from the shell, or "unset">
BUILD_TREES: $NSIGHT_AI_PORT_BUILD_DIR/cpu, $NSIGHT_AI_PORT_BUILD_DIR/gpu
RUN_BINARY: $NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/<program>
```

Detect the compute capability; never hardcode it:

```bash
nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d '.'
```

The `-gpu=ccXY` values `nvc++` 25.7 accepts are 35 50 60 61 70 75 80
86 89 90 100 120.

## Make Patterns

This Makefile shape replaces an in-source, single-configuration build.
It is complete for a project with `src/main.cpp` (holding `main()`),
`src/physics/solver.{cpp,hpp}` (holding the target `compute_kernel`),
one translated function and its test. Keep the project's own targets and
variables; change what this shape needs:

```makefile
# The ONE variable that must come from the environment. `?=` on purpose.
USE_OPENACC ?= 0
# config.json:memory_mode, copied here: separate | managed | unified
MEMORY_MODE := separate

BUILD_ROOT := $(NSIGHT_AI_PORT_BUILD_DIR)
ifeq ($(BUILD_ROOT),)
  $(error NSIGHT_AI_PORT_BUILD_DIR is unset: source .nsight-ai-port/env.sh first)
endif

ifeq ($(USE_OPENACC),1)
  CONFIG   := gpu
  # nvc++ compiles every project source and drives the link on the GPU path.
  CXX      := nvc++
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC   := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
                2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  ACCFLAGS := -acc=gpu -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  CXXFLAGS := -O2 -std=c++17 $(ACCFLAGS) -Minfo=accel -DUSE_OPENACC
  LDFLAGS  := $(ACCFLAGS)
else
  CONFIG   := cpu
  # The project's own compiler and flags, unchanged.
  CXX      := g++
  CXXFLAGS := -O2 -std=c++17
  LDFLAGS  :=
endif

OBJDIR := $(BUILD_ROOT)/$(CONFIG)/obj
BINDIR := $(BUILD_ROOT)/$(CONFIG)

# Every project source except the one holding main().
SRCS     := src/physics/solver.cpp
# GPU path only: one entry per {parent}/openacc/{function}_openacc.cpp.
ACC_SRCS := src/physics/openacc/compute_kernel_openacc.cpp
# Every directory a source or a test includes from by file name.
INCLUDES := -Isrc/physics -Isrc/physics/openacc -Iopenacc/test
# Any header change rebuilds every object.
HDRS     := $(wildcard src/*/*.hpp src/*/openacc/*.hpp openacc/test/*.hpp)

ifeq ($(USE_OPENACC),1)
  SRCS += $(ACC_SRCS)
endif
OBJS := $(patsubst %.cpp,$(OBJDIR)/%.o,$(SRCS))

# Standalone tests: one entry here and one link rule below per test.
TESTS := $(BINDIR)/test_compute_kernel

.PHONY: all
all: $(BINDIR)/myproj $(TESTS)

$(BINDIR)/myproj: $(OBJDIR)/src/main.o $(OBJS)
	$(CXX) $(LDFLAGS) $^ -o $@

$(BINDIR)/test_compute_kernel: \
    $(OBJDIR)/src/physics/openacc/test/test_compute_kernel/test_compute_kernel.o $(OBJS)
	$(CXX) $(LDFLAGS) $^ -o $@

$(OBJDIR)/%.o: %.cpp $(HDRS)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) $(INCLUDES) -c $< -o $@
```

- Wiring the build before any function is translated (Phase 3)? Leave
  `ACC_SRCS` empty and put only the device-utils test in `TESTS`;
  every later function adds its own entries.
- `make` (the build script's call) builds the program **and** every
  test, in both configurations. A test built with `USE_OPENACC=0` runs
  the reference only; that build proves the guards are right.
- `GPU_CC := $(shell ...)` yields to `make GPU_CC=120` on the command
  line, for a build host without a GPU.
- Export variables to sub-makes when the tree uses recursive Make.
- If the project already builds with `nvc++`, keep it on both paths;
  the CPU path then simply omits `ACCFLAGS` and `-DUSE_OPENACC`.

### Adding a translated function

For each new `{function}` (Phase 4b), and each new device-utils test
(Phase 3):

1. Append `{parent}/openacc/{function}_openacc.cpp` to `ACC_SRCS`
   (device-utils headers need no entry).
2. Append `$(BINDIR)/test_{function}` to `TESTS` and add its link rule,
   copying the one above with the test's own object path.
3. Make sure `INCLUDES` has `-I{parent}`, `-I{parent}/openacc`, and
   `-Iopenacc/test` (the comparison harness, at the source root), and
   that `HDRS` matches the new headers.
4. Confirm the original `{source}.cpp` is in `SRCS`: the test links it
   as the reference.

The test binary lands at `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`
on the GPU path and `$NSIGHT_AI_PORT_BUILD_DIR/cpu/test_{function}` on
the CPU path.

## CMake Patterns

CMake fixes the compiler when a binary directory is configured, so the
build script configures the GPU directory with `nvc++` (see
[Correctness and performance scripts](#correctness-and-performance-scripts))
and the CMakeLists checks it. Put this block **before** the first
`add_library` / `add_executable`, so its options reach every target:

```cmake
option(USE_OPENACC "Build the OpenACC GPU path" OFF)
set(MEMORY_MODE "separate" CACHE STRING "config.json:memory_mode")

if(USE_OPENACC)
  if(NOT CMAKE_CXX_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_OPENACC=ON needs nvc++: configure with -DCMAKE_CXX_COMPILER=nvc++")
  endif()
  if(NOT GPU_CC)
    execute_process(COMMAND nvidia-smi --query-gpu=compute_cap --format=csv,noheader
                    OUTPUT_VARIABLE GPU_CC OUTPUT_STRIP_TRAILING_WHITESPACE)
    string(REGEX REPLACE "\n.*" "" GPU_CC "${GPU_CC}")
    string(REPLACE "." "" GPU_CC "${GPU_CC}")
  endif()
  if(NOT GPU_CC)
    message(FATAL_ERROR "Could not detect compute capability; pass -DGPU_CC=NN")
  endif()
  set(ACC_FLAGS -acc=gpu -gpu=cc${GPU_CC},mem:${MEMORY_MODE})
  add_compile_definitions(USE_OPENACC)        # so #ifdef USE_OPENACC works
  add_compile_options(${ACC_FLAGS} -Minfo=accel)
  add_link_options(${ACC_FLAGS})
endif()
```

Then, after the targets exist, add the translated sources and tests:

```cmake
if(USE_OPENACC)
  target_sources(solver_lib PRIVATE src/physics/openacc/compute_kernel_openacc.cpp)
endif()
add_executable(test_compute_kernel
  src/physics/openacc/test/test_compute_kernel/test_compute_kernel.cpp)
target_include_directories(test_compute_kernel PRIVATE
  src/physics src/physics/openacc openacc/test)
target_link_libraries(test_compute_kernel PRIVATE solver_lib)
```

- The CMake option `-DUSE_OPENACC=ON` does not define the C++ macro by
  itself; `add_compile_definitions(USE_OPENACC)` does.
- For an external library built in the same tree, add the options to
  the project's targets with `target_compile_options` instead of
  `add_compile_options`, so the library gets none.
- The test binary lands in the configuration's binary directory:
  `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}` with the script below.

## Correctness and performance scripts

Apply the wiring to **both** build scripts and **every** run script.

- **Make:** the build script forwards the one switch:
  ```bash
  #!/usr/bin/env bash
  set -e
  cd "$NSIGHT_AI_PORT_SOURCE_DIR"
  make -j USE_OPENACC="${USE_OPENACC:-0}"
  ```
- **CMake:** one binary directory per configuration; the GPU one is
  configured with `nvc++`:
  ```bash
  #!/usr/bin/env bash
  set -e
  if [ "${USE_OPENACC:-0}" = "1" ]; then
    CONFIG=gpu; DEFINES="-DUSE_OPENACC=ON -DCMAKE_CXX_COMPILER=nvc++"
  else
    CONFIG=cpu; DEFINES=""
  fi
  cmake -S "$NSIGHT_AI_PORT_SOURCE_DIR" -B "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" $DEFINES
  cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" -j
  ```
- **Run scripts** run the binary of the configuration that was built.
  When the build moves out of the source tree, change the program
  invocation in `run_correctness.sh` and every `run_performance*.sh`
  to:
  ```bash
  if [ "${USE_OPENACC:-0}" = "1" ]; then CONFIG=gpu; else CONFIG=cpu; fi
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" > run_stdout.txt
  ```
  with the project's program name and arguments in place of `myproj`.
- Commit the build-file and script change on its own
  (`git add -- Makefile .nsight-ai-port`), after the CPU build and run
  pass with it.
- Do not add `make clean`. Do not put `USE_OPENACC`, `-acc` or
  `-gpu=...` in `env.sh`; it holds static paths only.
- Do not add `-gpu=fastmath` to a verification build.

## Verify the build did what you asked

After the first build of each configuration, confirm it rather than
trusting exit code 0:

```bash
# Which compiler ran, and did the guard reach it? (GPU path)
make -n USE_OPENACC=1 2>&1 | grep -E 'nvc\+\+|g\+\+' | head
make -n USE_OPENACC=1 2>&1 | grep -c -- -DUSE_OPENACC     # expect > 0

# Did objects land in the configuration's tree?
find "$NSIGHT_AI_PORT_BUILD_DIR" -name '*.o' -newermt '-5 minutes' | head

# Is the GPU code really in the binary? Prints kernel launches.
NVCOMPILER_ACC_NOTIFY=1 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" | head
```

`make -n` prints commands only for out-of-date targets; on a tree that
is already built, add `-B` (`make -n -B USE_OPENACC=1`), which only
prints and rebuilds nothing.

## Memory modes

`MEMORY_MODE` (Make) or `-DMEMORY_MODE=` (CMake) copies
`config.json:memory_mode`; the two must match.

| `memory_mode` | `-gpu=` | Directives (see [patterns.md](patterns.md)) | Verified on HPC SDK 25.7, WSL 2 |
|---------------|---------|-----------------------|----------|
| `separate` | `ccNN,mem:separate` | shaped data clauses | yes |
| `managed` | `ccNN,mem:managed` | compute only | yes |
| `unified` | `ccNN,mem:unified` | compute only | no: the binary builds, then stops at start-up |

- `managed` covers allocations made in code `nvc++` compiled with
  `-gpu=mem:managed`. A buffer from a `g++`-built library is copied in
  and out on every call instead; `NVCOMPILER_ACC_NOTIFY=2` shows those
  copies as `upload` / `download` lines.
- `unified` needs HMM or a coherent platform (Grace Hopper). Where the
  platform lacks it, every `-gpu=mem:unified` binary stops at start-up
  with `Accelerator Fatal Error: The application was compiled with
  -gpu=unified, but this platform does not support Unified Memory.`
  Record that in `build_notes.txt` and switch to `managed` with the
  user's approval.

## Compute Sanitizer attribution

For `file:line` in a `compute-sanitizer` report, add `-gpu=lineinfo`
to `ACCFLAGS` (`[no]lineinfo  Generate GPU line information`). The
`compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md` covers the HPC-compiler toolchains in more
detail.

## NVTX / Profiling (Nsys Orchestrator)

- Add NVTX ranges around the problem compute path (see
  `flavors/cpp/nvtx.md`); the header-only NVTX 3 API builds on both
  paths. Discover library paths; do not hardcode SDK paths.
- The NVTX build should work on the CPU path first.

## Anti-Patterns

- Compiling `{parent}/openacc/*.cpp` with a compiler other than
  `nvc++ -acc=gpu`: `g++` ignores `#pragma acc` and builds a CPU-only
  "GPU" function.
- Linking the GPU path with `g++`: the OpenACC runtime is missing.
- `managed` mode with the caller's sources built by `g++`: correct
  results, a copy per call.
- `-acc`, `-gpu=...` or `-DUSE_OPENACC` on external library builds.
- Hardcoding `-gpu=cc80` (or any `ccNN`) instead of detecting it.
- Defining the CMake option `USE_OPENACC=ON` without
  `add_compile_definitions(USE_OPENACC)`.
- CPU and GPU builds sharing one object tree or one CMake binary dir.
- `?=` for compiler variables; `make -e`; `make clean` in a build
  script.
- Reporting a build as successful on exit code alone, without the
  checks above.
