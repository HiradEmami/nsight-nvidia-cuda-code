# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

UNAME         := $(shell uname -s)
REPO_ROOT     := $(shell cd "$(CURDIR)/.." && pwd)

INSTALL_BIN    := $(HOME)/.local/bin
INSTALL_LIBEXEC:= $(HOME)/.local/libexec/nsight
NSIGHT_HOME       ?= $(HOME)/.nsight
SESSIONS_DIR   := $(HOME)/.nsight-sessions
COMPLETIONS_DIR := $(HOME)/.local/share/bash-completion/completions

IMAGE_PROXY    := $(shell "$(REPO_ROOT)/libexec/nsight-agent-flags" image proxy)
IMAGE_AGENT    := $(shell "$(REPO_ROOT)/libexec/nsight-agent-flags" image agent)
CUDA_IMAGE     ?= nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
# This machine's platform. The images are built for it, so a base image another platform
# left under the same tag is pulled again for this one, never run emulated.
PLATFORM       := linux/$(subst aarch64,arm64,$(subst x86_64,amd64,$(shell uname -m)))

.PHONY: help deps build install reinstall verify uninstall _not-root \
        _install-files _stage-files _install-integrations _install-completions

# ── help ──────────────────────────────────────────────────────────────────────

help:
	@echo "nsight: make targets"
	@echo ""
	@echo "  make install     deps, images, tools bundles, the nsight command and completions"
	@echo "  make reinstall   the nsight command, integrations and completions only (no image build)"
	@echo "  make build       the nsight-proxy and nsight-agent-base images and the tools bundles"
	@echo "  make deps        podman (apt on Linux, Homebrew and a podman machine on macOS)"
	@echo "  make verify      check this install: the built images, a session pod, egress confinement,"
	@echo "                   the credential proxy (needs podman and the images)"
	@echo "  make uninstall   the nsight command and images; sessions and ~/.nsight stay"
	@echo ""
	@echo "Next: nsight configure"

# ── deps ──────────────────────────────────────────────────────────────────────

# podman and what a session pod needs that Debian and Ubuntu list only as recommended:
# uidmap (the pod's user namespace), slirp4netns and passt (rootless networking, podman 4 and
# 5), catatonit (the pod's infra container and the agent's --init), dbus-user-session (the
# systemd cgroups that apply the pod's limits). Only what is missing is installed.
APT_DEPS := podman uidmap slirp4netns passt catatonit dbus-user-session

deps:
ifeq ($(UNAME),Linux)
	@missing=$$(for p in $(APT_DEPS); do \
	    dpkg-query -W -f='$${Status}' $$p 2>/dev/null | grep -q 'ok installed' || echo $$p; done); \
	[ -z "$$missing" ] || { sudo apt-get update && sudo apt-get install -y --no-install-recommends $$missing; }
else ifeq ($(UNAME),Darwin)
	brew install podman
	podman machine init 2>/dev/null || true
	podman machine start 2>/dev/null || true
else
	$(error Unsupported platform: $(UNAME))
endif
	@python3 "$(REPO_ROOT)"/libexec/nsight_podman.py check
# ── build ─────────────────────────────────────────────────────────────────────

# What an install stores (the images, the nsight command, the tools bundles) goes in the home of
# whoever runs it, which as root is not the operator's: `nsight configure` refuses root for the
# same reason, so the install stops before the 15 GB it would build. `uninstall` runs as root,
# to remove what an earlier install put there.
_not-root:
	@[ "$$(id -u)" != 0 ] || { echo "make: do not run as root; what it stores goes in root's home, not yours." >&2; exit 1; }

# Build context is the repo root so Dockerfiles can COPY from agent/, libexec/, etc.

build: _not-root
	podman build --platform $(PLATFORM) \
		-f "$(CURDIR)"/images/proxy/Dockerfile \
		-t $(IMAGE_PROXY) \
		"$(REPO_ROOT)"
	podman build --platform $(PLATFORM) \
		-f "$(CURDIR)"/images/agent/Dockerfile \
		--build-arg CUDA_IMAGE=$(CUDA_IMAGE) \
		-t $(IMAGE_AGENT) \
		"$(REPO_ROOT)"
	NSIGHT_HOME="$(NSIGHT_HOME)" python3 "$(REPO_ROOT)"/libexec/nsight-tools build
	@echo "Built $(IMAGE_PROXY), $(IMAGE_AGENT) and the tools bundles (in $(NSIGHT_HOME)/tools)."

# ── install ───────────────────────────────────────────────────────────────────

install: _not-root deps build _install-files _install-integrations _install-completions
	@echo ""
	@echo "Installation complete. Next steps:"
	@echo ""
	@echo "  1. nsight configure claude | codex   # each agent's model provider and credential"
	@echo "  2. make verify   # checks the images, a pod, egress and the credential proxy"
	@echo ""
	@echo "Optional, for local GPU jobs on this machine (Linux, an NVIDIA GPU and driver):"
	@echo "  nsight configure local   # checks the host, says what to fix, runs a GPU job"

# Reinstall scripts and completions without rebuilding container images.
# Use after pulling changes to bin/, libexec/, or completions/.
reinstall: _not-root _install-files _install-integrations _install-completions

# Host-side files only: the operator CLI and its helpers. agent/ is the container payload,
# baked by `build` (see images/agent/Dockerfile); of it, only nsight-session-config and its
# schema install here, for `nsight session create` / `nsight session config`.
#
# $(INSTALL_LIBEXEC) belongs to the install (`uninstall` removes it whole): the files go into a
# fresh tree beside it, which then replaces it, so a file an older version shipped and this one
# does not is gone. The integrations the old tree held stay until _install-integrations replaces them.
_install-files:
	@rm -rf "$(INSTALL_LIBEXEC)".new "$(INSTALL_LIBEXEC)".old
	@$(MAKE) _stage-files INSTALL_LIBEXEC="$(INSTALL_LIBEXEC)".new
	@if [ -d "$(INSTALL_LIBEXEC)" ]; then \
		if [ -d "$(INSTALL_LIBEXEC)"/integrations ]; then \
			mv "$(INSTALL_LIBEXEC)"/integrations "$(INSTALL_LIBEXEC)".new/integrations; fi; \
		mv "$(INSTALL_LIBEXEC)" "$(INSTALL_LIBEXEC)".old; fi
	@mv "$(INSTALL_LIBEXEC)".new "$(INSTALL_LIBEXEC)"
	@rm -rf "$(INSTALL_LIBEXEC)".old

_stage-files:
	install -d "$(INSTALL_BIN)" "$(INSTALL_LIBEXEC)"
	install -m 755 "$(REPO_ROOT)"/bin/nsight                                   "$(INSTALL_BIN)"/nsight
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-configure                     "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-agent-flags                   "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-pod-limits                    "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-install               "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-rm                    "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-helpers               "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-clone-git                     "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-hostrec                       "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-list                  "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-share                 "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-session-inject                "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-skill-install                 "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-skill-list                    "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-skill-remove                  "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-summary                       "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_environment.py                 "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_podman.py                      "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-tools                         "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_safefs.py                                     "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_pathid.py                                     "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_hostrec.py                                    "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_session.py                                    "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_proc.py                                       "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_hostenv.py                                    "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_credential.py                                 "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-provider                     "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_provider.py                  "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_pricing.py                   "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_status.py                    "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_integrations.py                "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_sessionview.py                 "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-integrations                   "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-socket-forward                   "$(INSTALL_LIBEXEC)"/
	install -m 755 "$(REPO_ROOT)"/libexec/nsight-notify-broker "$(REPO_ROOT)"/libexec/nsight-notify-configure "$(REPO_ROOT)"/libexec/nsight-notify-session "$(INSTALL_LIBEXEC)"/
	@rm -rf "$(INSTALL_LIBEXEC)"/nsight_notify/presets
	install -d "$(INSTALL_LIBEXEC)"/nsight_notify/presets
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_notify/*.py                    "$(INSTALL_LIBEXEC)"/nsight_notify/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_notify/presets/*.toml          "$(INSTALL_LIBEXEC)"/nsight_notify/presets/
	@rm -rf "$(INSTALL_LIBEXEC)"/providers
	install -d "$(INSTALL_LIBEXEC)"/providers/claude "$(INSTALL_LIBEXEC)"/providers/codex
	install -m 644 "$(REPO_ROOT)"/libexec/providers/claude/*.toml           "$(INSTALL_LIBEXEC)"/providers/claude/
	install -m 644 "$(REPO_ROOT)"/libexec/providers/codex/*.toml            "$(INSTALL_LIBEXEC)"/providers/codex/
	install -d "$(INSTALL_LIBEXEC)"/nsightbrokers
	install -m 644 "$(REPO_ROOT)"/libexec/nsightbrokers/*.py                                   "$(INSTALL_LIBEXEC)"/nsightbrokers/
	install -d "$(INSTALL_LIBEXEC)"/nsightbrokers/runtime
	install -m 644 "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/common.sh               "$(INSTALL_LIBEXEC)"/nsightbrokers/runtime/
	install -m 755 "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/build "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/run "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/probe "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/compile "$(REPO_ROOT)"/libexec/nsightbrokers/runtime/finish "$(INSTALL_LIBEXEC)"/nsightbrokers/runtime/
	install -m 755 "$(REPO_ROOT)"/agent/hooks/nsight-session-config            "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/agent/hooks/_nsight_session_config.py        "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_jobs.py                      "$(INSTALL_LIBEXEC)"/
	install -m 644 "$(REPO_ROOT)"/libexec/nsight_clonegit.py                  "$(INSTALL_LIBEXEC)"/
	install -d "$(NSIGHT_HOME)"/projects "$(NSIGHT_HOME)"/skills
	install -d "$(SESSIONS_DIR)"

# Integrations: each one's descriptor, host files (`host/`) and agent files (`agent/`: the host
# reads what the agent's side declares), copied by `nsight-integrations install` into
# $(INSTALL_LIBEXEC)/integrations/<name>/ (its tests stay in the source tree; the agent files are
# also baked into the agent image). Whatever is under integrations/ is installed.
_install-integrations:
	@rm -rf "$(INSTALL_LIBEXEC)"/integrations
	@python3 "$(REPO_ROOT)"/libexec/nsight-integrations install --side host \
		--from "$(REPO_ROOT)"/integrations --to "$(INSTALL_LIBEXEC)"/integrations

_install-completions:
	install -d "$(COMPLETIONS_DIR)"
	install -m 644 "$(REPO_ROOT)"/completions/nsight.bash "$(COMPLETIONS_DIR)"/nsight
	@echo "Completions installed to $(COMPLETIONS_DIR)/nsight"
	@echo "Reload in current shell:  source $(COMPLETIONS_DIR)/nsight  (or open a new shell)"

# ── verify ────────────────────────────────────────────────────────────────────

# Whether this install works for its user: the built images, a session pod, its egress
# proxy, the agent's confinement and the credential proxy. Needs podman and the images
# (make build). About 30 s.
verify:
	bash "$(CURDIR)"/smoke-test.sh
	bash "$(CURDIR)"/egress-uid-test.sh
	bash "$(CURDIR)"/proxy-log-test.sh
	bash "$(CURDIR)"/credproxy-test.sh

# ── uninstall ─────────────────────────────────────────────────────────────────

uninstall:
	-podman rmi $(IMAGE_PROXY) $(IMAGE_AGENT) 2>/dev/null || true
	-rm -f "$(INSTALL_BIN)"/nsight
	-rm -rf "$(INSTALL_LIBEXEC)"
	-rm -f "$(COMPLETIONS_DIR)"/nsight
	@echo ""
	@echo "Binaries, completion and images removed."
	@echo "Session data at $(SESSIONS_DIR) and config at $(NSIGHT_HOME) were NOT removed."
	@echo "To also remove those: rm -rf \"$(NSIGHT_HOME)\" \"$(SESSIONS_DIR)\""
