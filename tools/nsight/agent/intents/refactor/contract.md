## Intent: refactor

This cycle changes the code's structure without changing what it computes, and claims no advance in the objective. Its purpose is the code that follows: simpler to work in, or ready for the next move. A near-zero `neutral` is the expected result.

- **apply** — keep behaviour unchanged: the same outputs on every input the gate runs. Do not tune or extend behaviour alongside it; that is a separate cycle.
- **verify** — measure the objective against the checkpoint as for any candidate. A result within noise is `neutral` with `material` ≈ 0; a slower result is `neutral` with negative `material`, named with its mechanism, as for any regression. When the change is meant to be bit-identical, say whether the outputs were.
- **adversary** — PASS when the diff only restructures and the objective held within measurement noise. A diff that changes behaviour or adds capability is not a refactor — FLAG it under Q5. A refactor that regressed beyond noise is judged under Q6 like any regression: FLAG when the cost is addressable or the structure is what a named next move needs, and the proposal said so; REJECT when the restructure costs performance for nothing the session plans to use.
