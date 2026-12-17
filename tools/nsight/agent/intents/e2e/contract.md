## Close-out: origin against HEAD

The loop is done. Measure the session's end-to-end result: the origin checkpoint (`ORIGIN:` in the brief) against HEAD, side by side, now. No candidate is under test, nothing is accepted, and no commit is made.

- **Builds.** Each side is its own commit's clean tree, built by the measurement's job. Both are normally kept from earlier cycles; say, per side, whether its build was kept or built. Record each side's commit, binary hash or image id, and the build log.
- **Gate.** Run `commands.gate` on the HEAD build. A failed gate is `failed`, naming the failing check: it goes to the operator.
- **Measurement.** Compare the two builds as any speed claim is compared — interleaved, in one job on the session's substrate — with `nsight-run bench --commit <origin> --commit <HEAD> --rounds <n>`. A session with no `commands.bench` measures with its gate: `nsight-run run --commit <origin> --commit <HEAD> --rounds <n> -- <commands.gate>`. Report every run, the median of each side, and the ratio.
- **Verdict.** HEAD passed the gate and advanced the objective: `verified`. HEAD passed and did not advance it: `neutral`, with the measured difference. Record `claim.kind: objective` and `claim.material` as HEAD's percentage improvement over the origin (negative when it regressed). Use `evidence_level` as for any measurement.
- **Report.** Lead the analysis with one table, origin against HEAD per case, then the method, then anything that varied between runs. The close-out review and the final email quote it.
