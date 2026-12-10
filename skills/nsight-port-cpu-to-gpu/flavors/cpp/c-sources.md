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
`gnu89` and were not run.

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

**The test** is `test_{function}.c`, at the path the pack gives its
`.cpp` test, written from the pack's Phase 4b and 4d snippets with
[C forms of C++ constructs](#c-forms-of-c-constructs) and
[The C harness](#the-c-harness).

**Compiling the C files.** Where the pack's `build-integration.md` gives
C sources a compiler on the GPU path, it compiles them. Where it gives
none, the build compiles every C file, the original's, the call site's
and the test's, with one rule of its own, beside the pack's rule for
`.cpp` files:

- Make: a pattern rule into the pack's per-configuration object tree,
  `$(OBJDIR)/%.o: %.c`, whose command is
  `$(CC) $(CFLAGS) <the include directories> -c $< -o $@`. `CC` is the
  project's C compiler on both paths. `CFLAGS` holds the project's own
  C flags on both paths and adds `-D{include_guard}` on the GPU path
  (`config.json:include_guard`). The include directories are those the
  pack's test compile uses: the original's directory, the translated
  file's directory and the harness directory. The object list maps
  `.c` sources into the tree with the `.cpp` ones:
  `$(patsubst %.c,$(OBJDIR)/%.o,$(patsubst %.cpp,$(OBJDIR)/%.o,$(SRCS)))`.
- CMake: name C in `project(... C CXX)` and list the `.c` files in the
  same targets. The pack's `add_compile_definitions` and
  `target_include_directories` reach C sources as they reach C++ ones.

Without that rule, Make's built-in rule, or a C++ link line given the
`.c` file, compiles the C files without the guard: the guarded call
site and the test's guarded block compile away, the test prints
`TEST PASSED` with no `VERIFICATION` line, and the GPU run prints no
marker.

**Linking.** The test and the program are linked by the command that
links the pack's C++ tests, with the project's own link libraries
(`-lm`) at its end. A C++ statement that the pack writes into the test
`main` or the caller, such as a library's initialize and finalize
calls, goes into an `extern "C"` function defined in the translated
C++ file, which the C code calls (no run backs this wrapper).

**Checking the build.** On the GPU path the compiler check of
[Verify the build did what you asked](../../references/verification-guide.md#verify-the-build-did-what-you-asked)
shows the project's C compiler on every C compile line, and the
pack's compiler on the translated file.

**What was run.** HPC SDK 25.7 (CUDA 12.9), WSL 2, `separate`, with a C
program, a C test `main` using `compare_field.h`, and a pack whose
build compiles C++ and CUDA only:
- Make: the pack's Make pattern as written, with the C objects left to
  Make's built-in rule, compiled the call site and the test without the
  guard: the test printed `TEST PASSED` with no `VERIFICATION` line and
  the GPU run printed no marker. With the `%.c` rule above added
  (`gcc -O2 -std=c99`, `-D{include_guard}` on the GPU path), the
  translated file compiled by the pack's compiler and the link by the
  pack's `g++` command plus `-lm`: the standalone test printed
  `VERIFICATION PASSED`, the GPU run printed the marker, the sanitizer
  ended `ERROR SUMMARY: 0 errors`, and the CPU build and test passed.
  The compiler check counted `gcc` for the three C files, `nvcc` for
  the translated file and `g++` for the two links.
- CMake: the pack's CMake pattern under `project(... C CXX)`, with the
  `.c` files in the same targets, compiled them with the guard; the
  standalone test printed `VERIFICATION PASSED`, the program printed
  the marker, the sanitizer ended `ERROR SUMMARY: 0 errors`, and the
  CPU configuration's test passed. On that host the GPU binaries ran
  only with the CUDA library directory on `LD_LIBRARY_PATH`: the
  pattern linked `libcudart.so.12` without a run path (no C++ project
  was built with it to compare).

A pack whose build gives C sources `nvc` on the GPU path was run in
`managed`: the standalone test printed `VERIFICATION PASSED`; the same
objects linked by `nvc` instead of the pack's `nvc++` link command
failed with undefined C++ library symbols. No pack that builds through
a compiler wrapper (such as `nvcc_wrapper`) was run with C sources.
