# Build Integration — Fortran do concurrent

How to add a `do concurrent` GPU path to an **existing** Fortran build
(C sources in the project keep building beside it).
Wire it **once**, the first time a phase needs a `USE_STDPAR=1` build:
Phase 3 when the round's plan has device utilities, otherwise Phase 4a.
Work through this file from [Build Notes to Capture](#build-notes-to-capture)
to [Correctness and performance scripts](#correctness-and-performance-scripts)
in order; every later procedure only needs
[Adding a translated function](#adding-a-translated-function).

Every flag below was taken from `nvfortran -help -stdpar`, `nvfortran
-help -gpu`, `nvfortran -help -Minfo`, `nvfortran -help -cpp` and
`nvfortran -help -module` of NVIDIA HPC SDK 25.7, and `-cpp` / `-J`
from the GNU Fortran manual. On another SDK version, confirm each with
the same commands.

Verified on NVIDIA HPC SDK 25.7 (`nvfortran` 25.7, CUDA 12.9) under WSL 2
with `memory_mode` `managed`; `unified` not run (programs built with it
stop at start-up on WSL 2); the sanitizer command of
[Phase 4d](translation.md#phase-4d-verify-numerical-correctness) (Compute Sanitizer 2025.2.1) on the
standalone test ended `ERROR SUMMARY: 0 errors` in `managed`.

## Principles

1. **Dual path** — the CPU build keeps the project's own Fortran
   compiler and flags, adding only `-cpp` so the call-site guards are
   preprocessed; the GPU path sits behind the include guard
   (`USE_STDPAR`).
2. **One switch** — `USE_STDPAR` is the only variable that comes from
   the environment. The Makefile or CMakeLists pins everything else:
   `:=` in Make, see
   [The build system owns compiler choice](../../../references/verification-guide.md#the-build-system-owns-compiler-choice).
3. **The NVHPC compilers build the whole GPU path** — on the GPU path
   `nvfortran -stdpar=gpu` compiles every project Fortran source
   (originals, translated files, device utilities, tests, the harness),
   `nvc` every C source, both with the same `-gpu=cc..,mem:<mode>`
   flags, and `nvfortran -stdpar=gpu` drives the link. Only heap data
   allocated in a unit the NVHPC compiler built with managed memory in
   effect is in managed memory
   ([The managed-mode rule](patterns.md#the-managed-mode-rule)).
4. **Two compilers, two module trees** — the CPU path keeps the
   project's compiler (often `gfortran`), the GPU path uses `nvfortran`.
   Their `.mod` files are incompatible (`nvfortran` stops on a
   `gfortran` one with `NVFORTRAN-F-0004-Corrupt or Old Module file`),
   so each configuration writes and reads only its own module
   directory, `$NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/mod`. The two never
   meet in one link, so the verification guide's advice to move the CPU
   path to the GPU vendor's compiler does not apply to this pack: the
   CPU path stays as the project built it.
5. **What the CPU compiler compiles** — the originals, the call-site
   files (their guards preprocessed by `-cpp`), the tests (the GPU block
   is under `#ifdef USE_STDPAR`), the device utilities (plain `pure`
   Fortran; `!$acc routine seq` is a comment to it) and the harness.
   The translated `{function}_stdpar.f90` files are GPU-only.
6. **Managed or unified only** — `MEMORY_MODE` is `managed` or
   `unified`; both patterns stop the build on any other value.
7. **Scope accelerator flags** — `-stdpar=gpu`, `-gpu=...` and
   `-DUSE_STDPAR` reach project sources only, never vendored or
   third-party code. See
   [Libraries built by another Fortran compiler](#libraries-built-by-another-fortran-compiler).
8. **Per-configuration trees** — CPU objects, modules and binaries go
   to `$NSIGHT_AI_PORT_BUILD_DIR/cpu/`, GPU ones to
   `$NSIGHT_AI_PORT_BUILD_DIR/gpu/`. Never clean unconditionally; see
   [Per-configuration build trees](../../../references/verification-guide.md#per-configuration-build-trees).
9. **New subdirectories** — translated sources live in
   `{parent}/stdpar/`; list them explicitly, since globs such as
   `src/*.f90` miss them.

## Build Notes to Capture

Record in `.nsight-ai-port/build_notes.txt` before editing the build:

```text
INCLUDE_GUARD: USE_STDPAR (or config.json:include_guard)
GUARD_NAME_FREE: <yes, from the check below>
HOST_DO_CONCURRENT: <none, or the lines patterns.md "do concurrent already in the source" found>
NVFORTRAN: <command -v nvfortran>, version=<first non-empty line of nvfortran --version>
CPU_FC: <the project's Fortran compiler and flags, unchanged on the CPU path, plus -cpp>
CPU_CC: <the project's C compiler and flags, or "no C sources">
CPU_MODFLAG: <-J for gfortran, -module for nvfortran or ifx>
GPU_CC: <compute_cap from nvidia-smi, dot removed, e.g. 12.0 -> 120>
MEMORY_MODE: <config.json:memory_mode, managed or unified> -> -gpu=cc<GPU_CC>,mem:<mode>
GPU_FFLAGS: -cpp -stdpar=gpu -gpu=cc<GPU_CC>,mem:<mode> -Minfo=stdpar -DUSE_STDPAR
GPU_CFLAGS: -gpu=cc<GPU_CC>,mem:<mode> -DUSE_STDPAR
BUILD_SYSTEM: make | cmake; how sources, tests and externals are listed
FOREIGN_FORTRAN_LIBS: <none, or each library built by another Fortran compiler; see below>
AMBIENT_FC / AMBIENT_CC: <values inherited from the shell, or "unset">
BUILD_TREES: $NSIGHT_AI_PORT_BUILD_DIR/cpu, $NSIGHT_AI_PORT_BUILD_DIR/gpu
RUN_BINARY: $NSIGHT_AI_PORT_BUILD_DIR/<cpu|gpu>/<program>
NVTX: <NSIGHT_AI_PORT_NVTX_LIBDIR and NSIGHT_AI_PORT_NVTX_LINK from env.sh, or "not used">
```

Check that the project does not already use the switch's name:

```bash
grep -rniw --exclude-dir=.git --exclude-dir=.nsight-ai-port USE_STDPAR . | head
```

No output: the name is free. Any output: stop before editing the
build, show the lines to the user and ask for another name for the
macro, for example `USE_GPU_PORT`, and write it to
`config.json:include_guard`. The new name replaces `USE_STDPAR` in the
preprocessor macro and the build-file variable only: the `#ifdef`
guards, the define (`-DUSE_GPU_PORT`; CMake:
`add_compile_definitions(USE_GPU_PORT)`), the Make variable
(`USE_GPU_PORT ?= 0` and every `ifeq ($(USE_GPU_PORT),1)` line) or the
CMake option (`option(USE_GPU_PORT ...)` and `if(USE_GPU_PORT)`), and
the commands that name it below.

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

The `-gpu=ccXY` values `nvfortran` 25.7 accepts are 35 50 60 61 70 75
80 86 89 90 100 120.

### Libraries built by another Fortran compiler

List every library the project links that it does not build from
source with the project's own build (a `-l` or `.a` on the link line, a
`find_package` or `target_link_libraries` target). For each one built
by a Fortran compiler other than `nvfortran` (`gfortran`, `ifx`):

- A `gfortran` library's objects link into the GPU build when the
  GFortran runtime is on the link line; without it the link stops with
  `undefined reference to '_gfortran_st_write'` (measured). Write it on
  the GPU path only. Make: add `LDLIBS += -lgfortran` to the
  `ifeq ($(USE_STDPAR),1)` block that holds `SRCS += $(STDPAR_SRCS)`,
  below the `LDLIBS :=` line; never to the first `ifeq`, whose values
  `LDLIBS :=` then wipes. CMake: add
  `target_link_libraries(<executable> PRIVATE gfortran)`, for every
  executable that links the library, to the `if(USE_STDPAR)` block
  placed after the targets (the one holding the translated
  `target_sources`); never to the first `if(USE_STDPAR)`, which comes
  before any target exists.
- Its `.mod` files cannot be read by `nvfortran`: a `use` of one of its
  modules stops the GPU build with `NVFORTRAN-F-0004-Corrupt or Old Module file`.
- An array it allocates is not managed: a `do concurrent` that touches
  it copies it to the GPU and back on every execution.

Record each as `FOREIGN_FORTRAN_LIBS: <library>: <compiler>: <module
used | objects only>: <arrays the translation targets touch, or none>`
and tell the user before wiring. A library built by `gfortran` and used
as objects only is wired as above. Stop and ask the user, before
wiring, for a library whose modules the project `use`s (it needs a
build by `nvfortran` for the GPU path: the user provides one or chooses
another target) and for one built by any other compiler (not measured).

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
  # nvfortran compiles every Fortran source, nvc every C source; nvfortran links.
  FC       := nvfortran
  CC       := nvc
  # Detected on the GPU path only. A CPU build must still succeed on a host
  # where nvidia-smi is unavailable.
  GPU_CC   := $(shell nvidia-smi --query-gpu=compute_cap --format=csv,noheader \
                2>/dev/null | head -1 | tr -d '.')
  ifeq ($(GPU_CC),)
    $(error Could not detect compute capability; pass GPU_CC=NN explicitly)
  endif
  GPUFLAGS := -gpu=cc$(GPU_CC),mem:$(MEMORY_MODE)
  FFLAGS   := -O2 -cpp -stdpar=gpu $(GPUFLAGS) -Minfo=stdpar -DUSE_STDPAR
  CFLAGS   := -O2 $(GPUFLAGS) -DUSE_STDPAR
  LDFLAGS  := -stdpar=gpu $(GPUFLAGS)
  MODFLAG  := -module
else
  CONFIG   := cpu
  # The project's own compilers and flags, plus -cpp for the call-site guards.
  FC       := gfortran
  CC       := gcc
  FFLAGS   := -O2 -cpp
  CFLAGS   := -O2
  LDFLAGS  :=
  # Where this compiler writes .mod files: gfortran -J, nvfortran and ifx -module.
  MODFLAG  := -J
endif

OBJDIR := $(BUILD_ROOT)/$(CONFIG)/obj
MODDIR := $(BUILD_ROOT)/$(CONFIG)/mod
BINDIR := $(BUILD_ROOT)/$(CONFIG)

# Every project source (.f90, .F90 or .c) except the one holding the
# program, and every {parent}/stdpar/device_utils.f90 (both paths).
SRCS        := src/physics/solver.f90
# GPU path only: one entry per {parent}/stdpar/{function}_stdpar.f90.
STDPAR_SRCS := src/physics/stdpar/compute_kernel_stdpar.f90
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

ifeq ($(USE_STDPAR),1)
  SRCS += $(STDPAR_SRCS)
endif
OBJS        := $(patsubst %,$(OBJDIR)/%.o,$(basename $(SRCS)))
HARNESS_OBJ := $(OBJDIR)/stdpar/test/compare_field.o

# Standalone tests: one entry here and one link rule below per test.
TESTS := $(BINDIR)/test_compute_kernel

.PHONY: all
all: $(BINDIR)/myproj $(TESTS)

$(BINDIR)/myproj: $(OBJDIR)/src/main.o $(OBJS)
	$(FC) $(LDFLAGS) $^ $(LDLIBS) -o $@

$(BINDIR)/test_compute_kernel: \
    $(OBJDIR)/src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.o \
    $(OBJS) $(HARNESS_OBJ)
	$(FC) $(LDFLAGS) $^ $(LDLIBS) -o $@

$(OBJDIR)/%.o: %.f90 $(DEPS)
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) $(MODFLAG) $(MODDIR) -I$(MODDIR) -c $< -o $@

$(OBJDIR)/%.o: %.F90 $(DEPS)
	@mkdir -p $(dir $@) $(MODDIR)
	$(FC) $(FFLAGS) $(MODFLAG) $(MODDIR) -I$(MODDIR) -c $< -o $@

$(OBJDIR)/%.o: %.c $(DEPS)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -c $< -o $@

# Module dependencies: the object of a file that `use`s a project module
# depends on the object of the file that defines it, so `make -j`
# writes each .mod before a file that reads it is compiled.
$(OBJDIR)/src/main.o: $(OBJDIR)/src/physics/solver.o
$(OBJDIR)/src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.o: \
    $(OBJDIR)/src/physics/solver.o $(HARNESS_OBJ)
ifeq ($(USE_STDPAR),1)
$(OBJDIR)/src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.o: \
    $(OBJDIR)/src/physics/stdpar/compute_kernel_stdpar.o
endif

# The project's own run and clean targets, rewritten for the trees.
.PHONY: run clean
run: $(BINDIR)/myproj
	$(BINDIR)/myproj
clean:
	rm -rf $(BINDIR)
```

- Wiring the build before any procedure or utility is translated
  (Phase 3, or 4a)? Leave `STDPAR_SRCS` and `TESTS` empty and write
  none of the dependency lines for files that do not exist yet: their
  sources do not exist. Device-utils Step 5 and Phase 4b step 6 add the
  entries.
- Write the dependency lines from the sources: list each file's `use`
  statements, `grep -niE '^[[:space:]]*use[[:space:]]*(,[^:]*::)?[[:space:]]*[a-z]' <file>`,
  and find the file that defines each project module,
  `grep -rliE '^[[:space:]]*module[[:space:]]+<name>[[:space:]]*$' --include='*.[fF]90' .`.
  A module of the compiler (`iso_fortran_env`, `iso_c_binding`) has no
  file and no line.
- A project with no `run` or `clean` target leaves those lines out.
- A project without C sources keeps the `CC` / `CFLAGS` lines and the
  `%.c` rule; they are unused. C sources cannot hold `do concurrent`;
  `nvc` with the same `-gpu=` flags makes their allocations managed.
- `CPU`: `FC`, `CC`, `FFLAGS`, `CFLAGS` and `MODFLAG` are the project's
  own. If the project already builds with `nvfortran`, keep it on the
  CPU path, without `-stdpar` and `-gpu=`, with `MODFLAG := -module`.
- Every object depends on the Makefile (in `DEPS`), so every edit to
  the Makefile rebuilds the configuration's tree on its next build.
- `make` (the build script's call) builds the program **and** every
  test, in both configurations. A test built with `USE_STDPAR=0` runs
  the reference only; that build proves the guards are right.
- `GPU_CC := $(shell ...)` yields to `make GPU_CC=120` on the command
  line, for a build host without a GPU.
- Export variables to sub-makes when the tree uses recursive Make.

### Adding a translated function

For each new `{function}` (Phase 4b), and each new device-utils test
(Phase 3):

1. Append `{parent}/stdpar/{function}_stdpar.f90` to `STDPAR_SRCS`
   (a `device_utils.f90` goes to `SRCS` instead: both paths compile it).
2. Append `$(BINDIR)/test_{function}` to `TESTS` and add its link rule,
   copying the one above with the test's own object path. A
   device-utils test links no harness: leave `$(HARNESS_OBJ)` out of its
   rule.
3. Add the dependency lines: the test object on the original's object
   and (a procedure's test) on `$(HARNESS_OBJ)`; on the GPU path (inside
   `ifeq ($(USE_STDPAR),1)`), the test object on the translated object,
   and the translated object on the object of every project module it
   `use`s: the device-utils modules, the NVTX wrapper module
   (`nvtx_markers.f90`), and the modules holding the kinds, types and
   constants the original's interface uses. The `use` grep under
   [Make Patterns](#make-patterns) lists them.
4. Phase 4e: the object of the file holding the call site depends on
   the translated object, inside `ifeq ($(USE_STDPAR),1)`.
5. Confirm the original's source is in `SRCS`: the test links it as the
   reference.

CMake: add the translated source to the `target_sources` call (a
device-utils file goes into the library on both paths), and the test's
`add_executable` / `target_link_libraries` lines (see
[CMake Patterns](#cmake-patterns)). CMake orders module builds itself.

The test binary lands at `$NSIGHT_AI_PORT_BUILD_DIR/gpu/test_{function}`
on the GPU path and `$NSIGHT_AI_PORT_BUILD_DIR/cpu/test_{function}` on
the CPU path.

## CMake Patterns

CMake fixes the compilers when a binary directory is configured, so the
build script configures the GPU directory with `nvfortran` and `nvc`
and passes `config.json:memory_mode` on every configure (see
[Correctness and performance scripts](#correctness-and-performance-scripts));
the CMakeLists checks both. Put this block **before** the first
`add_library` / `add_executable`, so its settings reach every target:

```cmake
option(USE_STDPAR "Build the Fortran do concurrent GPU path" OFF)
# Set by the build script from config.json on every configure. A value
# given once is cached in the binary directory and wins over this default.
set(MEMORY_MODE "managed" CACHE STRING "config.json:memory_mode")
# Every Fortran source is preprocessed (the call-site guards), on both paths.
set(CMAKE_Fortran_PREPROCESS ON)
# One module directory per binary directory, so per configuration.
set(CMAKE_Fortran_MODULE_DIRECTORY ${CMAKE_BINARY_DIR}/mod)

if(USE_STDPAR)
  if(NOT CMAKE_Fortran_COMPILER_ID STREQUAL "NVHPC")
    message(FATAL_ERROR "USE_STDPAR=ON needs nvfortran: configure with -DCMAKE_Fortran_COMPILER=nvfortran")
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
  set(GPU_FLAGS -gpu=cc${GPU_CC},mem:${MEMORY_MODE})
  add_compile_definitions(USE_STDPAR)         # so #ifdef USE_STDPAR works
  add_compile_options(${GPU_FLAGS} "$<$<COMPILE_LANGUAGE:Fortran>:-stdpar=gpu;-Minfo=stdpar>")
  add_link_options(-stdpar=gpu ${GPU_FLAGS})
endif()
# NVTX library, when flavors/fortran/nvtx.md recorded it in env.sh.
if(DEFINED ENV{NSIGHT_AI_PORT_NVTX_LIBDIR})
  add_link_options(-L$ENV{NSIGHT_AI_PORT_NVTX_LIBDIR} -Wl,-rpath,$ENV{NSIGHT_AI_PORT_NVTX_LIBDIR})
  link_libraries($ENV{NSIGHT_AI_PORT_NVTX_LINK})
endif()
```

Then, after the targets exist, add the translated sources and tests
(here the project's library target is `solver_lib`):

```cmake
if(USE_STDPAR)
  target_sources(solver_lib PRIVATE src/physics/stdpar/compute_kernel_stdpar.f90)
endif()
add_library(compare_field STATIC stdpar/test/compare_field.f90)  # once per port
add_executable(test_compute_kernel
  src/physics/stdpar/test/test_compute_kernel/test_compute_kernel.F90)
target_link_libraries(test_compute_kernel PRIVATE solver_lib compare_field)
```

- The CMake option `-DUSE_STDPAR=ON` does not define the preprocessor
  macro by itself; `add_compile_definitions(USE_STDPAR)` does.
- `CMAKE_Fortran_PREPROCESS` needs CMake 3.18 or newer; it adds the
  compiler's own preprocessing flag to every Fortran source.
- CMake scans `use` statements and builds modules in order, also under
  `-j`; no dependency lines are written.
- A project whose sources all sit in one executable target (no
  library) gets one: move every source except the one holding the
  `program` into `add_library(<name>_lib STATIC ...)` and link the
  executable and the tests with it. Commit that as part of the wiring.
- A project with C sources names C in `project(... Fortran C)`; the C
  check above then requires `nvc` on the GPU path, and C files get the
  `-gpu=` flags without `-stdpar`. Without C sources it never fires.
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
- **CMake:** one binary directory per configuration, both configured
  with the Unix Makefiles generator; the GPU one is configured with
  `nvfortran` and `nvc`, and gets `config.json:memory_mode` on every
  run, so the cached value always matches the config:
  ```bash
  #!/usr/bin/env bash
  set -e
  if [ "${USE_STDPAR:-0}" = "1" ]; then
    MEMORY_MODE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["memory_mode"])' \
      "$NSIGHT_AI_PORT_SOURCE_DIR/.nsight-ai-port/config.json")
    CONFIG=gpu
    DEFINES="-DUSE_STDPAR=ON -DCMAKE_Fortran_COMPILER=nvfortran -DCMAKE_C_COMPILER=nvc -DMEMORY_MODE=$MEMORY_MODE"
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
  if [ "${USE_STDPAR:-0}" = "1" ]; then CONFIG=gpu; else CONFIG=cpu; fi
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
- Do not add `make clean`. Do not put `USE_STDPAR`, `-stdpar=gpu` or
  `-gpu=...` in `env.sh`; it holds static paths only.
- Do not add `-gpu=fastmath` to a verification build.

## Verify the build did what you asked

After the first build of each configuration, confirm it rather than
trusting exit code 0. First write the GPU path's commands to a file,
from the source root, with the block for the project's build system:

```bash
source .nsight-ai-port/env.sh
C="$NSIGHT_AI_PORT_BUILD_DIR/gpu/build_commands.txt"
# Make: prints every command of the GPU path and builds nothing.
make -n -B USE_STDPAR=1 > "$C" 2>&1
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
# Which compilers run on the GPU path? Expect nvfortran (and nvc with C sources) only.
awk '{for (i = 1; i <= NF; i++) if (i == 1 || $(i-1) == "&&") {c = $i; sub(/.*\//, "", c); if (c ~ /^(nvfortran|nvc|nvc\+\+|gfortran|gcc|g\+\+|cc|c\+\+|ifx|ifort|flang|flang-new|f95)$/) print c}}' "$C" | sort | uniq -c
# Did the guard reach the compiles, and -stdpar=gpu every nvfortran command?
grep -c -- -DUSE_STDPAR "$C"                                         # expect > 0
grep -E '(^|[ /])nvfortran ' "$C" | grep -vc -- '-stdpar=gpu'        # expect 0
```

A compiler other than `nvfortran` and `nvc` in the first count, a
second count of `0`, or a third count above `0`, is a wiring defect: a
source or a link that misses the GPU flags. Find it in `$C` and fix the
build file (CMake: the block of [CMake Patterns](#cmake-patterns)
placed after a target, or a target outside its scope). That the GPU
code runs is Phase 4d's launch count, never this check.

## Memory modes

`MEMORY_MODE` (Make: the Makefile line; CMake: the build script reads
it from `config.json`) must equal `config.json:memory_mode`.

| `memory_mode` | `-gpu=` | Code (see [patterns.md](patterns.md)) | Verified (HPC SDK 25.7, WSL 2) |
|---------------|---------|-----------------------|----------|
| `managed` | `ccNN,mem:managed` | arrays allocated in units the NVHPC compiler built with managed memory in effect | yes |
| `unified` | `ccNN,mem:unified` | the same | no: on WSL 2 the binary builds, then stops at start-up |
| `separate` | never written | not available for stdpar | the build patterns stop with an error |

- `managed` covers heap data allocated in a unit the NVHPC compiler
  built with managed memory in effect (here: `nvfortran -stdpar=gpu
  -gpu=mem:managed`, `nvc -gpu=mem:managed`). Any other array a `do
  concurrent` touches is copied to the GPU and back on every execution
  of the loop; Phase 4d's transfer count finds it.
- `unified` needs HMM or a coherent platform (Grace Hopper). Where the
  platform lacks it, every `-gpu=mem:unified` binary stops at start-up
  with `Accelerator Fatal Error: The application was compiled with
  -gpu=unified, but this platform does not support Unified Memory.`
  Record that in `build_notes.txt` and switch to `managed` with the
  user's approval, by [Changing the memory mode](#changing-the-memory-mode).
- Where `nvaccelinfo` reports `Concurrent Managed Memory: No`, expect
  a fixed cost per `do concurrent` execution in `managed` mode. Measured
  on NVIDIA HPC SDK 25.7 under WSL 2 with an RTX 5070 Laptop GPU (which
  reports `No`), for the 1-D advection program of patterns.md (32768
  cells, 32768 steps, two runs each): the CPU build (`gfortran -O2`)
  1.2 to 1.7 s; `managed` with only the call swapped (the copy
  `u = u_new` left on the host) 128 and 134 s; `managed` with that copy
  also written as a `do concurrent` 256 and 575 s, since each step then
  runs two loops on the GPU. Other platforms differ; see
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
3. Update the `MEMORY_MODE`, `GPU_FFLAGS` and `GPU_CFLAGS` lines of
   `build_notes.txt`.
4. The translated code stays as it is: both modes take the same code.
   A caller loop follows
   [Calls inside a loop](patterns.md#calls-inside-a-loop--host-statements-between-calls)
   again, platform check included: a `residency-deferred:` line it no
   longer needs is removed from `progress.json:notes`.
5. Build the GPU tree and confirm that every object was rebuilt for the
   new mode. Make: before the build, `make -n USE_STDPAR=1` must list a
   compile line, with `mem:<new mode>`, for every source. CMake: the
   build's output must show a `Building Fortran object` (or `Building C
   object`) line for every source.
6. For every procedure with `phases.accelerate: true`, re-run Phase 4d's
   verify and Phase 4e's dual-path verification.
7. Append `memory-mode: <old> -> <new>` to `progress.json:notes`, then
   commit the config, the build file and the port state by path
   (`git add -- .nsight-ai-port Makefile`, naming `CMakeLists.txt` for
   CMake, and the caller's file when step 4 changed it) with
   `git commit -m "memory mode: <old> -> <new>"`.
8. Set `progress.json:last_working_commit` to that commit's SHA, as
   after a Phase 4e commit. Every `status` field (top level, problems,
   procedures) and every `phases` flag stays as it is. Phase 5 is not
   re-run as part of the change: on a port under way, the round's own
   Phase 5 measures the new mode; on a finished port, build and time
   one GPU run of each problem's performance pair (single mode:
   `USE_STDPAR=1 bash .nsight-ai-port/build_performance.sh`, then
   `time USE_STDPAR=1 bash .nsight-ai-port/run_performance.sh`), append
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
   file and the caller's file when step 4 changed it; never a path under `$NSIGHT_AI_PORT_BUILD_DIR` or a
   run's output file. Untracked files (the build trees, a run's
   output) stay untracked: never `git add` them to make a status
   empty.

## Compute Sanitizer attribution

The `compute-sanitizer-diagnose-cuda-bugs` skill's
`references/toolchains.md` covers HPC-compiler builds, including the
flag for `file:line` in a report. On HPC SDK 25.7 a `-O2 -stdpar=gpu`
build already reported the `.f90` file and line of the offending loop
without it.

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

- Compiling `{parent}/stdpar/*_stdpar.f90` with anything other than
  `nvfortran -stdpar=gpu`: `gfortran`, `nvfortran` without the flag and
  `nvfortran -stdpar=multicore` all build a "GPU" procedure that runs on
  the host and passes its test.
- Linking the GPU path with `gfortran`, or with `nvfortran` without
  `-stdpar=gpu`.
- Any project source built by `gfortran` or `gcc` on the GPU path: its
  arrays are not managed, and every loop that touches them copies them.
- One module directory for both configurations, or `.mod` files left in
  the source tree.
- `-gpu=mem:separate` with `-stdpar=gpu`: it builds and runs, copying
  every array of every loop on every execution.
- `-stdpar=gpu`, `-gpu=...` or `-DUSE_STDPAR` on external library builds.
- Hardcoding `-gpu=cc80` (or any `ccNN`) instead of detecting it.
- Defining the CMake option `USE_STDPAR=ON` without
  `add_compile_definitions(USE_STDPAR)`.
- CPU and GPU builds sharing one object tree or one CMake binary dir.
- `?=` for compiler variables; `make -e`; `make clean` in a build
  script.
- Reporting a build as successful on exit code alone, without the
  checks above.
