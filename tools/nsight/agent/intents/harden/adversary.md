## Auditing a harden

PASS only when all of these hold:

- **Gate only.** The diff touches the gate as the contract defines it. A build file shared with the product changes only test-target rules. A diff that changes product code or the product's build is REJECT; when the check needed a hook, the finding says so.
- **Stricter only.** No tolerance raised, no check removed, skipped or made conditional, no exit status masked, no expected output regenerated. Loosening any existing check is REJECT.
- **The witness.** The named witness was the one run, and it failed in the new check, for the stated defect class, on both runs. For a perturbation, the edit run is the one the proposal gave and it introduces that class. An unwitnessed check has the operator's confirmation in the trace instead.
- **Stable on HEAD.** The new check gave the same result on all three HEAD runs.
- **Expected values** are independent of the code under test, or declared as recording today's behaviour. Expected outputs carry a tolerance unless they are bit-identical by construction.

Anything short of that is FLAG or REJECT. A FLAG on a harden goes to the operator instead of being accepted. Verify's method is `/usr/local/share/nsight/intents/harden/witness.md`.
