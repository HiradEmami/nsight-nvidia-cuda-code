#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the cost hold: while an essential meter's spend reaches the operator's cap,
nsight-frontier opens with a COST BUDGET REACHED banner (cost_banner) and the rest of its output is
what it is with no cap; the fold and the ledger never hold the cost state.

The caps come from the host record (host_limits) and the spend from the brokers' readings
(meter_readings); over_cap decides, at print time.
"""
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from tests.helpers import event

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "agent" / "hooks"
sys.path.insert(0, str(HOOKS))
import _nsight_fold as F  # noqa: E402
import _nsight_limits as LM  # noqa: E402

_COMMITTED = {"outcome": "committed", "commit": "abc123"}
_VERIFIED = {"verdict": "verified", "evidence_level": "mechanical",
             "claim": {"kind": "objective", "material": 10.0}}
_VERIFIED_BASELINE = {"verdict": "verified", "evidence_level": "mechanical",
                      "claim": {"kind": "baseline", "material": 0}}
PASS = {"verdict": "PASS"}
BANNER_TAIL = (". Do not dispatch subagents. Tell the operator in your reply and end your turn. "
               "The loop resumes when the operator raises the budget.")
BANNER_TAIL_NOTIFY = (". Do not dispatch subagents (nsight-notify is the only exception). Notify the "
                      "operator with nsight-notify, tell them in your reply, and end your turn. "
                      "The loop resumes when the operator raises the budget.")


def events_of(spec):
    """Events of (role, outcome[, top-level fields]) specs."""
    return [{"id": f"{i:08x}", "ts": "2026-12-04T00:00:00Z", "role": role, "outcome": out,
             "summary": [], **(top[0] if top else {})} for i, (role, out, *top) in enumerate(spec)]


def seed():
    return ("seed", {"config": {}})


def baseline():
    return [("propose", {"proposal": {"requires_confirmation": False, "intent": "baseline"}}),
            ("apply", _COMMITTED), ("verify", _VERIFIED_BASELINE), ("adversary", PASS)]


def proposal(intent="refactor", confirm=False):
    return ("propose", {"proposal": {"requires_confirmation": confirm, "intent": intent}})


def cycle(intent="refactor"):
    return [proposal(intent), ("apply", _COMMITTED), ("verify", _VERIFIED), ("adversary", PASS)]


def reading(meter="alpha", spent=0.0, essential=True, cap=None, as_of=1.0, **kw):
    return {"meter": meter, "essential": essential, "unit": "usd", "spent": spent,
            "cap": cap, "coverage": "complete", "as_of": as_of, **kw}


RUNNING = [seed(), *baseline(), *cycle()]          # a session owing its next proposal
CONFIRMING = [seed(), *baseline(), proposal(confirm=True)]   # a confirm_required is open


class OverCap(unittest.TestCase):
    """One rule: an essential meter is over when its spend reaches the host record's cap."""

    def over(self, caps, readings):
        return LM.over_cap({"cost_usd": caps}, readings)

    def test_over_at_exactly_the_cap(self):
        readings = {"alpha": reading("alpha", 5.0), "beta": reading("beta", 1.0)}
        self.assertEqual(self.over({"alpha": 5.0, "beta": 2.0}, readings),
                         [{"meter": "alpha", "spent": 5.0, "cap": 5.0, "coverage": "complete"}])

    def test_under_the_cap_is_not_over(self):
        self.assertEqual(self.over({"alpha": 5.0}, {"alpha": reading(spent=4.99)}), [])

    def test_cap_zero_is_over_at_once(self):
        self.assertEqual(self.over({"alpha": 0.0}, {"alpha": reading()}),
                         [{"meter": "alpha", "spent": 0.0, "cap": 0.0, "coverage": "complete"}])
        self.assertEqual(self.over({"alpha": 0.0}, {}), [])  # no reading yet: nothing to read

    def test_cap_comes_from_limits_not_the_reading(self):
        # The reading's own cap is frozen at its last charge; the host record's is the one.
        self.assertEqual(self.over({"alpha": 10.0}, {"alpha": reading(spent=6.0, cap=1.0)}), [])
        self.assertEqual(self.over({"alpha": 5.0}, {"alpha": reading(spent=6.0, cap=100.0)}),
                         [{"meter": "alpha", "spent": 6.0, "cap": 5.0, "coverage": "complete"}])
        # A reading with a cap of its own and no cap in the host record is not over.
        self.assertEqual(self.over({"beta": 1.0}, {"alpha": reading(spent=50.0, cap=1.0)}), [])
        self.assertEqual(LM.over_cap({}, {"alpha": reading(spent=50.0, cap=1.0)}), [])

    def test_an_old_as_of_still_counts(self):
        self.assertEqual(self.over({"alpha": 5.0}, {"alpha": reading(spent=6.0, as_of=0)}),
                         [{"meter": "alpha", "spent": 6.0, "cap": 5.0, "coverage": "complete"}])

    def test_optional_meter_is_never_over(self):
        self.assertEqual(self.over({"alpha": 1.0}, {"alpha": reading(spent=50.0,
                                                                     essential=False)}), [])

    def test_no_reading_is_not_over(self):
        self.assertEqual(self.over({"alpha": 1.0}, {}), [])
        self.assertEqual(self.over({"alpha": 1.0}, None), [])

    def test_a_reading_with_extra_keys_from_the_earlier_design_is_valid_and_they_are_ignored(
            self):
        # reserved and floor_usd were read once; whatever they hold, only spent counts.
        for extra in ({"reserved": 4.0, "floor_usd": 3.0}, {"reserved": "junk", "floor_usd": -1},
                      {"reserved": float("nan")}):
            with self.subTest(extra=extra):
                self.assertEqual(self.over({"alpha": 5.0}, {"alpha": reading(spent=2.0, **extra)}),
                                 [])
                self.assertEqual(self.over({"alpha": 5.0}, {"alpha": reading(spent=5.0, **extra)}),
                                 [{"meter": "alpha", "spent": 5.0, "cap": 5.0,
                                   "coverage": "complete"}])
        with tempfile.TemporaryDirectory() as tmp:
            meters = Path(tmp) / ".nsight" / "meters"
            meters.mkdir(parents=True)
            old = reading(spent=2.0, reserved=4.0, floor_usd=3.0)
            (meters / "alpha.json").write_text(json.dumps(old))
            self.assertEqual(LM.meter_readings(tmp), {"alpha": old})

    def test_garbage_is_never_over(self):
        for spent in (float("inf"), float("nan"), True, "9", None, -1):
            with self.subTest(spent=spent):
                self.assertEqual(self.over({"alpha": 1.0}, {"alpha": reading(spent=spent)}), [])
        for limits, readings in [
            (None, None), ({}, {}), ("junk", {"alpha": reading(spent=9)}),
            ({"cost_usd": "junk"}, {"alpha": reading(spent=9)}),
            ({"cost_usd": {"alpha": 1.0}}, "junk"),
            ({"cost_usd": {"alpha": 1.0}}, {"alpha": "junk"}),
            ({"cost_usd": {"alpha": True}}, {"alpha": reading(spent=9)}),
            ({"cost_usd": {"alpha": float("nan")}}, {"alpha": reading(spent=9)}),
            ({"cost_usd": {"alpha": 1.0}}, {"alpha": reading(spent=9, essential="yes")}),
            ({"cost_usd": {"alpha": 1.0}}, {"alpha": dict(reading(spent=9), meter="beta")}),
        ]:
            with self.subTest(limits=limits, readings=readings):
                self.assertEqual(LM.over_cap(limits, readings), [])

    def test_coverage_is_carried_and_never_moves_the_threshold(self):
        for coverage in ("complete", "partial", "assumed"):
            with self.subTest(coverage=coverage):
                r = dict(reading(spent=5.0), coverage=coverage)
                self.assertEqual(self.over({"alpha": 5.0}, {"alpha": r}),
                                 [{"meter": "alpha", "spent": 5.0, "cap": 5.0,
                                   "coverage": coverage}])
                self.assertEqual(self.over({"alpha": 5.01}, {"alpha": r}), [])
        # A reading with no coverage, or an unknown one, reads as complete.
        for r in ({k: v for k, v in reading(spent=5.0).items() if k != "coverage"},
                  dict(reading(spent=5.0), coverage="junk")):
            self.assertEqual(self.over({"alpha": 5.0}, {"alpha": r})[0]["coverage"], "complete")


class Session(unittest.TestCase):
    """A session clone on disk: the ledger, the host record and the meters' readings."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "clone"
        self.plain = Path(self._tmp.name) / "plain"     # the same session with no caps
        for root in (self.root, self.plain):
            (root / ".nsight" / "meters").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)

    def tearDown(self):
        self._tmp.cleanup()

    def session(self, spec, caps=None, readings=(), extra=()):
        evs = "".join(json.dumps(e) + "\n" for e in events_of(spec) + list(extra))
        for root in (self.root, self.plain):
            (root / ".nsight" / "events.jsonl").write_text(evs)
        self.set_caps(caps)
        for r in readings:
            (self.root / ".nsight" / "meters" / f"{r['meter']}.json").write_text(json.dumps(r))

    def set_caps(self, caps, notify=None):
        host = self.root / ".nsight" / "host.json"
        if caps is None:
            host.unlink(missing_ok=True)
        else:
            rec = {"limits": {"cost_usd": caps}}
            if notify is not None:
                rec["notify"] = notify
            host.write_text(json.dumps(rec))

    def hook(self, hook, *args, root=None, stdin="", expect=0):
        out = subprocess.run([str(HOOKS / hook), *args], cwd=root or self.root, input=stdin,
                             capture_output=True, text=True,
                             env=dict(os.environ, NSIGHT_BACKEND="claude"))
        self.assertEqual(out.returncode, expect, out.stderr)
        return out

    def frontier(self, root=None):
        return self.hook("nsight-frontier", root=root).stdout

    def fold(self, root):
        return F.fold_frontier(F.read_events(root))


class FoldIsCostBlind(Session):
    def test_the_fold_has_no_cost_inputs(self):
        self.assertEqual(list(inspect.signature(F.fold_frontier).parameters), ["events"])

    def test_a_fold_over_its_cap_is_the_fold_with_no_caps(self):
        for spec in (RUNNING, CONFIRMING, [seed(), *baseline(), proposal("advance"),
                                           ("apply", _COMMITTED)]):
            with self.subTest(spec=len(spec)):
                self.session(spec, {"alpha": 1.0, "beta": 0.0},
                             [reading("alpha", 9.0), reading("beta", 0.0)])
                self.assertTrue(LM.over_cap(LM.host_limits(self.root),
                                           LM.meter_readings(self.root)))
                over = self.fold(self.root)
                self.assertEqual(over, self.fold(self.plain))
                self.assertEqual(over, F.fold_frontier(events_of(spec)))
                self.assertNotIn("paused_open", over)

    def test_the_cycle_limit_still_comes_from_the_host_record(self):
        self.session([seed(), *baseline(), *cycle(), *cycle()])
        (self.root / ".nsight" / "host.json").write_text(json.dumps(
            {"limits": {"max_cycles": 2, "cost_usd": {"alpha": 1.0}}}))
        (self.root / ".nsight" / "meters" / "alpha.json").write_text(json.dumps(reading(spent=9.0)))
        folded = self.fold(self.root)
        self.assertEqual([o["type"] for o in folded["open"]], ["propose_required"])
        self.assertTrue(LM.cycle_banner(folded, self.root).startswith(
            "CYCLE LIMIT REACHED: 2 cycles started, limits.max_cycles is 2."))


class Banner(Session):
    def test_the_banner_is_the_first_line_when_over(self):
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=6.0)])
        out = self.frontier()
        first, rest = out.split("\n", 1)
        self.assertEqual(first, "COST BUDGET REACHED: alpha has spent $6.00 of its $5.00 budget"
                         + BANNER_TAIL)
        # Beneath it, byte for byte what the same session prints with no cap.
        self.assertEqual(rest, self.frontier(self.plain))

    def test_every_meter_over_is_named(self):
        self.session(RUNNING, {"alpha": 5.0, "beta": 7.0},
                     [reading("alpha", 5.75), reading("beta", 7)])
        self.assertEqual(self.frontier().split("\n", 1)[0],
                         "COST BUDGET REACHED: alpha has spent $5.75 of its $5.00 budget; "
                         "beta has spent $7.00 of its $7.00 budget" + BANNER_TAIL)

    def test_a_meter_whose_coverage_is_not_complete_is_marked_an_estimate(self):
        self.session(RUNNING, {"alpha": 5.0, "beta": 1.0},
                     [dict(reading("alpha", 6.0), coverage="partial"), reading("beta", 2.0)])
        self.assertEqual(self.frontier().split("\n", 1)[0],
                         "COST BUDGET REACHED: alpha has spent $6.00 of its $5.00 budget (estimate); "
                         "beta has spent $2.00 of its $1.00 budget" + BANNER_TAIL)

    def test_the_real_obligations_stand_beneath_the_banner(self):
        self.session(CONFIRMING, {"alpha": 1.0}, [reading(spent=2.0)])
        lines = self.frontier().splitlines()
        self.assertTrue(lines[0].startswith("COST BUDGET REACHED: "))
        self.assertTrue(lines[1].startswith("OPEN OBLIGATIONS"), lines[1])
        self.assertIn("[confirm_required]", "\n".join(lines[1:]))
        self.assertEqual(sum("COST BUDGET" in line for line in lines), 1)

    def test_under_the_cap_the_output_is_unchanged(self):
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=4.99)])
        self.assertEqual(self.frontier(), self.frontier(self.plain))
        self.assertNotIn("COST BUDGET", self.frontier())

    def test_a_raised_cap_removes_the_banner_at_once(self):
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=6.0)])
        self.assertTrue(self.frontier().startswith("COST BUDGET REACHED: "))
        self.set_caps({"alpha": 10.0})
        self.assertEqual(self.frontier(), self.frontier(self.plain))

    def test_an_optional_meter_never_prints_it(self):
        self.session(RUNNING, {"alpha": 1.0}, [reading(spent=50.0, essential=False)])
        self.assertEqual(self.frontier(), self.frontier(self.plain))

    def test_corrupt_inputs_print_no_banner(self):
        self.session(RUNNING, {"alpha": 1.0}, [reading(spent=50.0)])
        (self.root / ".nsight" / "host.json").write_text("{not json")
        self.assertEqual(self.frontier(), self.frontier(self.plain))
        self.set_caps({"alpha": 1.0})
        (self.root / ".nsight" / "meters" / "alpha.json").write_text("garbage")
        self.assertEqual(self.frontier(), self.frontier(self.plain))
        shutil.rmtree(self.root / ".nsight" / "meters")
        self.assertEqual(self.frontier(), self.frontier(self.plain))

    def notify_banner(self, notify, raw=None):
        """The banner of an over-cap session whose host record sets notify."""
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=6.0)])
        host = self.root / ".nsight" / "host.json"
        if raw is not None:
            host.write_text(raw)
        else:
            self.set_caps({"alpha": 5.0}, notify=notify)
        return LM.cost_banner(self.root)

    def test_the_banner_names_nsight_notify_only_when_email_is_set_up(self):
        banner = self.notify_banner(True)
        self.assertEqual(banner, "COST BUDGET REACHED: alpha has spent $6.00 of its $5.00 budget"
                         + BANNER_TAIL_NOTIFY)
        self.assertEqual(self.frontier().split("\n", 1)[0], banner)
        for notify in (False, "yes", 1, "true", None, [True]):
            with self.subTest(notify=notify):
                banner = self.notify_banner(notify)
                self.assertTrue(banner.startswith("COST BUDGET REACHED"), banner)
                self.assertNotIn("nsight-notify", banner)
                self.assertTrue(banner.endswith(BANNER_TAIL), banner)

    def test_no_integrations_or_a_bad_record_does_not_name_nsight_notify(self):
        for raw in ('{"limits": {"cost_usd": {"alpha": 5.0}}}',
                    '{"limits": {"cost_usd": {"alpha": 5.0}}, "integrations": []}'):
            with self.subTest(raw=raw):
                self.assertNotIn("nsight-notify", self.notify_banner(None, raw=raw))
        # A corrupt record has no cap either: no banner at all.
        self.assertEqual(self.notify_banner(None, raw="{not json"), "")

    def test_a_symlinked_host_record_does_not_name_nsight_notify(self):
        self.notify_banner(True)
        host = self.root / ".nsight" / "host.json"
        real = self.root / "real-host.json"
        real.write_text(host.read_text())
        host.unlink()
        host.symlink_to(real)
        self.assertFalse(LM.notify_enabled(self.root))

    def test_notify_enabled_is_true_only_for_a_real_true(self):
        host = self.root / ".nsight" / "host.json"
        self.assertFalse(LM.notify_enabled(self.root))            # no host record
        for rec, want in (({"notify": True}, True),
                          ({"notify": False}, False),
                          ({"notify": 1}, False),
                          ({"notify": "yes"}, False),
                          ({"integrations": {"notify": True}}, False),
                          ({"integrations": {}}, False), ({"integrations": 3}, False),
                          ([True], False)):
            with self.subTest(rec=rec):
                host.write_text(json.dumps(rec))
                self.assertIs(LM.notify_enabled(self.root), want)
        host.write_text("{not json")
        self.assertFalse(LM.notify_enabled(self.root))
        host.write_text(" " * (LM.HOST_RECORD_MAX + 1) + '{"notify": true}')
        self.assertFalse(LM.notify_enabled(self.root))
        self.assertFalse(LM.notify_enabled(Path(self._tmp.name) / "nowhere"))

    def test_the_refusal_follows_the_banner(self):
        payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": str(self.root),
                              "tool_name": "Agent",
                              "tool_input": {"subagent_type": "propose", "prompt": "go"}})
        for notify in (True, False):
            with self.subTest(notify=notify):
                banner = self.notify_banner(notify)
                out = self.hook("guard-cost-dispatch", stdin=payload).stdout
                reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertEqual(reason, f"Refused. {banner} Run nsight-frontier and tell the "
                                 "operator.")
                self.assertEqual("nsight-notify" in reason, notify)
                allowed = json.dumps({"hook_event_name": "PreToolUse", "cwd": str(self.root),
                                      "tool_name": "Agent",
                                      "tool_input": {"subagent_type": "nsight-notify"}})
                self.assertEqual(self.hook("guard-cost-dispatch", stdin=allowed).stdout, "")

    def test_the_helper_never_raises(self):
        self.assertEqual(LM.cost_banner(Path(self._tmp.name) / "nowhere"), "")
        with unittest.mock.patch.object(LM, "over_cap", side_effect=RuntimeError("boom")):
            self.assertEqual(LM.cost_banner(self.root), "")

    def test_one_helper_words_the_banner_and_the_refusal(self):
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=6.0)])
        banner = LM.cost_banner(self.root)
        self.assertEqual(self.frontier().split("\n", 1)[0], banner)
        payload = {"hook_event_name": "PreToolUse", "cwd": str(self.root), "tool_name": "Agent",
                   "tool_input": {"subagent_type": "propose", "prompt": "go"}}
        out = self.hook("guard-cost-dispatch", stdin=json.dumps(payload)).stdout
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(banner, reason)
        self.assertIn("alpha has spent $6.00 of its $5.00 budget", reason)
        self.assertTrue(reason.endswith("Run nsight-frontier and tell the operator."), reason)

    def test_post_compact_inject_carries_the_banner(self):
        self.session(RUNNING, {"alpha": 5.0}, [reading(spent=6.0)])
        out = subprocess.run([sys.executable, str(HOOKS / "post-compact-inject")], cwd=self.root,
                             input="{}", capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        ctx = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(LM.cost_banner(self.root), ctx)
        self.assertLess(ctx.index("COST BUDGET REACHED"), ctx.index("OPEN OBLIGATIONS"))
        self.assertIn("[propose_required]", ctx)
        self.assertNotIn("nsight-notify", ctx)
        self.set_caps({"alpha": 5.0}, notify=True)
        out = subprocess.run([sys.executable, str(HOOKS / "post-compact-inject")], cwd=self.root,
                             input="{}", capture_output=True, text=True)
        ctx = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("COST BUDGET REACHED: alpha has spent $6.00 of its $5.00 budget"
                      + BANNER_TAIL_NOTIFY, ctx)
        self.set_caps({"alpha": 10.0})
        out = subprocess.run([sys.executable, str(HOOKS / "post-compact-inject")], cwd=self.root,
                             input="{}", capture_output=True, text=True)
        self.assertIn("[propose_required]", out.stdout)
        self.assertNotIn("COST BUDGET", out.stdout)


class WritersWhileOver(Session):
    """With a meter over, the orchestrator's tools behave as in a session with no caps, except
    that stop-orchestrator lets the turn end with the obligations open."""

    def stop(self, root, active=False):
        payload = {"hook_event_name": "Stop"}
        if active:
            payload["stop_hook_active"] = True
        return self.hook("stop-orchestrator", root=root, stdin=json.dumps(payload)).stdout

    def test_stop_orchestrator_lets_the_session_wait_for_the_operator(self):
        # Over a cap the turn ends with the obligations open; with no caps the same frontier
        # holds the turn.
        for spec in (RUNNING, CONFIRMING):
            with self.subTest(spec=len(spec)):
                self.session(spec, {"alpha": 1.0}, [reading(spent=2.0)])
                for active in (False, True):
                    self.assertEqual(self.stop(self.root, active), "")
                self.assertIn("[" + F.fold_frontier(events_of(spec))["open"][0]["type"] + "]",
                              json.loads(self.stop(self.plain))["reason"])
                self.assertEqual([o["type"] for o in self.fold(self.root)["open"]],
                                 [o["type"] for o in self.fold(self.plain)["open"]])
        # Raising the cap holds the turn again.
        self.set_caps({"alpha": 10.0})
        self.assertEqual(self.stop(self.root), self.stop(self.plain))

    def test_under_codex_a_running_role_still_holds_the_turn_over_a_cap(self):
        dispatch = event("dispatch", {"of": "propose"}, agent_id="a7")
        self.session(RUNNING, {"alpha": 1.0}, [reading(spent=2.0)], extra=[dispatch])
        out = subprocess.run([str(HOOKS / "stop-orchestrator")], cwd=self.root,
                             input=json.dumps({"hook_event_name": "Stop"}), capture_output=True,
                             text=True, check=True, env=dict(os.environ, NSIGHT_BACKEND="codex"))
        self.assertIn("propose (agent a7)", json.loads(out.stdout)["reason"])

    def test_a_confirm_is_recorded_as_with_no_caps(self):
        self.session(CONFIRMING, {"alpha": 1.0}, [reading(spent=2.0)])
        for root in (self.root, self.plain):
            self.hook("nsight-emit-event", "confirm", "--opens", "apply_required", root=root)
        for root in (self.root, self.plain):
            self.assertEqual([(o["type"], o["state"]) for o in self.fold(root)["open"]],
                             [("apply_required", "pending")])
        # And refused as with no caps when no confirm_required is open.
        self.session(RUNNING, {"alpha": 1.0}, [reading(spent=2.0)])
        over = self.hook("nsight-emit-event", "confirm", "--opens", "apply_required", expect=1).stderr
        plain = self.hook("nsight-emit-event", "confirm", "--opens", "apply_required", root=self.plain,
                          expect=1).stderr
        self.assertEqual(over, plain)

    def test_a_resolve_is_as_with_no_caps(self):
        self.session(CONFIRMING, {"alpha": 1.0}, [reading(spent=2.0)])
        for root in (self.root, self.plain):
            out = self.hook("nsight-emit-event", "resolve", root=root)
            self.assertEqual(out.stdout, "Emitted event: resolve\n")
        self.assertEqual(self.fold(self.root)["open"], [])

    def test_a_requeue_finds_its_worker(self):
        dispatch = event("dispatch", {"of": "propose"}, agent_id="a7")
        self.session(RUNNING, {"alpha": 1.0}, [reading(spent=2.0)], extra=[dispatch])
        self.hook("nsight-emit-event", "requeue", "--agent", "a7")
        self.assertEqual([o["state"] for o in self.fold(self.root)["open"]], ["pending"])


if __name__ == "__main__":
    unittest.main()
