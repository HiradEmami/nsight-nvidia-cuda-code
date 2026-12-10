# Build Integration — C/C++ + OpenMP offload

How to add an OpenMP target-offload GPU path to an **existing** C or
C++ build.
Wire it **once**, the first time a phase needs a `USE_OPENMP=1` build:
Phase 3 when the round's plan has device utilities, otherwise Phase 4a.
Work through this file from [Build Notes to Capture](#build-notes-to-capture)
to [Correctness and performance scripts](#correctness-and-performance-scripts)
in order; every later function only needs
[Adding a translated function](#adding-a-translated-function).

Every flag below was taken from `nvc++ -help -mp`, `nvc++ -help -gpu`
and `nvc++ -help -Minfo`
of NVIDIA HPC SDK 25.7. On another SDK version, confirm each with the
same three commands.

Verified on NVIDIA HPC SDK 25.7 (nvc++ 25.7, CUDA 12.9) under WSL 2
with `memory_mode` `separate` and `managed`; `unified` not verified;
the sanitizer command of [Phase 4d](translation.md#phase-4d-verify-numerical-correctness) (Compute Sanitizer 2025.2.1) on the standalone
test ended `ERROR SUMMARY: 0 errors` in `separate` and in `managed`.
C sources (`source_dialect: c`), on the same SDK and host, in the
pack author's port of a C program only: in `separate`, the
standalone test, the marker and the sanitizer command
(`ERROR SUMMARY: 0 errors`); in `managed`, the standalone test and
the sanitizer command.

## Principles

1. **Dual path** — the CPU build keeps the project's own compiler and
   flags; the GPU path sits behind the include guard (`USE_OPENMP`).
2. **One switch** — `USE_OPENMP` is the only variable that comes from
   the environment. The Makefile or CMakeLists pins everything else:
   `:=` in Make, see
   [The build system owns compiler choice](../../../references/verification-guide.md#the-build-system-owns-compiler-choice).
3. **`nvc++` builds the whole GPU path** — on the GPU path `nvc++`
   compiles every project source (originals, translated files, tests)
   and drives the link. `-gpu=mem:managed` places only allocations made
   in code `nvc++` compiled in managed memory, and the OpenMP offload
   runtime is linked only by an `nvc++ -mp=gpu` link. C sources are compiled by
   `nvc` with the same flags; the patterns below wire both languages.
4. **Scope accelerator flags** — `-mp=gpu`, `-gpu=...` and
   `-DUSE_OPENMP` reach project sources only, never vendored or
   third-party code. `nvc++` objects link with `g++`-built libraries
   (both use GCC's `libstdc++`), so those stay as they are. A `g++`
   library built with `-fopenmp` brings GCC's OpenMP runtime (`libgomp`)
   beside `nvc++`'s; that mix was not verified with this pack: record it
   in `build_notes.txt` and tell the user before wiring.
5. **Per-configuration trees** — CPU objects and binaries go to
   `$NSIGHT_AI_PORT_BUILD_DIR/cpu/`, GPU ones to
   `$NSIGHT_AI_PORT_BUILD_DIR/gpu/`. Never clean unconditionally; see
   [Per-configuration build trees](../../../references/verification-guide.md#per-configuration-build-trees).
6. **New subdirectories** — translated sources live in
   `{parent}/openmp/`; list them explicitly, since globs such as
   `src/*.cpp` miss them.

## Build Notes to Capture

Record in `.nsight-ai-port/build_notes.txt` before editing the build:

```text
INCLUDE_GUARD: USE_OPENMP (or config.json:include_guard)
GUARD_NAME_FREE: <yes, from the check below>
NVCXX: <command -v nvc++>, version=<first line of nvc++ --version>
CPU_CXX: <the project's compiler and flags, unchanged on the CPU path>
CPU_CC: <the project's C compiler and flags, or "no C sources">
HOST_OPENMP: <the project's own OpenMP flag (-fopenmp, -mp), or "none">; CPU path keeps it, GPU path replaces it with -mp=gpu
CXX_STD: c++17
GPU_CC: <compute_cap from nvidia-smi, dot removed, e.g. 12.0 -> 120>
MEMORY_MODE: <config.json:memory_mode> -> -gpu=cc<GPU_CC>,mem:<mode>
GPU_FLAGS: -mp=gpu -gpu=cc<GPU_CC>,mem:<mode> -Minfo=mp -DUSE_OPENMP
BUILD_SYSTEM: make | cmake; how sources, tests and externals are listed
AMBIENT_CC / AMBIENT_CXX: <values inherited from the shell, or "unset">
BUILD_TREES: $NSIGHT_AI_PORT_BUILD_DIR/cpu, $NSIGHT_AI_PORT_BUILD_DIR/gpu
RUN_BINARY: $NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/<program>
NVTX_INC: <$NSIGHT_AI_PORT_NVTX_INC from env.sh, or "not needed"; see NVTX below>
```

Check that the project does not already use the switch's name; many
codes have their own `USE_OPENMP` for host threads:

```bash
grep -rnw --exclude-dir=.git --exclude-dir=.nsight-ai-port USE_OPENMP . | head
```

No output: the name is free. Any output: stop before editing the
build, show the lines to the user and ask for another name for the
macro, for example `USE_GPU_PORT`, and write it to
`config.json:include_guard`. The new name replaces `USE_OPENMP` in the
C/C++ macro and the build-file variable only:

- the `#ifdef` guards at call sites and in tests, and the define
  (`-DUSE_GPU_PORT`; CMake: `add_compile_definitions(USE_GPU_PORT)`);
- the Make variable (`USE_GPU_PORT ?= 0`, both `ifeq ($(USE_GPU_PORT),1)`
  lines) or the CMake option (`option(USE_GPU_PORT ...)`,
  `if(USE_GPU_PORT)`), and the commands that name it:
  `make -n USE_GPU_PORT=1` and `grep -c -- -DUSE_GPU_PORT` below.

The scripts' switch keeps its name. Every guide runs
`USE_OPENMP=1 bash .nsight-ai-port/build_correctness.sh` and the same
for the run scripts, so the run script pattern below stays as written,
and the build script maps `USE_OPENMP` to the new name. Make, in place
of the build script below (`env -u` keeps the shell's `USE_OPENMP` away
from the project's own variable):

```bash
#!/usr/bin/env bash
set -e
cd "$NSIGHT_AI_PORT_SOURCE_DIR"
env -u USE_OPENMP make -j USE_GPU_PORT="${USE_OPENMP:-0}"
```

CMake: in the build script below, write `-DUSE_GPU_PORT=ON` in place of
`-DUSE_OPENMP=ON`; its `if` test on `${USE_OPENMP:-0}` stays. The
project's own `USE_OPENMP` then keeps its default in both builds.

Detect the compute capability; never hardcode it:

```bash
nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d '.'
```

The `-gpu=ccXY` values `nvc++` 25.7 accepts are 35 50 60 61 70 75 80
86 89 90 100 120.

## Make Patterns

Before you replace an in-source Makefile, remove what the old build
left in the source tree: from the source root, run the old Makefile's
own clean target once (`make clean`), then list what is left:

```bash
git status --short --ignored | grep -v '^ M'
```

An old binary or object file still listed (`?? myproj`, `!! main.o`)
is deleted with `rm -f <name>`; anything else listed stays. A project
with no clean target goes straight to the listing. The new `clean`
target below no longer knows the in-source names.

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
USE_OPENMP ?= 0
# config.json:memory_mode, copied here: separate | managed | unified
MEMORY_MODE := separate

BUILD_ROOT := $(NSIGHT_AI_PORT_BUILD_DIR)
ifeq ($(BUILD_ROOT),)
  $(error NSIGHT_AI_PORT_BUILD_DIR is unset: source .nsight-ai-port/env.sh first)
endif

ifeq ($(USE_OPENMP),1)
  CONFIG   := gpu
  # nvc++ / nvc compile every project source; nvc++ drives the link.
  # -mp=gpu replaces the project's own -fopenmp / -mp on this path.
  CXX      := nvc++
  CC       := nvc
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC   := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
                2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  OMPFLAGS := -mp=gpu -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  CXXFLAGS := -O2 -std=c++17 $(OMPFLAGS) -Minfo=mp -DUSE_OPENMP
  CFLAGS   := -O2 $(OMPFLAGS) -Minfo=mp -DUSE_OPENMP
  LDFLAGS  := $(OMPFLAGS)
else
  CONFIG   := cpu
  # The project's own compilers and flags, unchanged (its -fopenmp too).
  CXX      := g++
  CC       := gcc
  CXXFLAGS := -O2 -std=c++17
  CFLAGS   := -O2
  LDFLAGS  :=
endif

OBJDIR := $(BUILD_ROOT)/$(CONFIG)/obj
BINDIR := $(BUILD_ROOT)/$(CONFIG)

# Every project source (.cpp or .c) except the one holding main().
SRCS     := src/physics/solver.cpp
# GPU path only: one entry per {parent}/openmp/{function}_openmp.cpp.
OMP_SRCS := src/physics/openmp/compute_kernel_openmp.cpp
# Every directory a source or a test includes from by file name.
INCLUDES := -Isrc/physics -Isrc/physics/openmp -Iopenmp/test
# NVTX 3 headers, when the compilers do not find them (see NVTX below).
ifneq ($(NSIGHT_AI_PORT_NVTX_INC),)
  INCLUDES += -I$(NSIGHT_AI_PORT_NVTX_INC)
endif
# Any header change rebuilds every object; so does any Makefile change,
# which is how a new MEMORY_MODE reaches objects already built. One glob
# per project directory in INCLUDES: {parent}/*.hpp {parent}/*.h {parent}/openmp/*.hpp
# openmp/test/*.hpp; sources at the source root ({parent} = .) give
# *.hpp *.h openmp/*.hpp openmp/test/*.hpp.
HDRS     := $(wildcard src/physics/*.hpp src/physics/*.h src/physics/openmp/*.hpp openmp/test/*.hpp) \
            Makefile

ifeq ($(USE_OPENMP),1)
  SRCS += $(OMP_SRCS)
endif
OBJS := $(patsubst %.c,$(OBJDIR)/%.o,$(patsubst %.cpp,$(OBJDIR)/%.o,$(SRCS)))

# Standalone tests: one entry here and one link rule below per test.
TESTS := $(BINDIR)/test_compute_kernel

.PHONY: all
all: $(BINDIR)/myproj $(TESTS)

$(BINDIR)/myproj: $(OBJDIR)/src/main.o $(OBJS)
	$(CXX) $(LDFLAGS) $^ -o $@

$(BINDIR)/test_compute_kernel: \
    $(OBJDIR)/src/physics/openmp/test/test_compute_kernel/test_compute_kernel.o $(OBJS)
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
  (Phase 3, or 4a)? Leave `OMP_SRCS` and `TESTS` empty: their sources do
  not exist yet. Device-utils Step 5 and Phase 4b step 5 add the entries.
- A project with no `run` or `clean` target leaves those lines out.
- A project without C sources keeps the `CC` / `CFLAGS` lines and the
  `%.c` rule; they are unused. A C source called from C++ needs
  `extern "C"` on its declaration in the C++ code.
- Every object depends on the Makefile (in `HDRS`), so every edit to
  the Makefile rebuilds the configuration's tree on its next build.
- `make` (the build script's call) builds the program **and** every
  test, in both configurations. A test built with `USE_OPENMP=0` runs
  the reference only; that build proves the guards are right.
- `GPU_CC := $(shell ...)` yields to `make GPU_CC=120` on the command
  line, for a build host without a GPU.
- Export variables to sub-makes when the tree uses recursive Make.
- If the project already builds with `nvc++`, keep it on both paths;
  the CPU path then simply omits `OMPFLAGS` and `-DUSE_OPENMP` (and
  keeps its own `-mp`, if it has one, for host threads).

### Adding a translated function

For each new `{function}` (Phase 4b), and each new device-utils test
(Phase 3):

1. Append `{parent}/openmp/{function}_openmp.cpp` to `OMP_SRCS`
   (device-utils headers need no entry).
2. Append `$(BINDIR)/test_{function}` to `TESTS` and add its link rule,
   copying the one above with the test's own object path.
3. Make sure `INCLUDES` has `-I{parent}`, `-I{parent}/openmp`, and
   `-Iopenmp/test` (the comparison harness, at the source root), and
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
`add_library` / `add_executable`, so its options reach every target:

```cmake
option(USE_OPENMP "Build the OpenMP GPU path" OFF)
# Set by the build script from config.json on every configure. A value
# given once is cached in the binary directory and wins over this default.
set(MEMORY_MODE "managed" CACHE STRING "config.json:memory_mode")

if(USE_OPENMP)
  if(CMAKE_CXX_COMPILER_LOADED AND NOT CMAKE_CXX_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_OPENMP=ON needs nvc++: configure with -DCMAKE_CXX_COMPILER=nvc++")
  endif()
  if(CMAKE_C_COMPILER_LOADED AND NOT CMAKE_C_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_OPENMP=ON needs nvc for C: configure with -DCMAKE_C_COMPILER=nvc")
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
  set(OMP_FLAGS -mp=gpu -gpu=cc${GPU_CC},mem:${MEMORY_MODE})
  add_compile_definitions(USE_OPENMP)        # so #ifdef USE_OPENMP works
  add_compile_options(${OMP_FLAGS} -Minfo=mp)
  add_link_options(${OMP_FLAGS})
endif()
# NVTX 3 headers, when the compilers do not find them (see NVTX below).
if(DEFINED ENV{NSIGHT_AI_PORT_NVTX_INC})
  include_directories($ENV{NSIGHT_AI_PORT_NVTX_INC})
endif()
```

Then, after the targets exist, add the translated sources and tests:

```cmake
if(USE_OPENMP)
  target_sources(solver_lib PRIVATE src/physics/openmp/compute_kernel_openmp.cpp)
endif()
add_executable(test_compute_kernel
  src/physics/openmp/test/test_compute_kernel/test_compute_kernel.cpp)
target_include_directories(test_compute_kernel PRIVATE
  src/physics src/physics/openmp openmp/test)
target_link_libraries(test_compute_kernel PRIVATE solver_lib)
```

- The CMake option `-DUSE_OPENMP=ON` does not define the C++ macro by
  itself; `add_compile_definitions(USE_OPENMP)` does.
- A project that already links `OpenMP::OpenMP_CXX` (from
  `find_package(OpenMP)`) for host threads keeps it on both paths: with
  `nvc++` it adds `-mp`, and `-mp=gpu` followed by `-mp` still
  generates GPU code.
- A project with C sources names C in `project(... C CXX)`; the C check
  above then requires `nvc` on the GPU path. Without C sources it never
  fires; in a project without C++ sources (`project(... C)`) the C++
  check never fires.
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
  make -j USE_OPENMP="${USE_OPENMP:-0}"
  ```
- **CMake:** one binary directory per configuration; the GPU one is
  configured with `nvc++` and `nvc`, and gets `config.json:memory_mode`
  on every run, so the cached value always matches the config:
  ```bash
  #!/usr/bin/env bash
  set -e
  if [ "${USE_OPENMP:-0}" = "1" ]; then
    MEMORY_MODE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["memory_mode"])' \
      "$NSIGHT_AI_PORT_SOURCE_DIR/.nsight-ai-port/config.json")
    CONFIG=gpu
    DEFINES="-DUSE_OPENMP=ON -DCMAKE_CXX_COMPILER=nvc++ -DCMAKE_C_COMPILER=nvc -DMEMORY_MODE=$MEMORY_MODE"
  else
    CONFIG=cpu; DEFINES=""
  fi
  cmake -S "$NSIGHT_AI_PORT_SOURCE_DIR" -B "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" $DEFINES
  cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" -j
  ```
- **Run scripts** run the binary of the configuration that was built.
  When the build moves out of the source tree, add this line before the
  program invocation in `run_correctness.sh` and in every
  `run_performance*.sh`:
  ```bash
  if [ "${USE_OPENMP:-0}" = "1" ]; then CONFIG=gpu; else CONFIG=cpu; fi
  ```
  and replace only the program path in that invocation (`./myproj`)
  with `"$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj"`, the project's
  program name in place of `myproj`. The arguments and redirections on
  that line stay as the script has them: `run_correctness.sh` writes
  `run_stdout.txt`, which its comparison reads; a
  `run_performance*.sh` keeps its own redirection, or none, so its
  output goes where it went before and never into `run_stdout.txt`.
  For example, `./myproj 128 > run_stdout.txt` in `run_correctness.sh`
  becomes
  ```bash
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" 128 > run_stdout.txt
  ```
  and `./myproj 32768` in `run_performance.sh` becomes
  ```bash
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" 32768
  ```
- Commit the build-file and script change on its own
  (`git add -- Makefile .nsight-ai-port`), after the CPU build and run
  pass with it.
- Do not add `make clean`. Do not put `USE_OPENMP`, `-mp=gpu` or
  `-gpu=...` in `env.sh`; it holds static paths only.
- Do not add `-gpu=fastmath` to a verification build.

## Verify the build did what you asked

After the first build of each configuration, confirm it rather than
trusting exit code 0:

```bash
source .nsight-ai-port/env.sh
# Which compiler ran (one count per compile or link command), and did
# the guard reach it? (GPU path)
# Make:
make -n USE_OPENMP=1 2>&1 | sed 's/^.*&& //' | awk '{print $1}' | sed 's|.*/||' | grep -xE 'nvc\+\+|nvc|g\+\+|gcc' | sort | uniq -c
make -n USE_OPENMP=1 2>&1 | grep -c -- -DUSE_OPENMP     # expect > 0
# CMake, instead (rebuilds the GPU tree from scratch and prints every command):
cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/gpu" --clean-first -v 2>&1 | sed 's/^.*&& //' | awk '{print $1}' | sed 's|.*/||' | grep -xE 'nvc\+\+|nvc|g\+\+|gcc' | sort | uniq -c
cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/gpu" --clean-first -v 2>&1 | grep -c -- -DUSE_OPENMP     # expect > 0

# Did objects land in the configuration's tree?
find "$NSIGHT_AI_PORT_BUILD_DIR" -name '*.o' -newermt '-5 minutes' | head

# Is the GPU code really in the binary? Prints kernel launches.
OMP_TARGET_OFFLOAD=MANDATORY NVCOMPILER_ACC_NOTIFY=1 "$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}" | head
```

`make -n` prints commands only for out-of-date targets; on a tree that
is already built, add `-B` (`make -n -B USE_OPENMP=1`), which only
prints and rebuilds nothing.

## Memory modes

`MEMORY_MODE` (Make: the Makefile line; CMake: the build script reads
it from `config.json`) must equal `config.json:memory_mode`.

| `memory_mode` | `-gpu=` | Directives (see [patterns.md](patterns.md)) | Verified (HPC SDK 25.7, WSL 2) |
|---------------|---------|-----------------------|----------|
| `separate` | `ccNN,mem:separate` | shaped `map` clauses | yes |
| `managed` | `ccNN,mem:managed` | compute only | yes |
| `unified` | `ccNN,mem:unified` | compute only | no: on WSL 2 the binary builds, then stops at start-up |

- `managed` covers allocations made in code `nvc++` compiled with
  `-gpu=mem:managed`. A buffer from a `g++`-built library is ordinary
  host memory: a target region without `map` clauses that touches it
  aborts with exit code 134. Allocate such a buffer in project code, or
  record it in `build_notes.txt` and tell the user.
- `unified` needs HMM or a coherent platform (Grace Hopper). Where the
  platform lacks it, every `-gpu=mem:unified` binary stops at start-up
  with `Accelerator Fatal Error: The application was compiled with
  -gpu=unified, but this platform does not support Unified Memory.`
  Record that in `build_notes.txt` and switch to `managed` with the
  user's approval, by [Changing the memory mode](#changing-the-memory-mode).
- `managed` is fast only where `nvaccelinfo` reports `Concurrent
  Managed Memory: Yes`. With `No`, as on the WSL 2 test machine, every
  target region cost milliseconds: a 1-D advection program (one
  timestep loop that calls the kernel on 32768 cells, then copies
  `u = u_new`) ran its 32768 steps about 40 times slower than on the
  CPU; see
  [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
  for what to do and record.

### Changing the memory mode

To move a port, under way or finished, from one `memory_mode` to
another, with the user's approval:

1. Set `config.json:memory_mode` to the new mode.
2. Make: set the Makefile's `MEMORY_MODE :=` line to it. CMake: nothing;
   the build script reads `config.json`.
3. Update the `MEMORY_MODE` and `GPU_FLAGS` lines of `build_notes.txt`.
4. Rewrite the directives for the new mode, per
   [patterns.md](patterns.md#map-clauses--memory-mode-policy): every
   `{parent}/openmp/{function}_openmp.cpp` of a function whose
   `phases.accelerate` is `true`, and every caller loop, by
   [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
   for the new mode, platform check included. A caller loop that rule
   now leaves alone goes back to the plain call-site swap of its first
   Phase 4e commit; a `residency-deferred:` line it no longer needs is
   removed from `progress.json:notes`.
5. Build the GPU tree and confirm that every object was rebuilt for the
   new mode. Make: before the build, `make -n USE_OPENMP=1` must list a
   compile line, with `mem:<new mode>`, for every source. CMake: the
   build's output must show a `Building C object` or `Building CXX
   object` line for every source. After the build, the transfer check
   must hold: `NVCOMPILER_ACC_NOTIFY=2` on the test prints no `upload` /
   `download` line for an array in `managed` (a reduction variable's
   lines aside, [Reductions](patterns.md#reductions)).
6. For every function with `phases.accelerate: true`, re-run Phase 4c
   steps 4 and 5 (`-Minfo=mp`, lint), Phase 4d's verify, and Phase
   4e's dual-path verification.
7. Append `memory-mode: <old> -> <new>` to `progress.json:notes`, then
   commit the config, the build file, the rewritten files and the port
   state with `git commit -m "memory mode: <old> -> <new>"`.
8. Set `progress.json:last_working_commit` to that commit's SHA, as
   after a Phase 4e commit. Every `status` field (top level, problems,
   functions) and every `phases` flag stays as it is. Phase 5 is not
   re-run as part of the change: on a port under way, the round's own
   Phase 5 measures the new mode; on a finished port, build and time
   one GPU run of each problem's performance pair (single mode:
   `USE_OPENMP=1 bash .nsight-ai-port/build_performance.sh`, then
   `time USE_OPENMP=1 bash .nsight-ai-port/run_performance.sh`), append
   `memory-mode: <new>: <problem id>: performance run <seconds> s` to
   `progress.json:notes`, and report it to the user. Profiling the new
   mode is a new run of the skill, which only the user starts.
9. Commit the port state step 8 changed, by path:
   `git add -- .nsight-ai-port` and
   `git commit -m "memory mode: <new>: record"`. `last_working_commit`
   keeps step 7's SHA (this commit changes the port state only). Then,
   from the source root:
   ```bash
   git status --short --untracked-files=no
   git diff --name-only HEAD~2 HEAD
   ```
   The first command prints nothing. The second lists only the files
   steps 7 and 9 committed: files under `.nsight-ai-port/`, the build
   file and the files step 4 rewrote; never a path under `$NSIGHT_AI_PORT_BUILD_DIR` or a
   run's output file. Untracked files (the build trees, a run's
   output) stay untracked: never `git add` them to make a status
   empty.

## Compute Sanitizer attribution

For `file:line` in a `compute-sanitizer` report, add `-gpu=lineinfo`
to `OMPFLAGS` (`[no]lineinfo  Generate GPU line information`). The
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

- Compiling `{parent}/openmp/*.cpp` with anything other than
  `nvc++ -mp=gpu`: `g++`, `g++ -fopenmp`, `nvc++ -fopenmp` and `nvc++ -mp`
  all build a "GPU" function that runs on the host and passes its test.
- Linking the GPU path with `g++`: the OpenMP offload runtime is
  missing.
- `managed` mode with the caller's sources built by `g++`: the
  caller's buffers are not managed, and the regions abort.
- `-mp=gpu`, `-gpu=...` or `-DUSE_OPENMP` on external library builds.
- Hardcoding `-gpu=cc80` (or any `ccNN`) instead of detecting it.
- Defining the CMake option `USE_OPENMP=ON` without
  `add_compile_definitions(USE_OPENMP)`.
- CPU and GPU builds sharing one object tree or one CMake binary dir.
- `?=` for compiler variables; `make -e`; `make clean` in a build
  script.
- Reporting a build as successful on exit code alone, without the
  checks above.

## C sources

When `config.json:source_dialect` is `c` (a C project; its file names
and code are in [C sources](translation.md#c-sources) of
translation.md), this file applies with `nvc` wherever it names
`nvc++` as the GPU compiler or the link driver, `gcc` (the project's C
compiler) wherever it names `g++`, and these changes:

1. **Build notes.** In place of the `NVCXX:`, `CPU_CXX:` and `CXX_STD:`
   lines, record `NVC: <command -v nvc>, version=<first line of nvc
   --version>` and `C_STD: <the project's -std= flag, or "compiler
   default">`. `CPU_CC:` holds the project's C compiler and flags.
2. **Make.** In the shape of [Make Patterns](#make-patterns):
   - `CFLAGS` carries the project's own C flags on both paths. For a
     project built with `gcc -O2 -std=c99`, the GPU path has
     `CFLAGS := -O2 -std=c99 $(OMPFLAGS) -Minfo=mp -DUSE_OPENMP` and the CPU
     path `CFLAGS := -O2 -std=c99`.
   - `LDLIBS` holds the project's own link libraries, the same value on
     both paths, and ends every link line. A program that calls
     `<math.h>` functions has `LDLIBS := -lm`: `gcc` does not link the
     math library by itself (on HPC SDK 25.7's host, `gcc -O2 -std=c99`
     of a file calling `sin` stopped with `undefined reference to 'sin'`
     until `-lm` was added; `nvc` linked it without `-lm`), and the C
     test of Phase 4b calls `sin` and `fabs`.
   - Every link rule, the program's and each test's, is
     `$(CC) $(LDFLAGS) $^ -o $@ $(LDLIBS)`. An `nvc -mp=gpu` link brings
     the OpenMP offload runtime, as an `nvc++ -mp=gpu` link does.
   - `SRCS`, `OMP_SRCS`, the test objects and `HDRS` name `.c` and `.h`
     files. `HDRS` has one `*.h` glob per project directory in `INCLUDES`,
     `$(wildcard {parent}/*.h {parent}/openmp/*.h openmp/test/*.h) Makefile`:
     `$(wildcard *.h openmp/*.h openmp/test/*.h) Makefile` for sources at the
     source root, `$(wildcard src/physics/*.h src/physics/openmp/*.h openmp/test/*.h) Makefile`
     for sources under `src/physics`.
   - The `CXX` and `CXXFLAGS` lines and the `%.cpp` rule stay, unused,
     as the `CC` lines stay in a project without C sources.
3. **CMake.** The project is `project(... C)`, so the block's C++ check
   never fires and its C check requires `nvc`. The build script stays
   as written; CMake then warns that `CMAKE_CXX_COMPILER` was not used
   by the project, which is expected.
4. **Verify the build did what you asked.** The compiler check of
   [Verify the build did what you asked](#verify-the-build-did-what-you-asked)
   counts C compilers too: on the GPU path it prints `nvc` only, one
   count for every compile and link command.
