# Cycle intents

One directory per intent in the fold's `INTENTS` table (`agent/hooks/_nsight_fold.py`), plus
`e2e`, the close-out measurement (`CLOSEOUT_INTENT`). The table is the closed set propose
chooses from and holds the rules the fold enforces; `e2e` is never offered, and its contract is
injected into the close-out's verify. A directory that is neither is never offered or injected.

Each directory holds a `manifest.json` and the topic files it names:

- `description` — the line propose chooses an intent by (absent from `e2e`).
- `roles` — `{role: [topics]}`. For the acting roles (apply, verify, adversary), the
  `inject-intent-contract` hook injects the cycle intent's topics, in a block of their own. A
  `propose` topic is how to write a proposal under the intent: it is not injected, and
  propose's intent menu names its path.

Intent topics are the contract a role works under for the cycle, written as rules in the
imperative. Domain topics stay factual. A role body states what the role does in an advance
cycle; an intent topic states what changes under its intent.

A domain manifest may add topics for one intent and role with an `intents` map:
`"intents": {"refactor": {"apply": ["<topic>"]}}`. Those topics come from the domain's own
directory and are injected by `inject-domain-knowledge`, after the domain's role topics.
