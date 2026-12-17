# Verifying a port step

The claim's value is the session's bench metric when `commands.bench` prints one; otherwise the
whole-step time of the time-step loop's NVTX range on the nsys timeline. It is whole-program
time on the benchmark workload against the checkpoint, steady-state steps only, with the same
workload, threading, pinning and flags apart from the change. A material claim carries an nsys
capture of each side.

From the candidate's nsys timeline, read through a profile-analysis skill when one is installed, or `nsys stats`,
report beside the whole-step time: the moved region's kernel
time; host↔device copy time and count inside the step, and managed-memory faults or migrations;
synchronization and idle gaps around the moved region; CPU time left in unported code. These
separate residency cost (transfers and gaps around a cheap kernel) from an inefficient kernel
(the kernel time itself), which is what a slower step is judged on. A step inside a declared arc
is measured against the `ARC_EXPECT` of the brief's `ARC:` block.

## Correctness evidence

- Run what the proposal's `CHECKS:` names — the replay, focused test or output comparison — beside
  the gate.
- The device code ran: its marker in the output, or its launches in an nsys timeline.
- Read differences by their pattern. Isolated outliers where a value sits near a physics
  threshold are expected. NaN or Inf, differences in a run, face, stride or boundary row,
  concentrated where the field is largest, or growing with problem size or thread count are
  defects whatever the element-wise numbers.
- A difference of exactly zero, for code with reductions, transcendentals or a different
  compiler, usually means both sides ran the same code.

Detail: `/usr/local/share/nsight/knowledge/gpu-port/reference/measurement.md`,
`/usr/local/share/nsight/knowledge/gpu-port/reference/correctness.md`, and
`/usr/local/share/nsight/knowledge/gpu-port/residency.md` for reading a regressing step.
