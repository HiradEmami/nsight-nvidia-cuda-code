## Verifying a harden

A harden claims coverage, not speed: run no objective A/B. The question is whether the new check is evidence, which it is only if it can fail.

1. **Passes on HEAD**: the full gate, with the new check, passes on the harden commit three times, with the same result for the new check each time.
2. **Fails on the witness**: the gate, run against the witness named in `CHECKS:`, fails in the new check, twice. Use exactly the witness named. If it cannot be built as named, stop there and report why; do not substitute another. An unwitnessed check skips this step.

**Verdicts.**
- Both steps hold: `verified`, `evidence_level: mechanical`.
- Unwitnessed, step 1 holds: `verified`, `evidence_level: judgment`, saying the operator's confirmation stands in for step 2.
- The new check fails on HEAD: `failed`, naming the live defect.
- Anything else (the witness passed, failed somewhere other than the new check, could not be built, or a result varied): `neutral`, named in the analysis.

Record `claim.kind: coverage` with `material: 0`.
