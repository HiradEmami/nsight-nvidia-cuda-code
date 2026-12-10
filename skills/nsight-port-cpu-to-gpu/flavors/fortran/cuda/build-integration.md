# Build Integration — Fortran + CUDA Fortran

How to add a CUDA Fortran GPU path to an **existing** Fortran build
(C sources in the project keep building beside it).
Wire it **once**, the first time a phase needs a `USE_CUDA=1` build:
Phase 3 when the round's plan has device utilities, otherwise Phase 4a.
Work through this file from [Build Notes to Capture](#build-notes-to-capture)
to [Correctness and performance scripts](#correctness-and-performance-scripts)
in order; every later procedure only needs
[Adding a translated function](#adding-a-translated-function).

Every flag below was taken from `nvfortran -help -cuda`, `nvfortran
-help -gpu`, `nvfortran -help -cpp`, `nvfortran -help -module` and
`nvfortran -help=suffix` of NVIDIA HPC SDK 25.7, and `-cpp` / `-J`
from the GNU Fortran manual. On another SDK version, confirm each with
the same commands.

Verified on NVIDIA HPC SDK 25.7 (`nvfortran` 25.7, CUDA 12.9) under
WSL 2 with `memory_mode` `separate` and `managed`; `unified` not run
(programs built with it stop at start-up on WSL 2); the branch of the
managed-memory rule for platforms that report
`Concurrent Managed Memory: Yes` not run (this machine reports `No`);
the sanitizer command of Phase 4d (Compute Sanitizer 2025.2.1) on the
standalone test ended `ERROR SUMMARY: 0 errors` in `separate` and in
`managed`.

## Principles

1. **Dual path** — the CPU build keeps the project's own Fortran
   compiler and flags, adding only `-cpp` so the call-site guards are
   preprocessed; the GPU path sits behind the include guard
   (`USE_CUDA`).
2. **One switch** — `USE_CUDA` is the only variable that comes from the
   environment. The Makefile or CMakeLists pins everything else: `:=`
   in Make, see
   [The build system owns compiler choice](../../../references/verification-guide.md#the-build-system-owns-compiler-choice).
3. **`nvfortran -cuda` builds every Fortran source of the GPU path** —
   originals, call sites, translated `.cuf` files, device utilities,
   tests and the harness, all with `-cpp -cuda -gpu=cc..,mem:<mode>
   -DUSE_CUDA`, and `nvfortran -cuda` drives the link. A call site
   needs `-cuda` to declare `device` arrays, and in `managed` mode an
   array is managed only when the unit that allocates it was compiled
   with `-cuda -gpu=mem:managed` ([Data](patterns.md#data-what-each-kind-of-array-does)).
4. **C sources keep the project's C compiler and flags on both paths.**
   They hold no kernel, and their objects link into the `nvfortran`
   link unchanged.
5. **Two compilers, two module trees** — the CPU path keeps the
   project's compiler (often `gfortran`), the GPU path uses `nvfortran`.
   Their `.mod` files are incompatible (`nvfortran` stops on a
   `gfortran` one with `NVFORTRAN-F-0004-Corrupt or Old Module file`),
   so each configuration writes and reads only its own module
   directory, `$NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/mod`. The two never
   meet in one link, so the verification guide's advice to move the CPU
   path to the GPU vendor's compiler does not apply to this pack: the
   CPU path stays as the project built it.
6. **`.cuf` files are GPU-only** — the CPU compiler never sees them
   (`gfortran -c x.cuf` writes no object and only warns). On the CPU
   path the tests' GPU blocks are under `#ifdef USE_CUDA`.
7. **Modes** — `MEMORY_MODE` is `separate`, `managed` or `unified`;
   both patterns stop the build on any other value.
8. **Scope accelerator flags** — `-cuda`, `-gpu=...` and `-DUSE_CUDA`
   reach project sources only, never vendored or third-party code.
9. **Per-configuration trees** — CPU objects, modules and binaries go
   to `$NSIGHT_AI_PORT_BUILD_DIR/cpu/`, GPU ones to
   `$NSIGHT_AI_PORT_BUILD_DIR/gpu/`. Never clean unconditionally; see
   [Per-configuration build trees](../../../references/verification-guide.md#per-configuration-build-trees).
10. **New subdirectories** — translated sources live in
    `{parent}/cuda/`; list them explicitly, since globs such as
    `src/*.f90` miss them.

## Build Notes to Capture

Record in `.nsight-ai-port/build_notes.txt` before editing the build:

```text
INCLUDE_GUARD: USE_CUDA (or config.json:include_guard)
GUARD_NAME_FREE: <yes, from the check below>
HOST_CUDA_FORTRAN: <none, or the files patterns.md "CUDA Fortran already in the source" found>
NVFORTRAN: <command -v nvfortran>, version=<first non-empty line of nvfortran --version>
CPU_FC: <the project's Fortran compiler and flags, unchanged on the CPU path, plus -cpp>
CC: <the project's C compiler and flags, the same on both paths, or "no C sources">
CPU_MODFLAG: <-J for gfortran, -module for nvfortran or ifx>
GPU_CC: <compute_cap from nvidia-smi, dot removed, e.g. 12.0 -> 120>
MEMORY_MODE: <config.json:memory_mode> -> -gpu=cc<GPU_CC>,mem:<mode>
GPU_FFLAGS: -cpp -cuda -gpu=cc<GPU_CC>,mem:<mode> -DUSE_CUDA
GPU_LDFLAGS: -cuda -gpu=cc<GPU_CC>,mem:<mode>
BUILD_SYSTEM: make | cmake; how sources, tests and externals are listed
FOREIGN_FORTRAN_LIBS: <none, or each library built by another Fortran compiler; see below>
AMBIENT_FC / AMBIENT_CC: <values inherited from the shell, or "unset">
BUILD_TREES: $NSIGHT_AI_PORT_BUILD_DIR/cpu, $NSIGHT_AI_PORT_BUILD_DIR/gpu
RUN_BINARY: $NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/<program>
NVTX: <NSIGHT_AI_PORT_NVTX_LIBDIR and NSIGHT_AI_PORT_NVTX_LINK from env.sh, or "not used">
```

Check that the project does not already use the switch's name:

```bash
grep -rniw --exclude-dir=.git --exclude-dir=.nsight-ai-port USE_CUDA . | head
```

No output: the name is free. Any output: stop before editing the
build, show the lines to the user and ask for another name for the
macro, for example `USE_GPU_PORT`, and write it to
`config.json:include_guard`. The new name replaces `USE_CUDA` in the
preprocessor macro and the build-file variable only: the `#ifdef`
guards, the define (`-DUSE_GPU_PORT`; CMake:
`add_compile_definitions(USE_GPU_PORT)`), the Make variable
(`USE_GPU_PORT ?= 0` and every `ifeq ($(USE_GPU_PORT),1)` line) or the
CMake option (`option(USE_GPU_PORT ...)` and `if(USE_GPU_PORT)`), and
the commands that name it below.

The scripts' switch keeps its name: every guide runs
`USE_CUDA=1 bash .nsight-ai-port/build_correctness.sh`. Make: the build
script becomes

```bash
#!/usr/bin/env bash
set -e
cd "$NSIGHT_AI_PORT_SOURCE_DIR"
env -u USE_CUDA make -j USE_GPU_PORT="${USE_CUDA:-0}"
```

CMake: in the build script below, write `-DUSE_GPU_PORT=ON` in place of
`-DUSE_CUDA=ON`; its `if` test on `${USE_CUDA:-0}` stays.

Detect the compute capability; never hardcode it:

```bash
nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d '.'
```

The `-gpu=ccXY` values `nvfortran` 25.7 accepts are 35 50 60 61 70 75
80 86 89 90 100 120.

### Libraries built by another Fortran compiler

List every library the project links that it does not build from
source with the project's own build (a `-l` or `.a` on the link line, a
`find_package` or `target_link_libraries` target). For each one built
by a Fortran compiler other than `nvfortran` (`gfortran`, `ifx`):

- Its `.mod` files cannot be read by `nvfortran`: a `use` of one of its
  modules stops the GPU build with `NVFORTRAN-F-0004-Corrupt or Old Module file`.
- An array it allocates is not managed: in `managed` mode a translated
  procedure handed it stops with `an illegal memory access was
  encountered` ([Data](patterns.md#data-what-each-kind-of-array-does));
  in `separate` mode it is copied like any host array.

Record each as `FOREIGN_FORTRAN_LIBS: <library>: <compiler>: <module
used | objects only>: <arrays the translation targets touch, or none>`
and stop and ask the user before wiring: it needs a build by
`nvfortran` for the GPU path, or the user chooses another target.

## Make Patterns

Before you replace an in-source Makefile, remove what the old build
left in the source tree: from the source root, run the old Makefile's
own clean target once (`make clean`), then list what is left:

```bash
git status --short --ignored | grep -v '^ M'
```

An old binary, object file or module file still listed (`?? myproj`,
`!! main.o`, `?? solver_mod.mod`) is a regular file: delete each with
`rm -f -- <name>`. A name that ends in `/` is a directory, and
everything else listed stays. A project with no clean target goes
straight to the listing. The new `clean` target below no longer knows
the in-source names, and an old `.mod` left in the source root is read
by `nvfortran` whenever a module is missing from the configuration's
own directory.

Both build patterns put every object, module and binary under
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
It is complete for a project with `src/main.f90` (the `program`, which
`use`s `solver_mod`), `src/physics/solver.f90` (module `solver_mod`,
holding the target `compute_kernel`), one translated procedure and its
test. Keep the project's own targets and variables; change what this
shape needs. A target that names the in-source layout (`clean: rm -f
*.o *.mod $(EXEC)`, `run: ./$(EXEC)`) is rewritten for the
configuration's tree, as at the end of the shape: `clean` removes only
the tree of the configuration it is called with, and no build script
calls it.

```makefile
# The ONE variable that must come from the environment. `?=` on purpose.
USE_CUDA ?= 0
# config.json:memory_mode, copied here: separate | managed | unified
MEMORY_MODE := separate

BUILD_ROOT := $(NSIGHT_AI_PORT_BUILD_DIR)
ifeq ($(BUILD_ROOT),)
  $(error NSIGHT_AI_PORT_BUILD_DIR is unset: source .nsight-ai-port/env.sh first)
endif

ifeq ($(USE_CUDA),1)
  CONFIG   := gpu
  ifeq ($(filter $(MEMORY_MODE),separate managed unified),)
    $(error MEMORY_MODE=$(MEMORY_MODE): CUDA Fortran builds separate, managed or unified)
  endif
  # nvfortran -cuda compiles every Fortran source and links.
  FC       := nvfortran
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC   := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
                2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  GPUFLAGS := -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  FFLAGS   := -O2 -cpp -cuda $(GPUFLAGS) -DUSE_CUDA
  LDFLAGS  := -cuda $(GPUFLAGS)
  MODFLAG  := -module
else
  CONFIG   := cpu
  # The project's own Fortran compiler and flags, plus -cpp for the guards.
  FC       := gfortran
  FFLAGS   := -O2 -cpp
  LDFLAGS  :=
  # Where this compiler writes .mod files: gfortran -J, nvfortran and ifx -module.
  MODFLAG  := -J
endif
# The project's own C compiler and flags, the same on both paths.
CC     := gcc
CFLAGS := -O2

OBJDIR := $(BUILD_ROOT)/$(CONFIG)/obj
MODDIR := $(BUILD_ROOT)/$(CONFIG)/mod
BINDIR := $(BUILD_ROOT)/$(CONFIG)

# Every project source (.f90, .F90 or .c) except the one holding the program.
SRCS        := src/physics/solver.f90
# GPU path only: every {parent}/cuda/*.cuf (translated procedures and
# device utilities).
CUDA_SRCS   := src/physics/cuda/compute_kernel_cuda.cuf
# NVTX library, when flavors/fortran/nvtx.md recorded it in env.sh.
LDLIBS      :=
ifneq ($(NSIGHT_AI_PORT_NVTX_LIBDIR),)
  LDLIBS += -L$(NSIGHT_AI_PORT_NVTX_LIBDIR) $(NSIGHT_AI_PORT_NVTX_LINK) \
            -Wl,-rpath,$(NSIGHT_AI_PORT_NVTX_LIBDIR)
endif
# Any change to the Makefile or an include file rebuilds every object;
# that is how a new MEMORY_MODE reaches objects already built. One glob
# per project directory that holds include files: {parent}/*.inc;
# sources at the source root ({parent} = .) give *.inc.
DEPS        := Makefile $(wildcard src/*.inc src/physics/*.inc)

ifeq ($(USE_CUDA),1)
  SRCS += $(CUDA_SRCS)
endif
OBJS        := $(patsubst %,$(OBJDIR)/%.o,$(basename $(SRCS)))
HARNESS_OBJ := $(OBJDIR)/cuda/test/compare_field.o

# Standalone tests built on both paths: one entry here and one link rule below per test.
TESTS      := $(BINDIR)/test_compute_kernel
# Standalone tests built on the GPU path only (device-utils tests).
CUDA_TESTS :=
ifeq ($(USE_CUDA),1)
  TESTS += $(CUDA_TESTS)
endif

.PHONY: all
all: $(BINDIR)/myproj $(TESTS)

$(BINDIR)/myproj: $(OBJDIR)/src/main.o $(OBJS)
	$(FC) $(LDFLAGS) $^ $(LDLIBS) -o $@

$(BINDIR)/test_compute_kernel: \
    $(OBJDIR)/src/physics/cuda/test/test_compute_kernel/test_compute_kernel.o \
    $(OBJS) $(HARNESS_OBJ)
	$(FC) $(LDFLAGS) $^ $(LDLIBS) -o $@

$(OBJDIR)/%.o: %.f90 $(DEPS)
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) $(MODFLAG) $(MODDIR) -I$(MODDIR) -c $< -o $@

$(OBJDIR)/%.o: %.F90 $(DEPS)
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) $(MODFLAG) $(MODDIR) -I$(MODDIR) -c $< -o $@

$(OBJDIR)/%.o: %.cuf $(DEPS)
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) $(MODFLAG) $(MODDIR) -I$(MODDIR) -c $< -o $@

$(OBJDIR)/%.o: %.c $(DEPS)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -c $< -o $@

# Module dependencies: the object of a file that `use`s a project module
# depends on the object of the file that defines it, so `make -j`
# writes each .mod before a file that reads it is compiled.
$(OBJDIR)/src/main.o: $(OBJDIR)/src/physics/solver.o
$(OBJDIR)/src/physics/cuda/test/test_compute_kernel/test_compute_kernel.o: \
    $(OBJDIR)/src/physics/solver.o $(HARNESS_OBJ)
ifeq ($(USE_CUDA),1)
$(OBJDIR)/src/physics/cuda/test/test_compute_kernel/test_compute_kernel.o: \
    $(OBJDIR)/src/physics/cuda/compute_kernel_cuda.o
endif

# The project's own run and clean targets, rewritten for the trees.
.PHONY: run clean
run: $(BINDIR)/myproj
	$(BINDIR)/myproj
clean:
	rm -rf $(BINDIR)
```

- Wiring the build before any procedure or utility is translated
  (Phase 3, or 4a)? Leave `CUDA_SRCS`, `TESTS` and `CUDA_TESTS` empty
  and write none of the link rules and dependency lines for files that
  do not exist yet. Device-utils Step 5 and Phase 4b step 6 add them.
- The **GPU dependency block** is the `ifeq ($(USE_CUDA),1)` ...
  `endif` block right after the dependency lines under the
  `# Module dependencies` comment, before
  `# The project's own run and clean targets` (in the shape above, the
  block that makes the test object depend on
  `compute_kernel_cuda.o`). Every GPU-only link rule and dependency line
  goes there. When the build was wired with nothing translated, the
  block is not there yet: the first rule that needs it writes it, at
  that place. It sits below the `OBJDIR` and `BINDIR` lines, which a
  rule's target and prerequisites need; the first `ifeq ($(USE_CUDA),1)`
  block, the one that sets `FC` and `FFLAGS`, sits above them.
- Write the dependency lines from the sources: list each file's `use`
  statements, `grep -niE '^[[:space:]]*use[[:space:]]*(,[^:]*::)?[[:space:]]*[a-z]' <file>`,
  and find the file that defines each project module,
  `grep -rliE '^[[:space:]]*module[[:space:]]+<name>[[:space:]]*$' --include='*.[fF]90' --include='*.cuf' .`.
  A module of the compiler (`iso_fortran_env`, `iso_c_binding`,
  `cudafor`) has no file and no line.
- A project with no `run` or `clean` target leaves those lines out.
- A project without C sources keeps the `CC` / `CFLAGS` lines and the
  `%.c` rule; they are unused. With C sources, `CC` and `CFLAGS` are the
  project's own.
- `CPU`: `FC`, `FFLAGS` and `MODFLAG` are the project's own. If the
  project already builds with `nvfortran`, keep it on the CPU path,
  without `-cuda` and `-gpu=`, with `MODFLAG := -module`.
- Every object depends on the Makefile (in `DEPS`), so every edit to
  the Makefile rebuilds the configuration's tree on its next build.
- `make` (the build script's call) builds the program **and** every
  test of the configuration. A test built with `USE_CUDA=0` runs the
  reference only; that build proves the guards are right.
- `GPU_CC := $(shell ...)` yields to `make GPU_CC=120` on the command
  line, for a build host without a GPU.
- Export variables to sub-makes when the tree uses recursive Make.

### Adding a translated function

For each new `{function}` (Phase 4b), and each new device-utils test
(Phase 3):

1. Append `{parent}/cuda/{function}_cuda.cuf` (or
   `{parent}/cuda/device_utils.cuf`) to `CUDA_SRCS`.
2. A procedure's test: append `$(BINDIR)/test_{function}` to `TESTS`
   and add its link rule, copying the one above with the test's own
   object path. A device-utils test: append `$(BINDIR)/test_device_utils`
   (or `test_device_utils_{parent_id}`) to `CUDA_TESTS` and add its
   link rule, without `$(HARNESS_OBJ)`, inside the **GPU dependency
   block** (measured: placed in the block that sets `FC` and `FFLAGS`,
   where `$(BINDIR)` and `$(OBJDIR)` are still empty, its target became
   `/test_device_utils` and the GPU build stopped with
   `No rule to make target '/cuda/test/test_device_utils/test_device_utils.o'`).
3. Add the dependency lines: a procedure's test object on the
   original's object and on `$(HARNESS_OBJ)`; on the GPU path (inside
   the **GPU dependency block**), the test object on the translated
   object,
   and the translated object on the object of every project module it
   `use`s: the device-utils modules, the NVTX wrapper module
   (`nvtx_markers.f90`), and the modules holding the kinds, types and
   constants the original's interface uses. A device-utils test's
   object depends on the device-utils object and on the object of the
   module holding the host versions. The `use` grep under
   [Make Patterns](#make-patterns) lists them.
4. Phase 4e: the object of the file holding the call site depends on
   the translated object, inside the **GPU dependency block**.
5. Confirm the original's source is in `SRCS`: the test links it as the
   reference.

CMake: add the translated source to the `set(CUDA_SRCS ...)` line of
the `if(USE_CUDA)` block that sets `CUDA_SRCS` (the second fence of
[CMake Patterns](#cmake-patterns), after the targets), and the test's
`add_executable` / `target_link_libraries` lines next to the other
tests; a device-utils test goes inside that same `if(USE_CUDA)` block.
CMake orders module builds itself.

The test binary lands at `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`
on the GPU path and `$NSIGHT_AI_PORT_BUILD_DIR/cpu/test_{function}` on
the CPU path.

## CMake Patterns

CMake fixes the compilers when a binary directory is configured, so the
build script configures the GPU directory with `nvfortran` and passes
`config.json:memory_mode` on every configure (see
[Correctness and performance scripts](#correctness-and-performance-scripts));
the CMakeLists checks both. Put this block **before** the first
`add_library` / `add_executable`, so its settings reach every target:

```cmake
option(USE_CUDA "Build the CUDA Fortran GPU path" OFF)
# Set by the build script from config.json on every configure. A value
# given once is cached in the binary directory and wins over this default.
set(MEMORY_MODE "separate" CACHE STRING "config.json:memory_mode")
# Every Fortran source is preprocessed (the call-site guards), on both paths.
set(CMAKE_Fortran_PREPROCESS ON)
# One module directory per binary directory, so per configuration.
set(CMAKE_Fortran_MODULE_DIRECTORY ${CMAKE_BINARY_DIR}/mod)

if(USE_CUDA)
  if(NOT CMAKE_Fortran_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_CUDA=ON needs nvfortran: configure with -DCMAKE_Fortran_COMPILER=nvfortran")
  endif()
  if(NOT MEMORY_MODE MATCHES "^(separate|managed|unified)$")
    message(FATAL_ERROR "MEMORY_MODE=${MEMORY_MODE}: CUDA Fortran builds separate, managed or unified")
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
  set(GPU_FLAGS -cuda -gpu=cc${GPU_CC},mem:${MEMORY_MODE})
  add_compile_options("$<$<COMPILE_LANGUAGE:Fortran>:${GPU_FLAGS};-DUSE_CUDA>")
  add_link_options(${GPU_FLAGS})
endif()
# NVTX library, when flavors/fortran/nvtx.md recorded it in env.sh.
if(DEFINED ENV{NSIGHT_AI_PORT_NVTX_LIBDIR})
  add_link_options(-L$ENV{NSIGHT_AI_PORT_NVTX_LIBDIR} -Wl,-rpath,$ENV{NSIGHT_AI_PORT_NVTX_LIBDIR})
  link_libraries($ENV{NSIGHT_AI_PORT_NVTX_LINK})
endif()
```

Then, after the targets exist, add the translated sources and tests
(here the project's library target is `solver_lib`). CMake does not
know the `.cuf` suffix, so every `.cuf` file gets the Fortran language
by a source property:

```cmake
add_library(compare_field STATIC cuda/test/compare_field.f90)  # once per port
add_executable(test_compute_kernel
  src/physics/cuda/test/test_compute_kernel/test_compute_kernel.F90)
target_link_libraries(test_compute_kernel PRIVATE solver_lib compare_field)
if(USE_CUDA)
  set(CUDA_SRCS src/physics/cuda/compute_kernel_cuda.cuf)
  set_source_files_properties(${CUDA_SRCS} PROPERTIES LANGUAGE Fortran)
  target_sources(solver_lib PRIVATE ${CUDA_SRCS})
endif()
```

- The CMake option `-DUSE_CUDA=ON` does not define the preprocessor
  macro by itself; the `-DUSE_CUDA` in `add_compile_options` does, for
  Fortran sources only.
- `CMAKE_Fortran_PREPROCESS` needs CMake 3.18 or newer; it adds the
  compiler's own preprocessing flag to every Fortran source, `.cuf`
  files included once they have the Fortran language.
- CMake scans `use` statements and builds modules in order, also under
  `-j`; no dependency lines are written.
- A project whose sources all sit in one executable target (no
  library) gets one: move every source except the one holding the
  `program` into `add_library(<name>_lib STATIC ...)` and link the
  executable and the tests with it. Commit that as part of the wiring.
- A project with C sources names C in `project(... Fortran C)`; C keeps
  the project's compiler on both configurations and gets none of the
  GPU flags (the generator expression limits them to Fortran).
- A device-utils test: inside the `if(USE_CUDA)` block that sets
  `CUDA_SRCS`,
  `set_source_files_properties(<its .cuf> PROPERTIES LANGUAGE Fortran)`,
  `add_executable(test_device_utils <its .cuf>)` and
  `target_link_libraries(test_device_utils PRIVATE solver_lib)`. Its
  `.cuf` stays out of `CUDA_SRCS`, which goes into the library.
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
  make -j USE_CUDA="${USE_CUDA:-0}"
  ```
- **CMake:** one binary directory per configuration, both configured
  with the Unix Makefiles generator; the GPU one is configured with
  `nvfortran` and gets `config.json:memory_mode` on every run, so the
  cached value always matches the config:
  ```bash
  #!/usr/bin/env bash
  set -e
  if [ "${USE_CUDA:-0}" = "1" ]; then
    MEMORY_MODE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["memory_mode"])' \
      "$NSIGHT_AI_PORT_SOURCE_DIR/.nsight-ai-port/config.json")
    CONFIG=gpu
    DEFINES="-DUSE_CUDA=ON -DCMAKE_Fortran_COMPILER=nvfortran -DMEMORY_MODE=$MEMORY_MODE"
  else
    CONFIG=cpu; DEFINES=""
  fi
  cmake -G "Unix Makefiles" -S "$NSIGHT_AI_PORT_SOURCE_DIR" -B "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" $DEFINES
  cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG" -j
  ```
  A binary directory configured earlier with another generator is
  deleted once (`rm -rf "$NSIGHT_AI_PORT_BUILD_DIR/cpu"`, likewise
  `gpu`) before the first run of this script.
- **Run scripts** run the binary of the configuration that was built.
  When the build moves out of the source tree, add this line before the
  program invocation in `run_correctness.sh` and in every
  `run_performance*.sh`:
  ```bash
  if [ "${USE_CUDA:-0}" = "1" ]; then CONFIG=gpu; else CONFIG=cpu; fi
  ```
  and replace only the program path in that invocation (`./myproj`)
  with `"$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj"`, the project's
  program name in place of `myproj`. The arguments and redirections on
  that line stay as the script has them: `run_correctness.sh` writes
  `run_stdout.txt`, which its comparison reads; a
  `run_performance*.sh` keeps its own redirection, or none, so its
  output goes where it went before and never into `run_stdout.txt`.
  For example, `./myproj 256 > run_stdout.txt` in `run_correctness.sh`
  becomes
  ```bash
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" 256 > run_stdout.txt
  ```
  and `./myproj 32768` in `run_performance.sh` becomes
  ```bash
  "$NSIGHT_AI_PORT_BUILD_DIR/$CONFIG/myproj" 32768
  ```
- Commit the build-file and script change on its own
  (`git add -- Makefile .nsight-ai-port`), after the CPU build and run
  pass with it.
- Do not add `make clean`. Do not put `USE_CUDA`, `-cuda` or `-gpu=...`
  in `env.sh`; it holds static paths only.
- Do not add `-gpu=fastmath` to a verification build.

## Verify the build did what you asked

After the first build of each configuration, confirm it rather than
trusting exit code 0. First write the GPU path's commands to a file,
from the source root, with the block for the project's build system:

```bash
source .nsight-ai-port/env.sh
C="$NSIGHT_AI_PORT_BUILD_DIR/gpu/build_commands.txt"
# Make: prints every command of the GPU path and builds nothing.
make -n -B USE_CUDA=1 > "$C" 2>&1
```

```bash
source .nsight-ai-port/env.sh
C="$NSIGHT_AI_PORT_BUILD_DIR/gpu/build_commands.txt"
# CMake (Unix Makefiles): rebuilds the GPU tree from scratch and prints every command.
cmake --build "$NSIGHT_AI_PORT_BUILD_DIR/gpu" --clean-first -v > "$C" 2>&1
```

Then, for both:

```bash
source .nsight-ai-port/env.sh
C="$NSIGHT_AI_PORT_BUILD_DIR/gpu/build_commands.txt"
# Which compilers run on the GPU path? Expect nvfortran, and the project's C compiler with C sources.
awk '{for (i = 1; i <= NF; i++) if (i == 1 || $(i-1) == "&&") {c = $i; sub(/.*\//, "", c); if (c ~ /^(nvfortran|nvc|nvc\+\+|gfortran|gcc|g\+\+|cc|c\+\+|ifx|ifort|flang|flang-new|f95)$/) print c}}' "$C" | sort | uniq -c
# Did the guard reach the compiles, did -cuda reach every nvfortran command, was every .cuf compiled?
grep -c -- -DUSE_CUDA "$C"                                                        # expect > 0
grep -E '(^|[ /])nvfortran ' "$C" | grep -vcE -e '-cuda( |$)'                     # expect 0
grep -E '(^|[ /])nvfortran ' "$C" | grep -c '\.cuf'                               # expect: the number of .cuf files
```

A Fortran compiler other than `nvfortran` in the first count, a second
count of `0`, a third count above `0`, or a fourth count below the
number of `.cuf` files the build lists, is a wiring defect: a source
or a link that misses the GPU flags, or a `.cuf` the build never
compiles. Find it in `$C` and fix the build file (CMake: the block of
[CMake Patterns](#cmake-patterns) placed after a target, a target
outside its scope, or a `.cuf` without the Fortran language property).
That the GPU code runs is Phase 4d's launch count, never this check.

## Memory modes

`MEMORY_MODE` (Make: the Makefile line; CMake: the build script reads
it from `config.json`) must equal `config.json:memory_mode`.

| `memory_mode` | `-gpu=` | Code (see [patterns.md](patterns.md)) | Verified (HPC SDK 25.7, WSL 2) |
|---------------|---------|-----------------------|----------|
| `separate` | `ccNN,mem:separate` | the `.cuf` files; a caller loop keeps `device` copies | yes |
| `managed` | `ccNN,mem:managed` | the same `.cuf` files; arrays passed are allocatable where `{function}_cuda` is called | yes |
| `unified` | `ccNN,mem:unified` | the same `.cuf` files (`nvfortran -help -gpu` accepts `mem:unified` with `-cuda`) | no: on WSL 2 the binary builds, then stops at start-up |

- `separate`: every call with host arrays copies them in and out in the
  host specific; a caller that keeps its data on the device copies once
  before its loop and once after.
- `managed`: an array that is allocatable where `{function}_cuda` is
  called, allocated in a unit the GPU build compiles, reaches the
  kernels without a copy; any other actual argument is copied
  ([Data](patterns.md#data-what-each-kind-of-array-does)).
- `unified` (not verified: on WSL 2 a `unified` binary was built and
  stopped at start-up, so no port ran in this mode) needs HMM
  or a coherent platform (Grace Hopper). Where the
  platform lacks it, every `-gpu=mem:unified` binary stops at start-up
  with `Accelerator Fatal Error: The application was compiled with
  -gpu=unified, but this platform does not support Unified Memory.`
  Record that in `build_notes.txt` and switch to `managed` or
  `separate` with the user's approval, by
  [Changing the memory mode](#changing-the-memory-mode).
- Where `nvaccelinfo` reports `Concurrent Managed Memory: No`, expect
  a fixed cost per launch in `managed` mode. For scale only, one
  machine (RTX 5070 Laptop under WSL 2, HPC SDK 25.7, `No`), the 1-D
  advection program at 32768 cells and 32768 steps: CPU (`gfortran
  -O2`) 1.2 to 1.6 s; `separate` with the data kept on the device 2.3
  to 6.7 s; `managed` with the loop deferred (plain swap) 262 to 264 s.
  Measure the user's own program in Phase 5.

### Changing the memory mode

To move a port, under way or finished, between `separate` and
`managed`, with the user's approval:

1. Set `config.json:memory_mode` to the new mode.
2. Make: set the Makefile's `MEMORY_MODE :=` line to it. CMake: nothing;
   the build script reads `config.json`.
3. Update the `MEMORY_MODE`, `GPU_FFLAGS` and `GPU_LDFLAGS` lines of
   `build_notes.txt`.
4. The `.cuf` files and the tests stay as they are: both modes take the
   same code. Every caller loop of a procedure with `phases.integrate:
   true` follows
   [Calls inside a loop](patterns.md#calls-inside-a-loop--keep-the-data-on-the-device)
   again for the new mode, platform check included:
   - `separate` → `managed`: remove the caller's `#ifdef USE_CUDA`
     lines that declare, allocate and copy the `_d` arrays, and return
     the loop to the plain call-site swap of the procedure's first
     Phase 4e commit (`call {function}_cuda(...)` with the original
     arrays, and the host statements as the CPU branch has them). When
     nothing else in the caller's file changed since that commit, that
     is its version of the file:
     `git show <that commit's SHA>:<caller's file> > <caller's file>`.
     Then apply the `managed` rule.
   - `managed` → `separate`: remove the `residency-deferred:` line the
     platform check wrote; apply the `separate` rule.
   - A move to `managed`: act first on every entry of the
     `allocations:` lines (`progress.json:notes`) as the second table of
     [Data](patterns.md#data-what-each-kind-of-array-does) says for
     `managed`; an entry that goes back to planning or to the user
     stops the move until it is resolved.
5. Build the GPU tree and confirm that every object was rebuilt for the
   new mode. Make: before the build, from the source root,
   ```bash
   source .nsight-ai-port/env.sh
   make -n USE_CUDA=1 | grep -E '(^|[ /])nvfortran .* -c ' | grep -c 'mem:managed'
   make -n USE_CUDA=1 | grep -E '(^|[ /])nvfortran .* -c ' | grep -vc 'mem:managed'
   ```
   (the new mode in place of `managed`) must print the number of
   Fortran sources the GPU build compiles, then `0`. CMake: the build's
   output must show a `Building Fortran object` line for every Fortran
   source.
6. For every procedure with `phases.accelerate: true`, re-run Phase 4d's
   verify and Phase 4e's dual-path verification; the transfer counts
   follow the new mode's rows.
7. Append `memory-mode: <old> -> <new>` to `progress.json:notes`, then
   commit the config, the build file, the callers step 4 changed and
   the port state by path (`git add -- .nsight-ai-port Makefile
   src/main.f90`, naming `CMakeLists.txt` for CMake and your callers'
   files) with `git commit -m "memory mode: <old> -> <new>"`.
8. Set `progress.json:last_working_commit` to that commit's SHA, as
   after a Phase 4e commit. Every `status` field (top level, problems,
   procedures) and every `phases` flag stays as it is. Phase 5 is not
   re-run as part of the change: on a port under way, the round's own
   Phase 5 measures the new mode; on a finished port, build and time
   one GPU run of each problem's performance pair (single mode:
   `USE_CUDA=1 bash .nsight-ai-port/build_performance.sh`, then
   `time USE_CUDA=1 bash .nsight-ai-port/run_performance.sh`), append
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
   file and the callers step 4 changed; never a path under `$NSIGHT_AI_PORT_BUILD_DIR` or a
   run's output file. Untracked files (the build trees, a run's
   output) stay untracked: never `git add` them to make a status
   empty.

## Compute Sanitizer

Phase 4d's command runs `NVCOMPILER_ACC_POOL_ALLOC=0 compute-sanitizer
--language fortran --padding 64`; translation.md says what each part
does there. The `compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md` covers this toolchain: "Build for
Attribution" (no extra flag is needed for `file:line` with
`nvfortran -cuda` on HPC SDK 25.7), "Run" (`--language fortran` prints
1-based thread and block indices for a CUDA Fortran kernel), and
"memcheck reports 0 errors, data is still corrupted → memory pool".

## NVTX / Profiling (Nsys Orchestrator)

- NVTX ranges come from the project's wrapper, `nvtx_markers.f90` at
  the source root (module `nvtx_markers_mod`), which Round 0 added to
  the original build by `flavors/fortran/nvtx.md`; that recipe also
  records the library directory and link flag as
  `NSIGHT_AI_PORT_NVTX_LIBDIR` and `NSIGHT_AI_PORT_NVTX_LINK` in
  `.nsight-ai-port/env.sh`. When the Make or CMake pattern above
  replaces that build, keep the same file: list `nvtx_markers.f90` in
  `SRCS` (CMake: in the library target's sources), give every file that
  `use`s it a dependency line on its object (Make), and drop the link
  lines Round 0 added, since the pattern's `LDLIBS` (CMake: the
  `NSIGHT_AI_PORT_NVTX_LIBDIR` block) links it on both paths. Never
  create a second wrapper. Copy the two env.sh values into
  `build_notes.txt` (`NVTX:`).
- A translated procedure carries its original's `function:` range; see
  Phase 4c in [translation.md](translation.md).

## Anti-Patterns

- Compiling a `.cuf` file without `-cpp` (its `#` lines are then
  errors) or without `-cuda`, or linking the GPU path without `-cuda`.
- Listing a `.cuf` file in a source list the CPU path compiles.
- Any project Fortran source compiled without `-cuda -gpu=...` on the
  GPU path: a call site cannot declare `device` arrays, and in
  `managed` mode its allocations are not managed.
- `-gpu=nordc`: a kernel can then no longer call a device procedure of
  another file.
- One module directory for both configurations, or `.mod` files left in
  the source tree.
- `-cuda`, `-gpu=...` or `-DUSE_CUDA` on external library builds.
- Hardcoding `-gpu=cc80` (or any `ccNN`) instead of detecting it.
- Defining the CMake option `USE_CUDA=ON` without the `-DUSE_CUDA`
  compile definition.
- CPU and GPU builds sharing one object tree or one CMake binary dir.
- `?=` for compiler variables; `make -e`; `make clean` in a build
  script.
- Reporting a build as successful on exit code alone, without the
  checks above.
