# C Sources: C Projects — C/C++

Language docs: `flavors/cpp/`. Read this file when
`config.json:source_dialect` is `c` (a C project, set in Q1b of
[setup-guide.md](../../references/setup-guide.md#q1b-detect-source-language--from_lang-source_dialect)).
It holds the C rules that are the same for every C/C++ pack. Why the
test `main` is C, and which of the two cases below applies, is in
[A C project](../../references/verification-guide.md#a-c-project-source_dialect-c).

- **The pack's `translation.md` has a section "C sources".** The
  translated file is C. That section gives the pack's file names, its
  C compiler and its Phase 4b–4e snippets in C; the section "C sources"
  of its `build-integration.md` gives the build. This file gives the
  rest: [Language](#language), [C forms of C++ constructs](#c-forms-of-c-constructs)
  and [The C harness](#the-c-harness).
- **It has none.** The translated file stays C++; every other file the
  port writes is C. Read [A pack with no C form](#a-pack-with-no-c-form)
  as well as the three sections named above.

## Language

Every C file the port writes is C99, the test `main` among them.
Pointer parameters of a translated C function take `restrict`, in its
declaration and in its definition. Leave `restrict` off two pointer
parameters through which a call site passes the same or overlapping
arrays (a C99 rule: no run here covers an aliasing call). C has no
references, templates, classes, namespaces, overloads or default
arguments.

**A project built as C89.** If the project's C flags select a standard
older than C99 (`-std=c89`, `-std=c90`, `-ansi`, `-std=gnu89`,
`-std=gnu90`), replace that flag on both build paths, before the first
file of the port is written: `-std=c99` for `-std=c89`, `-std=c90` and
`-ansi`, `-std=gnu99` for `-std=gnu89` and `-std=gnu90`. Then run the
CPU build and `run_correctness.sh`, record the change in
`.nsight-ai-port/build_notes.txt`, and commit it on its own. With
`nvc` 25.7 and `gcc` 13.3, a file with `restrict` parameters and a
`for (size_t i = 0; ...)` loop failed to compile under `gcc -std=c89`,
`gcc -ansi`, `gcc -std=gnu89`, `nvc -std=c89` and `nvc -std=gnu89`,
and `nvc` rejected `-ansi` as an unknown switch; under `-std=c99` and
`-std=gnu99` both compilers built that file and a C89-style project
file. `-std=c90` and `-std=gnu90` name the same standards as `c89` and
`gnu89` and were not run. In a CMake project whose standard comes from
`CMAKE_C_STANDARD` or a target's `C_STANDARD` property, the action is
the same: change `90` to `99`, and leave `CMAKE_C_EXTENSIONS` /
`C_EXTENSIONS` as they are. With CMake 3.28 and `gcc`, `90` passed
`-std=gnu90` (extensions on) or `-std=c90` (off) and the file above
failed to compile; `99` passed `-std=gnu99` or `-std=c99` and it
compiled.

## C forms of C++ constructs

A pack's snippets are C++. Write each C++ construct in them in its C
form:

| C++ in a snippet | C |
|------------------|---|
| `#include <cstdio>`, `<cmath>`, `<vector>`, `<cstring>` | `#include <stdio.h>`, `<math.h>`, `<stdlib.h>`, `<string.h>` |
| `std::printf`, `std::sin`, `std::fabs`, `std::fmax` | `printf`, `sin`, `fabs`, `fmax` |
| `int main()` | `int main(void)` |
| `std::vector<T> v(m);`, then `v.data()` | `T *v = malloc((size_t)m * sizeof *v);` with a `NULL` check that returns `1`, then `v`; `free(v)` before the function's last `return` |
| `std::vector<T> v(m, 0.0);` | `T *v = calloc((size_t)m, sizeof *v);`, with the same `NULL` check and `free` |
| `v.size()` | the element count the test holds in a `size_t n` |
| `for (double x : v)` | `for (size_t i = 0; i < n; ++i)` over `v[i]` |
| `static bool marker_printed = false;`, `marker_printed = true;` | `static int marker_printed = 0;`, `marker_printed = 1;` |
| an `inline` device utility | a `static inline` one (run with `nvc` and `gcc`; a plain C99 `inline` definition, not run, can leave an undefined reference) |
| `#include <nvtx3/nvtx3.hpp>` and `nvtx3::scoped_range fn{"<name>"};` | `#include <nvtx3/nvToolsExt.h>` and `nvtxRangePushA("<name>");`, with `nvtxRangePop();` before every `return` of the function and at its end ([nvtx.md](nvtx.md#c-sources-configjsonsource_dialect-is-c)) |
| a container assignment `u = u_new;` | `memcpy(u, u_new, n * sizeof *u);` (`<string.h>`): the same host statement |
| a member `p_` or `this` inside a GPU region | a struct field (`s->p`, `s.p`): the same rule, a local taken before the region |
| `#include "compare_field.hpp"` and the `nsight_ai_port::` calls | `#include "compare_field.h"` and the calls of [The C harness](#the-c-harness) |
| a pack's `.cpp` and `.hpp` file of the port (the original, the test, the harness) | `.c` and `.h` |

## The C harness

The comparison harness of a C project is
`assets/test-harness/compare_field.h`, copied once per port into the
directory where the pack's Phase 4d copies `compare_field.hpp`, under
the same rule. Its contract, the C form of the C++ one:

| Call | What it does |
|------|--------------|
| `nsight_ai_port_tolerances_for(sizeof(double))` | element-size defaults (`sizeof(float)` for a `float` field), then `WMAD_TOL` / `ABS_TOL` / `REL_TOL` / `REL_FLOOR` / `MAX_REL_CHECK` from the environment |
| `nsight_ai_port_compare_field_f64(candidate, reference, n, &tol, weights)` | a `double` field (`nsight_ai_port_compare_field_f32`: a `float` one); `weights` is the cell volume or area on a non-uniform mesh, `NULL` on a uniform one |
| `nsight_ai_port_report_and_gate(&result, &tol, label)` | prints `wmad`, `max_rel`, `n_exceed` of `n_total`, and the worst flat index; returns `1` on pass, `0` on failure |

The C form of a pack's Phase 4d comparison, for one `double` output:

```c
#ifdef USE_{FRAMEWORK}
  {
    double *output_candidate = calloc(n, sizeof *output_candidate);
    const nsight_ai_port_tolerances tol =
        nsight_ai_port_tolerances_for(sizeof(double));
    nsight_ai_port_compare_result result;
    if (output_candidate == NULL) return 1;
    compute_kernel_{framework}(input, output_candidate, nx, ny, nz);
    result = nsight_ai_port_compare_field_f64(output_candidate,
                                              output_reference, n, &tol, NULL);
    if (!nsight_ai_port_report_and_gate(&result, &tol, "compute_kernel"))
      return 1;
    free(output_candidate);
  }
#endif
```

`USE_{FRAMEWORK}` is `config.json:include_guard`. Each further output
is one more `nsight_ai_port_compare_field_f64` and
`nsight_ai_port_report_and_gate` pair, with its own label.

## A pack with no C form

The translated file stays C++, under the pack's own file names and
compiler. The rest is C.

**Its header.** The C call site and the C test include it, so it
compiles as C: C types only, and the declaration inside an `extern "C"`
block that only C++ sees. The translated C++ file includes it before
its definition, which then has C linkage:

```c
#pragma once
#ifdef __cplusplus
extern "C" {
#endif
void compute_kernel_{framework}(const double *input, double *output,
                                int nx, int ny, int nz);
#ifdef __cplusplus
}
#endif
```

**Setup and teardown.** A C++ statement that the pack writes into the
test `main` or the caller, such as a library's initialize and finalize
calls (or a scope guard that makes them), goes into an `extern "C"`
function defined in the translated C++ file: `void
{function}_{framework}_initialize(void)` and `void
{function}_{framework}_finalize(void)`, declared in the header's
`extern "C"` block above. The C test `main` and the C caller call them
under `#ifdef {include_guard}`: initialize as the first statement of
`main`, finalize after the last translated call and before `main`
returns.

**The test** is `test_{function}.c`, at the path the pack gives its
`.cpp` test, written from the pack's Phase 4b and 4d snippets with
[C forms of C++ constructs](#c-forms-of-c-constructs) and
[The C harness](#the-c-harness).

**Building the C files.** Where the pack's `build-integration.md` gives
C sources a compiler on the GPU path, it compiles them. Where it gives
none, the C files need a rule of their own: without it, Make's built-in
rule, or a C++ link line given the `.c` file, compiles them without the
guard, the guarded call site and the test's guarded block compile away,
the test prints `TEST PASSED` with no `VERIFICATION` line, and the GPU
run prints no marker.

*Make.* Put this block after the pack's Make pattern, which supplies
`CONFIG`, `OBJDIR`, `CXX`, `CXXFLAGS`, `LDLIBS` and the rule for the
translated file. Fill in the four file lists and the project's own C
compiler, C flags and link libraries; `{ext}` is the extension of the
pack's translated file, and `{include_guard}` is `config.json:include_guard`.
With the sources at the source root, `{parent}` is `.`.

```makefile
# The project's C files, and the pack's translated file (GPU path only).
C_SRCS   := {parent}/{source}.c
C_MAIN   := {parent}/main.c
C_TEST   := {parent}/{framework}/test/test_{function}/test_{function}.c
GPU_SRCS := {parent}/{framework}/{function}_{framework}.{ext}

# The project's own C compiler and C flags; the guard on the GPU path.
CC         := gcc
CFLAGS     := -O2 -std=c99
C_INCLUDES := -I{parent} -I{parent}/{framework} -I{framework}/test
ifneq ($(NSIGHT_AI_PORT_NVTX_INC),)
  C_INCLUDES += -I$(NSIGHT_AI_PORT_NVTX_INC)
endif
ifeq ($({include_guard}),1)
  CFLAGS   += -D{include_guard}
else
  GPU_SRCS :=
endif

C_BINDIR  := $(NSIGHT_AI_PORT_BUILD_DIR)/$(CONFIG)
c_obj      = $(addprefix $(OBJDIR)/,$(addsuffix .o,$(basename $(1))))
PORT_OBJS := $(call c_obj,$(C_SRCS) $(GPU_SRCS))

.PHONY: all
all: $(C_BINDIR)/{program} $(C_BINDIR)/test_{function}

$(OBJDIR)/%.o: %.c
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(C_INCLUDES) -c $< -o $@

# Linked by the pack's C++ driver; the project's own libraries at the end.
$(C_BINDIR)/{program}: $(call c_obj,$(C_MAIN)) $(PORT_OBJS)
	@mkdir -p $(dir $@)
	$(CXX) $^ -o $@ $(LDLIBS) -lm

$(C_BINDIR)/test_{function}: $(call c_obj,$(C_TEST)) $(PORT_OBJS)
	@mkdir -p $(dir $@)
	$(CXX) $^ -o $@ $(LDLIBS) -lm
```

*CMake.* Name C beside the pack's languages in the project line:

```cmake
project({project} C CXX)
```

Then, after the part of the pack's CMake block that ends at its first
`endif()` (the part that defines the option and the guard), add the
targets. `{gpu_library}` is the library target
the pack's block links (its `target_link_libraries` line):

```cmake
set(C_SRCS {parent}/{source}.c)
set(GPU_SRCS {parent}/{framework}/{function}_{framework}.{ext})
add_executable({program} {parent}/main.c ${C_SRCS})
add_executable(test_{function}
  {parent}/{framework}/test/test_{function}/test_{function}.c ${C_SRCS})
foreach(t {program} test_{function})
  target_include_directories(${t} PRIVATE
    ${CMAKE_SOURCE_DIR}/{parent} ${CMAKE_SOURCE_DIR}/{parent}/{framework}
    ${CMAKE_SOURCE_DIR}/{framework}/test $ENV{NSIGHT_AI_PORT_NVTX_INC})
  target_link_libraries(${t} PRIVATE m)
  if({include_guard})
    target_sources(${t} PRIVATE ${GPU_SRCS})
    target_link_libraries(${t} PRIVATE {gpu_library})
  endif()
endforeach()
```

The pack's `add_compile_definitions` reaches the C files of these
targets as it reaches C++ ones.

**Checking the build.** On the GPU path the compiler check of
[Verify the build did what you asked](../../references/verification-guide.md#verify-the-build-did-what-you-asked)
shows the project's C compiler on every C compile command, the pack's
compiler on the translated file, and the pack's C++ driver on the
links.

**What was run.** HPC SDK 25.7 (CUDA 12.9) and Kokkos 4.7 under WSL 2,
`separate`, with a C program whose sources sit at the source root
(`{parent}` = `.`), a C test `main` using `compare_field.h`, and the
translated function in the pack's language, for two packs without a C
form: one whose build compiles CUDA with `nvcc` and links with `g++`,
and one whose build compiles and links with the `nvcc_wrapper`
compiler wrapper and needs the initialize and finalize calls above.
For each, the build file was the pack's own pattern followed by the
blocks above, taken from this file with the placeholders filled in.
Three things were added that these blocks do not give: in the wrapper
pack's Make pattern, its library install-path variable was set to that
host's install path; the CMake run of the `nvcc` pack began with a
`cmake_minimum_required` line, standing in for the project's own
CMake file (the fixture has none); and the initialize and finalize
declarations of [Setup and teardown](#a-pack-with-no-c-form) were
written into the header by the run script. The wrapper's `-arch` flag
is described below.
- Make, on a fresh tree, the CPU path first: `gcc` compiled the three
  C files, `g++` linked, and the test and the program passed. On the
  GPU path the compiler check counted `gcc` for the C files, the pack's
  compiler for the translated file and its C++ driver for the links
  (`nvcc` and `g++`; `nvcc_wrapper` for both); the guard
  reached the C files; the standalone test printed
  `VERIFICATION PASSED`, the program printed the marker, and the
  sanitizer ended `ERROR SUMMARY: 0 errors`. The wrapper's Make pattern
  also needed `-arch=sm_<compute capability>` on its compile line, for
  C and C++ sources alike: without it, a C++ program built with that
  pattern stopped at its first kernel with
  `cudaErrorUnsupportedPtxVersion` on that host.
- CMake, with the project line and the targets block above after the
  part of the pack's CMake block that ends at its first `endif()` (the
  part that defines the option and the guard): the CPU
  configuration's test passed, and the GPU configuration's test printed
  `VERIFICATION PASSED`, the program printed the marker, and the
  sanitizer ended `ERROR SUMMARY: 0 errors`. With the CUDA toolkit's
  `CUDA::cudart` target the GPU binaries ran on that host only with the
  CUDA library directory on `LD_LIBRARY_PATH`: they were linked without
  a run path.

A pack whose build gives C sources `nvc` on the GPU path was run in
`managed`: the standalone test printed `VERIFICATION PASSED`; the same
objects linked by `nvc` instead of the pack's `nvc++` link command
failed with undefined C++ library symbols.
