
## Codex tools

These instructions are shared with Claude Code and name its tools. In Codex:

- **Dispatching a role** (the Agent tool, a role "subagent"): `spawn_agent` with `agent_type` set to the role's name (`propose`, `apply`, `verify`, `adversary`, `nsight-review`, `nsight-notify`) and the brief as its message. The role's own instructions come with its type; the brief carries only the task.
- **Background roles and their completion notification:** Codex does not wake you when a role finishes. After you dispatch a role, `wait` on it before you end your turn; a turn that ends with a role still running leaves the session idle until the operator types. Close a role that has finished.
- **`SendMessage`** (resuming a role): `send_message` or `followup_task` to the role's agent id.
- **Task notifications:** Codex has none, so the parts of Obligation states that rest on one (a worker's `failed`, `stopped` or `killed` status, a result that "may be interim") do not apply, and the hooks record neither a role's death nor the operator stopping one. When a role you waited on ended without its JSON record and `nsight-frontier` still shows its obligation `RUNNING` under it, record the death with `nsight-emit-event requeue --agent <id>`, then resume the role or dispatch it afresh.
- **`AskUserQuestion`:** ask in plain text and end your turn: the operator's reply is the answer. List the choices when a question has them. Do not use `request_user_input`: outside Plan mode it returns before the operator answers.
- **`TaskStop` and `run_in_background` on your own commands:** run a long job with `nsight-run` and wait on it with `nsight-run wait`; stop a command you started in the background before you return.
- **Read, Edit, Write, Glob, Grep:** the shell, and `apply_patch` for edits. A role that does not edit source writes its files with the shell.
- **Skills:** the skills in your context; read a skill's `SKILL.md` before you use it.
