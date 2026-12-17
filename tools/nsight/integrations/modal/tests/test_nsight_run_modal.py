#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight-run` with kind modal: a client of the session's Modal broker, which holds the token and
talks to Modal (here the stub `modal`, whose Sandboxes run the job runtime on this host).
"""
import json
import sys
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(REPO / "integrations" / "modal" / "host"))
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_nsight_run import NsightRunCase, ENV_REF  # noqa: E402
from modal_harness import ModalBrokerMixin  # noqa: E402


class ModalRun(ModalBrokerMixin, NsightRunCase):
    """`nsight-run` with kind modal: a client of the session's host broker, which holds the token
    and talks to Modal (here the stub, running each job's runtime on this host)."""

    def setUp(self):
        super().setUp()
        self.pin()
        self.host_json(name="s1")  # nsight-run takes the session's name from it
        self.start_modal_broker(ENV_REF)

    def pin_modal(self, gpu="l4"):
        rc, out, stderr = self.run_("pin", "--kind", "modal", gpu)
        self.assertEqual(rc, 0, stderr)
        return out

    def pinned(self):
        """Pin l4 for the session (the pin holds the GPU's targets)."""
        self.pin_modal()
        self.pin("modal", "l4")

    def config(self, build=None, gate=None):
        text = "schema: 1\nenvironment: env:1\nsubstrate:\n  kind: modal\n  gpu: l4\n"
        commands = [(k, v) for k, v in (("build", build), ("gate", gate)) if v]
        if commands:
            text += "commands:\n" + "".join("  %s: %s\n" % kv for kv in commands)
        (self.clone / ".nsight" / "session.yaml").write_text(text)

    # -- describe and pin ---------------------------------------------------------------------

    def test_describe_reports_the_brokers_offer(self):
        rc, offer, stderr = self.run_("describe", "--kind", "modal")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((offer["kind"], offer["session"], offer["max_time_min"],
                          offer["default_time_min"]), ("modal", "s1", 1440, 60))
        self.assertIn("l4", offer["gpus"])
        self.assertEqual(offer["environment"], ENV_REF)
        self.assertIsNone(offer["pinned"])
        self.pin_modal()
        self.pin("modal", "l4")
        rc, again, _ = self.run_("describe")  # the session's kind
        self.assertEqual((rc, again["pinned"]["gpu"]), (0, "l4"))

    def test_a_pin_builds_the_environment_image_on_modal(self):
        out = self.pin_modal("h100")
        self.assertEqual((out["state"], out["gpu"], out["platform"]),
                         ("pinned", "h100", "linux/amd64"))
        self.assertEqual(self.modal_svc.names("Image.from_registry")[0]["tag"], ENV_REF)
        self.assertIn("kind: modal", (self.clone / ".nsight" / "session.yaml").read_text())

    def test_a_pin_still_building_says_to_run_it_again(self):
        self.modal_svc.build_gate = threading.Event()
        self.pin_wait_s = 0
        rc, _, stderr = self.run_("pin", "--kind", "modal", "l4")
        self.assertEqual(rc, 78)
        self.assertIn("the job environment is still being prepared for modal", stderr)
        self.assertIn("nsight-run pin --kind modal l4", stderr)
        self.assertNotIn("kind: modal", (self.clone / ".nsight" / "session.yaml").read_text())
        # The next pin waits on the same build, and pins once Modal has it.
        self.modal_svc.build_gate.set()
        self.pin_wait_s = 60  # nsight-run asks again while the pin prepares
        rc, out, stderr = self.run_("pin", "--kind", "modal", "l4")
        self.assertEqual((rc, out["state"]), (0, "pinned"), stderr)
        self.assertEqual(len(self.modal_svc.names("Image.build")), 1)

    def test_a_pin_modal_cannot_build_says_what_modal_pulls(self):
        import modal_fakes
        self.modal_svc.fail["Image.build"] = modal_fakes.Error("pull denied")
        rc, _, stderr = self.run_("pin", "--kind", "modal", "l4")
        self.assertEqual(rc, 79)
        self.assertIn("pull denied", stderr)
        self.assertIn("Modal pulls public images", stderr)

    def test_a_pin_refuses_a_gpu_modal_does_not_offer(self):
        rc, _, stderr = self.run_("pin", "--kind", "modal", "h300")
        self.assertEqual(rc, 79)
        self.assertIn("gpu 'h300' is not offered here; choose from a10, a100-40gb", stderr)

    def test_pin_needs_an_environment(self):
        self.modal_env_record.unlink()
        rc, _, stderr = self.run_("pin", "--kind", "modal", "l4")
        self.assertEqual(rc, 79)
        self.assertIn("set environment <image>", stderr)

    # -- jobs, with the real job runtime in the Sandboxes ---------------------------------

    def test_a_job_runs_on_the_image_of_its_tree_through_the_broker(self):
        self.pinned()
        rc, summary, stderr = self.run_("run", "--", "bash", "gate.sh")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["outcome"], "ok")
        run = summary["sides"][0]["runs"][0]
        self.assertTrue((self.clone / run["log"]).exists())
        self.assertEqual((summary["job"]["kind"], summary["job"]["gpu"]), ("modal", "l4"))
        listing = (self.clone / "out" / "listing.txt").read_text()
        self.assertIn("k.cu", listing)
        self.assertNotIn("big.o", listing)  # git ignores it: it is not sent
        (build,), (job,) = self.sandboxes("build"), self.sandboxes("job")
        snapshot = self.modal_svc.names("Sandbox.snapshot_filesystem")
        self.assertEqual(len(snapshot), 2)  # the tools in the environment at the pin, and the build
        self.assertNotEqual(job.kwargs["image"].object_id, build.kwargs["image"].object_id)
        self.assertEqual(job.kwargs["gpu"], "L4")

    def test_a_command_sees_the_pinned_gpus_targets(self):
        self.pinned()
        rc, _, stderr = self.run_("run", "--", "bash", "-c", 'env > "$NSIGHT_OUT/env"')
        self.assertEqual(rc, 0, stderr)
        env = (self.clone / "out" / "env").read_text()
        self.assertIn("NSIGHT_CUDA_ARCH=89", env)
        self.assertIn("NSIGHT_CPU_ARCH=x86-64-v3", env)

    def test_a_tree_is_built_once_with_the_sessions_cache_volume(self):
        self.pinned()
        self.config(build="echo built > product", gate="grep -q built product")
        rc, summary, stderr = self.run_("gate")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["sides"][0]["build"]["state"], "built")
        rc, summary, stderr = self.run_("gate")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["sides"][0]["build"], {"state": "kept"})
        (build,) = self.sandboxes("build")
        self.assertEqual(build.kwargs["volumes"]["/nsight-cache"].name, "nsight-builds-s1")

    def test_a_failed_build_fails_the_gate_and_runs_nothing(self):
        self.pinned()
        self.config(build="echo broken >&2; exit 2", gate='touch "$NSIGHT_OUT/ran"')
        rc, summary, _ = self.run_("gate")
        self.assertEqual((rc, summary["outcome"]), (1, "code_failure"))
        self.assertEqual(summary["failed"], {"side": "tree", "phase": "build"})
        self.assertFalse((self.clone / "out" / "ran").exists())
        self.assertEqual(self.sandboxes("job"), [])

    def test_ncu_in_a_job_is_the_shim_that_asks_for_clock_control_none(self):
        self.pinned()
        rc, _, stderr = self.run_("run", "--", "bash", "-c",
                                  'ncu --set full ./k > "$NSIGHT_OUT/ncu.txt"; '
                                  'command -v ncu > "$NSIGHT_OUT/where.txt"')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((self.clone / "out" / "ncu.txt").read_text().strip(),
                         "real ncu: --clock-control none --set full ./k")
        self.assertTrue((self.clone / "out" / "where.txt").read_text().strip()
                        .endswith("/opt/nsight-tools/bin/ncu"))

    def test_results_past_the_limit_leave_out_the_largest_files_and_say_so(self):
        self.pinned()
        self.modal_broker.substrate.max_out = 100_000  # the job keeps nine tenths: 90 000 bytes
        rc, summary, stderr = self.run_("run", "--", "bash", "-c",
                                        'head -c 200000 /dev/zero > "$NSIGHT_OUT/big" '
                                        '&& echo small > "$NSIGHT_OUT/small.txt"')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["outcome"], "ok")
        self.assertEqual(summary["omitted"], [{"path": "out/big", "bytes": 200000}])
        self.assertEqual((self.clone / "out" / "small.txt").read_text(), "small\n")
        self.assertFalse((self.clone / "out" / "big").exists())

    def test_the_summary_carries_a_cost_estimate(self):
        self.pinned()
        rc, summary, _ = self.run_("run", "--", "true")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(summary["job"]["cost_usd_estimate"]), ["build", "run"])
        self.assertIn("compile_s", summary["job"]["timing"])

    def test_a_modal_job_that_fails_is_an_infrastructure_failure_with_the_reason(self):
        self.pinned()
        self.modal_svc.exec_handler = lambda sandbox, argv, workdir: (
            (0, "nsight-build: done\n") if "runtime/compile" in " ".join(argv)
            else (94, "tar: disk full\n"))
        rc, summary, _ = self.run_("run", "--", "true")
        self.assertEqual((rc, summary["outcome"]), (75, "infra_failure"))
        self.assertIn("disk full", summary["reason"])

    def test_a_job_needs_a_pin_of_the_current_environment(self):
        self.pinned()
        self.modal_env_record.write_text(json.dumps({"reference": "nvidia/cuda:14",
                                                     "tools": "tools-1"}))
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("changed since the GPU was pinned", stderr)
        self.assertIn("nsight-run pin --kind modal l4 again", stderr)
        self.assertEqual(self.sandboxes("job"), [])

    def test_no_wait_and_wait_go_to_the_modal_broker(self):
        self.pinned()
        rc, submitted, stderr = self.run_("run", "--no-wait", "--", "true")
        self.assertEqual(rc, 0, stderr)
        rc, summary, stderr = self.run_("wait", submitted["id"])
        self.assertEqual((rc, summary["outcome"]), (0, "ok"), stderr)
        self.assertEqual([r["op"] for r in self.modal_requests if r["op"] in ("submit", "wait")][:1],
                         ["submit"])

    def test_a_job_the_broker_refuses_says_why(self):
        self.pinned()
        (self.modal_home / "sessions" / "s1" / "host.json").write_text(json.dumps(
            {"name": "s1", "mounts": [{"host": str(self.base), "container": "/data"}]}))
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("take no host mounts", stderr)


class ModalNoBroker(NsightRunCase):
    def test_without_a_broker_the_operator_is_told_to_configure_modal(self):
        self.host_json(name="s1")
        rc, _, stderr = self.run_("describe", "--kind", "modal")
        self.assertEqual(rc, 79)
        self.assertIn("nsight configure modal", stderr)
        self.assertNotIn("`nsight configure`", stderr)


if __name__ == "__main__":
    unittest.main()
