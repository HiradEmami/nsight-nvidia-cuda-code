# A GPU port cycle

A port moves the program's compute to the GPU. The objective is the program's speed; moving code
is the means. It takes one of two shapes, recorded in the proposal: **in place**, region by
region behind a build switch inside the running program, or **onto a device framework**, as new
code beside the original that widens its coverage case by case
(`/usr/local/share/nsight/knowledge/gpu-port/strategies.md`).

- **The original stays.** It is unchanged — except at a moved region's call site, in place —
  and it is the reference every port is checked against.
- **Units of a cycle:** in place, preparing a region (output unchanged), moving one region,
  making shared data resident, or moving a helper; onto a framework, the first end-to-end slice
  or one widening of what the new code covers.
- **The objective is whole-program time.** A region's kernel time explains a result; it is not
  the result.

## Partial ports

In place, while part of a coupled computation is on the device and the rest on the host, the
arrays they share cross between them every step. Those states are usually slower than the
all-CPU original: whole-step time rises as regions move, then falls below the original once
enough is resident (`/usr/local/share/nsight/knowledge/gpu-port/residency.md`). Onto a framework,
a partial port runs a subset of the cases, and the objective is unchanged until it covers the
benchmark case.

A proposal may declare an arc (its `ARC` block: `ARC`, `ARC_STEP`, `ARC_EXPECT`, `ARC_PAYOFF`): a
multi-step port judged against its declared plan. Its `PORTED:` block records what has moved,
or what the new code covers, as of the checkpoint.

## The gate is far from the moved code

The whole-program gate passes a port of any term its inputs leave inactive (a zero coefficient,
a count of one, a boundary branch no case selects) and a small defect inside roundoff
tolerance. A porting proposal's `CHECKS:` names a focused check — a replay of the region against
the original at its call site, or the new code's outputs against the original program's on the
same inputs — and the input that drives the inactive code. It also names the compute-sanitizer
run `/usr/local/share/nsight/knowledge/cuda/reference/sanitizer.md` gives a port step, for the
device-code defects a matching result hides.

## Evidence the device code ran

A build can link and pass its gate while still running the original: the switch did not reach
every compiler, the dispatcher fell back to the host body, objects from another configuration
were linked, or the gate ran the original program. A device-ran marker in the run's output, or
kernel launches in an nsys timeline, is the evidence that the port ran. On a directive or
portability-layer route the marker is printed by host code whatever ran; the launches are the
evidence.

The port's detail is under `/usr/local/share/nsight/knowledge/gpu-port/`, and the source
language's under its own domain; the port's topic for each role, and the language overview,
name the files for its work.
