## Running the witness

Every run is a `nsight-run` job on a commit. `nsight-witness` builds a witness as a commit of its own and prints its sha: the session's branch, index and working tree stay as they are, and the commit is on no branch.

**HEAD.** `nsight-run gate --commit <harden> --rounds 3`: three runs of the gate on the harden commit, built once. Record each run's log and the build's hash.

**A rejected commit.** `nsight-witness rejected <harden> <rejected sha>` gives the rejected commit's tree with every file the harden commit added or changed laid over it. Run `nsight-run gate --commit <witness> --rounds 2`. When the gate's files do not fit that tree, because the gate changed after the rejected commit, the build or the gate fails before the new check runs: the witness cannot be built as named.

**A perturbation.** Write each file the proposal's edit touches, edited, into your artifact directory (`git show <harden>:<path>` gives the original), then `nsight-witness perturb <harden> <path>=<edited file>... --patch <your artifact directory>/perturbation.patch` gives the harden commit's tree with those files in place, and the edit as a patch. Run `nsight-run gate --commit <witness> --rounds 2`. The witness commit is never merged.

**Reading a witness run.** The gate must fail in the new check. A failure elsewhere (the build broke, an existing check failed first) shows nothing about the new check.

Report each run's result and log path, the witness commit's sha, and the patch for a perturbation.
