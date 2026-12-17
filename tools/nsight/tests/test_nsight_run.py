#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight-run against a fake substrate and its substrate dispatch. A real
integration's brokers are covered end to end by that integration's own tests.

Each test runs nsight-run as the agent would, from inside a throwaway git clone. Jobs go to the
session's host broker: the FakeBroker of fake_substrate.py (the shared broker framework and the
job runtime's real scripts, run as plain processes) serving <clone>/.nsight/fake.sock on a thread
of the test, installed as substrate kind "fake" through an integrations root named in
$NSIGHT_INTEGRATIONS.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from tests.helpers import fake_clock, git

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_substrate  # noqa: E402
from fake_substrate import IMAGE  # noqa: E402

NSIGHT_RUN = REPO_ROOT / "libexec" / "nsight-run"
# Runs nsight-run (argv[1]) with PIN_POLL_S and PIN_WAIT_S set to argv[2] and argv[3], on the
# arguments after them.
PATCHED_NSIGHT_RUN = """import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
path, poll, wait, args = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
sys.argv = [path] + args
loader = SourceFileLoader("nsight_run", path)
nsight_run = module_from_spec(spec_from_loader("nsight_run", loader))
loader.exec_module(nsight_run)
nsight_run.PIN_POLL_S, nsight_run.PIN_WAIT_S = float(poll), float(wait)
sys.exit(nsight_run.main(args))
"""


ENV_REF = "nvcr.io/nvidia/cuda:13"


class Help(unittest.TestCase):
    def test_help_prints_the_usage_and_the_exit_codes(self):
        out = subprocess.run([sys.executable, str(NSIGHT_RUN), "--help"], capture_output=True,
                             text=True, timeout=60).stdout
        self.assertIn("nsight-run pin   [--kind KIND] GPU", out)
        self.assertIn("Exit status:", out)
        self.assertIn("2 usage", out)


class NsightRunCase(unittest.TestCase):
    """A session clone with its environment published, and an installed substrate kind helper."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = self.base = Path(self._tmp.name).resolve()  # macOS: /var -> /private/var
        self.clone = base / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "-q")
        (self.clone / ".gitignore").write_text("build/\n")
        (self.clone / "src").mkdir()
        (self.clone / "src" / "k.cu").write_text("kernel\n")
        (self.clone / "gate.sh").write_text('ls -R > "$NSIGHT_OUT/listing.txt"; pwd > "$NSIGHT_OUT/where"\n')
        git(self.clone, "add", ".")
        git(self.clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        (self.clone / "build").mkdir()
        (self.clone / "build" / "big.o").write_text("ignored\n")
        (self.clone / ".nsight").mkdir()
        self.pin()
        self.publish()
        self.env = dict(os.environ)
        self.pin_poll_s, self.pin_wait_s = 0.05, 90

    def pin(self, kind=None, gpu=None):
        """Write session.yaml with the environment, pinning the substrate when kind is given."""
        text = "schema: 1\nenvironment: env:1\n"
        if kind:
            text += "substrate:\n  kind: %s\n" % kind + ("  gpu: %s\n" % gpu if gpu else "")
        (self.clone / ".nsight" / "session.yaml").write_text(text)

    def publish(self, reference=ENV_REF):
        """Write .nsight/environment.json as the host records the environment."""
        env = {"reference": reference, "tools": "tools-1"}
        (self.clone / ".nsight" / "environment.json").write_text(json.dumps(env))

    def run_(self, *args, timeout=60, cwd=None):
        proc = subprocess.run([sys.executable, "-P", "-c", PATCHED_NSIGHT_RUN, str(NSIGHT_RUN),
                               str(self.pin_poll_s), str(self.pin_wait_s), *args],
                              cwd=cwd or self.clone,
                              env=self.env, capture_output=True, timeout=timeout)
        out = proc.stdout.decode()
        return proc.returncode, (json.loads(out) if out.strip() else None), proc.stderr.decode()

    def installed_kind(self, kind="demo"):
        """An installed integration with a substrate of this kind and no broker running: nsight-run
        makes its client from the descriptor, and reaches for its socket."""
        d = self.base / "integrations" / kind
        d.mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(
            'name = "%s"\ndescription = "x"\n[broker]\n'
            'state = "%s/sessions"\n[substrate]\nkind = "%s"\n' % (kind, kind, kind))
        self.env["NSIGHT_INTEGRATIONS"] = str(self.base / "integrations")

    def host_json(self, **meta):
        (self.clone / ".nsight" / "host.json").write_text(json.dumps(meta))


class FakeRun(NsightRunCase):
    """`nsight-run` with kind fake: a client of the session's host broker, a FakeBroker already
    pinned to gb10."""

    def setUp(self):
        super().setUp()
        self.env["NSIGHT_INTEGRATIONS"] = str(fake_substrate.install(self.base))
        self.pin("fake", "gb10")
        # The clone's host record: nsight-run takes the session's name from it.
        self.host_json(name="s1")
        self.tools = self.base / "tools"
        (self.tools / "bin").mkdir(parents=True)
        self.substrate = fake_substrate.FakeSubstrate(self.base, self.clone)
        self.addCleanup(self.substrate.close)
        self.broker = self.substrate.broker
        self.substrate.fake.tools_bin = str(self.tools / "bin")
        self.requests = self.substrate.requests
        self.requests.clear()
        self.sock, self.server = self.substrate.sock, self.substrate.server

    def unpin(self, **options):
        """Forget the broker's pin, so the next pin prepares again."""
        (self.broker.state_dir / "pin.json").unlink(missing_ok=True)
        for name, value in options.items():
            setattr(self.substrate.fake, name, value)

    def jobs_run(self):
        """The job requests the broker took."""
        return self.substrate.jobs_run()

    def cache(self):
        return self.substrate.cache()

    # -- describe and pin -----------------------------------------------------------------

    def test_describe_reports_the_brokers_offer(self):
        rc, offer, stderr = self.run_("describe", "--kind", "fake")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((offer["kind"], offer["session"], offer["max_time_min"]),
                         ("fake", "s1", 60))
        self.assertEqual(offer["gpus"], ["gb10"])
        self.assertEqual(offer["pinned"]["state"], "pinned")
        self.assertEqual(offer["pinned"]["image"], IMAGE)
        rc, again, _ = self.run_("describe")  # the session's kind
        self.assertEqual((rc, again["kind"]), (0, "fake"))

    def test_without_a_broker_every_request_says_why(self):
        self.sock.unlink()
        for args in (["describe", "--kind", "fake"], ["describe"], ["run", "--", "true"],
                     ["wait", "j0001"], ["pin", "--kind", "fake", "gb10"]):
            with self.subTest(args):
                rc, out, stderr = self.run_(*args)
                self.assertEqual((rc, out), (79, None), stderr)
                self.assertIn("no fake broker for this session", stderr)
                self.assertIn("fake is not available on this host, or the broker is not running",
                              stderr)
                self.assertIn("the broker's log, $NSIGHT_HOME/fake/sessions/s1/broker.log", stderr)

    def test_pin_waits_while_the_image_is_prepared_then_records_it(self):
        self.unpin(prepare_s=0.5)
        self.pin()
        rc, out, stderr = self.run_("pin", "--kind", "fake", "GB10")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((out["state"], out["gpu"], out["image"]), ("pinned", "gb10", IMAGE))
        self.assertEqual(out["pin"], "recorded in .nsight/session.yaml")
        self.assertIn("nsight-run: the job environment is being prepared for fake (fetched and "
                      "probed); waiting...", stderr)
        self.assertEqual(stderr.count("being prepared"), 1, stderr)  # said once
        config = (self.clone / ".nsight" / "session.yaml").read_text()
        self.assertIn("kind: fake", config)
        self.assertIn("gpu: gb10", config)
        self.assertNotIn("image", config)
        pins = [r for r in self.requests if r.get("op") == "pin"]
        self.assertGreater(len(pins), 1)
        self.assertEqual(pins[0], {"op": "pin", "gpu": "gb10"})
        # After the baseline the substrate is frozen: the same pin passes, another is the
        # operator's to record.
        (self.clone / ".nsight" / "events.jsonl").write_text(
            json.dumps({"id": "00000000", "ts": "2026-01-01T00:00:00Z", "role": "seed",
                        "outcome": {}, "summary": []}) + "\n")
        rc, out, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual(rc, 0, stderr)
        rc, out, stderr = self.run_("pin", "--kind", "fake", "gb11")
        self.assertEqual((rc, out), (79, None))
        self.assertIn("nsight session config s1 set substrate fake:gb11", stderr)

    def test_a_pin_still_preparing_says_to_run_it_again(self):
        self.unpin(prepare_s=1.5)
        self.pin()
        self.pin_wait_s = 0.3
        rc, out, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual((rc, out), (78, None), stderr)
        self.assertIn("still being prepared", stderr)
        self.assertIn("run the same command again", stderr)
        self.assertIn("nsight-run pin --kind fake gb10", stderr)
        self.assertNotIn("substrate", (self.clone / ".nsight" / "session.yaml").read_text())
        self.pin_wait_s = 30
        rc, out, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual((rc, out["state"]), (0, "pinned"), stderr)
        self.assertIn("kind: fake", (self.clone / ".nsight" / "session.yaml").read_text())

    def test_pin_failures_are_the_brokers(self):
        self.unpin()
        rc, _, stderr = self.run_("pin", "--kind", "fake", "a100")
        self.assertEqual(rc, 79)
        self.assertIn("gpu 'a100' is not offered here; choose from gb10", stderr)
        self.unpin(pin_error="cannot prepare the environment: unauthorized")
        rc, _, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual(rc, 79)
        self.assertIn("cannot prepare the environment: unauthorized", stderr)

    def test_a_pin_needs_only_the_sessions_environment(self):
        # No environment in the clone's environment.json: the session config's decides.
        (self.clone / ".nsight" / "environment.json").unlink()
        rc, out, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual((rc, out["image"]), (0, IMAGE), stderr)
        (self.clone / ".nsight" / "session.yaml").write_text("schema: 1\n")
        rc, _, stderr = self.run_("pin", "--kind", "fake", "gb10")
        self.assertEqual(rc, 79)
        self.assertIn("set environment <image>", stderr)

    # -- jobs -------------------------------------------------------------------------

    def commit(self, rel, text, message="edit"):
        path = self.clone / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(self.clone, "add", rel)
        git(self.clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)
        return subprocess.run(["git", "-C", str(self.clone), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()

    def config(self, build=None, gate=None, bench=None):
        text = "schema: 1\nenvironment: env:1\nsubstrate:\n  kind: fake\n  gpu: gb10\n"
        commands = [(k, v) for k, v in (("build", build), ("gate", gate), ("bench", bench)) if v]
        if commands:
            text += "commands:\n" + "".join("  %s: %s\n" % kv for kv in commands)
        (self.clone / ".nsight" / "session.yaml").write_text(text)

    def test_run_returns_the_summary_and_its_results(self):
        rc, summary, stderr = self.run_("run", "--", "bash", "gate.sh")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((summary["id"], summary["outcome"], summary["exit_code"]),
                         ("j0001", "ok", 0))
        self.assertIn("out/listing.txt", summary["files"])
        (side,) = summary["sides"]
        self.assertEqual(side["side"], "tree")
        self.assertNotIn("build", side)  # the session has no build command
        (run,) = side["runs"]
        self.assertEqual((run["round"], run["exit_code"]), (1, 0))
        self.assertTrue((self.clone / run["log"]).exists())
        self.assertEqual(summary["job"]["image"], IMAGE)
        listing = (self.clone / "out" / "listing.txt").read_text()
        self.assertIn("k.cu", listing)
        self.assertNotIn("big.o", listing)
        self.assertNotIn("session.yaml", listing)
        (submit,) = self.jobs_run()
        self.assertEqual(submit, {"op": "submit", "trees": [{}], "build": None,
                                  "run": {"argv": ["bash", "gate.sh"]}, "rounds": 1,
                                  "out": "out"})

    def test_exit_code_is_the_commands(self):
        rc, summary, _ = self.run_("run", "--", "bash", "-c", "seq 1 30; exit 3")
        self.assertEqual((rc, summary["outcome"]), (3, "code_failure"))
        self.assertEqual(summary["failed"], {"side": "tree", "phase": "run", "round": 1})
        self.assertEqual(summary["sides"][0]["runs"][0]["tail"], [str(i) for i in range(26, 31)])
        self.assertIn("Side tree exited 3 in round 1", summary["next"])

    def test_a_failed_job_with_omitted_results_keeps_the_failure_advice(self):
        self.substrate.fake.max_out = 20000
        rc, summary, stderr = self.run_("run", "--", "bash", "-c",
                                        'head -c 50000 /dev/zero > "$NSIGHT_OUT/big"; exit 3')
        self.assertEqual(rc, 3, stderr)
        self.assertEqual(summary["omitted"], [{"path": "out/big", "bytes": 50000}])
        self.assertTrue(summary["next"].startswith("Side tree exited 3 in round 1"),
                        summary["next"])
        self.assertIn("omitted lists them", summary["next"])

    def test_what_a_command_writes_in_its_tree_stays_in_the_job(self):
        rc, summary, stderr = self.run_("run", "--", "bash", "-c",
                                        'echo x > in-tree; echo y > "$NSIGHT_OUT/kept"')
        self.assertEqual(rc, 0, stderr)
        self.assertFalse((self.clone / "in-tree").exists())
        self.assertEqual((self.clone / "out" / "kept").read_text(), "y\n")

    def test_a_command_sees_the_substrates_facts_and_none_of_the_internals(self):
        rc, _, stderr = self.run_("run", "--", "bash", "-c", 'env > "$NSIGHT_OUT/env"')
        self.assertEqual(rc, 0, stderr)
        env = (self.clone / "out" / "env").read_text()
        for line in ("NSIGHT_JOB_CPUS=4", "NSIGHT_CUDA_ARCH=90", "NSIGHT_CPU_ARCH=x86-64-v3"):
            self.assertIn(line, env)
        for name in ("NSIGHT_BUILD_SRC", "NSIGHT_BUILD_DIR", "NSIGHT_COMMIT", "NSIGHT_ROUND", "NSIGHT_LABEL",
                     "NSIGHT_CACHE"):
            self.assertNotIn(name + "=", env)

    def test_workspace_is_the_jobs_only_tree(self):
        scratch = self.clone / "scratch"
        scratch.mkdir()
        (scratch / "only-here").write_text("x")
        rc, summary, stderr = self.run_("run", "--workspace", "scratch", "--",
                                        "bash", "-c", 'ls > "$NSIGHT_OUT/ls"')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((self.clone / "out" / "ls").read_text(), "only-here\n")
        self.assertEqual(self.jobs_run()[0]["trees"], [{"workspace": "scratch"}])

    def test_an_artifact_directory_takes_a_jobs_results_and_is_a_workspace(self):
        art = self.clone / ".nsight" / "artifacts" / "0005-verify"
        (art / "w").mkdir(parents=True)
        (art / "w" / "only-here").write_text("x")
        rc, summary, stderr = self.run_("run", "--workspace", ".nsight/artifacts/0005-verify/w",
                                        "--out", ".nsight/artifacts/0005-verify/res", "--",
                                        "bash", "-c", 'ls > "$NSIGHT_OUT/ls"')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual((art / "res" / "ls").read_text(), "only-here\n")
        rc, _, stderr = self.run_("run", "--workspace", ".nsight/context", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("but for an artifact directory", stderr)

    def test_every_path_flag_is_read_from_the_cwd(self):
        (self.clone / "src" / "build").mkdir()
        (self.clone / "src" / "build" / "x.o").write_text("ignored\n")
        rc, summary, stderr = self.run_("run", "--input", "build", "--out", "res", "--",
                                        "bash", "-c", 'ls -R > "$NSIGHT_OUT/ls"',
                                        cwd=self.clone / "src")
        self.assertEqual(rc, 0, stderr)
        (request,) = self.jobs_run()
        self.assertEqual((request["inputs"], request["out"]), (["src/build"], "src/res"))
        self.assertIn("x.o", (self.clone / "src" / "res" / "ls").read_text())
        rc, _, stderr = self.run_("run", "--workspace", ".", "--out", "res", "--", "true",
                                  cwd=self.clone / "src")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.jobs_run()[1]["trees"], [{"workspace": "src"}])

    def test_input_adds_ignored_paths(self):
        rc, _, stderr = self.run_("run", "--input", "build", "--", "bash", "gate.sh")
        self.assertEqual(rc, 0, stderr)
        self.assertIn("big.o", (self.clone / "out" / "listing.txt").read_text())

    # -- builds ----------------------------------------------------------------------

    def test_a_tree_is_built_once(self):
        self.config(build="echo compiled >&2; touch product", gate="test -f product")
        rc, summary, stderr = self.run_("gate")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["sides"][0]["build"]["state"], "built")
        self.assertIn("build:  echo compiled >&2; touch product   (commands.build)", stderr)
        rc, summary, stderr = self.run_("gate")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["sides"][0]["build"], {"state": "kept"})
        rc, summary, stderr = self.run_("build")
        self.assertEqual((rc, summary["sides"][0]["build"]), (0, {"state": "kept"}), stderr)
        self.assertNotIn("runs", summary["sides"][0])
        (self.clone / "src" / "k.cu").write_text("edited\n")
        rc, summary, stderr = self.run_("build")
        self.assertEqual((rc, summary["sides"][0]["build"]["state"]), (0, "built"), stderr)

    def test_a_commit_and_the_working_tree_it_came_from_share_a_build(self):
        self.config(build="touch product", gate="test -f product")
        rc, _, stderr = self.run_("gate")
        self.assertEqual(rc, 0, stderr)
        rc, summary, stderr = self.run_("gate", "--commit", "HEAD")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(summary["sides"][0]["build"], {"state": "kept"})

    def test_a_failed_build_fails_the_job_and_runs_nothing(self):
        self.config(build="echo broken >&2; exit 2", gate="touch $NSIGHT_OUT/ran")
        rc, summary, _ = self.run_("gate")
        self.assertEqual((rc, summary["outcome"]), (2, "code_failure"))
        self.assertEqual(summary["failed"], {"side": "tree", "phase": "build"})
        build = summary["sides"][0]["build"]
        self.assertEqual((build["state"], build["tail"]), ("failed", ["broken"]))
        self.assertNotIn("runs", summary["sides"][0])
        self.assertFalse((self.clone / "out" / "ran").exists())
        self.assertIn("The build of side tree failed", summary["next"])
        rc, summary, _ = self.run_("gate")
        self.assertEqual(summary["sides"][0]["build"]["state"], "failed")  # never kept

    def test_gate_and_bench_need_their_commands(self):
        self.config(gate="exit 0")
        rc, _, stderr = self.run_("bench")
        self.assertEqual(rc, 79)
        self.assertIn("no commands.bench", stderr)
        rc, _, stderr = self.run_("build")
        self.assertEqual(rc, 79)
        self.assertIn("no commands.build", stderr)
        self.config(build="none", gate="exit 1")
        rc, summary, _ = self.run_("gate")
        self.assertEqual((rc, summary["failed"]["phase"]), (1, "run"))
        self.assertEqual(self.jobs_run()[-1]["build"], None)

    # -- the job's time limit ----------------------------------------------------------

    def test_time_min_is_sent_in_the_request(self):
        self.config(gate="exit 0", bench="exit 0")
        rc, _, stderr = self.run_("run", "--time-min", "5", "--", "true")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.jobs_run()[-1], {
            "op": "submit", "trees": [{}], "build": None, "run": {"argv": ["true"]},
            "rounds": 1, "out": "out", "time_min": 5})
        for verb in ("gate", "bench"):
            with self.subTest(verb=verb):
                rc, _, stderr = self.run_(verb, "--time-min", "7")
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(self.jobs_run()[-1]["time_min"], 7)

    def test_no_time_min_leaves_the_request_unchanged(self):
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.jobs_run()[-1], {
            "op": "submit", "trees": [{}], "build": None, "run": {"argv": ["true"]},
            "rounds": 1, "out": "out"})

    def test_time_min_rejects_zero_negative_and_text(self):
        for value in ("0", "-3", "ten", "1.5"):
            with self.subTest(value=value):
                rc, out, stderr = self.run_("run", "--time-min", value, "--", "true")
                self.assertEqual((rc, out), (2, None))
                self.assertIn("--time-min: a positive whole number of minutes: %r" % value,
                              stderr)
        self.assertEqual(self.jobs_run(), [])

    def test_build_does_not_take_time_min(self):
        self.config(build="true")
        rc, out, stderr = self.run_("build", "--time-min", "5")
        self.assertEqual((rc, out), (2, None))
        self.assertIn("unrecognized arguments: --time-min", stderr)
        self.assertEqual(self.jobs_run(), [])

    # -- several commits ---------------------------------------------------------------

    def test_gate_runs_a_commit_for_several_rounds_on_one_build(self):
        head = self.commit("v", "1\n")
        self.config(build="cp v built", gate='cat built >> "$NSIGHT_OUT/seen"')
        rc, summary, stderr = self.run_("gate", "--commit", head, "--rounds", "3")
        self.assertEqual(rc, 0, stderr)
        (side,) = summary["sides"]
        self.assertEqual([r["round"] for r in side["runs"]], [1, 2, 3])
        self.assertEqual(self.jobs_run()[-1]["rounds"], 3)

    def test_bench_compares_commits_side_by_side_in_alternating_rounds(self):
        first = self.commit("v", "1\n")
        second = self.commit("v", "2\n")
        self.config(build="cp v built", bench='cat built >> "$NSIGHT_OUT/seen"')
        rc, summary, stderr = self.run_("bench", "--commit", first, "--commit", "HEAD",
                                        "--rounds", "3")
        self.assertEqual(rc, 0, stderr)
        sides = [s["side"] for s in summary["sides"]]
        self.assertEqual(sides, [first[:12], second[:12]])
        self.assertEqual([s["commit"] for s in summary["sides"]], [first, second])
        for side in summary["sides"]:
            self.assertEqual([r["round"] for r in side["runs"]], [1, 2, 3])
        for side, value in ((first[:12], "1"), (second[:12], "2")):
            for r in (1, 2, 3):
                self.assertEqual((self.clone / "out" / side / ("r%d" % r) / "seen")
                                 .read_text().strip(), value)
        runs = json.loads((self.clone / "out" / "runs.json").read_text())
        self.assertEqual(len(runs), 6)
        self.assertEqual(self.jobs_run()[0]["trees"], [{"commit": first}, {"commit": second}])

    def test_the_same_commit_twice_is_two_sides(self):
        self.config(bench="exit 0")
        rc, summary, stderr = self.run_("bench", "--commit", "HEAD", "--commit", "HEAD")
        self.assertEqual(rc, 0, stderr)
        head = summary["sides"][0]["commit"][:12]
        self.assertEqual([s["side"] for s in summary["sides"]], [head, head + "#2"])

    def test_a_gate_across_commits_reports_each_side_and_fails_when_one_does(self):
        good = self.commit("ok", "1\n")
        self.commit("ok", "0\n")
        self.config(gate='test "$(cat ok)" = 1')
        rc, summary, _ = self.run_("gate", "--commit", good, "--commit", "HEAD")
        self.assertEqual((rc, summary["outcome"]), (1, "code_failure"))
        self.assertEqual([s["runs"][0]["exit_code"] for s in summary["sides"]], [0, 1])
        self.assertEqual(summary["failed"]["side"], summary["sides"][1]["side"])

    # -- waiting and failures ----------------------------------------------------------

    def test_nsight_run_exits_80_and_prints_the_cap_message(self):
        from nsightbrokers import budget
        self.broker.budget = budget.Budget(self.broker.state_dir, lambda: 1.0)
        self.broker.budget.charge(1.25)
        rc, out, stderr = self.run_("run", "--", "true")
        self.assertEqual((rc, out), (80, None), stderr)
        self.assertIn("nsight-run: the substrate's cost budget is reached: $1.25 of $1.00 spent. Do "
                      "not run this again unless the operator raises the budget.", stderr)
        self.assertIn("The substrate's cost budget is reached: stop and tell the operator. Do not "
                      "run this again unless the operator raises the budget.", stderr)
        self.assertEqual(self.broker.jobs, {})

    def test_no_wait_then_wait(self):
        go = self.base / "go"  # the job runs until the test creates it
        rc, out, _ = self.run_("run", "--no-wait", "--", "bash", "-c",
                               'until [ -e "$0" ]; do sleep 0.05; done', str(go))
        self.assertEqual((rc, out), (0, {"id": "j0001"}))
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("job j0001 is still in progress", stderr)
        rc, summary, _ = self.run_("wait", "j0001", "--wait-max", "0")
        self.assertEqual((rc, summary["state"]), (78, "in_progress"))
        self.assertEqual(summary["next"],
                         "nsight-run wait j0001 --wait-max 540, as a Bash call with timeout 600000")
        go.touch()
        rc, summary, _ = self.run_("wait", "j0001")
        self.assertEqual((rc, summary["outcome"]), (0, "ok"))
        rc, _, stderr = self.run_("wait", "j0042")
        self.assertEqual(rc, 79)
        self.assertIn("no job 'j0042'", stderr)

    def test_a_job_that_never_starts_says_why(self):
        self.substrate.fake.start_error = "cannot start the job: no room on the host"
        rc, summary, _ = self.run_("run", "--", "true")
        self.assertEqual((rc, summary["outcome"]), (75, "infra_failure"))
        self.assertIn("cannot start the job", summary["reason"])
        self.assertIn("Your command never ran", summary["next"])

    def test_a_job_stopped_at_the_time_limit_says_so(self):
        self.substrate.fake.time_limit_s = 1
        rc, summary, _ = self.run_("run", "--", "sleep", "30")
        self.assertEqual((rc, summary["outcome"]), (75, "infra_failure"))
        self.assertIn("the job reached its time limit", summary["reason"])
        self.assertIn("stopped at this substrate's time limit", summary["next"])

    def test_a_command_the_runtime_stops_before_the_time_limit_returns_its_logs(self):
        self.substrate.fake.time_limit_s = 120  # the runtime stops the command at 90 s
        clock = self.base / "clock"
        fake_clock(self.tools / "bin", clock)
        with mock.patch.dict(os.environ, FAKE_CLOCK=str(clock)):
            rc, summary, _ = self.run_("run", "--", "bash", "-c",
                                       'echo started; echo 9000 > "$FAKE_CLOCK"')
        self.assertEqual((rc, summary["outcome"], summary["cause"]),
                         (75, "infra_failure", "time_limit"))
        self.assertIn("the job's run phase reached its time limit of 2 min", summary["reason"])
        self.assertIn("stopped at this substrate's time limit", summary["next"])
        run = summary["sides"][0]["runs"][0]
        self.assertEqual((run["exit_code"], run["tail"]), (124, ["started"]))
        self.assertIn(run["log"], summary["files"])
        self.assertEqual((self.clone / run["log"]).read_text(), "started\n")
        self.assertEqual((self.base / "clock.calls").read_text().split(), ["90"])

    def test_a_job_stopped_at_a_disk_limit_says_it_ran(self):
        self.substrate.fake.scratch_cap = 100_000
        rc, summary, _ = self.run_("run", "--", "bash", "-c",
                                   'head -c 1000000 /dev/zero > "$NSIGHT_OUT/big"; sleep 30')
        self.assertEqual((rc, summary["outcome"]), (75, "infra_failure"))
        self.assertIn("100000 bytes", summary["reason"])
        self.assertIn("Your command ran and was stopped at a limit", summary["next"])

    def test_refusals(self):
        for args, said in ((["--out", "src"], "holds files git tracks"),
                           (["--out", ".nsight/x"], "but for an artifact directory"),
                           (["--out", ".nsight/artifacts"], "but for an artifact directory"),
                           (["--out", "../x"], "--out must be a directory"),
                           (["--out", "/tmp/elsewhere"], "--out must be a directory"),
                           (["--workspace", "missing"], "workspace"),
                           (["--workspace", "src", "--input", "gate.sh"], "does not combine"),
                           (["--commit", "HEAD", "--workspace", "src"], "two ways"),
                           (["--commit", "no-such-ref"], "names no commit"),
                           (["--commit", "HEAD", "--input", "gate.sh"], "does not combine")):
            with self.subTest(args):
                rc, _, stderr = self.run_("run", *args, "--", "true")
                self.assertEqual(rc, 79, stderr)
                self.assertIn(said, stderr)
        for args in (["bench", "--rounds", "0"], ["bench", "--wait-max", "-1"],
                     ["wait", "j0001", "--wait-max", "-1"]):
            with self.subTest(args):
                rc, _, stderr = self.run_(*args)
                self.assertEqual(rc, 2, stderr)  # usage, as argparse says it
        self.assertEqual(self.broker.jobs, {})  # no job was taken

    def test_a_git_failure_is_reported_as_itself_not_as_a_missing_commit(self):
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        real = subprocess.run(["sh", "-c", "command -v git"], capture_output=True,
                              text=True).stdout.strip()
        (bin_dir / "git").write_text(
            '#!/bin/sh\ncase " $* " in *" rev-parse --verify "*) '
            'echo "fatal: unable to read the object store" >&2; exit 128 ;; esac\n'
            'exec %s "$@"\n' % real)
        (bin_dir / "git").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (bin_dir, self.env["PATH"])
        rc, _, stderr = self.run_("run", "--commit", "HEAD", "--", "true")
        self.assertEqual(rc, 79, stderr)
        self.assertIn("git rev-parse failed (exit 128): fatal: unable to read the object store",
                      stderr)
        self.assertNotIn("names no commit", stderr)

    def test_a_broker_that_stops_says_the_result_is_kept(self):
        rc, submitted, stderr = self.run_("run", "--no-wait", "--", "sleep", "30")
        self.assertEqual(rc, 0, stderr)
        # The broker goes; its socket file stays behind, and nothing answers on it.
        self.substrate.stop()
        self.assertTrue(self.sock.exists())
        for args in (["wait", submitted["id"]], ["describe"]):
            with self.subTest(args):
                rc, out, stderr = self.run_(*args)
                self.assertEqual((rc, out), (79, None), stderr)
                self.assertIn("the session's fake broker is not answering (it may have "
                              "stopped)", stderr)
                self.assertIn("the broker's log, $NSIGHT_HOME/fake/sessions/s1/broker.log", stderr)
                self.assertNotIn("unreadable", stderr)
        _, _, stderr = self.run_("wait", submitted["id"])
        self.assertIn("once it runs again, `nsight-run wait %s` reports it" % submitted["id"], stderr)
        self.assertIn("finishes an unfinished job as an infrastructure failure", stderr)
        _, _, stderr = self.run_("describe")
        self.assertNotIn("nsight-run wait", stderr)  # no job to wait on

    def test_wait_asks_the_kinds_broker(self):
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 0, stderr)
        rc, summary, stderr = self.run_("wait", "j0001")
        self.assertEqual((rc, summary["outcome"]), (0, "ok"), stderr)
        # Another kind: its own broker's socket, never the fake's.
        self.installed_kind()
        self.pin("demo", "h100")
        rc, _, stderr = self.run_("wait", "j0001")
        self.assertEqual(rc, 79)
        self.assertIn("no demo broker for this session", stderr)
        self.assertNotIn("fake broker", stderr)
        rc, _, stderr = self.run_("describe", "--kind", "demo")
        self.assertEqual(rc, 79)
        self.assertIn("no demo broker for this session", stderr)

    def test_substrate_dispatch(self):
        self.pin()
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("no substrate is pinned", stderr)
        # pin and describe take the kind with --kind, and say so with the installed kinds.
        for args in (["pin", "h100"], ["describe"]):
            with self.subTest(args):
                rc, _, stderr = self.run_(*args)
                self.assertEqual(rc, 79)
                self.assertRegex(stderr, r"no substrate is pinned for this session; pass "
                                         r"--kind \(one of: [^)]*\bfake\b")
        self.pin("cloud")
        rc, _, stderr = self.run_("run", "--", "true")
        self.assertEqual(rc, 79)
        self.assertIn("session config is unreadable", stderr)
        self.pin()
        self.installed_kind()
        rc, _, stderr = self.run_("describe", "--kind", "demo")
        self.assertEqual(rc, 79)
        self.assertIn("no demo broker for this session", stderr)
        rc, _, stderr = self.run_("describe", "--kind", "elsewhere")
        self.assertEqual(rc, 2)  # argparse: not one of the installed kinds
        rc, offer, _ = self.run_("describe", "--kind", "fake")
        self.assertEqual((rc, offer["kind"]), (0, "fake"))



if __name__ == "__main__":
    unittest.main()
