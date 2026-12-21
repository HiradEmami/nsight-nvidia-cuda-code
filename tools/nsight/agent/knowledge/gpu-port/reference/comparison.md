# Comparing a port against its original

## The statistics

For a candidate field `a` and reference `ref` of `n` elements (optional weights `w`, e.g. cell
volume on a non-uniform grid):

- **weighted mean absolute difference** `wmad = Σ w|a − ref| / Σ w|ref|` — the primary
  statistic. Robust to a few outliers, sensitive to a systematic error.
- **worst element**: the largest relative difference `|a − ref| / (|ref| + floor)`, its index
  (reported in the original language's subscripts), and the values there.
- **exceedance count**: elements where both `|a − ref| > abs_tol` and the relative difference
  exceeds `rel_tol`. Requiring both keeps near-zero reference values (huge relative, tiny
  absolute) from counting.
- **floor**: `rel_floor × max|ref|` added to the denominator of the relative difference, so
  elements orders of magnitude below the field's peak do not dominate it.
- **non-finite count** in either field — any non-zero value is a failure.

Accumulate in double whatever the field's precision. A shape mismatch between candidate and
reference is a defect in the test, not a numerical result, and so is an empty field: a
comparison over zero elements passes everything, so it fails. Over an all-zero reference the
`wmad` denominator is zero; the absolute sum `Σ w|a − ref|` is the statistic there.

## Default tolerances

| | double | single |
|---|---|---|
| wmad (the gate) | 1e-12 | 1e-6 |
| abs_tol | 1e-12 | 1e-5 |
| rel_tol | 1e-10 | 1e-4 |
| rel_floor (× peak) | 1e-10 | 1e-10 |

These suit a field computed once by a translated routine. Single-precision physics with many
transcendental calls and thresholds can need a larger wmad tolerance; derive it from what
harmless changes produce (below) rather than raising it until the test passes.

## Calibrating from harmless changes

The difference a correct translation produces is the difference any roundoff-level change
produces. Running the original with a different optimization level, with FMA contraction off
(`-ffp-contract=off`), or from inputs with their last bit flipped, and comparing each to the
unmodified original, shows that envelope per field. A tolerance a few times the worst of those
admits a correct translation and rejects errors larger than roundoff. The same procedure gives
per-field tolerances for a whole-program comparison of a chaotic model, where differences grow
with run length.

For a chaotic or long iterative run, compare after one step, or a few, before differences have
grown. Where only the full run can be compared, the comparison moves to quantities that do not
diverge — conserved totals, field statistics, spectra — or to the growth rate of the difference
against the growth between the original and its own perturbed run. The record states which was
used.

## Reviewing outliers

`wmad` passing with a non-zero exceedance count is common and often benign. Before accepting
it, look at where the exceedances are:

- **Benign:** scattered single elements, far below the field peak or at points where a
  thresholded quantity sits near its threshold (a branch taken differently), count not growing
  with problem size. Remedy, least drastic first: raise `rel_floor`; then judge on `wmad` alone
  for that field. Record what was seen and why it is roundoff.
- **Never waived:** any non-finite value; exceedances at or near the field peak (unless each is
  a demonstrated threshold flip); a structured pattern — a contiguous run, a plane, a stride, a
  boundary row (indexing, halo, bounds); a count that grows with problem size, iteration count,
  or thread count; a `wmad` failure.

## Scalars

- A quantity accumulated over the field (a total, a norm, a mean) — relative tolerance.
- A quantity formed by cancellation (a residual, `max|u − u_exact|`, a difference of nearly
  equal values) — absolute tolerance set from the operands' magnitude
  (`eps × max|operand| × safety`), never relative to the result itself.
- A single global sum is never the gate for a field: it hides cancelling errors and is
  ill-conditioned when the mean is near zero.

## The test program

A test program written in the original language, calling the port through the same interface
the production call site uses, also tests the interface layer — argument passing, types, array
copies at the boundary. A test written in the port's language bypasses it. The source
language's domain has the form of such a program.

## Capturing inputs

A capture point at the region's call site, enabled by an environment variable or a build
switch, writes every input argument (and the outputs after the call, for reference) to a file
on a chosen call — for example the Nth call, or the first call after a given model time when
the processes the region handles are active, written in a binary form that holds every value
exactly. The test reads the same file. Several captures at different times or places
exercise different branches.
