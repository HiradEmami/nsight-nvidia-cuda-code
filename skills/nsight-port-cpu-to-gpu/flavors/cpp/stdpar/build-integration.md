# Build Integration — C++ standard parallelism

How to add a C++ standard-parallelism GPU path to an **existing** C++
build (C sources in the project keep building beside it).
Wire it **once**, the first time a phase needs a `USE_STDPAR=1` build:
Phase 3 when the round's plan has device utilities, otherwise Phase 4a.
Work through this file from [Build Notes to Capture](#build-notes-to-capture)
to [Correctness and performance scripts](#correctness-and-performance-scripts)
in order; every later function only needs
[Adding a translated function](#adding-a-translated-function).

Every flag below was taken from `nvc++ -help -stdpar`, `nvc++ -help
-gpu`, `nvc++ -help -Minfo` and `nvc++ -help -std` of NVIDIA HPC SDK
25.7. On another SDK version, confirm each with the same four commands.

## Principles

1. **Dual path** — the CPU build keeps the project's own compiler,
   flags and C++ standard; the GPU path sits behind the include guard
   (`USE_STDPAR`).
2. **One switch** — `USE_STDPAR` is the only variable that comes from
   the environment. The Makefile or CMakeLists pins everything else:
   `:=` in Make, see
   [The build system owns compiler choice](../../../references/verification-guide.md#the-build-system-owns-compiler-choice).
3. **`nvc++` builds the whole GPU path** — on the GPU path `nvc++
   -std=c++20 -stdpar=gpu` compiles every project C++ source
   (originals, translated files, tests), `nvc` every C source, and
   `nvc++ -stdpar=gpu` drives the link. Only allocations made in code
   compiled that way are in managed memory
   ([The managed-mode rule](patterns.md#the-managed-mode-rule)).
4. **Managed or unified only** — `MEMORY_MODE` is `managed` or
   `unified`; both patterns stop the build on any other value.
5. **Scope accelerator flags** — `-stdpar=gpu`, `-gpu=...`,
   `-std=c++20` and `-DUSE_STDPAR` reach project sources only, never
   vendored or third-party code. `nvc++` objects link with `g++`-built
   libraries (both use GCC's `libstdc++`), but a buffer such a library
   allocates is not managed: record it in `build_notes.txt` and tell the
   user before wiring.
6. **Per-configuration trees** — CPU objects and binaries go to
   `$NSIGHT_AI_PORT_BUILD_DIR/cpu/`, GPU ones to
   `$NSIGHT_AI_PORT_BUILD_DIR/gpu/`. Never clean unconditionally; see
   [Per-configuration build trees](../../../references/verification-guide.md#per-configuration-build-trees).
7. **New subdirectories** — translated sources live in
   `{parent}/stdpar/`; list them explicitly, since globs such as
   `src/*.cpp` miss them.

## Build Notes to Capture

Record in `.nsight-ai-port/build_notes.txt` before editing the build:

```text
INCLUDE_GUARD: USE_STDPAR (or config.json:include_guard)
GUARD_NAME_FREE: <yes, from the check below>
HOST_STDPAR: <none, or the lines patterns.md "Parallel algorithms already in the source" found>
NVCXX: <command -v nvc++>, version=<first line of nvc++ --version>
CPU_CXX: <the project's compiler, flags and -std, unchanged on the CPU path>
CPU_CC: <the project's C compiler and flags, or "no C sources">
CXX_STD: c++20 on the GPU path (the project's own standard if it is newer)
GPU_CC: <compute_cap from nvidia-smi, dot removed, e.g. 12.0 -> 120>
MEMORY_MODE: <config.json:memory_mode, managed or unified> -> -gpu=cc<GPU_CC>,mem:<mode>
GPU_FLAGS: -std=c++20 -stdpar=gpu -gpu=cc<GPU_CC>,mem:<mode> -Minfo=stdpar -DUSE_STDPAR
GPU_CFLAGS: -gpu=cc<GPU_CC>,mem:<mode> -DUSE_STDPAR
BUILD_SYSTEM: make | cmake; how sources, tests and externals are listed
AMBIENT_CC / AMBIENT_CXX: <values inherited from the shell, or "unset">
BUILD_TREES: $NSIGHT_AI_PORT_BUILD_DIR/cpu, $NSIGHT_AI_PORT_BUILD_DIR/gpu
RUN_BINARY: $NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/<program>
NVTX_INC: <$NSIGHT_AI_PORT_NVTX_INC from env.sh, or "not needed"; see NVTX below>
```

Check that the project does not already use the switch's name:

```bash
grep -rnw --exclude-dir=.git --exclude-dir=.nsight-ai-port USE_STDPAR . | head
```

No output: the name is free. Any output: stop before editing the
build, show the lines to the user and ask for another name for the
macro, for example `USE_GPU_PORT`, and write it to
`config.json:include_guard`. The new name replaces `USE_STDPAR` in the
C++ macro and the build-file variable only: the `#ifdef` guards, the
define (`-DUSE_GPU_PORT`; CMake: `add_compile_definitions(USE_GPU_PORT)`),
the Make variable (`USE_GPU_PORT ?= 0` and both `ifeq ($(USE_GPU_PORT),1)`
lines) or the CMake option (`option(USE_GPU_PORT ...)` and
`if(USE_GPU_PORT)`), and the commands that name it below.

The scripts' switch keeps its name: every guide runs
`USE_STDPAR=1 bash .nsight-ai-port/build_correctness.sh`. Make: the build
script becomes

```bash
#!/usr/bin/env bash
set -e
cd "$NSIGHT_AI_PORT_SOURCE_DIR"
env -u USE_STDPAR make -j USE_GPU_PORT="${USE_STDPAR:-0}"
```

CMake: in the build script below, write `-DUSE_GPU_PORT=ON` in place of
`-DUSE_STDPAR=ON`; its `if` test on `${USE_STDPAR:-0}` stays.

Detect the compute capability; never hardcode it:

```bash
nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d '.'
```

The `-gpu=ccXY` values `nvc++` 25.7 accepts are 35 50 60 61 70 75 80
86 89 90 100 120.

## Make Patterns

Both build patterns put every object and binary under
`$NSIGHT_AI_PORT_BUILD_DIR/cpu` and `/gpu`, outside the source files.
When setup left `NSIGHT_AI_PORT_BUILD_DIR` out of
`.nsight-ai-port/env.sh` or set it to the source directory (an
in-source build), point it at `build/` under the source root before
wiring, from the source root:

```bash
unset NSIGHT_AI_PORT_BUILD_DIR; source .nsight-ai-port/env.sh
if [ -z "$NSIGHT_AI_PORT_BUILD_DIR" ] || [ "$NSIGHT_AI_PORT_BUILD_DIR" = "$NSIGHT_AI_PORT_SOURCE_DIR" ]; then
  sed -i '/NSIGHT_AI_PORT_BUILD_DIR/d' .nsight-ai-port/env.sh
  echo 'export NSIGHT_AI_PORT_BUILD_DIR="$NSIGHT_AI_PORT_SOURCE_DIR/build"' >> .nsight-ai-port/env.sh
fi
source .nsight-ai-port/env.sh && echo "$NSIGHT_AI_PORT_BUILD_DIR"
```

`build/` stays untracked: every commit in this pack stages by path.

This Makefile shape replaces an in-source, single-configuration build.
It is complete for a project with `src/main.cpp` (holding `main()`),
`src/physics/solver.{cpp,hpp}` (holding the target `compute_kernel`),
one translated function and its test. Keep the project's own targets and
variables; change what this shape needs. A target that names the
in-source layout (`clean: rm -f *.o $(EXEC)`, `run: ./$(EXEC)`) is
rewritten for the configuration's tree, as at the end of the shape:
`clean` removes only the tree of the configuration it is called with,
and no build script calls it.

```makefile
# The ONE variable that must come from the environment. `?=` on purpose.
USE_STDPAR ?= 0
# config.json:memory_mode, copied here: managed | unified
MEMORY_MODE := managed

BUILD_ROOT := $(NSIGHT_AI_PORT_BUILD_DIR)
ifeq ($(BUILD_ROOT),)
  $(error NSIGHT_AI_PORT_BUILD_DIR is unset: source .nsight-ai-port/env.sh first)
endif

ifeq ($(USE_STDPAR),1)
  CONFIG   := gpu
  ifeq ($(filter $(MEMORY_MODE),managed unified),)
    $(error MEMORY_MODE=$(MEMORY_MODE): stdpar builds managed or unified only)
  endif
  # nvc++ compiles every C++ source, nvc every C source; nvc++ links.
  CXX      := nvc++
  CC       := nvc
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC   := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
                2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  GPUFLAGS := -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  CXXFLAGS := -O2 -std=c++20 -stdpar=gpu $(GPUFLAGS) -Minfo=stdpar -DUSE_STDPAR
  CFLAGS   := -O2 $(GPUFLAGS) -DUSE_STDPAR
  LDFLAGS  := -stdpar=gpu $(GPUFLAGS)
else
  CONFIG   := cpu
  # The project's own compilers, flags and standard, unchanged.
  CXX      := g++
  CC       := gcc
  CXXFLAGS := -O2 -std=c++17
  CFLAGS   := -O2
  LDFLAGS  :=
endif

OBJDIR := $(BUILD_ROOT)/$(CONFIG)/obj
BINDIR := $(BUILD_ROOT)/$(CONFIG)

# Every project source (.cpp or .c) except the one holding main().
SRCS        := src/physics/solver.cpp
# GPU path only: one entry per {parent}/stdpar/{function}_stdpar.cpp.
STDPAR_SRCS := src/physics/stdpar/compute_kernel_stdpar.cpp
# Every directory a source or a test includes from by file name.
INCLUDES    := -Isrc/physics -Isrc/physics/stdpar -Istdpar/test
# NVTX 3 headers, when the compilers do not find them (see NVTX below).
ifneq ($(NSIGHT_AI_PORT_NVTX_INC),)
  INCLUDES += -I$(NSIGHT_AI_PORT_NVTX_INC)
endif
# Any header change rebuilds every object; so does any Makefile change,
# which is how a new MEMORY_MODE reaches objects already built.
HDRS        := $(wildcard src/*/*.hpp src/*/*.h src/*/stdpar/*.hpp stdpar/test/*.hpp) \
               Makefile

ifeq ($(USE_STDPAR),1)
  SRCS += $(STDPAR_SRCS)
endif
OBJS := $(patsubst %.c,$(OBJDIR)/%.o,$(patsubst %.cpp,$(OBJDIR)/%.o,$(SRCS)))

# Standalone tests: one entry here and one link rule below per test.
TESTS := $(BINDIR)/test_compute_kernel

.PHONY: all
all: $(BINDIR)/myproj $(TESTS)

$(BINDIR)/myproj: $(OBJDIR)/src/main.o $(OBJS)
	$(CXX) $(LDFLAGS) $^ -o $@

$(BINDIR)/test_compute_kernel: \
    $(OBJDIR)/src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.o $(OBJS)
	$(CXX) $(LDFLAGS) $^ -o $@

$(OBJDIR)/%.o: %.cpp $(HDRS)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) $(INCLUDES) -c $< -o $@

$(OBJDIR)/%.o: %.c $(HDRS)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(INCLUDES) -c $< -o $@

# The project's own run and clean targets, rewritten for the trees.
.PHONY: run clean
run: $(BINDIR)/myproj
	$(BINDIR)/myproj
clean:
	rm -rf $(BINDIR)
```

- Wiring the build before any function or utility is translated
  (Phase 3, or 4a)? Leave `STDPAR_SRCS` and `TESTS` empty: their sources
  do not exist yet. Device-utils Step 5 and Phase 4b step 6 add the
  entries.
- A project with no `run` or `clean` target leaves those lines out.
- A project without C sources keeps the `CC` / `CFLAGS` lines and the
  `%.c` rule; they are unused. C sources cannot hold parallel
  algorithms; `nvc` with the same `-gpu=` flags makes their
  allocations managed. A C function called from C++ needs `extern "C"`
  on its declaration in the C++ code.
- The CPU path's `-std=` is the project's own; the GPU path's is
  `-std=c++20`, or the project's own when that is newer.
- Every object depends on the Makefile (in `HDRS`), so every edit to
  the Makefile rebuilds the configuration's tree on its next build.
- `make` (the build script's call) builds the program **and** every
  test, in both configurations. A test built with `USE_STDPAR=0` runs
  the reference only; that build proves the guards are right.
- `GPU_CC := $(shell ...)` yields to `make GPU_CC=120` on the command
  line, for a build host without a GPU.
- Export variables to sub-makes when the tree uses recursive Make.
- If the project already builds with `nvc++`, keep it on the CPU path
  too, without `-stdpar` and `-gpu=`.

### Adding a translated function

For each new `{function}` (Phase 4b), and each new device-utils test
(Phase 3):

1. Append `{parent}/stdpar/{function}_stdpar.cpp` to `STDPAR_SRCS`
   (device-utils headers need no entry).
2. Append `$(BINDIR)/test_{function}` to `TESTS` and add its link rule,
   copying the one above with the test's own object path.
3. Make sure `INCLUDES` has `-I{parent}`, `-I{parent}/stdpar`, and
   `-Istdpar/test` (the comparison harness, at the source root), and
   that `HDRS` matches the new headers.
4. Confirm the original `{source}.cpp` is in `SRCS`: the test links it
   as the reference.

The test binary lands at `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`
on the GPU path and `$NSIGHT_AI_PORT_BUILD_DIR/cpu/test_{function}` on
the CPU path.

## CMake Patterns

CMake fixes the compilers when a binary directory is configured, so the
build script configures the GPU directory with `nvc++` and `nvc` and
passes `config.json:memory_mode` on every configure (see
[Correctness and performance scripts](#correctness-and-performance-scripts));
the CMakeLists checks both. Put this block **before** the first
`add_library` / `add_executable`, and after any line of the project
that sets `CMAKE_CXX_STANDARD`, so its settings reach every target:

```cmake
option(USE_STDPAR "Build the C++ standard parallelism GPU path" OFF)
# Set by the build script from config.json on every configure. A value
# given once is cached in the binary directory and wins over this default.
set(MEMORY_MODE "managed" CACHE STRING "config.json:memory_mode")

if(USE_STDPAR)
  if(NOT CMAKE_CXX_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_STDPAR=ON needs nvc++: configure with -DCMAKE_CXX_COMPILER=nvc++")
  endif()
  if(CMAKE_C_COMPILER_LOADED AND NOT CMAKE_C_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_STDPAR=ON needs nvc for C: configure with -DCMAKE_C_COMPILER=nvc")
  endif()
  if(NOT MEMORY_MODE MATCHES "^(managed|unified)$")
    message(FATAL_ERROR "MEMORY_MODE=${MEMORY_MODE}: stdpar builds managed or unified only")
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
  if(NOT CMAKE_CXX_STANDARD OR CMAKE_CXX_STANDARD LESS 20)
    set(CMAKE_CXX_STANDARD 20)
  endif()
  set(GPU_FLAGS -gpu=cc${GPU_CC},mem:${MEMORY_MODE})
  add_compile_definitions(USE_STDPAR)         # so #ifdef USE_STDPAR works
  add_compile_options(${GPU_FLAGS} "$<$<COMPILE_LANGUAGE:CXX>:-stdpar=gpu;-Minfo=stdpar>")
  add_link_options(-stdpar=gpu ${GPU_FLAGS})
endif()
# NVTX 3 headers, when the compilers do not find them (see NVTX below).
if(DEFINED ENV{NSIGHT_AI_PORT_NVTX_INC})
  include_directories($ENV{NSIGHT_AI_PORT_NVTX_INC})
endif()
```

Then, after the targets exist, add the translated sources and tests:

```cmake
if(USE_STDPAR)
  target_sources(solver_lib PRIVATE src/physics/stdpar/compute_kernel_stdpar.cpp)
endif()
add_executable(test_compute_kernel
  src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.cpp)
target_include_directories(test_compute_kernel PRIVATE
  src/physics src/physics/stdpar stdpar/test)
target_link_libraries(test_compute_kernel PRIVATE solver_lib)
```

- The CMake option `-DUSE_STDPAR=ON` does not define the C++ macro by
  itself; `add_compile_definitions(USE_STDPAR)` does.
- A project with C sources names C in `project(... C CXX)`; the C check
  above then requires `nvc` on the GPU path, and C files get the
  `-gpu=` flags without `-stdpar`. Without C sources it never fires.
- The executables are linked by `nvc++` (CMake links a target that has
  any C++ source with the C++ compiler), which is what `-stdpar=gpu`
  in the link options needs.
- Changing the compile options (a new `MEMORY_MODE`) makes CMake
  rebuild every object of that binary directory on the next build.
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
  make -j USE_STDPAR="${USE_STDPAR:-0}"
  ```
- **CMake:** one binary directory per configuration; the GPU one is
  configured with `nvc++` and `nvc`, and gets `config.json:memory_mode`
  on every run, so the cached value always matches the config:
  ```bash
  #!/usr/bin/env bash
  set -e
  if [ "${USE_STDPAR:-0}" = "1" ]; then
    MEMORY_MODE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["memory_mode"])' \
      "$NSIGHT_AI_PORT_SOURCE_DIR/.nsight-ai-port/config.json")
    CONFIG=gpu
    DEFINES="-DUSE_STDPAR=ON -DCMAKE_CXX_COMPILER=nvc++ -DCMAKE_C_COMPILER=nvc -DMEMORY_MODE=$MEMORY_MODE"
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
  if [ "${USE_STDPAR:-0}" = "1" ]; then CONFIG=gpu; else CONFIG=cpu; fi
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" > run_stdout.txt
  ```
  with the project's program name and arguments in place of `myproj`.
- Commit the build-file and script change on its own
  (`git add -- Makefile .nsight-ai-port`), after the CPU build and run
  pass with it.
- Do not add `make clean`. Do not put `USE_STDPAR`, `-stdpar=gpu` or
  `-gpu=...` in `env.sh`; it holds static paths only.
- Do not add `-gpu=fastmath` to a verification build.

## Verify the build did what you asked

After the first build of each configuration, confirm it rather than
trusting exit code 0:

```bash
# Which compilers would run on the GPU path? Expect nvc++ (and nvc with C sources) only.
make -n -B USE_STDPAR=1 2>&1 | awk '$1 ~ /^(nvc\+\+|nvc|g\+\+|gcc|c\+\+|cc|clang\+\+|clang)$/ {print $1}' | sort | uniq -c
# Did the guard and the stdpar flag reach every C++ compile?
make -n -B USE_STDPAR=1 2>&1 | grep -c -- -DUSE_STDPAR      # expect > 0
make -n -B USE_STDPAR=1 2>&1 | grep '^nvc++ ' | grep -vc -- '-stdpar=gpu'   # expect 0

# Did objects land in the configuration's tree?
find "$NSIGHT_AI_PORT_BUILD_DIR" -name '*.o' -newermt '-5 minutes' | head
```

`make -n -B` only prints the commands; it rebuilds nothing. That the
GPU code runs is Phase 4d's launch count, never this check.

## Memory modes

`MEMORY_MODE` (Make: the Makefile line; CMake: the build script reads
it from `config.json`) must equal `config.json:memory_mode`.

| `memory_mode` | `-gpu=` | Code (see [patterns.md](patterns.md)) | Verified (HPC SDK 25.7, WSL 2) |
|---------------|---------|-----------------------|----------|
| `managed` | `ccNN,mem:managed` | heap data in `-stdpar` units | yes (stub: hand port only) |
| `unified` | `ccNN,mem:unified` | the same | no: on WSL 2 the binary builds, then stops at start-up |
| `separate` | never written | not available for stdpar | the build patterns stop with an error |

- `managed` covers allocations made in code compiled `nvc++
  -stdpar=gpu -gpu=mem:managed` or `nvc -gpu=mem:managed`. A buffer
  from a `g++`-built library is ordinary host memory, and a lambda that
  touches it crashes the program. Allocate such a buffer in project
  code, or record it in `build_notes.txt` and tell the user.
- `unified` needs HMM or a coherent platform (Grace Hopper). Where the
  platform lacks it, every `-gpu=mem:unified` binary stops at start-up
  with `Accelerator Fatal Error: The application was compiled with
  -gpu=unified, but this platform does not support Unified Memory.`
  Record that in `build_notes.txt` and switch to `managed` with the
  user's approval, by [Changing the memory mode](#changing-the-memory-mode).
- `managed` is fast only where `nvaccelinfo` reports `Concurrent
  Managed Memory: Yes`. With `No`, as on the WSL 2 test machine, every
  parallel algorithm call costs milliseconds (about 3.5 ms per call
  there: 114 to 122 s for 32768 timesteps of a 1-D advection kernel
  against 3.3 s on the CPU); see
  [Calls inside a loop](patterns.md#calls-inside-a-loop--host-statements-between-calls)
  for what to do, record and tell the user.

### Changing the memory mode

To move a port, under way or finished, between `managed` and
`unified`, with the user's approval (no other mode exists for this
pack; a port that needs `separate` moves to another target, which is a
new port the user starts):

1. Set `config.json:memory_mode` to the new mode.
2. Make: set the Makefile's `MEMORY_MODE :=` line to it. CMake: nothing;
   the build script reads `config.json`.
3. Update the `MEMORY_MODE`, `GPU_FLAGS` and `GPU_CFLAGS` lines of
   `build_notes.txt`.
4. The translated code stays as it is: both modes take the same code.
   A caller loop follows
   [Calls inside a loop](patterns.md#calls-inside-a-loop--host-statements-between-calls)
   again, platform check included: a `residency-deferred:` line it no
   longer needs is removed from `progress.json:notes`.
5. Build the GPU tree and confirm that every object was rebuilt for the
   new mode. Make: before the build, `make -n USE_STDPAR=1` must list a
   compile line, with `mem:<new mode>`, for every source. CMake: the
   build's output must show a `Building C object` or `Building CXX
   object` line for every source.
6. For every function with `phases.accelerate: true`, re-run Phase 4d's
   verify and Phase 4e's dual-path verification.
7. Append `memory-mode: <old> -> <new>` to `progress.json:notes`, then
   commit the config, the build file and the port state by path
   (`git add -- .nsight-ai-port Makefile`, naming `CMakeLists.txt` for
   CMake, and the caller's file when step 4 changed it) with
   `git commit -m "memory mode: <old> -> <new>"`.
8. Set `progress.json:last_working_commit` to that commit's SHA, as
   after a Phase 4e commit. Every `status` field (top level, problems,
   functions) and every `phases` flag stays as it is. Phase 5 is not
   re-run as part of the change: on a port under way, the round's own
   Phase 5 measures the new mode; on a finished port, build and time
   one GPU run of each problem's performance pair (single mode:
   `USE_STDPAR=1 bash .nsight-ai-port/build_performance.sh`, then
   `time USE_STDPAR=1 bash .nsight-ai-port/run_performance.sh`), append
   `memory-mode: <new>: <problem id>: performance run <seconds> s` to
   `progress.json:notes`, and report it to the user. Profiling the new
   mode is a new run of the skill, which only the user starts.

## Compute Sanitizer attribution

For `file:line` in a `compute-sanitizer` report, add `-gpu=lineinfo`
to `GPUFLAGS` (`[no]lineinfo  Generate GPU line information`). The
`compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md` covers the HPC-compiler toolchains in more
detail.

## NVTX / Profiling (Nsys Orchestrator)

- NVTX ranges and the include directory of the header-only NVTX 3 API
  are set up in Round 0 by `flavors/cpp/nvtx.md`, which records the
  directory as `NSIGHT_AI_PORT_NVTX_INC` in `.nsight-ai-port/env.sh`.
  The Make and CMake patterns above add `-I$NSIGHT_AI_PORT_NVTX_INC` on
  both paths when it is set; copy that line into `build_notes.txt`
  (`NVTX_INC:`).
- A translated function carries its original's `function:` range; see
  Phase 4c in [translation.md](translation.md).

## Anti-Patterns

- Compiling `{parent}/stdpar/*.cpp` with anything other than `nvc++
  -stdpar=gpu`: `g++`, `nvc++` without the flag and `nvc++
  -stdpar=multicore` all build a "GPU" function that runs on the host
  and passes its test.
- Linking the GPU path with `g++`, or with `nvc++` without
  `-stdpar=gpu`.
- Any project source built by `g++` or `gcc` on the GPU path: its
  allocations are not managed, and a lambda that touches them crashes.
- `-gpu=mem:separate` with `-stdpar=gpu`: it builds, then crashes at
  the first algorithm call.
- `-stdpar=gpu`, `-gpu=...` or `-DUSE_STDPAR` on external library builds.
- Hardcoding `-gpu=cc80` (or any `ccNN`) instead of detecting it.
- Defining the CMake option `USE_STDPAR=ON` without
  `add_compile_definitions(USE_STDPAR)`.
- CPU and GPU builds sharing one object tree or one CMake binary dir.
- `?=` for compiler variables; `make -e`; `make clean` in a build
  script.
- Reporting a build as successful on exit code alone, without the
  checks above.
