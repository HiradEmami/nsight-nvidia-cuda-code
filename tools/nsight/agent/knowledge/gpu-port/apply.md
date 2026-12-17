# Applying a port step

Read the file for the kind of change in full before making it. All are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/`; the language overview names its own files
for translating, interfacing and building:

- the device code — `device-code.md`; on a directive route (OpenACC, OpenMP offload),
  `directives.md`
- the build — `building.md`
- the focused check — `correctness.md`, then `comparison.md`
- preparing a region — `refactoring.md`
- making data resident — `/usr/local/share/nsight/knowledge/gpu-port/residency.md`, and
  `device-code.md`

## What fails silently

Each of these builds, runs, and can pass the gate while being wrong:

- **Onto a framework, the gate and benchmark run the new program** only for the cases it
  covers; for the others they run the original.
- **Separate build trees** for the original, any intermediate CPU form, and on-device. Shared
  objects link a program that is part one configuration and part another.
- **No reduced-accuracy device flags** (`--use_fast_math`) in a build whose results are
  compared.
- **A device-ran marker** printed once from inside the device implementation. On a directive or
  portability-layer route that code is host code (`directives.md`; for Kokkos,
  `/usr/local/share/nsight/knowledge/cpp-gpu/reference/kokkos.md`).

## The check that goes with a port step

The cycle adds or updates the focused check its proposal's `CHECKS:` names, beside the port: the
replay at the call site behind a check switch (off in production), a test program in the
original language calling the original and the port through the production interface on captured
real inputs, or — onto a framework — the new code's outputs compared with the original program's
on the same inputs. A deliberately broken build shows it fails; a check that cannot fail is not
evidence.
