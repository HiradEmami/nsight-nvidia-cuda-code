# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The real Modal broker beside a `nsight-run` subprocess, for the tests that drive nsight-run on kind modal.

`ModalBrokerMixin.start_modal_broker()` runs a session's Modal broker in this process, on
<clone>/.nsight/modal.sock, over the stub `modal` (modal_fakes.py) in its rooted mode: each
Sandbox is a directory of this host and runs the real job runtime with real bash. The host's own
records (environment, host.json, tools) are under `self.modal_home`, outside the clone. Mix it
into test_nsight_run.NsightRunCase, which supplies `base`, `clone` and the helpers.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(REPO_ROOT / "integrations" / "modal" / "host"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402



# What the stub tools bundle's ncu says it was called with.
STUB_NCU = '#!/bin/sh\necho "real ncu: $*"\n'


class ModalBrokerMixin:
    def start_modal_broker(self, reference):
        from nsight_modal import broker as modal_broker, sdk
        from nsightbrokers import server
        base = self.base
        self.modal_svc = svc = modal_fakes.install_fake_modal(self, run_root=base / "modal-root")
        # First on the Sandboxes' PATH: an nvidia-smi that finds no GPU, so a job sees the pinned
        # GPU's targets, never this host's.
        shim = base / "modal-bin"
        shim.mkdir()
        (shim / "nvidia-smi").write_text("#!/bin/sh\nexit 1\n")
        (shim / "nvidia-smi").chmod(0o755)
        svc.path_prefix = str(shim)
        self.modal_home = home = base / "modal-home"
        (home / "sessions" / "s1").mkdir(parents=True)
        self.modal_env_record = home / "sessions" / "s1" / "environment.json"
        self.modal_env_record.write_text(json.dumps({"reference": reference, "tools": "tools-1"}))
        (home / "sessions" / "s1" / "host.json").write_text(json.dumps({"name": "s1",
                                                                         "mounts": []}))
        # what `make build` makes: a gzip tar of the bundle, whose bin/ncu is a relative symlink
        tools = home / "tools" / "tools-1"
        bundle = base / "bundle-src"
        (bundle / "bin").mkdir(parents=True)
        ncu = bundle / "nsight-compute" / "ncu"
        ncu.parent.mkdir()
        ncu.write_text(STUB_NCU)
        ncu.chmod(0o755)
        os.symlink("../nsight-compute/ncu", bundle / "bin" / "ncu")
        tools.mkdir(parents=True)
        subprocess.run(["tar", "-czf", str(tools / "amd64.tar.gz"), "-C", str(bundle), "."],
                       check=True, env=dict(os.environ, COPYFILE_DISABLE="1"))
        transport = sdk.ModalSdk(TOKEN_ID, TOKEN_SECRET)
        self.addCleanup(transport.close)

        self.modal_broker = broker = modal_broker.modal_broker(
            "s1", self.clone, transport, base / "modal-state", nsight_home=home, max_in=1 << 20,
            max_out=1 << 20)
        broker.settle()
        broker.substrate.pin_wait_s = 0.3
        self.modal_requests = []
        handle = broker.handle

        def recording(request):
            self.modal_requests.append(request)
            return handle(request)
        broker.handle = recording
        self.modal_sock = self.clone / ".nsight" / "modal.sock"
        srv = self.modal_server = server.bind(self.modal_sock, broker, "test")
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(broker.close)
        return broker

    def sandboxes(self, kind):
        return [s for s in self.modal_svc.sandboxes.values() if s.tags.get("nsight-kind") == kind]
