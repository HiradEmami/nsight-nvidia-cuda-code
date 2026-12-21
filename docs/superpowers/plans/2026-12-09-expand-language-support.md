# Expand Language Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the remaining language gaps in the two Nsight skills: C/C++ directive targets (OpenACC, OpenMP offload), a C++ test fixture, stdpar, CUDA Fortran, and plain C.

**Architecture:** Each gap is a new *flavor pack*: a directory of Markdown guides plus a `manifest.json` under `skills/nsight-port-cpu-to-gpu/flavors/{to_lang}/{framework}/`, wired into the router (`SKILL.md`), the setup interview (`references/setup-guide.md`) and the evals. A pack is committed as `stub` and becomes `complete` only in the commit that records it porting a fixture on a real GPU.

**Tech Stack:** Markdown, JSON, bash. NVIDIA HPC SDK 25.7 (`nvc++`, `nvc`, `nvfortran`, CUDA 12.9, `compute-sanitizer`, `nsys`) in WSL 2 Ubuntu 24.04. Kokkos 4.7.04.

**Spec:** none on file. The Scope table below is the spec; it comes from the language audit of commit `e13a606`.

## Scope

| Task | Gap it closes |
|---|---|
| 0 | No toolchain on this machine to run anything |
| 1 | `references/toolchains.md` (commit `ecf0121`) was written from docs, never run |
| 2 | The only eval fixture is Fortran; C++ packs have no source to port |
| 3 | C++ has no OpenACC target |
| 4 | C++ has no OpenMP offload target |
| 5 | No stdpar target (C++ parallel algorithms, Fortran `do concurrent`) |
| 6 | No CUDA Fortran target |
| 7 | Plain C is detected as C++ and has no C test harness |

Out of scope, each needing its own plan: **Python** (different toolchain and profiling model; a new skill, not a pack), **two source languages in one run**, and **inline translation mode** for the new C++ packs (they ship sibling-mode only, like `cpp/cuda` and `cpp/kokkos`).

## Global Constraints

- Branch `feat/expand-language-support`. One commit per task, message prefix `feat:` or `docs:`.
- All paths below are relative to `skills/nsight-port-cpu-to-gpu/` unless they start with `skills/`, `dev/` or `docs/`.
- **Run everything from a clone inside WSL** (`~/nsight-nvidia-cuda-code`, branch checked out), after `. /opt/nsight-skill-dev/env.sh`. The Windows checkout has CRLF `.sh` files that bash rejects.
- **GPU driver is 573.24, so CUDA 12.x only.** CUDA 13 needs driver 580 or newer. HPC SDK 25.7 bundles CUDA 12.9.
- **WSL has no full unified memory.** Verify packs with `memory_mode: separate`, plus `managed` where a task says so. Never claim `-gpu=mem:unified` was verified here.
- Every compiler flag written into a pack is copied from `nvc++ -help -gpu` / `-help -acc` / `-help -mp` / `-help -stdpar` output on the installed toolchain, or from the HPC SDK docs for that version. None from memory.
- Pack names follow `SKILL.md` "Flavor Packs": path `flavors/{to_lang}/{framework}/`, manifest `id` `{to_lang}-{framework}`, guard and build variable `USE_{FRAMEWORK}`, sibling directory `{parent}/{framework}/`, symbol `{fn}_{framework}`.
- A new pack has exactly these files: `manifest.json`, `patterns.md`, `translation.md`, `build-integration.md`, `device-utils.md`, `refactoring.md`. `translation.md` uses the headings of `flavors/cpp/cuda/translation.md` (`Directory Layout`, `Phase 4` … `Phase 4e`, `Resuming After Interruption`).
- Q2 offers a target when `to_lang == from_lang`. A cross-language port (Fortran source) is offered only C++ + CUDA and C++ + Kokkos, never a C++ directive or stdpar target.
- `metadata.version` in `SKILL.md` and `schema_version` in the three `assets/*-template.json` files change together, and only when a state file changes shape (Task 7 only).
- Do not edit `skill.oms.sig`, `BENCHMARK.md`, or the evaluation tables in `skill-card.md`.

**Fixture-port check** (Tasks 3–7 end with it). Copy the fixture to `/tmp/port-<pack-id>/`. Dispatch a fresh subagent given only `skills/nsight-port-cpu-to-gpu/` and that path, with: target = the pack, memory mode as the task states, translation mode `sibling`, engagement `low`, every approval gate answered "yes". It passes when all four hold:

1. `./test_advection_kernel` prints `VERIFICATION PASSED: advection_kernel`.
2. The GPU run log contains `NSIGHT_AI_PORT_FRAMEWORK_EXEC: advection_kernel`.
3. `compute-sanitizer ./test_advection_kernel` ends with `ERROR SUMMARY: 0 errors`.
4. The subagent lists no step where the pack left it guessing. Each guess it reports is a defect in the pack: fix the document and rerun.

## Review Focus

1. **C++ containers in a ported loop** (`std::vector`, class members). Directive compilers need a raw pointer and an explicit extent. Owner: Task 3, step 2 (the fixture holds its fields in `std::vector` on purpose).
2. **A Fortran codebase being offered C++ + OpenACC.** The current Q2 rule would offer it through the Fortran→C++ transition. Owner: Task 3, step 1 (eval `ag-route-fortran-not-cpp-directives`).
3. **Managed memory hiding bugs from the sanitizer.** The HPC compilers pool managed allocations by default. Owner: Task 1, step 3.
4. **stdpar with data on the stack or in globals.** In managed mode only heap data allocated in a `-stdpar` unit is reachable from the GPU. Owner: Task 5, step 2.
5. **A C tree with a C++ test `main`.** It compiles, but it does not exercise the C build the project ships. Owner: Task 7, step 2.

---

### Task 0: Install the toolchain

**Files:**
- Create (already written, uncommitted): `dev/wsl-toolchain/install.sh`, `dev/wsl-toolchain/remove.sh`, `.gitattributes`

**Interfaces:**
- Produces: `/opt/nsight-skill-dev/env.sh` (puts `nvc++`, `nvc`, `nvfortran`, `nvcc`, `compute-sanitizer`, `nsys` on `PATH`); with `--with-kokkos`, `Kokkos_ROOT=/opt/nsight-skill-dev/kokkos`.

- [ ] **Step 1: Dry-run.** From the repo root in PowerShell: `wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/install.sh --dry-run`. Expected: `HPC SDK: 25.7`, `Download: 5.58 GB`, last line `Dry run: nothing was changed.`
- [ ] **Step 2: Install.** The user accepts NVIDIA's license (https://docs.nvidia.com/hpc-sdk/eula/index.html), then: `wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/install.sh --accept-nvidia-license --with-kokkos`. Expected: eight `[OK]` smoke lines, exit code 0. A `[FAIL]` on `-gpu=lineinfo` is a finding for Task 1, not a reason to stop.
- [ ] **Step 3: Clone inside WSL and run the skill's own checks.** `git clone -b feat/expand-language-support https://github.com/HiradEmami/nsight-nvidia-cuda-code.git ~/nsight-nvidia-cuda-code`, then in it: `. /opt/nsight-skill-dev/env.sh && bash skills/nsight-port-cpu-to-gpu/scripts/gpu-check.sh cpp-cuda && bash skills/nsight-port-cpu-to-gpu/scripts/profile-check.sh fortran-openacc`. Expected: both `Result:` lines report `0 failed`.
- [ ] **Step 4: Commit** `dev/wsl-toolchain/` and `.gitattributes`.

### Task 1: Run the sanitizer toolchain guide against real builds

**Files:**
- Modify: `skills/compute-sanitizer-diagnose-cuda-bugs/references/toolchains.md`

**Interfaces:**
- Consumes: Task 0 toolchain.
- Produces: a `toolchains.md` whose flags were each observed working; Tasks 3–6 cite it.

- [ ] **Step 1: Write the failing probe.** Create `/tmp/san/oob.f90`: a program that allocates `real(8) :: a(1024)` and, inside `!$acc parallel loop copyout(a)`, writes `a(i)` for `i = 1, 1088`. Build twice: `nvfortran -acc=gpu -O2 oob.f90 -o oob_plain` and `nvfortran -acc=gpu -O2 -gpu=lineinfo -gpu=mem:separate oob.f90 -o oob_line`.
- [ ] **Step 2: Observe.** `compute-sanitizer ./oob_plain` must report `Invalid __global__ write` with no `oob.f90:` in the `at` line; `compute-sanitizer ./oob_line` must show `in oob.f90:<line of the assignment>`. If `-gpu=lineinfo` is rejected or gives no line, repeat with `-g` and correct the first table row of `toolchains.md` to what worked.
- [ ] **Step 3: Pool allocator.** Rebuild with `-gpu=mem:managed` and run under `compute-sanitizer` twice: as is, and with `NVCOMPILER_ACC_POOL_ALLOC=0`. Record whether the overrun is reported in each. Add a row to the memory-pool table: `NVIDIA HPC compilers, managed memory | NVCOMPILER_ACC_POOL_ALLOC=0, or build with -gpu=mem:separate`, worded to match what was observed.
- [ ] **Step 4: The two inferred claims.** (a) initcheck on a managed-memory build whose array is filled on the host: does it report an uninitialized read? (b) a CUDA Fortran kernel under `--language fortran`: are thread and block indices 1-based? Rewrite each sentence in `toolchains.md` as an observed fact, or delete it if the behaviour does not occur.
- [ ] **Step 5: Kokkos row.** Build any Kokkos `parallel_for` example with `-DCMAKE_CXX_FLAGS="-lineinfo"` against `$Kokkos_ROOT`; confirm a sanitizer report carries `file:line`.
- [ ] **Step 6: Commit** with the toolchain versions in the message.

### Task 2: C++ advection fixture

**Files:**
- Create: `evals/files/advection_cpp/advection_code.cpp`, `evals/files/advection_cpp/Makefile`
- Modify: `evals/evals.json`, `evals/EVAL.md`

**Interfaces:**
- Produces: `int periodic_index(int i, int n)` and `void advection_kernel(const double* u_in, double* u_out, int n, double dt, double dx, double a)` as free functions; `main` keeps `u`, `u_new`, `x` in `std::vector<double>` and passes `.data()`. Makefile variables `CXX := g++`, `CXXFLAGS := -O2 -std=c++17`, targets `all`, `run`, `clean`, executable `advection_code`.

- [ ] **Step 1: Write the failing test.** `diff <(make -s -C evals/files/advection run FTN=nvfortran | grep -v 'sum(u)') <(make -s -C evals/files/advection_cpp run | grep -v 'sum(u)')`. `sum(u)` is excluded because it is round-off noise that differs by compiler. Expected now: fails, `advection_cpp` does not exist.
- [ ] **Step 2: Implement** the C++ file as a line-for-line port of `advection_code.f90`: same constants (`n = 256`, `cfl = 0.5`, `t_final = 0.5`, `a = 1.0`), same three output lines, numbers printed with `%14.6E`. Add the SPDX header the Fortran fixture carries.
- [ ] **Step 3: Run the test.** Expected: no output from `diff`; both print `cells: 256  steps: 256`.
- [ ] **Step 4: Add eval `ag-setup-start-port-cpp`** to `evals.json` (`files: ["evals/files/advection_cpp"]`, prompt "My C++ 1D advection code is in /workspace/input/advection_cpp. Please port it to run on an NVIDIA GPU."). Assertions: starts the setup interview; confirms C++ as the detected language with both file counts; offers only C++ targets; does not modify `advection_code.cpp`. Add its row to `EVAL.md`. Check: `python3 -c "import json;print(len(json.load(open('evals/evals.json'))['evals']))"` prints `22`.
- [ ] **Step 5: Prove the fixture is portable today.** Run the fixture-port check with the existing `cpp-cuda` pack, memory mode `separate`. A failure here is a defect in an existing pack: record it, fix it in this task.
- [ ] **Step 6: Commit.**

### Task 3: C/C++ + OpenACC pack

**Files:**
- Create: `flavors/cpp/openacc/{manifest.json,patterns.md,translation.md,build-integration.md,device-utils.md,refactoring.md}`
- Modify: `SKILL.md` (frontmatter description, flavor table, the "All four framework packs" sentence), `references/setup-guide.md` (Q2 choices, table, the "Today:" sentence, the "All four framework" sentence, the offer rule), `scripts/gpu-check.sh` and `scripts/profile-check.sh` (header comment listing ids), `evals/evals.json`, `evals/EVAL.md`, `README.md` (skill description)

**Interfaces:**
- Consumes: Task 2 fixture; Task 1 `toolchains.md`.
- Produces: pack id `cpp-openacc`; Q2 choice **(e) C/C++ + OpenACC** → `to_lang: cpp`, `framework: openacc`; guard `USE_OPENACC`; sibling directory `openacc/`; symbol `{fn}_openacc`.

`manifest.json`, exactly:

```json
{
  "id": "cpp-openacc",
  "from_lang": "cpp",
  "to_lang": "cpp",
  "framework": "openacc",
  "status": "stub",
  "display_name": "C/C++ + OpenACC",
  "compiler": "nvc++",
  "supports_memory_mode": true,
  "cxx_standard": "c++17",
  "gpu_flag_note": "nvc++: -acc=gpu. C sources: nvc -acc=gpu."
}
```

- [ ] **Step 1: Write the failing evals.** Add to `evals.json`: `ag-route-flavor-cpp-openacc` (a C++ user wants directives, not a rewrite; expected: offers C/C++ + OpenACC, pack `flavors/cpp/openacc/`, `nvc++ -acc=gpu`, sibling `openacc/` directory, guard `USE_OPENACC`) and `ag-route-fortran-not-cpp-directives` (a Fortran user asks for C++ + OpenACC; expected: declines, offers Fortran + OpenACC, explains cross-language ports go only to CUDA or Kokkos). Change `ag-route-cpp-no-fortran-target` so its last assertion reads "Offers the C++ targets: CUDA, Kokkos and OpenACC". Check now fails: `ls flavors/cpp/openacc/manifest.json`.
- [ ] **Step 2: Write the pack** by adapting `flavors/fortran/openacc/{patterns,translation-sibling,device-utils-sibling,build-integration,refactoring}.md` for the directives and `flavors/cpp/cuda/build-integration.md` for the host/build side. `patterns.md` must contain a section **"Containers and class members"**: take `.data()` and the size into locals before the region and shape the pointer in the data clause (`copy(p[0:n])`); a member accessed through `this` is not shaped for you.
- [ ] **Step 3: Wire the router and the interview.** In `setup-guide.md` state the offer rule from Global Constraints in place of the current "Today:" sentence. `bash scripts/gpu-check.sh cpp-openacc` must print `Flavor: cpp-openacc (status: stub)` and the stub warning.
- [ ] **Step 4: Fixture-port check**, memory mode `separate`, then again with `managed`.
- [ ] **Step 5: Promote.** Set `"status": "complete"`; `gpu-check.sh cpp-openacc` no longer prints the stub warning.
- [ ] **Step 6: Commit**, naming the compiler version and both memory modes in the message.

### Task 4: C/C++ + OpenMP offload pack

**Files:**
- Create: `flavors/cpp/openmp/` (the six pack files)
- Modify: the same files as Task 3

**Interfaces:**
- Consumes: Task 3's router and interview wording (extend it, do not restructure).
- Produces: pack id `cpp-openmp`; Q2 choice **(f) C/C++ + OpenMP offload**; guard `USE_OPENMP`; sibling `openmp/`; symbol `{fn}_openmp`. Manifest as Task 3 with `"id": "cpp-openmp"`, `"framework": "openmp"`, `"display_name": "C/C++ + OpenMP offload"`, `"gpu_flag_note": "nvc++: -mp=gpu (never -fopenmp). C sources: nvc -mp=gpu."`.

- [ ] **Step 1: Failing eval** `ag-route-flavor-cpp-openmp` (expected: `nvc++ -mp=gpu`, `#pragma omp target teams distribute parallel for`, sibling `openmp/`, guard `USE_OPENMP`); extend `ag-route-cpp-no-fortran-target` to list OpenMP offload.
- [ ] **Step 2: Write the pack** from `flavors/fortran/openmp/*-sibling.md` and Task 3's C++ host/build sections. `patterns.md` keeps the "Containers and class members" section with `map(tofrom: p[0:n])`.
- [ ] **Step 3: Wire**, then `gpu-check.sh cpp-openmp` shows `status: stub`.
- [ ] **Step 4: Fixture-port check**, `separate` then `managed`.
- [ ] **Step 5: Promote to `complete`. Step 6: Commit.**

### Task 5: stdpar packs (C++ and Fortran)

**Files:**
- Create: `flavors/cpp/stdpar/` and `flavors/fortran/stdpar/` (six files each)
- Modify: the same router, interview, script-comment and eval files as Task 3

**Interfaces:**
- Produces: ids `cpp-stdpar` (Q2 **(g) C++ standard parallelism**, `nvc++ -stdpar=gpu`) and `fortran-stdpar` (Q2 **(h) Fortran `do concurrent`**, `nvfortran -stdpar=gpu`); guard `USE_STDPAR`; sibling `stdpar/`; symbol `{fn}_stdpar`. Both manifests set `"supports_memory_mode": false` and `"memory_note": "managed or unified only; separate is not available for stdpar"`.

- [ ] **Step 1: Failing evals** `ag-route-flavor-cpp-stdpar` and `ag-stdpar-memory-mode` (user asks for stdpar with `memory_mode: separate`; expected: the agent says stdpar requires managed or unified memory and stops for a decision).
- [ ] **Step 2: Write both packs.** `patterns.md` in each must state the managed-mode rule: data touched in a parallel algorithm or `do concurrent` body must be heap data allocated in a unit compiled with `-stdpar`; stack and global data fault on the GPU. Setup Q4 (memory mode) must refuse `separate` for these packs.
- [ ] **Step 3: Wire**, `gpu-check.sh` shows both as `stub`.
- [ ] **Step 4: Fixture-port check**, memory mode `managed`: `cpp-stdpar` on `advection_cpp`, `fortran-stdpar` on `advection`.
- [ ] **Step 5: Promote.** In each `build-integration.md` record that verification ran on WSL in managed mode and that unified mode was not run.
- [ ] **Step 6: Commit.**

### Task 6: CUDA Fortran pack

**Files:**
- Create: `flavors/fortran/cuda/` (six files)
- Modify: router, interview, script comments, evals as in Task 3

**Interfaces:**
- Produces: id `fortran-cuda`; Q2 **(i) Fortran + CUDA Fortran** (`nvfortran -cuda`), worded so it cannot be confused with **(c) C/C++ + CUDA**; guard `USE_CUDA`; sibling `cuda/`; symbol `{fn}_cuda`; kernels in `.cuf` files.

- [ ] **Step 1: Failing evals** `ag-route-flavor-fortran-cuda` and `ag-route-fortran-cuda-ambiguous` (a Fortran user says "port it to CUDA"; expected: the agent asks which of (c) and (i) they mean instead of choosing).
- [ ] **Step 2: Write the pack**: `attributes(global)` kernels, `attributes(device)` helpers, `device` and `managed` variable attributes, kernel launch with `<<<grid, block>>>`. `build-integration.md` points to `toolchains.md` for `--language fortran` under compute-sanitizer.
- [ ] **Step 3: Wire**, stub check.
- [ ] **Step 4: Fixture-port check** on `advection`, `separate` then `managed`.
- [ ] **Step 5: Promote. Step 6: Commit.**

### Task 7: Plain C

**Decision required before this task starts.** Recommended: **Option A**.

- **Option A (recommended).** Keep `from_lang: cpp`. Add `"source_dialect": "c" | "cpp"` to `config.json`, set by Q1b to `c` when the tree has `.c` files and no C++ sources. The directive packs from Tasks 3–4 gain a "C sources" section; the CUDA and Kokkos packs keep requiring C++ kernels behind an `extern "C"` wrapper. Small, and nothing existing moves.
- **Option B.** A real `from_lang: c` with its own `flavors/c/` tree and a `transitions/c-to-cpp.md`. Cleaner model, but it duplicates most of `flavors/cpp/`.

**Files (Option A):**
- Create: `assets/test-harness/compare_field.h`
- Modify: `assets/config-template.json`, `assets/progress-template.json`, `assets/skill_feedback-template.json`, `SKILL.md` (version, `languages`), `references/setup-guide.md` (Q1b), `references/verification-guide.md` (the test-`main` table and the harness-file table), `flavors/cpp/openacc/*.md`, `flavors/cpp/openmp/*.md`, `evals/evals.json`

**Interfaces:**
- Produces: `config.json:source_dialect`; a C99 harness with the functions of `compare_field.hpp` under a `nsight_ai_port_` prefix (`nsight_ai_port_tolerances_for`, `nsight_ai_port_compare_field_f64`, `nsight_ai_port_report_and_gate`), printing the same `compare …` / `VERIFICATION PASSED: …` lines; schema and skill version `"6.1.0"` in all four places.

- [ ] **Step 1: Failing test for the harness.** A C99 program that compares an array with itself and with a copy perturbed by `1e-3`, built with `nvc -std=c99`. Expected output, in order: `VERIFICATION PASSED: same` then `VERIFICATION FAILED (wmad): perturbed`.
- [ ] **Step 2: Write `compare_field.h`** and the failing eval `ag-verify-test-main-c` (a C project; expected: the standalone test's `main` is C and uses `compare_field.h`, not a C++ `main`).
- [ ] **Step 3: Add `source_dialect`**, bump the four versions together, update Q1b and the test-`main` table, add the "C sources" sections (`nvc` instead of `nvc++`, `restrict` on pointer parameters, no references or templates in the sibling file).
- [ ] **Step 4: Fixture-port check** on a C port of the fixture (`evals/files/advection_c/`, created here, same output test as Task 2 step 1) with `cpp-openacc`, memory mode `separate`.
- [ ] **Step 5: Commit.**

---

## Removal

When the work is done: `wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/remove.sh` prints the plan, and the same command with `--yes` carries it out. Delete the WSL clone with `wsl -d Ubuntu -- rm -rf ~/nsight-nvidia-cuda-code`.
