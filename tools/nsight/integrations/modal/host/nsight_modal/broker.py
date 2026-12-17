# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal broker: one per session, on the operator host, between an Nsight agent and Modal.

Usage:
  nsight-modal-broker --session NAME --clone DIR [--state-dir DIR]

The broker is nsightbrokers.broker.Broker on the Modal substrate (substrate.Modal), which runs each
phase of a job in a Modal Sandbox; its socket is <clone>/.nsight/modal.sock. The ops (describe, pin, submit, wait) are the core's; describe adds Modal's GPUs,
their prices and CUDA architectures, and its limits. The Modal token comes from
$NSIGHT_HOME/credentials/modal/modal.json, written by `nsight configure modal`; the process
environment and ~/.modal.toml are not consulted, and the agent never sees it. The job environment
and tools bundle come from the host's records ($NSIGHT_HOME/sessions/<session>/environment.json and
the tools under $NSIGHT_HOME/tools), never the clone's copies. The `modal` meter (budget.meter)
admits a job while what the session spent is under the operator's cap in
$NSIGHT_HOME/sessions/<session>/host.json, and publishes the reading to meters/modal.json beside it.
State (pin, job records, kept images' index, ledger, audit log, broker.log) is in --state-dir
(default $NSIGHT_HOME/modal/sessions/<session>), outside the agent's reach.
"""
from pathlib import Path

import nsight_integrations
from nsightbrokers.broker import Broker, venv_main
from nsightbrokers.budget import meter
from nsightbrokers.lifecycle import venv_credential
from nsightbrokers.substrate import log_file
from nsight_modal import credential
from nsight_modal.sdk import ModalError, ModalSdk
from nsight_modal.substrate import Modal


def connect(nsight_home):
    """The transport, holding the operator's token from $NSIGHT_HOME/credentials/modal/modal.json;
    nothing is asked of Modal yet. SystemExit naming the operator's fix when there is no usable
    token or no `modal` package."""
    cred = venv_credential(nsight_home, "modal", credential=credential,
                           error=credential.ModalConfigError, secret="Modal token")
    try:
        return ModalSdk(cred["token_id"], cred["token_secret"])
    except ModalError as e:
        raise SystemExit("nsight-modal-broker: %s" % e)


def modal_broker(session, clone, transport, state_dir, *, nsight_home, env_record=None,
                 host_json=None, max_in=256 << 20, max_out=1 << 30):
    """The session's Broker on a Modal substrate over `transport`, metered against the
    operator's cap; the host's records are under `nsight_home` unless named."""
    sessions = Path(nsight_home) / "sessions" / session
    host_json = Path(host_json or sessions / "host.json")
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)  # nsight-lint: ok state_dir is the host's
    note = log_file(state_dir / "broker.log")
    # The meter integration.toml's [meter] declares: its name keys the operator's cap.
    declared = next(i.meter for i in nsight_integrations.discover(
        [Path(__file__).resolve().parents[3]]).integrations if i.name == "modal")
    budget = meter(state_dir, host_json, session, declared.name, declared.essential, note)
    modal = Modal(session, transport, state_dir, tools_root=Path(nsight_home) / "tools",
                  host_json=host_json, max_in=max_in, max_out=max_out, charge=budget.charge,
                  note=note)
    return Broker(modal, session, clone, state_dir, env_record or sessions / "environment.json",
                  budget=budget, note=note)


def main(argv):
    import nsightbrokers.server
    return venv_main(argv, "modal", connect=connect, make_broker=modal_broker,
                     serve=nsightbrokers.server.serve)
