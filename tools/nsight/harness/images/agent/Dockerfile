# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

ARG CUDA_IMAGE=nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
FROM ${CUDA_IMAGE}

# Nsight Systems (its command-line package) and Nsight Compute, from NVIDIA's devtools apt
# repository. A report opens only in a tool at least as new as the one that wrote it; jobs
# profile with Nsight AI Agent's tools bundle, which `make build` (libexec/nsight-tools) makes from these
# same packages at these versions, so every report a job writes opens here.
ARG NSYS_VERSION=2026.5.1
ARG NCU_VERSION=2026.3.0
ARG NVIDIA_DEVTOOLS_REPO=https://developer.download.nvidia.com/devtools/repos/ubuntu2404

# System packages.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        python3 \
        python3-venv \
        python3-pip \
        curl \
        ca-certificates \
        sqlite3 \
        file \
    && rm -rf /var/lib/apt/lists/*

# The hooks' one package beyond the standard library: pydantic, for the event log's models
# (agent/hooks/_nsight_events.py), at the version uv.lock pins for the tests
# (tests/test_python_env.py holds the two equal).
ARG PYDANTIC_VERSION=2.14.4
RUN python3 -m pip install --no-cache-dir --break-system-packages "pydantic==${PYDANTIC_VERSION}" \
    && python3 -c "import pydantic"

RUN set -eu; \
    arch=$(dpkg --print-architecture); \
    install -d /etc/apt/keyrings; \
    curl -fsSL "${NVIDIA_DEVTOOLS_REPO}/${arch}/nvidia.pub" -o /etc/apt/keyrings/nvidia-devtools.asc; \
    echo "deb [signed-by=/etc/apt/keyrings/nvidia-devtools.asc] ${NVIDIA_DEVTOOLS_REPO}/${arch}/ /" \
        > /etc/apt/sources.list.d/nvidia-devtools.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends "nsight-systems-cli-${NSYS_VERSION}" \
        "nsight-compute-${NCU_VERSION}"; \
    rm -rf /var/lib/apt/lists/*; \
    nsys=$(find /opt/nvidia -path "*/${NSYS_VERSION}*/bin/nsys" | head -n 1); \
    ln -sf "${nsys:?no nsys in nsight-systems-cli-${NSYS_VERSION}}" /usr/local/bin/nsys; \
    nsys --version; \
    nsys stats --help-reports | grep -q cuda_gpu_kern_sum; \
    /opt/nvidia/nsight-compute/${NCU_VERSION}/ncu --version

# From here on, `set -o pipefail`: a curl failure (e.g. a 404 HTML body) aborts the build at
# its line instead of piping garbage into the shell and erroring further down.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Node.js 22
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Claude Code (global, under /usr/local). Pinned so a rebuild is reproducible. On a bump,
# re-check that a subagent the operator stops fires no Stop hook and reaches the session
# only as a <status>killed</status> task-notification, which UserPromptSubmit sees. The
# promptCacheTtl / subagentPromptCacheTtl settings need 2.1.242 or later.
ARG CLAUDE_CODE_VERSION=2.1.295
RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}

# Codex, the other agent backend (`nsight session create --backend codex`). Pinned so a rebuild
# is reproducible. On a bump, re-check that SubagentStart/SubagentStop name the custom agent as
# agent_type and that tool hooks inside a subagent carry it.
ARG CODEX_VERSION=0.167.0
RUN npm install -g @openai/codex@${CODEX_VERSION}

# The jail user, at a fixed uid that libexec/nsight-agent-flags runs the container as (and maps the
# operator onto). The agent runs as this user with no capability, never as root.
RUN useradd --create-home --shell /bin/bash --uid 1001 nsight-user

ENV HOME=/home/nsight-user

# Claude Code's controls are its managed (system) configuration in /etc/claude-code, root-owned,
# so the agent can neither change nor replace them: managed-settings.json (the hooks, the status
# line; from agent/settings.json), CLAUDE.md, and the role definitions in .claude/agents/ (from
# agent/subagents/). Managed hooks run whatever a user or project setting says; the managed
# disableAllHooks: false keeps the roles' frontmatter hooks running too. A managed role wins over
# one of the same name anywhere else. ~/.claude is the agent's: Claude Code writes its state
# there, and skills/ is filled below.
RUN install -d -o nsight-user -g nsight-user -m 700 \
        /home/nsight-user/.claude \
        /home/nsight-user/.claude/skills
COPY agent/CLAUDE.md     /etc/claude-code/CLAUDE.md
COPY agent/settings.json /etc/claude-code/managed-settings.json
COPY agent/subagents/    /etc/claude-code/.claude/agents/
RUN chmod -R u=rwX,go=rX /etc/claude-code

# Bake in hooks and nsight-summary.
# agent/hooks/: the hook executables and their `_nsight_*.py` library (OVERVIEW.md)
# The executables need +x; the _nsight_*.py modules are import-only. .dockerignore keeps
# __pycache__ out of the COPY.
COPY agent/hooks/ /usr/local/libexec/nsight/hooks/
COPY libexec/nsight-summary /usr/local/libexec/nsight/nsight-summary
# statusline.sh is a wrapper that imports nsight_statusline.py from its own directory.
COPY agent/statusline.sh agent/nsight_statusline.py /usr/local/libexec/nsight/
# nsight-run: every build, gate, benchmark and profile on the session's substrate, in the
# session's environment — through the session's broker, on a socket in the clone, on a
# substrate an integration adds. nsight_jobs.py holds the job format
# it shares with the broker; nsight_substrate.py the client of a session broker (the same for every
# substrate), and nsight_integrations.py the registry that finds them. nsight_pricing.py prices the
# inference meter's token counts and holds the limits' rules for the hooks and nsight-summary.
# nsight-notify-send hands an email to the session's notify broker (operator email).
COPY libexec/nsight-run libexec/nsight-notify-send libexec/nsight-integrations libexec/nsight_jobs.py libexec/nsight_substrate.py libexec/nsight_integrations.py libexec/nsight_sessionview.py libexec/nsight_safefs.py libexec/nsight_pricing.py /usr/local/libexec/nsight/
# Each integration's descriptor and agent/ files (not its host/ or tests/), where the registry
# looks: /usr/local/libexec/nsight/integrations/<name>/, what is in its agent/bin/ on PATH, and the
# knowledge domains its agent/knowledge/ holds in the knowledge tree.
# Nothing here names an integration: the image has whatever directories integrations/ holds.
COPY integrations/ /tmp/integrations/
RUN /usr/local/libexec/nsight/nsight-integrations install --side agent --from /tmp/integrations \
      --to /usr/local/libexec/nsight/integrations --knowledge /usr/local/share/nsight/knowledge \
      --bin /usr/local/bin \
    && rm -rf /tmp/integrations
RUN chmod +x /usr/local/libexec/nsight/hooks/* /usr/local/libexec/nsight/nsight-summary /usr/local/libexec/nsight/statusline.sh /usr/local/libexec/nsight/nsight-run /usr/local/libexec/nsight/nsight-notify-send /usr/local/libexec/nsight/nsight-integrations \
    && chmod -x /usr/local/libexec/nsight/hooks/_nsight_hookio.py /usr/local/libexec/nsight/hooks/_nsight_hooklib.py /usr/local/libexec/nsight/hooks/_nsight_fold.py /usr/local/libexec/nsight/hooks/_nsight_limits.py /usr/local/libexec/nsight/hooks/_nsight_knowledge.py /usr/local/libexec/nsight/hooks/_nsight_events.py /usr/local/libexec/nsight/hooks/_nsight_session_config.py /usr/local/libexec/nsight/hooks/_nsight_session_block.py /usr/local/libexec/nsight/nsight_jobs.py /usr/local/libexec/nsight/nsight_substrate.py /usr/local/libexec/nsight/nsight_integrations.py /usr/local/libexec/nsight/nsight_sessionview.py /usr/local/libexec/nsight/nsight_safefs.py /usr/local/libexec/nsight/nsight_pricing.py /usr/local/libexec/nsight/nsight_statusline.py \
    && python3 -m compileall -q /usr/local/libexec/nsight \
    && ln -s /usr/local/libexec/nsight/nsight-summary /usr/local/bin/nsight-summary \
    && ln -s /usr/local/libexec/nsight/nsight-run /usr/local/bin/nsight-run \
    && ln -s /usr/local/libexec/nsight/nsight-notify-send /usr/local/bin/nsight-notify-send \
    && for cmd in nsight-session-config nsight-witness nsight-frontier nsight-emit-event render-trace; do \
         ln -s /usr/local/libexec/nsight/hooks/$cmd /usr/local/bin/$cmd; done

# The engine (libexec/nsight + share/nsight) is root-owned and not group- or world-writable. The agent
# is nsight-user with no capability (so no way around file permissions), which makes it read-only
# to the agent; the bytecode is compiled above, at build time. The `chmod` after the knowledge
# and intent packs below makes that explicit whatever modes the repo files carry.

# Nsight-authored domain knowledge — factual reference the inject-domain-knowledge SubagentStart
# hook reads and injects into a role by its cycle's domain + role.
COPY agent/knowledge/ /usr/local/share/nsight/knowledge/
# The cycle-intent packs: the contract text for the fold's INTENTS table, injected by
# inject-intent-contract. Engine-owned, outside the knowledge tree.
COPY agent/intents/ /usr/local/share/nsight/intents/
RUN chmod -R go-w /usr/local/libexec/nsight /usr/local/share/nsight

# Bake in .claude.json (onboarding flags; trust + API key injected at runtime by entrypoint)
COPY agent/claude.json /home/nsight-user/.claude.json
RUN chown nsight-user:nsight-user /home/nsight-user/.claude.json

# Codex's view of the same roles and hooks: the provider and the managed hooks in its system
# config, and the custom agents, profiles and AGENTS.md that agent/codex/build makes from the
# role definitions and CLAUDE.md above. The entrypoint runs agent/codex/launch for a Codex
# session.
COPY agent/codex/config.toml /etc/codex/config.toml
COPY agent/codex/ /usr/local/libexec/nsight/codex/
RUN chmod +x /usr/local/libexec/nsight/codex/build /usr/local/libexec/nsight/codex/launch \
    && chmod -R go-w /usr/local/libexec/nsight/codex /etc/codex \
    && /usr/local/libexec/nsight/codex/build /etc/claude-code/.claude/agents \
        /etc/claude-code/CLAUDE.md /usr/local/libexec/nsight/codex/tools.md \
        /home/nsight-user/.codex \
    && chown -R nsight-user:nsight-user /home/nsight-user/.codex

# Nsight AI Agent's own skills, shipped in this repo → skills/nsight-run
COPY agent/skills/ /home/nsight-user/.claude/skills/

RUN chown -R nsight-user:nsight-user /home/nsight-user/.claude/skills

SHELL ["/bin/sh", "-c"]

COPY harness/images/agent/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV USER=nsight-user
ENV LOGNAME=nsight-user
ENV IS_SANDBOX=1

USER nsight-user
ENTRYPOINT ["/entrypoint.sh"]
