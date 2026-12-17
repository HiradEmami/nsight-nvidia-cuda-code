## Proposing a harden

Name the defect class the new check catches, the input that drives it (a case from the project's own tests or CI configuration when one exists), where the check goes by the gate's own convention, and the finding ids it closes in `proposal.closes`. `CHECKS:` names the witness and nothing else, in one of the forms below. It is the one part of the proposal verify reads.

- **A rejected commit**: `CHECKS: witness <sha>`. Prefer this whenever the defect class has one.
- **A perturbation**: `CHECKS: witness perturbation — <the edit, specific enough to apply: file, location, change>`.
- **Unwitnessed**: `CHECKS: witness none — <why no known-bad code can be built>`. Set `requires_confirmation: true` and give the same reason in the `CONFIRM:` block. The cycle runs only on the operator's yes.

A check comparing against expected outputs carries a tolerance derived from repeated runs of a known-good build, unless the outputs are bit-identical by construction. A golden output with no tolerance fails every later change that legitimately moves the numbers.
