# Building a program with a device port

## A switch reaches every compiler that compiles a file naming it

- Each compiler in the build preprocesses by its own rules, and a build system may run its own
  preprocessing step before the compiler. A switch that reaches the device compile but not the
  compile of the call site compiles out the dispatch: the program links, runs the original,
  and passes its gate on unported code. The source language's domain has its compilers' rules.
- Confirm the switch reached each compile line for the configuration under test (`make -n`,
  the build log) rather than inferring it from a successful build. A device-ran marker or a
  launch in an nsys timeline is the runtime confirmation.
- **A recursive Make build passes the switch to a sub-make only when it is exported**
  (`export USE_X`, or on the `$(MAKE)` line); otherwise the sub-make's files compile the
  original.
- **A CMake `option(USE_X ...)` defines no macro.** `-DUSE_X=ON` sets a CMake variable; `#ifdef
  USE_X` sees it only through `target_compile_definitions` or `add_compile_definitions`.
- Vendored and third-party code builds without the device compiler, device include paths or the
  switch. A vendored library that tests a macro of the same name changes behaviour with it.

## Which compiler ran

- In Make, `CC ?= gcc` loses to a `CC` (or `CXX`, `FC`, `NVCC`) left in the environment, and the
  build silently uses another compiler; `CC := gcc` wins over the environment and still yields
  to `make CC=...` on the command line; `override CC := ...` wins over both. `make -e` puts the
  whole environment above the Makefile. Compiler choices are pinned with `:=` in the build
  files, with the switch itself (`USE_X ?= 0`) left settable from the environment.
- One switch on the command line selects the configuration; compilers, flags and object
  locations live in the build files, version-controlled.
- `make -n` or the build log shows which compiler compiled each file.

## Linking

- The compiler that owns the program's entry point drives the link, and it adds the device
  runtime and any other language's runtime the moved code needs.
- New object files are added to whatever the build uses to collect objects — an archive rule,
  an object list, a CMake target. Pattern rules and globs often miss files in new
  subdirectories.
- The device architecture is `$NSIGHT_CUDA_ARCH` (e.g. `90`), never `native` or the GPU detected
  at build time: `-gencode arch=compute_$NSIGHT_CUDA_ARCH,code=[sm_$NSIGHT_CUDA_ARCH,compute_$NSIGHT_CUDA_ARCH]`
  with nvcc, `-gpu=cc$NSIGHT_CUDA_ARCH` with nvfortran / nvc++.
- `--use_fast_math` and other reduced-accuracy flags change device math and are not used in a
  build whose results are being compared for correctness.

## Build trees

The original, any intermediate CPU form, and on-device configurations build into separate
object trees, or the build is fully cleaned between them. Two configurations sharing objects
link a program that is part one and part the other — results identical across configurations,
or no kernel in a profile, are the symptoms. Compiled interface files (module files,
precompiled headers) are part of this: a changed interface with a stale file from another
configuration compiles against the wrong interface.

A partial rebuild links stale objects when the switch reached only some files, the compiler
changed, or a CMake source list changed (delete `CMakeCache.txt`). Two CMake configurations
sharing one binary directory reuse the first one's cache. A project build script that skips
compiling when the binary already exists leaves the previous binary in place.

## Rebuild cost

A large code's rebuild is often dominated by a few big files that depend on many others.
Changing a widely used interface recompiles everything that uses it. A port that adds new
files and a call-site switch, without changing shared interfaces, keeps the rebuild small.
