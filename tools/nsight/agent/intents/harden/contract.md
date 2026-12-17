## Intent: harden

This cycle makes the gate catch a class of defect it is known to pass. It changes the gate and nothing else, and the gate only gets stricter.

**The gate** is `commands.gate` and what it reads to decide pass or fail: the scripts it runs, the cases and expected outputs it finds, the tolerances it applies, and the build rules for the test targets it builds. A new test the gate finds by its own convention is part of the gate. Everything else, product code and the product's build included, is code.

**The witness** is known-bad code the new check must fail on. The proposal's `CHECKS:` field names it, in one of three forms:

- **a rejected commit**, by its sha: the defect is real and already passed the gate once;
- **a perturbation**: an edit, given in the proposal, that introduces the defect class into a scratch build of HEAD;
- **unwitnessed**: no known-bad code can be built. The operator confirmed the check before the cycle began, and that confirmation stands in for the witness.

A check that needs a hook in the code (a call-site capture, a debug switch, an exported symbol) is two cycles: a refactor that adds the hook with output unchanged, then a harden that adds the check using it.
