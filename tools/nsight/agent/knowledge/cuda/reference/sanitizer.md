# Running compute-sanitizer

`compute-sanitizer` ships with the CUDA toolkit in the job environment and is on `PATH` in a `nsight-run` job. It finds device-code defects that an output comparison passes: an out-of-bounds read that happens to land in valid memory, a buffer read before it is written, a shared-memory race that loses on another GPU or block count, a buffer freed while a copy on another stream still reads it.

## When a change needs it

A sanitized run is 10–100× slower than the program, so it is named for the changes whose defects a gate passes, and only for those:

- new device code, or a kernel's changed memory accesses: indexing, bounds, strides, the buffers it reads or writes;
- shared memory, barriers, warp-level synchronization;
- atomics or a reduction;
- device allocation lifetime or stream ordering: where a buffer is allocated, freed or reused, and which stream a free, copy or kernel runs on;
- a port step: code newly running on the device.

It is not named for a host-only change, a revert to code already checked, a change to launch configuration or a tuning constant on a kernel whose bounds checks are unchanged, or a kernel the diff does not touch. A kernel checked in an earlier cycle and unchanged since is not checked again.

## Which tool

Name the tools for the kinds of change the diff makes, and no others.

| The change | Tools |
|---|---|
| a new kernel; changed indexing, bounds or buffers | `memcheck`; `initcheck` when it adds a buffer |
| shared memory | `racecheck` |
| barriers, warp-level synchronization | `synccheck` |
| atomics or a reduction | `memcheck`; `racecheck` when it stages through shared memory |
| allocation lifetime or stream ordering | `memcheck` |
| a port step | `memcheck`, `initcheck` |

- `memcheck` — out-of-bounds and misaligned device accesses, use of freed device memory, and failed CUDA API calls.
- `initcheck` — device global memory read before anything wrote it. In a port, this is a device buffer read before the copy or kernel that fills it.
- `racecheck` — hazards in shared memory only; it does not see races in global memory, so it is no evidence about a change that has none.
- `synccheck` — barriers in divergent code and invalid warp-synchronization masks.

## Running it

- **A case that runs the changed code.** The case is the smallest input that launches each changed kernel or reaches the changed allocation path — not the smallest input the program takes. An input that stays under a size threshold, a fast path or a cached workspace the change sits behind does not check the change. For a new or changed kernel, use a problem size its block size does not divide evenly, so a missing bounds check reads out of range.
- **Instrument the changed kernels only.** `--kernel-name kns=<name>` (repeat per kernel; `--kernel-name-exclude` for the inverse) confines the tool to the kernels the diff touches and cuts the run's time by the share of the rest. Leave it off for an allocation-lifetime or stream-ordering change, whose defect is in the API calls.
- **Show the changed code ran.** The tool's log does not list the kernels it instrumented. The changed kernels' launches in the same job's output (a launch count, an nsys capture of the same case without the sanitizer) show the run reached them; without that the check is not met.
- **The candidate, one job:** `nsight-run run --commit <candidate> -- bash -c 'compute-sanitizer --tool memcheck --log-file "$NSIGHT_OUT/cs-memcheck-cand.log" <program> <args>'`. The log comes back only from `$NSIGHT_OUT`; the job's tree is discarded.
- **The checkpoint only when the candidate reports errors.** Run the same tool on the checkpoint, on the same case, to tell the candidate's new errors from pre-existing ones (`nsight-run run --commit <checkpoint> --commit <candidate> -- <tool command>` runs it in each commit's built tree). A candidate with no errors needs no checkpoint run.
- **Under `mpirun`,** compute-sanitizer goes after it, with one log per rank: `bash -c 'mpirun -np 2 compute-sanitizer --tool memcheck --log-file "$NSIGHT_OUT/cs-memcheck-%p.log" <program> <args>'`.
- **Within the job's time limit.** Estimate a case's time under the tool before launching it: its time without the tool (a bench line, an earlier run) times 10–100. A case that cannot finish inside the substrate's time limit (`nsight-run describe` gives it) is too large: take a smaller case that still runs the changed code. Bound each tool run with `timeout`, below the job's limit, so a case that overruns ends alone and the job still reports the others. When no case fits, the check is not run — write the case and its estimate under `NOT RUN:` rather than retrying it.
- **Source lines** appear only when the build has `-lineinfo`. Run `commands.build` as written; the kernel name and address in the log locate the error.

## Reading the result

- **The check passes when the candidate's log has no error the checkpoint's lacks.** An error on both sides is pre-existing (a library's kernels, such as cuBLAS reporting "Kernel … cannot be found in library"): name it and its count, and do not count it against the candidate.
- **Report per tool:** the command, the case and the changed kernels' launches in it, the error count on each side run, each error new on the candidate with its kernel and location, and the logs in your artifacts.
- **A new error is a defect in the candidate**, even when the gate passes.

## Judging the coverage

- **REVERIFY** when the diff makes a change of a kind under "When a change needs it" and the tool "Which tool" gives it has no result, or ran on a case that never reached the changed code. Name the tool, the kernels or allocation path, and a case that reaches them.
- **FLAG** any other gap in the coverage.
- **No gap:** a tool the change does not call for (`racecheck` on a change with no shared memory), or no run on a change this file exempts.
