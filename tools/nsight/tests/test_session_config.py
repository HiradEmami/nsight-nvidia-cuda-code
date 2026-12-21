#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the session config: agent/hooks/_nsight_session_config.py, the nsight-session-config
tool, the guard-session-config hook, and the seed / CONFIG DRIFT integration in
nsight-emit-event and nsight-frontier.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent / "agent" / "hooks"
sys.path.insert(0, str(HOOKS))
import _nsight_session_config as sc  # noqa: E402
from tests.limits import run_limited  # noqa: E402

try:
    import yaml
except ImportError:
    yaml = None


# A remote substrate kind for the tests, from a made-up integration, so they do not depend on which
# integrations are installed: the in-process config and the tools they run both see `remote`.
_FAKE = {}


def setUpModule():
    _FAKE["tmp"] = tempfile.TemporaryDirectory()
    d = Path(_FAKE["tmp"].name) / "remote"
    d.mkdir()
    (d / "integration.toml").write_text(
        'name = "remote"\ndescription = "a remote substrate"\n[broker]\n'
        'state = "remote/sessions"\n[substrate]\nkind = "remote"\n')
    _FAKE["env"] = os.environ.get("NSIGHT_INTEGRATIONS")
    os.environ["NSIGHT_INTEGRATIONS"] = _FAKE["tmp"].name


def tearDownModule():
    if _FAKE["env"] is None:
        os.environ.pop("NSIGHT_INTEGRATIONS", None)
    else:
        os.environ["NSIGHT_INTEGRATIONS"] = _FAKE["env"]
    _FAKE["tmp"].cleanup()


def tool(root, *args, operator=False):
    argv = [sys.executable, str(HOOKS / "nsight-session-config"), "--root", str(root)]
    if operator:
        argv.append("--operator")
    return subprocess.run(argv + list(args), capture_output=True, text=True, cwd=root)


class Session(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".nsight").mkdir()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
        return p

    def config(self, **flat):
        sc.write_config(self.root, sc.validate(flat))

    def seed(self):
        return subprocess.run([sys.executable, str(HOOKS / "nsight-emit-event"), "seed"],
                              capture_output=True, text=True, cwd=self.root)

    def events(self):
        return sc.read_ledger(self.root)


class YamlSubset(unittest.TestCase):
    DOCS = [
        """
        # comment
        goal:
          objective: maximize req/s   # trailing comment
          done_when: "no worthwhile change remains"
          context: |
            line one
              indented
            line three
        commands:
          build: none
          gate: cd demo && ./bench --test
          bench: 'it''s quoted'
        constraints:
        - edit only config.env
        - "do not edit: gate.sh"
        limits:
          max_cycles: 30
          cost_usd:
            alpha: 500.5
        flags:
          yes_value: true
          no_value: no
          nothing: null
          empty: []
        folded: >-
          one
          two

          three
        """,
        "a: 1\nb:\n  - x\n  - y\n",
    ]

    def test_parses_like_pyyaml(self):
        if yaml is None:
            self.skipTest("PyYAML not installed")
        for doc in self.DOCS:
            doc = textwrap.dedent(doc)
            self.assertEqual(sc.parse_yaml(doc), yaml.safe_load(doc), doc)

    def test_dump_round_trips_through_both_parsers(self):
        data = {"schema": 1,
                "commands": {"gate": "bash gate.sh", "bench": "x: y", "build": "none"},
                "constraints": ["no", "a # b", "  padded", "multi\nline", "1.5", ""],
                "enabled": False,
                "limits": {"cost_usd": {"alpha": 500}}}
        text = sc.dump_yaml(data)
        self.assertEqual(sc.parse_yaml(text), data)
        if yaml is not None:
            self.assertEqual(yaml.safe_load(text), data)

    def test_refuses_what_it_does_not_read(self):
        for doc in ("a: [1, 2]\n", "a: {b: 1}\n", "a: &x 1\n", "a: b: c\n", "\ta: 1\n",
                    "a: 1\na: 2\n", "- 1\n", "a:\n  - b: 1\n", 'a: "open\n'):
            with self.assertRaises(sc.ConfigError, msg=doc):
                sc.parse_yaml(doc)


class Schema(unittest.TestCase):
    def test_values_are_typed_and_normalized(self):
        flat = sc.validate({"substrate.gpu": " H200 ", "constraints": "one rule"})
        self.assertEqual(flat, {"substrate.gpu": "h200", "constraints": ["one rule"]})

    def test_bad_values_and_unknown_fields_are_refused(self):
        for flat in ({"substrate.kind": "cloud"}, {"limits.max_cycles": 3},
                     {"limits.cost_usd.alpha": 5}, {"commands.gate": ""},
                     {"constraints": [1]}, {"DOMAIN": "cuda"}, {"environment": "a b"},
                     {"substrate.image": "x"}):
            with self.assertRaises(sc.ConfigError, msg=flat):
                sc.validate(flat)

    def test_every_unknown_field_is_named_with_the_fields_the_file_holds(self):
        with self.assertRaises(sc.ConfigError) as e:
            sc.validate({"limits.max_cycles": 3, "commands.gate": "g", "limits.max_cost_usd": 5})
        msg = str(e.exception)
        self.assertIn("unknown fields 'limits.max_cycles', 'limits.max_cost_usd'", msg)
        self.assertIn("The file holds " + ", ".join(sc.FIELD), msg)
        self.assertIn("nsight session config <name> set limits.<field>", msg)
        with self.assertRaises(sc.ConfigError) as e:
            sc.validate({"DOMAIN": "cuda"})
        self.assertIn("unknown field 'DOMAIN'.", str(e.exception))

    def test_seed_needs_commands_and_the_whole_substrate(self):
        base = {"commands.build": "make", "commands.gate": "make test",
                "substrate.kind": "local", "substrate.gpu": "gb10"}
        for kind in sc.kinds():
            self.assertEqual(sc.missing_for_seed(dict(base, **{"substrate.kind": kind})),
                             ["environment"])
        self.assertEqual(sc.missing_for_seed(dict(base, **{"environment": "env:1"})),
                         [])
        self.assertEqual(sc.missing_for_seed({}), ["commands.build", "commands.gate",
                                                  "substrate.kind", "substrate.gpu",
                                                  "environment"])

    def test_environment_is_an_image_reference(self):
        self.assertEqual(sc.validate({"environment": " nvcr.io/o/env@sha256:ab "}),
                         {"environment": "nvcr.io/o/env@sha256:ab"})



class Tool(Session):
    def test_set_get_add_unset(self):
        self.assertEqual(tool(self.root, "set", "commands.gate", "make test").returncode, 0)
        self.assertEqual(tool(self.root, "set", "substrate", "REMOTE:H100").returncode, 0)
        tool(self.root, "add", "constraints", "rule one")
        tool(self.root, "add", "constraints", "rule two")
        self.assertEqual(tool(self.root, "get", "commands.gate").stdout, "make test\n")
        self.assertEqual(tool(self.root, "get", "substrate").stdout, "remote:h100\n")
        self.assertEqual(tool(self.root, "get", "constraints").stdout, "rule one\nrule two\n")
        tool(self.root, "unset", "commands.gate")
        self.assertEqual(tool(self.root, "get", "commands.gate").returncode, 1)
        self.assertIn("kind: remote", tool(self.root, "show").stdout)

    def test_refuses_unknown_fields_and_limits(self):
        r = tool(self.root, "set", "APP_CONFIG_OPT", "14")
        self.assertEqual(r.returncode, 1)
        self.assertIn(".nsight/context/", r.stderr)
        r = tool(self.root, "set", "limits.max_cycles", "3")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nsight session config", r.stderr)

    def test_check(self):
        self.assertIn("commands.build", tool(self.root, "check").stderr)
        self.config(**{"commands.build": "none", "commands.gate": "g", "substrate.kind": "local",
                       "substrate.gpu": "gb10", "environment": "env:1"})
        self.assertEqual(tool(self.root, "check").stdout, "ready\n")

    def test_environment_is_the_operators(self):
        r = tool(self.root, "set", "environment", "my-env:1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("operator", r.stderr)
        r = tool(self.root, "set", "environment", "my-env:1", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("environment: my-env:1", (self.root / ".nsight/session.yaml").read_text())


class SeedAndFreeze(Session):
    READY = {"commands.build": "make", "commands.gate": "make test", "constraints": ["a"],
             "substrate.kind": "remote", "substrate.gpu": "h100", "environment": "env:1"}

    def test_seed_is_refused_until_the_config_is_ready(self):
        r = self.seed()
        self.assertEqual(r.returncode, 1)
        self.assertIn("commands.build", r.stderr)
        self.assertEqual(self.events(), [])

    def test_seed_records_the_config_and_freezes_it(self):
        self.config(**self.READY)
        self.assertEqual(self.seed().returncode, 0)
        seed = self.events()[0]["outcome"]
        self.assertEqual(seed["config"]["commands.gate"], "make test")
        self.assertEqual(seed["config_hash"], sc.file_hash(self.root))
        for args in (("set", "commands.gate", "other"), ("add", "constraints", "b"),
                     ("set", "substrate", "remote:h200")):
            r = tool(self.root, *args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("frozen since the baseline", r.stderr)
        self.assertEqual(tool(self.root, "get", "commands.gate").stdout, "make test\n")

    def test_a_multi_line_value_is_shown_back_by_line(self):
        r = tool(self.root, "set", "commands.gate", "make -j8\nCHECK=1 \\\n  ./run-tests")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("commands.gate is now 3 lines; a line break ends a command unless the line ends with \\:\n"
                      "   1  make -j8\n   2  CHECK=1 \\\n   3    ./run-tests\n", r.stderr)
        self.assertEqual(tool(self.root, "set", "commands.build", "make").stderr, "")

    def test_writes_after_the_seed_are_recorded(self):
        self.config(**self.READY)
        self.seed()
        self.assertEqual(tool(self.root, "set", "commands.gate", "make check", operator=True)
                         .returncode, 0)
        config_events = [e for e in self.events() if e["role"] == "config"]
        self.assertEqual([e["outcome"]["by"] for e in config_events], ["operator"])
        self.assertEqual(config_events[0]["outcome"]["changes"],
                         {"commands.gate": ["make test", "make check"]})
        self.assertEqual(config_events[0]["outcome"]["config_hash"], sc.file_hash(self.root))
        self.assertFalse(sc.drift(self.root))

    def test_a_write_around_the_tool_is_drift(self):
        self.config(**self.READY)
        self.seed()
        frontier = [sys.executable, str(HOOKS / "nsight-frontier")]
        out = subprocess.run(frontier, capture_output=True, text=True, cwd=self.root).stdout
        self.assertNotIn("CONFIG DRIFT", out)
        path = sc.config_path(self.root)
        path.write_text(path.read_text().replace("make test", "true"))
        self.assertTrue(sc.drift(self.root))
        out = subprocess.run(frontier, capture_output=True, text=True, cwd=self.root).stdout
        self.assertIn("CONFIG DRIFT", out)

    def test_a_ledger_line_that_is_not_an_object_is_skipped(self):
        self.config(**self.READY)
        self.seed()
        with open(self.root / sc.EVENTS_REL, "a") as f:
            f.write("5\n[]\n\"text\"\n")
        frontier = subprocess.run([sys.executable, str(HOOKS / "nsight-frontier")],
                                  capture_output=True, text=True, cwd=self.root)
        self.assertEqual(frontier.returncode, 0, frontier.stderr)
        r = tool(self.root, "set", "commands.gate", "make check", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["role"] for e in self.events()], ["seed", "config"])

    def test_config_events_are_inert_to_the_fold(self):
        from _nsight_fold import fold_frontier
        self.config(**self.READY)
        self.seed()
        before = fold_frontier(self.events())["open"]
        tool(self.root, "set", "commands.gate", "make check", operator=True)
        self.assertEqual([o["type"] for o in fold_frontier(self.events())["open"]],
                         [o["type"] for o in before])


class AfterTheSeed(Session):
    READY = SeedAndFreeze.READY

    def frontier(self):
        return subprocess.run([sys.executable, str(HOOKS / "nsight-frontier")],
                              capture_output=True, text=True, cwd=self.root)

    def test_a_second_seed_is_refused_and_keeps_the_drift(self):
        self.config(**self.READY)
        self.assertEqual(self.seed().returncode, 0)
        path = sc.config_path(self.root)
        path.write_text(path.read_text().replace("make test", "make check"))
        before = self.events()
        r = self.seed()
        self.assertEqual(r.returncode, 1)
        self.assertIn("already seeded", r.stderr)
        self.assertEqual(self.events(), before)
        self.assertTrue(sc.drift(self.root))
        self.assertIn("CONFIG DRIFT", self.frontier().stdout)

    def test_a_config_that_is_not_a_regular_file_is_drift(self):
        self.config(**self.READY)
        self.seed()
        path = sc.config_path(self.root)
        (self.root / "elsewhere.yaml").write_text(path.read_text())
        path.unlink()
        path.symlink_to(self.root / "elsewhere.yaml")
        self.assertTrue(sc.drift(self.root))
        out = self.frontier()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("CONFIG DRIFT", out.stdout)
        stop = subprocess.run([sys.executable, str(HOOKS / "stop-orchestrator")],
                              input="{}", capture_output=True, text=True, cwd=self.root)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn("CONFIG DRIFT", json.loads(stop.stdout)["reason"])


class Describe(SeedAndFreeze):
    def test_describe_shows_the_whole_session_to_the_operator(self):
        name = self.root.name  # on the host, the session is named by its directory
        data = self.root / "data"  # and a mount's host directory is checked
        data.mkdir()
        self.write(".nsight/host.json", json.dumps(
            {"name": name, "alias": "my-test", "source": "/src/repo", "base": "main",
             "branch": "nsight/" + name, "created": "2026-10-30T00:00:00Z", "operator": "op",
             "mounts": [{"host": str(data), "container": "/data"}],
             "integrations": {"demo": True}, "notify": False}))
        self.write(".nsight/goal.md", "<!-- PRIVATE -->\nGOAL:      faster\nDONE_WHEN: no move\n")
        r = tool(self.root, "describe", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        for text in ("session      " + name, "alias        my-test", "/src/repo (main -> nsight/%s)" % name, "%s -> /data (ro)" % data,
                     "GOAL:      faster", "not seeded", "demo: set up", "notify: not set up"):
            self.assertIn(text, r.stdout)
        self.assertNotIn("PRIVATE", r.stdout)
        self.config(**self.READY)
        self.seed()
        tool(self.root, "set", "commands.gate", "make check", operator=True)
        out = tool(self.root, "describe", operator=True).stdout
        self.assertIn("are frozen", out)
        self.assertIn("commands.gate: make test -> make check (operator)", out)
        self.assertNotIn("CONFIG DRIFT", out)
        path = sc.config_path(self.root)
        path.write_text(path.read_text().replace("make check", "make other"))
        self.assertIn("CONFIG DRIFT", tool(self.root, "describe", operator=True).stdout)
        path.write_text(path.read_text().replace("make other", "true"))
        out = tool(self.root, "describe", operator=True).stdout
        self.assertIn("gate: true", out)
        self.assertIn("INVALID: ", out)

    def test_describe_reads_the_hosts_copy_of_the_metadata(self):
        host = Path(self._tmp.name) / "host.json"
        host.write_text(json.dumps({"name": "s1", "source": "/src/repo"}))
        self.write(".nsight/host.json", json.dumps({"name": "s1", "source": "/elsewhere"}))
        argv = [sys.executable, str(HOOKS / "nsight-session-config"), "--root", str(self.root),
                "--operator", "describe"]
        out = subprocess.run(argv, capture_output=True, text=True, cwd=self.root,
                             env=dict(os.environ, NSIGHT_HOST_JSON=str(host))).stdout
        self.assertIn("/src/repo", out)
        self.assertNotIn("/elsewhere", out)

    def test_describe_is_refused_in_the_session(self):
        r = tool(self.root, "describe")
        self.assertEqual(r.returncode, 1)
        self.assertIn("orchestrator-private goal", r.stderr)


class Spec(Session):
    def spec(self, text):
        return self.write("spec/run.yaml", text)

    def test_spec_file_and_flags_merge_flags_winning(self):
        self.write("spec/ctx.md", "long context\n")
        self.write("spec/notes/how.md", "the gate works so\n")
        spec = self.spec("""
            goal:
              objective: faster
              done_when: no move
              context_file: ctx.md
            commands:
              build: none
              gate: bash gate.sh
            constraints:
              - from file
            notes:
              - notes/how.md
            substrate: remote:H200
            limits:
              max_cycles: 30
            """)
        s = sc.load_spec(spec, {"gate": "bash gate2.sh", "constraint": ["from flag"]})
        self.assertEqual(s.config["commands.gate"], "bash gate2.sh")
        self.assertEqual(s.config["constraints"], ["from flag"])
        self.assertEqual(s.config["substrate.gpu"], "h200")
        self.assertEqual(s.goal["context"], "long context")
        self.assertEqual(s.limits, {"max_cycles": 30})
        sc.install_spec(s, self.root)
        self.assertNotIn("limits", sc.config_path(self.root).read_text())
        goal = (self.root / ".nsight/goal.md").read_text()
        self.assertIn("ORCHESTRATOR-PRIVATE", goal)
        self.assertIn("GOAL:      faster", goal)
        self.assertIn("DONE_WHEN: no move", goal)
        self.assertEqual((self.root / ".nsight/notes/how.md").read_text(), "the gate works so\n")
        self.assertNotIn("faster", sc.config_path(self.root).read_text())

    def test_environment_from_the_spec_or_its_flag(self):
        spec = self.spec("environment: nvcr.io/o/env:1\n")
        self.assertEqual(sc.load_spec(spec, {}).config["environment"], "nvcr.io/o/env:1")
        self.assertEqual(sc.load_spec(spec, {"environment": "my-env:2"}).config["environment"],
                         "my-env:2")
        with self.assertRaises(sc.ConfigError):
            sc.load_spec(None, {"environment": "two words"})

    def test_bad_specs_are_refused(self):
        cases = [("goal:\n  objective: x\n", {}),                       # no done_when
                 ("commands:\n  test: x\n", {}),                         # unknown command
                 ("DOMAIN: cuda\n", {}),                                 # unknown field
                 ("substrate: cloud:a100\n", {}),
                 ("notes:\n  - missing.md\n", {}),
                 ("limits:\n  max_cycles: 0\n", {})]
        for text, flags in cases:
            with self.assertRaises(sc.ConfigError, msg=text):
                sc.load_spec(self.spec(text), flags)

    def test_no_intake_needs_build_gate_goal_and_substrate(self):
        with self.assertRaises(sc.ConfigError) as e:
            sc.load_spec(None, {"gate": "g"}, no_intake=True)
        self.assertIn("goal.objective", str(e.exception))
        self.assertIn("commands.build", str(e.exception))
        flags = {"build": "none", "gate": "g", "goal": "x", "done_when": "y", "substrate": "remote"}
        with self.assertRaises(sc.ConfigError) as e:
            sc.load_spec(None, flags, no_intake=True)
        self.assertIn("substrate.gpu", str(e.exception))
        sc.load_spec(None, dict(flags, substrate="local"), no_intake=True)

    def test_spec_command_line(self):
        spec = self.spec("commands:\n  gate: g\n")
        clone = self.root / "clone"
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--into",
                            str(clone), "--spec", str(spec), "--build", "none"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sc.read_config(clone)["commands.build"], "none")
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--check",
                            "--max-cycles", "lots"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)  # a flag: a usage error
        self.assertIn("--max-cycles lots: limits.max_cycles", r.stderr)


class HostRecord(unittest.TestCase):
    """A session clone and its host record, and the tool run on them. The integrations named in
    METERS are installed (on $NSIGHT_INTEGRATIONS), each declaring its meter."""
    NAME = "limits-test"
    METERS = ("alpha", "beta")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "sessions" / self.NAME
        (self.root / ".nsight").mkdir(parents=True)
        self.home = base / "home"
        self.record = self.home / "sessions" / self.NAME / "host.json"
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"name": self.NAME}))
        extra = base / "integrations"
        for meter in self.METERS:
            (extra / meter).mkdir(parents=True)
            (extra / meter / "integration.toml").write_text(
                'name = "%s"\ndescription = "A meter"\n[meter]\n' % meter)
        self.env = dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_SESSIONS=str(base / "sessions"),
                        NSIGHT_HOST_JSON=str(self.record), NSIGHT_INTEGRATIONS=str(extra))

    def tool(self, *args, operator=False):
        argv = [sys.executable, str(HOOKS / "nsight-session-config"), "--root", str(self.root)]
        if operator:
            argv.append("--operator")
        return subprocess.run(argv + list(args), capture_output=True, text=True,
                              cwd=self.root, env=self.env)

    def limits(self):
        return json.loads(self.record.read_text()).get("limits")


class HostLimits(HostRecord):
    """The operator's limits live in the host record ($NSIGHT_HOME/sessions/<name>/host.json),
    never in the clone's session.yaml; the session's name is the clone directory's."""

    def no_limits_in_session_yaml(self):
        path = sc.config_path(self.root)
        self.assertNotIn("limits", path.read_text() if path.exists() else "")

    def test_operator_set_cost_cap_lands_in_host_json_not_session_yaml(self):
        for path, value in (("limits.cost_usd.alpha", "20"), ("limits.cost_usd.beta", "2.5"),
                            ("limits.max_cycles", "30")):
            r = self.tool("set", path, value, operator=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.limits(), {"cost_usd": {"alpha": 20, "beta": 2.5},
                                         "max_cycles": 30})
        self.no_limits_in_session_yaml()
        self.assertEqual(self.tool("get", "limits.cost_usd.alpha", operator=True).stdout, "20\n")
        self.assertEqual(self.tool("get", "limits.cost_usd.beta", operator=True).stdout, "2.5\n")
        self.assertEqual(self.tool("get", "limits.max_cycles", operator=True).stdout, "30\n")
        shown = self.tool("show", operator=True).stdout
        self.assertIn("limits:\n  max_cycles: 30\n  cost_usd:\n    alpha: 20\n    beta: 2.5\n",
                      shown)
        described = self.tool("describe", operator=True).stdout
        self.assertIn("limits (the host record)\n  max_cycles: 30\n  cost_usd:\n    alpha: 20\n",
                      described)
        for bad in (("limits.max_cycles", "0"), ("limits.max_cycles", "2.5"),
                    ("limits.cost_usd.alpha", "-1"), ("limits.cost_usd.alpha", "lots"),
                    ("limits.cost_usd.Alpha", "1")):
            r = self.tool("set", *bad, operator=True)
            self.assertEqual(r.returncode, 1, bad)
        self.assertEqual(self.limits(), {"cost_usd": {"alpha": 20, "beta": 2.5},
                                         "max_cycles": 30})

    def test_unset_cost_cap(self):
        self.tool("set", "limits.cost_usd.alpha", "20", operator=True)
        self.tool("set", "limits.max_cycles", "4", operator=True)
        r = self.tool("unset", "limits.cost_usd.alpha", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.limits(), {"max_cycles": 4})
        self.assertEqual(self.tool("get", "limits.cost_usd.alpha", operator=True).returncode, 1)
        self.tool("unset", "limits.max_cycles", operator=True)
        self.assertIsNone(self.limits())

    def test_agent_cannot_set_limits(self):
        self.tool("set", "limits.cost_usd.alpha", "20", operator=True)
        before = self.record.read_text()
        for args in (("set", "limits.cost_usd.alpha", "99"), ("set", "limits.max_cycles", "9"),
                     ("unset", "limits.cost_usd.alpha"), ("set", "limits.cost_usd.beta", "1")):
            r = self.tool(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("is the operator's field", r.stderr)
        self.assertEqual(self.record.read_text(), before)
        self.no_limits_in_session_yaml()

    def test_fields_lists_limits_with_operator_writer(self):
        rows = {line.split()[0]: line.split()[1]
                for line in self.tool("fields").stdout.splitlines()}
        self.assertEqual(rows["limits.max_cycles"], "operator")
        self.assertEqual(rows["limits.cost_usd.<meter>"], "operator")
        self.assertFalse([p for p in rows if "max_cost_usd" in p or "more" in p])

    def test_spec_limits_recorded(self):
        spec = Path(self._tmp.name) / "run.yaml"
        spec.write_text("commands:\n  gate: g\nlimits:\n  max_cycles: 30\n  cost_usd:\n"
                        "    alpha: 20\n    beta: 7.5\n")
        s = sc.load_spec(spec, {})
        self.assertEqual(s.limits, {"max_cycles": 30, "cost_usd.alpha": 20, "cost_usd.beta": 7.5})
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--into",
                            str(self.root), "--spec", str(spec), "--nsight-home", str(self.home)],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.limits(), {"max_cycles": 30,
                                         "cost_usd": {"alpha": 20, "beta": 7.5}})
        self.no_limits_in_session_yaml()
        # flags win over the file, a meter at a time
        s = sc.load_spec(spec, {"max_cycles": "5", "cost_budget": ["beta=1", "gamma=0"]})
        self.assertEqual(s.limits, {"max_cycles": 5, "cost_usd.alpha": 20, "cost_usd.beta": 1,
                                    "cost_usd.gamma": 0})
        for text, flags in (("limits:\n  cost_usd: 5\n", {}),
                            ("limits:\n  cost_usd:\n    Alpha: 5\n", {}),
                            ("limits:\n  cost_usd:\n    alpha: -5\n", {}),
                            ("", {"cost_budget": ["alpha"]}),
                            ("", {"cost_budget": ["alpha=x"]})):
            spec.write_text(text)
            with self.assertRaises(sc.ConfigError, msg=(text, flags)):
                sc.load_spec(spec, flags)

    def test_max_cost_usd_is_rejected_as_unknown(self):
        r = self.tool("set", "limits.max_cost_usd", "5", operator=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a session config field", r.stderr)
        for path in ("limits.more.max_cost_usd", "limits.cost_usd"):
            self.assertEqual(self.tool("set", path, "5", operator=True).returncode, 1, path)
        spec = Path(self._tmp.name) / "run.yaml"
        for text in ("limits:\n  max_cost_usd: 5\n", "limits:\n  more:\n    max_cost_usd: 5\n"):
            spec.write_text(text)
            with self.assertRaises(sc.ConfigError, msg=text):
                sc.load_spec(spec, {})
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--check",
                            "--max-cost-usd", "5"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIsNone(self.limits())

    def test_spec_check_prints_a_limit_from_the_flags_or_the_spec_file(self):
        # `nsight session create` reads the inference budget this way before anything is cloned.
        def printed(*args):
            r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--check",
                                *args, "--print", "limits.cost_usd.inference", "--print", "limits.max_cycles"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.split("\n")[:2]
        self.assertEqual(printed("--cost-budget", "inference=7.5"), ["7.5", ""])
        spec = Path(self._tmp.name) / "run.yaml"
        spec.write_text("limits:\n  cost_usd:\n    inference: 3\n  max_cycles: 9\n")
        self.assertEqual(printed("--spec", str(spec)), ["3", "9"])
        self.assertEqual(printed(), ["", ""])


    def test_a_limit_flag_that_is_wrong_exits_2_naming_it_and_a_spec_file_exits_1(self):
        def spec_check(*args):
            return subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec",
                                   "--check", *args], capture_output=True, text=True)
        for args, message in [(("--cost-budget", "inference=abc"),
                               "--cost-budget inference=abc: limits.cost_usd.inference must be a number"),
                              (("--cost-budget", "inference"), "--cost-budget takes <meter>=<usd>"),
                              (("--cost-budget", "inference=-1"), "--cost-budget inference=-1:"),
                              (("--cost-budget", "Bad=1"), "--cost-budget Bad=1:"),
                              (("--max-cycles", "0"), "--max-cycles 0: limits.max_cycles must be"),
                              (("--max-cycles", "x"), "--max-cycles x:")]:
            r = spec_check(*args)
            self.assertEqual(r.returncode, 2, (args, r.stderr))
            self.assertIn(message, r.stderr)
        spec = Path(self._tmp.name) / "bad.yaml"
        spec.write_text("limits:\n  max_cycles: 0\n")
        r = spec_check("--spec", str(spec))
        self.assertEqual(r.returncode, 1, r.stderr)  # a file, not a flag
        self.assertNotIn("--max-cycles", r.stderr)


class UndeclaredMeter(HostRecord):
    """A cap for a meter no installed integration declares has no effect: the operator is
    warned (on stderr; the cap is still stored, since the integration may be set up later)
    and `describe` and `show` mark it."""

    MARK = "no installed integration declares this meter"
    METERS = ("alpha",)

    def test_set_warns_on_an_undeclared_meter_and_stores_the_cap(self):
        r = self.tool("set", "limits.cost_usd.alpah", "50", operator=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertIn("warning", r.stderr)
        self.assertIn("alpah", r.stderr)
        self.assertIn("alpha", r.stderr)  # the meters that are declared
        self.assertIn("no effect", r.stderr)
        self.assertEqual(self.limits(), {"cost_usd": {"alpah": 50}})

    def test_the_core_inference_meter_is_declared(self):
        self.assertIn("inference", sc.declared_meters())
        r = self.tool("set", "limits.cost_usd.inference", "50", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("no installed integration declares", r.stderr)
        r = self.tool("set", "limits.cost_usd.alpah", "50", operator=True)
        self.assertIn("inference", r.stderr)  # among the declared meters it names

    def test_an_integration_declaring_the_inference_meter_is_not_installed(self):
        extra = Path(self.env["NSIGHT_INTEGRATIONS"])
        (extra / "gamma").mkdir()
        (extra / "gamma" / "integration.toml").write_text(
            'name = "gamma"\ndescription = "A meter"\n[meter]\nname = "inference"\n')
        r = self.tool("set", "limits.cost_usd.gamma", "5", operator=True)
        self.assertIn("no installed integration declares the meter 'gamma'", r.stderr)
        declared = r.stderr.split("the declared meters are ", 1)[1].split(")", 1)[0].split(", ")
        self.assertEqual(declared.count("inference"), 1, r.stderr)
        self.assertNotIn("gamma", declared)

    def test_no_warning_on_a_declared_meter(self):
        r = self.tool("set", "limits.cost_usd.alpha", "50", operator=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        r = self.tool("set", "limits.max_cycles", "5", operator=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_spec_into_warns_for_the_spec_and_the_flag(self):
        spec = Path(self._tmp.name) / "run.yaml"
        spec.write_text("commands:\n  gate: g\nlimits:\n  cost_usd:\n    alpha: 20\n"
                        "    beta: 7.5\n")
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "spec", "--into",
                            str(self.root), "--spec", str(spec), "--cost-budget", "gamma=3",
                            "--nsight-home", str(self.home)],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        warnings = [line for line in r.stderr.splitlines() if "warning" in line]
        self.assertEqual(len(warnings), 2, r.stderr)
        self.assertIn("beta", warnings[0])
        self.assertIn("gamma", warnings[1])
        self.assertEqual(self.limits(), {"cost_usd": {"alpha": 20, "beta": 7.5, "gamma": 3}})

    def test_describe_and_show_mark_an_undeclared_cap(self):
        self.tool("set", "limits.cost_usd.alpha", "20", operator=True)
        self.tool("set", "limits.cost_usd.beta", "5", operator=True)
        for cmd in ("describe", "show"):
            out = self.tool(cmd, operator=True).stdout
            lines = {line.strip().split(":")[0]: line for line in out.splitlines()
                     if line.strip().startswith(("alpha:", "beta:"))}
            self.assertIn(self.MARK, lines["beta"], cmd)
            self.assertNotIn(self.MARK, lines["alpha"], cmd)
        shown = self.tool("show", operator=True).stdout
        self.assertEqual(sc.parse_yaml(shown)["limits"]["cost_usd"], {"alpha": 20, "beta": 5})


class Guard(unittest.TestCase):
    HOOK = HOOKS / "guard-session-config"

    def decision(self, tool_name, tool_input):
        r = subprocess.run([sys.executable, str(self.HOOK)], capture_output=True, text=True,
                           input=json.dumps({"tool_name": tool_name, "tool_input": tool_input}))
        self.assertEqual(r.returncode, 0)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] \
            if r.stdout else None

    def test_refuses_writes_around_the_tool(self):
        for cmd in ("echo 'x: 1' >> .nsight/session.yaml", "sed -i s/a/b/ .nsight/session.yaml",
                    "cp /tmp/s .nsight/session.yaml", "rm .nsight/session.yaml",
                    "python3 -c \"open('.nsight/session.yaml','w')\"",
                    "cat .nsight/session.yaml | tee .nsight/session.yaml",
                    "nsight-session-config --operator set limits.max_cycles 99"):
            self.assertEqual(self.decision("Bash", {"command": cmd}), "deny", cmd)
        for name in ("Edit", "Write", "MultiEdit"):
            self.assertEqual(self.decision(name, {"file_path": "/s/x/.nsight/session.yaml"}), "deny")

    def test_refuses_a_codex_patch_of_the_protected_files(self):
        def patch(*lines):
            return {"command": "\n".join(["*** Begin Patch", *lines, "*** End Patch"])}
        for target in (".nsight/session.yaml", ".nsight/host.json", ".nsight/environment.json"):
            for marker in ("Update File", "Add File", "Delete File"):
                self.assertEqual(self.decision("apply_patch", patch(f"*** {marker}: {target}")),
                                 "deny", (marker, target))
        self.assertEqual(self.decision("apply_patch", patch(
            "*** Update File: notes.md", "*** Move to: .nsight/session.yaml")), "deny")
        self.assertIsNone(self.decision("apply_patch", patch(
            "*** Update File: src/k.cu", "@@", "-a", "+b", "*** Add File: .nsight/context/n.md",
            "+note")))

    def test_refuses_writes_to_the_hosts_session_metadata(self):
        for cmd in ("sed -i s/false/true/ .nsight/host.json",
                    "echo '{}' > .nsight/host.json"):
            self.assertEqual(self.decision("Bash", {"command": cmd}), "deny", cmd)
        self.assertEqual(self.decision("Edit", {"file_path": "/s/x/.nsight/host.json"}), "deny")
        self.assertIsNone(self.decision("Bash", {"command": "cat .nsight/host.json"}))

    def test_allows_reads_the_tool_and_other_files(self):
        # The reads roles actually run, `2>/dev/null` included.
        for cmd in ("cat .nsight/session.yaml", "grep gate .nsight/session.yaml",
                    "nsight-session-config set commands.gate 'make > log'",
                    "echo hi > notes.md",
                    "grep integrations .nsight/host.json 2>/dev/null",
                    "cat .nsight/session.yaml 2>/dev/null || echo \"(no .nsight/session.yaml yet)\"",
                    "cat .nsight/environment.json | head -30 2>&1",
                    "cp .nsight/session.yaml /tmp/s.yaml",
                    "diff .nsight/session.yaml /tmp/x > /tmp/d",
                    "python3 -c \"import json; print(open('.nsight/environment.json').read())\""):
            self.assertIsNone(self.decision("Bash", {"command": cmd}), cmd)
        self.assertIsNone(self.decision("Write", {"file_path": "/s/x/.nsight/context/notes.md"}))
        self.assertIsNone(self.decision("Write", {"file_path": "/s/x/session.yaml"}))

    def test_refuses_writes_to_the_environment(self):
        for cmd in ("mv /tmp/e .nsight/environment.json", "echo {} > .nsight/environment.json"):
            self.assertEqual(self.decision("Bash", {"command": cmd}), "deny", cmd)
        self.assertEqual(self.decision("Write", {"file_path": "/s/x/.nsight/environment.json"}),
                         "deny")

    def test_bad_payload_passes(self):
        r = subprocess.run([sys.executable, str(self.HOOK)], input="not json",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))


class AppendLine(unittest.TestCase):
    def test_a_short_write_is_finished(self):
        from unittest import mock
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        real = os.write
        calls = []

        def short(fd, data):
            calls.append(len(data))
            return real(fd, bytes(data)[:3] if len(calls) == 1 else data)

        with mock.patch("os.write", short):
            sc.append_line(root, sc.EVENTS_REL, '{"a": 1}\n')
        sc.append_line(root, sc.EVENTS_REL, '{"b": 2}\n')
        self.assertEqual((root / sc.EVENTS_REL).read_text(), '{"a": 1}\n{"b": 2}\n')
        self.assertGreater(len(calls), 1)


class HostWritesNeverFollowSymlinks(unittest.TestCase):
    """`nsight session config` runs this tool on the host (--operator) on a clone the agent
    writes: no write may go through a symlink planted in .nsight/."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "clone"
        (self.root / ".nsight").mkdir(parents=True)
        self.victim = base / "victim"
        self.victim.mkdir()
        (self.victim / "f").write_text("precious")
        r = tool(self.root, "set", "environment", "env:3", operator=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def untouched(self):
        self.assertEqual(sorted(p.name for p in self.victim.iterdir()), ["f"])
        self.assertEqual((self.victim / "f").read_text(), "precious")

    def test_a_symlinked_session_yaml(self):
        (self.root / ".nsight" / "session.yaml").unlink()
        (self.root / ".nsight" / "session.yaml").symlink_to(self.victim / "f")
        tool(self.root, "set", "environment", "env:4", operator=True)
        self.untouched()

    def test_a_symlinked_events_ledger(self):
        (self.root / ".nsight" / "events.jsonl").symlink_to(self.victim / "f")
        tool(self.root, "set", "environment", "env:4", operator=True)
        self.untouched()

    def test_a_symlinked_dot_nsight(self):
        old = self.root / ".nsight"
        for p in old.iterdir():
            p.unlink()
        old.rmdir()
        old.symlink_to(self.victim)
        r = tool(self.root, "set", "environment", "env:4", operator=True)
        self.assertNotEqual(r.returncode, 0)
        self.untouched()

    def test_a_planted_temp_name(self):
        # The temp file's name is predictable (pid): every one a pid could take is planted.
        for pid in range(300, 400):
            (self.root / ".nsight" / (".session.yaml.%d.tmp" % pid)).symlink_to(self.victim / "f")
        for _ in range(3):
            tool(self.root, "set", "environment", "env:4", operator=True)
        self.untouched()

    def test_a_deeply_nested_session_yaml_is_an_error_not_a_traceback(self):
        deep = "".join("%sk%d:\n" % ("  " * i, i) for i in range(1200))
        (self.root / ".nsight" / "session.yaml").write_text(deep)
        for cmd in (["show"], ["--operator", "describe"]):
            with self.subTest(cmd=cmd):
                argv = [sys.executable, str(HOOKS / "nsight-session-config"), "--root",
                        str(self.root)]
                argv += cmd if cmd[0] != "--operator" else []
                if cmd[0] == "--operator":
                    argv = argv[:2] + ["--root", str(self.root), "--operator", "describe"]
                r = run_limited(argv, timeout=30)
                self.assertIsNone(r.stopped)
                self.assertNotIn("Traceback", r.stderr)

    def test_a_fifo_ledger_does_not_hang(self):
        os.mkfifo(self.root / ".nsight" / "events.jsonl")
        r = run_limited([sys.executable, str(HOOKS / "nsight-session-config"), "--root",
                         str(self.root), "--operator", "set", "environment", "env:4"],
                        timeout=30)
        self.assertIsNone(r.stopped, r.stderr)


if __name__ == "__main__":
    unittest.main()
