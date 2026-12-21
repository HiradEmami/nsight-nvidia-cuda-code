## Intent: baseline

This cycle records the starting state as the origin checkpoint that every later cycle is measured against.

- **apply** — change no code. When the file `commands.gate` runs is in the working tree but git does not track it (the gate script intake wrote), `git add` it. Then commit with `git commit --allow-empty -m "nsight: baseline (origin checkpoint)"` and return that commit as your record.
- **verify** — there is no prior reference: run the gate and measure the objective on the untouched repo, and record it as the origin. Use `claim.kind: baseline` with `material: 0`. A failed gate is `failed`; it goes to the operator, who decides whether the session fixes the starting state first or stops.
- **adversary** — PASS when the gate genuinely ran and passed on the untouched origin and the measurement is recorded as artifacts later cycles can compare against. There is nothing to compare and no regression to judge: Q2 same-session comparison, Q4 and Q6 are `n/a`. Audit Q0, Q1 and Q3 as usual — a mis-measured origin skews every later cycle.
