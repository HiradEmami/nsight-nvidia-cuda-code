---
name: nsight-run
description: Run every build, correctness gate, benchmark and profile on the session's substrate with `nsight-run`. Use for every command that needs the GPU or its toolchain, whatever substrate `.nsight/session.yaml` pins.
---

# nsight-run — jobs on the session's substrate

Every command that builds, gates, checks, benchmarks or profiles runs as a `nsight-run` job, on
the session's pinned GPU, in the job environment — the image `.nsight/environment.json` names,
which holds the project's toolchain; your container does not. The job's summary and logs are
the evidence: cite a result by its run's `log`.

`nsight-run describe` shows what the session's substrate offers, including `max_time_min`, the
longest a job's run may take.

## The verbs

```bash
nsight-run build [TREES]                       # build each tree (commands.build)
nsight-run run   [TREES] [--rounds N] [--time-min N] -- <command> [<args>...]
nsight-run gate  [TREES] [--rounds N] [--time-min N]   # commands.gate in each tree
nsight-run bench [TREES] [--rounds N] [--time-min N]   # commands.bench in each tree
nsight-run wait  <job id> [--wait-max SECONDS]
```

**TREES** is what the job runs on:

- nothing: the working tree — every file git tracks or would track (untracked but not
  ignored), never `.git`, `.nsight` or the output directory. Add ignored files or directories
  with `--input <path>` (repeatable).
- `--commit <ref>`: that commit's clean tree. Give it several times to run commits side by
  side in one job; the same commit twice is two sides (an A/A control, which shows the
  measurement's own noise).
- `--workspace <dir>`: a directory of the session, as the job's only tree — a modified copy
  to test, for example. It may be in your artifact directory; elsewhere in `.nsight` it may not.

`gate` and `bench` run exactly the session's `commands.gate` and `commands.bench` from
`.nsight/session.yaml`, and print them first.

`--time-min N` sets the job's time limit in minutes, within the substrate's limit
(`max_time_min`). A command still running 30 s before the limit is stopped, the runs after it
do not run, and the job returns its run logs but not its results (cause `time_limit`).

## How a job runs

1. **Build.** Each tree is built with `commands.build` when the session has one — once: a
   tree built before (by any role, as a commit or as the working tree it was made from) is
   not built again, and the summary says `kept`.
2. **Run.** Your command (for `gate` and `bench`, the session's) runs in each side's built
   tree, for `--rounds` rounds (default 1): the sides in order on odd rounds, in reverse on
   even ones, so no side always goes first. A side is its commit's first 12 hex digits
   (`<sha>#2` for a repeat), or `tree`.

Numbers from two jobs may come from two machines; numbers from one job come from one: compare
commits in one job, by giving each as a `--commit`.

```bash
nsight-run bench --commit <floor> --commit <candidate> --rounds 3
nsight-run run --commit <floor> --commit <candidate> -- bash -c 'nsys profile -o "$NSIGHT_OUT/prof" ./app'
```

## What a command sees

| | |
|---|---|
| working directory | its side's built tree: the job's own copy, gone after the job; a later round, or a repeat of the same commit, sees what earlier runs wrote in it |
| `NSIGHT_OUT` | where its results go and come back: `out/` for one side and one round, else `out/<side>/r<round>/` |
| `NSIGHT_JOB_CPUS` | the CPUs the job may use: use it for `-j`, never `nproc` |
| `NSIGHT_CUDA_ARCH`, `NSIGHT_CPU_ARCH` | the run node's GPU (e.g. `90`) and CPU targets; `NSIGHT_CPU_ARCH` is empty where the compiler cannot name the CPU |
| `PATH` | the tools bundle first (`nsys`, `ncu`, `ccache`), compilers through the compiler cache |

- **Write results by `$NSIGHT_OUT`.** Only what a run writes there comes back; what it writes
  in its tree is gone with the job. `--out <dir>` names the results directory (default
  `out`): your artifact directory (`--out .nsight/artifacts/<dir>/<name>`), or a directory of
  its own in the session, never one that holds your sources.
- **Only the tree is in the job.** A script in your artifact directory or in `/tmp` is not
  there: pass its text (`bash -c "$(cat <script>)"`), or put it in the `--workspace` tree.
- These variables exist only inside the job: write a command that uses them as
  `bash -c '<command using $NSIGHT_OUT>'`, in single quotes, for the job's shell to expand.
- **A script of several steps:** the job's exit code is the script's, so start it with
  `set -euo pipefail`. A command ending in `; echo …` or `|| true` exits 0 whatever failed.
- **Input:** jobs have closed stdin. Stage a script as a file or pass its text as a
  `bash -c` argument.
- **Network:** none, in any job: everything the job needs is in the job environment or the
  tree.
- **Tools:** what the job environment ships, plus `nsys`, `ncu` and `ccache` from
  `/opt/nsight-tools`. A plain CUDA image has no `python3`: capture in the job, bring the files
  back by `$NSIGHT_OUT`, and analyze them in your own shell (a profile-analysis skill when one is
  installed, else `nsys stats` and `ncu --import`). The `nsys` and `ncu` on a job's `PATH` are
  the bundle's, the versions your container has, so their reports open in your shell. A report
  opens only in a tool at least as new as the one that wrote it: when a job runs any other
  `nsys` or `ncu` (an absolute path such as `/usr/local/cuda/bin/nsys`, a project script, a
  module the environment loads), print its `--version` beside the capture and, when it is newer
  than yours, export the report in the same job (`nsys export --type sqlite`,
  `ncu --import <rep> --csv --page details`) and bring both back. A tool that is missing or fails on a
  correct invocation is an environment fault (When something is blocked, `CLAUDE.md`).
- **GPU counters:** an `ncu` error that says the counters are not permitted (`ERR_NVGPUCTRPERM`)
  means the host does not allow them: report it as an environment fault (When something is
  blocked, `CLAUDE.md`). On the `local` kind the operator enables them with
  `nsight configure local`; on another kind it is the substrate's restriction, reported as is.

## The build contract

`commands.build` runs in its tree, and what it builds is what every later run of that tree
uses:

- It runs where there may be no GPU: build for `$NSIGHT_CUDA_ARCH` and `$NSIGHT_CPU_ARCH`
  (`-DCMAKE_CUDA_ARCHITECTURES=$NSIGHT_CUDA_ARCH`, `-arch=sm_$NSIGHT_CUDA_ARCH`,
  `-march=$NSIGHT_CPU_ARCH`, or no `-march` when it is empty), never `native`, never by
  detecting the GPU.
- No network, no host mounts: the operator's read-only data reaches runs only.
- Everything a run needs stays in the tree (in-tree or out-of-tree products under it). A
  Python project installs into a venv in its tree
  (`python -m venv --system-site-packages .venv && .venv/bin/pip install -e .`); an install
  into the image's site-packages is gone when the run starts.
- A build stopped at the substrate's build time limit fails; it is not resumed.

## Reading the summary

Every job verb prints a JSON summary:

- `outcome` and `exit_code`; `files`, what came back.
- `sides`, one per side: `side`, `commit`, `build` (`state` `kept`, `built` or `failed`;
  a failed build's `tail` and `log`) and `runs` (`round`, `exit_code`, `seconds`, `log`, and
  `tail`, the log's last lines, where a benchmark's printed result usually is). A log longer
  than the job keeps is its tail, after a first line that says how many bytes are cut.
- `failed`, the first side and phase (`build` or `run`, and its `round`) that failed: a
  failed build runs nothing; a gate across commits fails when any side fails.
- `omitted`, results left out to stay within the substrate's limit (`path`, `bytes`),
  largest first, never a log.
- `build_cache`, the compiler cache's `hits`, `misses` and `uncacheable` compiles
  (`uncacheable` is most often a compile and link in one command, with no `-c`).
- `job`, where and how it ran; `next`, what to do, whenever it did not succeed.

With several sides or rounds, `<out>/runs.json` lists every run.

| Exit | Meaning | Do |
|---|---|---|
| your command's code | it ran; `outcome` is `ok` (0) or `code_failure` | read `failed`, the run's `tail` and `log` |
| 2 | usage: a flag or its value is wrong | read the message; `nsight-run <verb> --help` lists the flags |
| 75 | your command never ran, or was stopped at a limit | read `reason` and `next`: they say whether running it again can help |
| 76 | rejected | read the `reason`, fix the request |
| 78 | still queued or running; from `nsight-run pin`, the image is still being prepared | `nsight-run wait <job id> --wait-max 540`, as below; after a pin, run the same `nsight-run pin` again |
| 79 | no substrate, broker unreachable, or request refused | read the message. When it says the job environment changed, run the `nsight-run pin` it names, then the job again |
| 80 | `over_budget`: the substrate's cost budget is reached; the job did not run | stop and tell the operator; do not run it again unless the operator raises the budget |

Nothing is retried for you. A job passes only when `outcome` is `ok`, the exit status is 0,
and every output you expected is in `files`.

**Waiting on a long job.** A Bash call runs at most 10 minutes (`timeout: 600000`), so wait
in calls of that length: `nsight-run wait <job id> --wait-max 540`, as many times as it takes.
Wait in the foreground (Long commands, `CLAUDE.md`). `--no-wait` prints the job id at once.

Wait for a job before submitting the next: nsight-run refuses one the substrate cannot run yet,
and says which job to wait for.
