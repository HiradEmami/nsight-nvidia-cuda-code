#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The wire contract of the Modal broker (the other half of tests/test_wire_contract.py: the
transport tests every broker shares), over the stub `modal`.
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
HOST = REPO / "integrations" / "modal" / "host"
sys.path[:0] = [str(HERE), str(HOST), str(REPO / "libexec"), str(REPO / "tests")]
import nsightbrokers.server  # noqa: E402
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402
from test_wire_contract import Transport, exchange, make_clone  # noqa: E402

REFERENCE = "nvidia/cuda:12.8.1-devel-ubuntu24.04"
TOOLS = "nsys-2026.5.1-ncu-2026.1.1-ccache-4.10.2"


class ModalWire(Transport, unittest.TestCase):
    """The Modal broker on the stub `modal`, over its socket."""

    def setUp(self):
        self.modal = modal_fakes.install_fake_modal(self)
        from nsight_modal import broker, sdk
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp = Path(self.tmpdir.name).resolve()
        # The host's own records, the tools bundle `make build` makes among them: the pin
        # neither needs nor touches the real ones.
        self.nsight_home = self.tmp / "nsighthome"
        bundle = self.nsight_home / "tools" / TOOLS / "amd64.tar.gz"
        bundle.parent.mkdir(parents=True)
        bundle.write_bytes(b"TGZ")
        self.clone = make_clone(self.tmp / "clone", "modal")
        self.env_record = self.tmp / "host" / "environment.json"
        self.env_record.parent.mkdir()
        self.env_record.write_text(json.dumps({"reference": REFERENCE, "tools": TOOLS}))
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.transport = sdk.ModalSdk(TOKEN_ID, TOKEN_SECRET)
        self.addCleanup(self.transport.close)
        self.broker = broker.modal_broker("s1", self.clone, self.transport, self.state,
                                          nsight_home=self.nsight_home, env_record=self.env_record,
                                          host_json=self.tmp / "host" / "host.json")
        self.broker.settle()
        self.sock = self.clone / ".nsight" / "modal.sock"
        self.serve(self.sock)

    def serve(self, path):
        server = nsightbrokers.server.bind(path, self.broker, "test")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, request):
        return json.loads(exchange(self.sock, json.dumps(request).encode() + b"\n"))

    def pin(self, gpu="l4"):
        return self.call({"op": "pin", "gpu": gpu})

    def pinned_first(self):
        """Pin, asking again while it prepares; the answer that said `pinned`. (A pin asked
        after that one prepares afresh, so it may answer `preparing` again.)"""
        for _ in range(100):
            r = self.pin()
            if r["ok"] and r.get("state") == "pinned":
                return r
            time.sleep(0.05)
        self.fail("the pin never finished")

    def test_describe_answers_these_keys(self):
        r = self.call({"op": "describe"})
        self.assertEqual(sorted(r), ["cpu_arch", "cuda_arch", "default_time_min", "environment",
                                     "gpus", "kind", "max_build_min", "max_output_bytes",
                                     "max_time_min", "ok", "pinned", "prices", "session"])
        self.assertEqual((r["kind"], r["session"], r["pinned"]), ("modal", "s1", None))

    def test_pin_answers_preparing_then_pinned_with_these_keys(self):
        self.modal.build_gate = threading.Event()
        self.broker.substrate.pin_wait_s = 0.2
        r = self.pin()
        self.assertEqual(sorted(r), ["gpu", "kind", "ok", "state"])
        self.assertEqual(r["state"], "preparing")
        self.modal.build_gate.set()
        r = self.pinned_first()
        # the core's whole pin record, with Modal's own fields (base, platform)
        self.assertEqual(sorted(r), ["base", "cpu_arch", "cuda_arch", "digest", "gpu",
                                     "image", "kind", "ok", "platform", "reference", "state",
                                     "tools"])
        self.assertEqual((r["state"], r["platform"]), ("pinned", "linux/amd64"))

    def test_pin_refusals_are_error_lines(self):
        r = self.call({"op": "pin", "gpu": "zz"})
        self.assertEqual(r["ok"], False)
        self.assertTrue(r["error"].startswith("gpu 'zz' is not offered here; choose from "))

    def test_submit_before_pin(self):
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "no GPU is pinned for this session yet; pin one first "
                                  "(nsight-run pin --kind modal <gpu>)"})

    def test_wait_for_an_unknown_job(self):
        self.assertEqual(self.call({"op": "wait", "id": "j9999", "timeout_s": 1}),
                         {"ok": False, "error": "no job 'j9999'"})


if __name__ == "__main__":
    unittest.main()
