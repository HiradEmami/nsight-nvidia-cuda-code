# Ways to move a program to the GPU

A port takes one of two shapes. Which one fits is a property of the project, read from its
evidence: whether it already has a device framework or library its maintainers build on, how
its compute is structured, and how its existing GPU code, if any, was written. The rest of this
domain — the original as the reference, whole-program time as the objective, what the gate
cannot see, evidence the device code ran, comparison by the pattern of differences — holds for
both.

## In place, region by region

The program keeps running throughout. One region at a time gets a second implementation behind
a build switch at its call site, and the original region stays as the reference.

- **Fits** a program with no device framework, or one whose framework can be called on the
  program's own data from inside the original; directive and standard-parallelism routes are
  this shape too.
- **Increments:** preparing a region, moving a region, making shared data resident, moving a
  helper.
- **Partial state:** some regions on the device, the rest on the host. While a coupled
  computation is split, its shared arrays cross every step and whole-step time usually rises
  before it falls (`/usr/local/share/nsight/knowledge/gpu-port/residency.md`).
- **Reference:** the original region in the same run — a replay at the call site, or a test
  program calling both on captured inputs.
- **State:** the `PORTED` block lists regions and how far each has moved.

## Onto a device framework

The computation is rebuilt on a framework or library that already runs on the device — the
project's own, or one such as Kokkos — as new code beside the original program, which stays
unchanged as the reference.

- **Fits** a project whose maintainers already build device code on such a framework, and
  where the framework already provides most of the operations the computation needs; the work
  is then expressing the program's own operations in it.
- **Increments:** a thin end-to-end slice first — the smallest case the new code runs from
  input to output — then widening what it covers: more cases, more equations, more boundary
  conditions, more of the program's options. Each increment runs; a stretch of work with
  nothing runnable is the risk this shape carries.
- **Partial state:** the new code runs a subset of the original's cases, entirely on the
  device. There is no residency dip; until it covers the benchmark case, the objective is
  unchanged.
- **Reference:** the original program's outputs on the same inputs, compared field by field
  with the comparison statistics; for one operation, the original's inputs captured at its call
  site and replayed against the new operation.
- **The switch** is which program the gate and benchmark run for a case: the original until the
  new code covers it.
- **State:** the `PORTED` block lists what the new code covers (cases, equations, options) and
  what it does not yet.
- **Judging the steps:** a step that widens coverage changes no benchmark time, so a sequence
  of them is declared as an arc whose `ARC_EXPECT` is "objective unchanged" and whose
  `ARC_PAYOFF` is the step that runs the benchmark case on the new code.

## Combining them

When the framework's operations can be called on the original program's data, its operations
can serve as the device implementation of an in-place port: region by region, behind the
switch, with the framework doing the device work. Whether they can is read from the code — the
data types the framework's operations take, and whether the original's data can be handed to
them or wrapped without copying.
