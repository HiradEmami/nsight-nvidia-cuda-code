# Knowledge domains

A *knowledge domain* is a set of facts the loop's roles are given for one kind of work: what to
look for in the evidence, how a build or a measurement can mislead, the ways a change passes the
gate while still being wrong. This page covers the domains Nsight AI Agent ships, how a cycle
picks one, and how to write and install your own.

## How a cycle uses a domain

Each cycle runs under at most one domain:

- **propose** chooses it. At start, propose is given every installed domain's `description` and
  the paths of the topics that domain lists for propose, which it reads before proposing under
  that domain. It is given no domain's facts directly.
- **apply**, **verify** and **adversary** are each given the topics the chosen domain's manifest
  lists for their role, at the moment they start.
- A cycle whose proposal names no domain runs with no domain facts.

## Domains Nsight AI Agent ships

| Domain | For |
|---|---|
| `cuda` | making existing CUDA code faster: kernels and the pipeline around them, measured with `nsys` and diagnosed with `ncu` |
| `fortran-gpu` | moving compute in a Fortran program onto the GPU |
| `cpp-gpu` | moving compute in a C or C++ program onto the GPU |
| `gpu-port` | a base, never chosen by a cycle: what every port shares, used by `fortran-gpu` and `cpp-gpu` |

They are in the agent's image at `/usr/local/share/nsight/knowledge/<domain>/`, the *knowledge
root*, and in `agent/knowledge/` of this repository.

## Writing a domain

A domain is a directory named after the domain, holding a `manifest.json` and one `<topic>.md`
file per topic:

```
mydomain/
  manifest.json
  overview.md
  correctness.md
  measurement.md
  reference/
    solver-layout.md
```

### manifest.json

```json
{
  "description": "Making the Foo solver's sparse kernels faster. Select when the change is to src/solver/ kernels; porting new code to the GPU is the cpp-gpu domain.",
  "roles": {
    "propose":   ["overview"],
    "apply":     ["overview", "correctness"],
    "verify":    ["measurement"],
    "adversary": ["measurement", "correctness"]
  },
  "intents": {
    "refactor": {"apply": ["layout"]}
  },
  "claim_evidence": {
    "objective": [
      {"any_of": [".nsys-rep", ".sqlite"],
       "describe": "an nsys capture of each side (.nsys-rep, or its .sqlite export)"}
    ]
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `description` | yes | What propose weighs when choosing the cycle's domain. Say what work the domain is for, and when to pick it over another domain. |
| `roles` | yes | Maps `propose`, `apply`, `verify` and `adversary` to lists of topics. A role you leave out gets nothing. Roles may share topics. Propose's topics are not handed to it: they are the files it reads when deciding whether the domain fits. |
| `intents` | no | Extra topics for one kind of cycle: `{"<intent>": {"<role>": [topics]}}`, added after the role's `roles` topics. Intents are `baseline` (the first cycle, which records the starting point), `advance` (a change toward the goal), `refactor` (a restructuring that does not change what the code computes), `harden` (a stricter gate) and `e2e` (the closing measurement). Only `apply`, `verify` and `adversary` take intent topics. |
| `claim_evidence` | no | Files a verification must collect for a claim of a given kind. Keys are claim kinds: `objective` (a change in the goal's measure, such as a speedup), `correctness`, `baseline`, `coverage`. Each value is a list of `{"any_of": [".suffix", ...], "describe": "..."}`; every item needs at least one file ending in one of its suffixes in verify's own artifact directory. A verify whose claim reports a non-zero change and lacks an item is sent back once to collect it. Without `claim_evidence`, no evidence is required for the domain. |
| `abstract` | no | `true` makes the domain a base: it is never offered to propose, its `roles` and `intents` are not read, and other domains use its topics as `<base>/<topic>`. |

Other keys, such as `_comment`, are ignored.

### Topics

- A topic name `overview` is `overview.md` in the domain's directory. `<domain>/<topic>` is a
  topic of another installed domain (`gpu-port/strategies`): share a topic this way instead of
  copying it.
- Write topics as facts about the domain, not instructions to a role. The roles' own
  instructions say what to do; a domain says what is true: "A kernel launched on the default
  stream serializes with every other stream", not "Check the stream".
- Files under `reference/` are never handed to a role. Name them in a topic by their absolute
  path in the container (`/usr/local/share/nsight/knowledge/mydomain/reference/solver-layout.md`),
  with the condition under which to read them; a role reads them when the condition applies.
- Keep each role's topics, together, under 10,000 characters. Over that, the role is handed the
  list of files to read instead of their text, and may not read them all.

## Installing your domain

Mount the directory into the knowledge root when you create the session:

```sh
nsight session create ~/src/foo --environment docker.io/<you>/foo-env:1 \
  --mount ~/src/foo/nsight-knowledge/mydomain:/usr/local/share/nsight/knowledge/mydomain
```

- The directory name under the knowledge root is the domain's name.
- A mount at a shipped domain's name (`.../knowledge/cuda`) replaces that domain for the
  session.
- Keep the domain in your project's repository, beside the code it describes.
- A session with mounts cannot run `modal` jobs (see
  [Environments and jobs](environments-and-jobs.md#read-only-data-mounts)). To use a domain on
  `modal`, add it under `agent/knowledge/<name>/` in your Nsight AI Agent checkout and rebuild
  the images with `make build && make reinstall`.

### Checking it was picked up

At session start and resume, the agent checks every installed domain. When one has a problem
(no `manifest.json`, no `description`, an unknown role or intent, a missing or malformed topic,
a malformed `claim_evidence`, topics over the size limit, a base nothing uses), the orchestrator
is told and is instructed to tell you. With no problem, nothing is reported.

To see what is installed in a running session:

```sh
podman exec nsight-<name>-agent ls /usr/local/share/nsight/knowledge
```

A mount of the wrong directory, such as the parent of the domain, installs no domain or one
with no `manifest.json`.

### Editing a mounted domain

The mount is read live: an edited topic or manifest reaches the next role that starts. The
problem check runs only at session start and resume, so resume the session to check an edited
manifest.
