## Applying a harden

**Touch the gate only.** Read `commands.gate` and follow what it pulls in to see what the gate is. In a build file shared with the product, add or change only the rules for the gate's test targets. If the check cannot be written without changing code, reset and report that it needs a hook.

**Stricter only.** Every existing check keeps its pass criterion. Do not raise a tolerance, remove or skip a check, make one conditional, mask an exit status, or regenerate an expected output. Extending how the gate finds checks is allowed only when that is the change the proposal names.

**Expected values** come from something other than the code under test: the origin build, a reference implementation, or an analytic result. When they can only come from the current code, the check records today's behaviour, and your report says so. Expected outputs carry the tolerance the proposal states.

**Run the full gate on HEAD before committing.** If the new check fails there, it has found a live defect. A harden cycle does not change code, so reset and report the defect. Otherwise commit the gate change alone.
