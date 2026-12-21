#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight_integrations.py: the registry of integrations. An integration is a directory
`<root>/<name>/` with an `integration.toml` and its host files under `host/`; the core finds
them by scanning, and a broken one is reported and skipped, never fatal.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_integrations as ci  # noqa: E402

DEMO = """
name = "demo"
description = "Demo substrate jobs"

[host]
session = "host/session"
check_gpu = "host/check-gpu"

[configure]
command = "demo"
handler = "host/configure"
flags = ["--host", "--secret-stdin"]

[broker]
state = "demo/sessions"
share = "whole"

[substrate]
kind = "demo"
"""


class Root(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def add(self, name, toml, files=("host/session", "host/configure", "host/check-gpu")):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(toml)
        for rel in files:
            f = d / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
        return d

    def discover(self):
        return ci.discover([self.root])


class Discovery(Root):
    def test_nothing_is_found_in_a_missing_or_empty_root(self):
        self.assertEqual(ci.discover([self.root / "nowhere"]), ci.Found([], []))
        self.assertEqual(self.discover(), ci.Found([], []))

    def test_an_integration_is_described_by_its_file(self):
        self.add("demo", DEMO)
        found = self.discover()
        self.assertEqual(found.problems, [])
        [demo] = found.integrations
        self.assertEqual((demo.name, demo.description), ("demo", "Demo substrate jobs"))
        self.assertEqual(demo.path, self.root / "demo")
        self.assertEqual(demo.session, self.root / "demo" / "host" / "session")
        self.assertEqual((demo.configure.command, demo.configure.handler, demo.configure.flags),
                         ("demo", self.root / "demo" / "host" / "configure",
                          ("--host", "--secret-stdin")))
        self.assertEqual((demo.substrate.kind, demo.broker.state), ("demo", "demo/sessions"))
        self.assertEqual(demo.broker.share, "whole")
        self.assertEqual(demo.check_gpu, self.root / "demo" / "host" / "check-gpu")

    def test_share_files_are_plain_distinct_file_names(self):
        self.add("demo", DEMO.replace('share = "whole"', 'share_files = ["pending.json", "probe.log"]'))
        [demo] = self.discover().integrations
        self.assertEqual(demo.broker.share_files, ("pending.json", "probe.log"))
        for bad in ('share_files = ["../x"]', 'share_files = ["a/b"]', 'share_files = ["x", "x"]',
                    'share_files = "x"', 'share_files = [".hidden"]'):
            with self.subTest(bad=bad):
                self.add("demo", DEMO.replace('share = "whole"', bad))
                self.assertTrue(any("share_files" in p for p in self.discover().problems), bad)

    def test_share_defaults_to_the_records_and_is_one_of_two_words(self):
        plain = DEMO.replace('share = "whole"\n', "")
        self.add("demo", plain)
        self.assertEqual(self.discover().integrations[0].broker.share, "records")
        for bad in ('share = "all"', 'share = 1', 'share = ""'):
            self.add("demo", DEMO.replace('share = "whole"', bad))
            self.assertTrue(any("share" in p for p in self.discover().problems), bad)

    def test_every_part_is_optional_but_the_name_and_description(self):
        self.add("hub", 'name = "hub"\ndescription = "presets"\n', files=())
        [hub] = self.discover().integrations
        self.assertEqual((hub.session, hub.configure, hub.substrate), (None, None, None))

    def test_integrations_come_in_name_order_and_roots_are_merged(self):
        self.add("zeta", DEMO.replace('"demo"', '"zeta"').replace("demo/sessions", "zeta/sessions"))
        other = self.root / "other"
        (other / "alpha").mkdir(parents=True)
        (other / "alpha" / "integration.toml").write_text('name = "alpha"\ndescription = "a"\n')
        found = ci.discover([self.root, other])
        self.assertEqual([i.name for i in found.integrations], ["alpha", "zeta"])

    def test_the_first_root_wins_a_name(self):
        self.add("demo", DEMO)
        other = self.root / "other"
        (other / "demo").mkdir(parents=True)
        (other / "demo" / "integration.toml").write_text('name = "demo"\ndescription = "shadow"\n')
        found = ci.discover([self.root, other])
        self.assertEqual([i.description for i in found.integrations],
                         ["Demo substrate jobs"])

    def test_a_directory_without_a_descriptor_is_not_an_integration(self):
        (self.root / "notes").mkdir()
        (self.root / "README.md").write_text("x")
        self.assertEqual(self.discover(), ci.Found([], []))


AGENT = """
name = "demo"
description = "Demo substrate jobs"

[agent]
session_view = "agent/session_view.py"

[broker]
state = "demo/sessions"

[substrate]
kind = "demo"
hint = "GPUs the demo hosts"
"""


class AgentSide(Root):
    """The agent image carries each integration's descriptor and agent/ directory, not host/."""

    def add_agent(self, toml=AGENT, files=("agent/session_view.py",)):
        d = self.root / "demo"
        d.mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(toml)
        for rel in files:
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text("x = 1\n")  # not executable: it is imported
        return d

    def test_the_agent_side_needs_the_agent_files_and_not_the_host_ones(self):
        self.add_agent(AGENT.replace('[agent]', '[host]\nsession = "host/session"\n[agent]'))
        found = ci.discover([self.root], side="agent")
        self.assertEqual(found.problems, [])
        [demo] = found.integrations
        self.assertEqual(demo.session_view, self.root / "demo" / "agent" / "session_view.py")
        self.assertIsNone(demo.session)
        self.assertEqual(demo.substrate.hint, "GPUs the demo hosts")

    def test_a_missing_agent_file_is_a_problem_on_the_agent_side(self):
        self.add_agent(files=())
        found = ci.discover([self.root], side="agent")
        self.assertEqual(found.integrations, [])
        self.assertTrue(any("agent/session_view.py" in p for p in found.problems), found.problems)

    def test_an_agent_file_may_not_leave_the_integration(self):
        for path in ("../x.py", "/etc/passwd.py"):
            self.add_agent(AGENT.replace("agent/session_view.py", path), files=())
            found = ci.discover([self.root], side="agent")
            self.assertTrue(any("inside" in p for p in found.problems), path)

    def test_the_agent_table_and_the_hint_are_strict(self):
        for toml in (AGENT.replace('session_view = "agent/session_view.py"', 'extra = 1'),
                     AGENT.replace('session_view = "agent/session_view.py"',
                                   'session_view = "agent/session_view.txt"'),
                     AGENT.replace('hint = "GPUs the demo hosts"', 'hint = ""'),
                     AGENT.replace('hint = "GPUs the demo hosts"',
                                   'hint = "%s"' % ("x" * 201)),
                     AGENT.replace('hint = "GPUs the demo hosts"', 'hint = 5')):
            self.add_agent(toml)
            self.assertTrue(ci.discover([self.root], side="agent").problems, toml)

    def test_the_names_side_checks_no_files(self):
        self.add_agent(AGENT.replace('[agent]', '[host]\nsession = "host/session"\n[agent]'),
                       files=())
        found = ci.discover([self.root], side="names")
        self.assertEqual(found.problems, [])
        self.assertEqual([s.kind for s in found.substrates()], ["demo"])

    def test_an_unknown_side_is_refused(self):
        with self.assertRaises(ValueError):
            ci.discover([self.root], side="nowhere")


class Contributions(Root):
    """An integration may give another one's extension point files: a directory under a name that
    point defines (`notify.presets`)."""

    def contributor(self, name, point="notify.presets", rel="host/presets", make=True):
        d = self.add(name, 'name = "%s"\ndescription = "x"\n[contributes]\n"%s" = "%s"\n'
                     % (name, point, rel), files=())
        if make:
            (d / rel).mkdir(parents=True)
        return d

    def test_the_directories_a_point_is_given_come_in_integration_order(self):
        b = self.contributor("beta")
        a = self.contributor("alpha")
        self.contributor("gamma", point="provider.presets")
        found = self.discover()
        self.assertEqual(found.problems, [])
        self.assertEqual(found.contributions("notify.presets"),
                         [a / "host" / "presets", b / "host" / "presets"])
        self.assertEqual(found.contributions("nobody.asks"), [])

    def test_a_contributed_directory_must_exist_inside_the_integration_on_the_host_side(self):
        self.contributor("alpha", make=False)
        self.assertTrue(any("host/presets" in p for p in self.discover().problems))
        self.assertEqual(ci.discover([self.root], side="names").problems, [])
        for rel in ("../x", "/etc"):
            self.contributor("alpha", rel=rel, make=False)
            self.assertTrue(any("inside" in p for p in self.discover().problems), rel)

    def test_a_point_is_a_dotted_name(self):
        for point in ("presets", "Notify.presets", "notify.", "a b.c"):
            self.contributor("alpha", point=point, make=False)
            self.assertTrue(self.discover().problems, point)


class Lookups(Root):
    def setUp(self):
        super().setUp()
        self.add("demo", DEMO)
        self.add("plain", 'name = "plain"\ndescription = "no parts"\n', files=())
        self.found = self.discover()

    def test_substrates_and_configure_commands(self):
        self.assertEqual([s.kind for s in self.found.substrates()], ["demo"])
        self.assertEqual(self.found.configure_commands(), ["demo"])
        self.assertEqual(self.found.check_gpu_for("demo"), self.root / "demo" / "host" / "check-gpu")
        self.assertIsNone(self.found.check_gpu_for("local"))
        self.assertEqual(self.found.configure_handler("demo"),
                         self.root / "demo" / "host" / "configure")
        self.assertIsNone(self.found.configure_handler("claude"))
        self.assertIsNone(self.found.substrate_for("local"))
        self.assertEqual(self.found.substrate_for("demo").kind, "demo")
        self.assertEqual(self.found.integration_for("demo").name, "demo")
        self.assertIsNone(self.found.integration_for("local"))


class Problems(Root):
    def one(self, toml, files=("host/session", "host/configure"), name="bad"):
        self.add(name, toml, files)
        found = self.discover()
        self.assertEqual(found.integrations, [], found.problems)
        self.assertEqual(len(found.problems), 1, found.problems)
        return found.problems[0]

    def test_a_file_that_is_not_toml(self):
        self.assertIn("bad", self.one("not = = toml"))

    def test_the_name_must_be_the_directory_and_plain(self):
        self.assertIn("name", self.one('name = "other"\ndescription = "x"\n'))
        self.add("Bad_Name", 'name = "Bad_Name"\ndescription = "x"\n')
        self.assertTrue(any("Bad_Name" in p for p in self.discover().problems))

    def test_unknown_keys_and_tables_are_refused(self):
        self.assertIn("unknown", self.one('name = "bad"\ndescription = "x"\nsurprise = 1\n'))
        (self.root / "bad").joinpath("integration.toml").write_text(
            'name = "bad"\ndescription = "x"\n[host]\nsession = "host/session"\nextra = 1\n')
        self.assertTrue(any("unknown" in p for p in self.discover().problems))
        (self.root / "bad").joinpath("integration.toml").write_text(
            'name = "bad"\ndescription = "x"\n[nope]\na = 1\n')
        self.assertTrue(any("unknown" in p for p in self.discover().problems))

    def test_a_description_is_required(self):
        self.assertIn("description", self.one('name = "bad"\n'))

    def test_a_listed_file_must_exist_and_be_executable(self):
        self.assertIn("host/session", self.one(
            'name = "bad"\ndescription = "x"\n[host]\nsession = "host/session"\n', files=()))
        d = self.add("bad2", 'name = "bad2"\ndescription = "x"\n[host]\nsession = "host/session"\n',
                     files=("host/session",))
        (d / "host" / "session").chmod(0o644)
        self.assertTrue(any("bad2" in p and "executable" in p for p in self.discover().problems))

    def test_a_path_may_not_leave_the_integration(self):
        for path in ("../x", "/etc/passwd", "host/../../x"):
            toml = 'name = "esc"\ndescription = "x"\n[host]\nsession = "%s"\n' % path
            self.add("esc", toml, files=())
            problems = [p for p in self.discover().problems if "esc" in p]
            self.assertTrue(problems, path)
            self.assertTrue(any("inside" in p for p in problems), problems)

    def test_a_symlinked_file_may_not_point_out_of_the_integration(self):
        d = self.add("ln", 'name = "ln"\ndescription = "x"\n[host]\nsession = "host/session"\n',
                     files=())
        (d / "host").mkdir()
        os.symlink("/bin/sh", d / "host" / "session")
        self.assertTrue(any("ln" in p and "inside" in p for p in self.discover().problems))

    def test_a_broker_needs_a_relative_state_dir_and_names_no_socket(self):
        base = 'name = "bad"\ndescription = "x"\n[broker]\n'
        for body in ('state = "../x"\n',
                     '',
                     'socket = ".nsight/bad.sock"\nstate = "x/sessions"\n'):
            self.add("bad", base + body, files=())
            self.assertTrue(self.discover().problems, body)

    def test_a_substrate_needs_a_plain_kind_and_a_broker(self):
        broker = '[broker]\nstate = "x/sessions"\n'
        self.add("bad", 'name = "bad"\ndescription = "x"\n[substrate]\nkind = "xx"\n', files=())
        self.assertTrue(any("broker" in p for p in self.discover().problems))
        for kind in ('"DEMO"', '"x y"', '5', '""'):
            self.add("bad", 'name = "bad"\ndescription = "x"\n%s[substrate]\nkind = %s\n'
                     % (broker, kind), files=())
            self.assertTrue(self.discover().problems, kind)

    def test_a_broker_alone_is_not_a_substrate(self):
        self.add("mailer", 'name = "mailer"\ndescription = "x"\n[broker]\n'
                 'state = "mailer/sessions"\nshare = "whole"\n',
                 files=())
        found = self.discover()
        self.assertEqual(found.problems, [])
        self.assertEqual(found.substrates(), [])
        self.assertEqual(found.brokers(), [("mailer", ci.Broker("mailer/sessions", "whole"))])

    def test_configure_flags_are_long_options(self):
        for flags in ('"host"', '"--"', '["host"]', '["--Host"]', "[1]", '["--ok", "--ok"]'):
            self.add("fl", 'name = "fl"\ndescription = "x"\n[configure]\ncommand = "fl"\n'
                     'handler = "host/configure"\nflags = %s\n' % flags)
            self.assertTrue(any("flags" in p for p in self.discover().problems), flags)

    def test_a_configure_command_is_a_plain_word(self):
        self.assertIn("configure", self.one(
            'name = "bad"\ndescription = "x"\n[configure]\ncommand = "a b"\n'
            'handler = "host/configure"\n'))

    def test_names_the_core_owns_are_reserved(self):
        for toml in ('name = "cc"\ndescription = "x"\n[configure]\ncommand = "claude"\n'
                     'handler = "host/configure"\n',):
            self.add("cc", toml)
            self.assertTrue(any("reserved" in p for p in self.discover().problems), toml)

    def test_two_integrations_may_not_share_a_kind_or_a_command(self):
        self.add("demo", DEMO)
        clash = DEMO.replace('name = "demo"', 'name = "demo2"')
        self.add("demo2", clash)
        found = self.discover()
        self.assertEqual([i.name for i in found.integrations], ["demo"])
        self.assertTrue(any("demo2" in p and "already" in p for p in found.problems), found.problems)

    def test_a_good_integration_survives_a_bad_neighbour(self):
        self.add("demo", DEMO)
        self.add("bad", "not = = toml", files=())
        found = self.discover()
        self.assertEqual([i.name for i in found.integrations], ["demo"])
        self.assertEqual(len(found.problems), 1)


class ProxyAndSetup(Root):
    TOML = """
name = "svc"
description = "a service behind the credential proxy"

[host]
proxy = "host/proxy"

[configure]
command = "svc"
handler = "host/configure"
configured = "credentials/svc/account.json"
"""

    def test_the_proxy_hook_and_the_setup_marker_are_read(self):
        self.add("svc", self.TOML, files=("host/proxy", "host/configure"))
        item = self.discover().integrations[0]
        self.assertEqual(item.proxy, self.root / "svc" / "host" / "proxy")
        self.assertEqual(item.configure.configured, "credentials/svc/account.json")
        self.assertEqual([i.name for i in self.discover().proxies()], ["svc"])

    def test_a_missing_proxy_hook_skips_the_integration_on_the_host(self):
        self.add("svc", self.TOML, files=("host/configure",))
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertTrue(any("proxy" in p for p in found.problems), found.problems)

    def test_the_marker_may_be_a_file_in_the_integrations_own_state_directory(self):
        self.add("svc", self.TOML.replace("credentials/svc/account.json", "svc/config.json"),
                 files=("host/proxy", "host/configure"))
        found = self.discover()
        self.assertEqual(found.problems, [])
        self.assertEqual(found.integrations[0].configure.configured, "svc/config.json")

    def test_the_marker_must_be_a_file_in_the_integrations_own_directories(self):
        for bad in ("../outside", "/etc/passwd", "credentials/../../x", "env", "credentials/",
                    "other/config.json", "credentials/other/x.json", "svc/", "svc/../x"):
            with self.subTest(marker=bad):
                self.add("svc", self.TOML.replace("credentials/svc/account.json", bad),
                         files=("host/proxy", "host/configure"))
                found = self.discover()
                self.assertEqual(found.integrations, [])
                self.assertTrue(any("configured" in p for p in found.problems), found.problems)

    def test_the_agent_side_reads_no_host_file(self):
        self.add("svc", self.TOML, files=())
        found = ci.discover([self.root], side="agent")
        self.assertEqual([i.name for i in found.integrations], ["svc"])
        self.assertIsNone(found.integrations[0].proxy)


class SessionParts(Root):
    TOML = """
name = "svc"
description = "a service whose work shows in the session"

[host]
share_dirs = ["svc", "svc-extra"]

[agent]
session_view = "agent/session_view.py"
"""

    def make(self, toml=None, files=("agent/session_view.py",)):
        return self.add("svc", toml or self.TOML, files=files)

    def test_the_view_and_share_dirs_are_read(self):
        self.make()
        found = ci.discover([self.root], side="agent")
        item = found.integrations[0]
        self.assertEqual(item.session_view, self.root / "svc" / "agent" / "session_view.py")
        self.assertEqual(item.share_dirs, ("svc", "svc-extra"))
        self.assertEqual(found.session_views(), [("svc", item.session_view)])
        self.assertEqual(self.discover().session_views(), [("svc", item.session_view)])  # the host has it too
        self.assertEqual(found.share_dirs(), ["svc", "svc-extra"])

    def test_each_side_reads_only_its_own_files(self):
        self.make()
        found = ci.discover([self.root], side="names")
        self.assertEqual([i.name for i in found.integrations], ["svc"])
        self.assertIsNone(found.integrations[0].session_view)  # `names` checks no file

    def test_a_missing_session_view_file_is_a_problem_on_both_sides(self):
        self.make(files=())
        for side in ("host", "agent"):
            found = ci.discover([self.root], side=side)
            self.assertEqual(found.integrations, [], side)
            self.assertTrue(any("session_view" in p for p in found.problems), (side, found.problems))

    def test_bad_values_are_refused(self):
        for bad in ('share_dirs = ["../x"]', 'share_dirs = ["Up"]', 'share_dirs = "svc"',
                    'share_dirs = ["a", "a"]'):
            with self.subTest(bad=bad):
                key = bad.split(" =")[0]
                toml = "\n".join(l for l in self.TOML.splitlines() if not l.startswith(key)) + "\n"
                toml = toml.replace("[host]\n", "[host]\n%s\n" % bad, 1)
                self.make(toml)
                found = ci.discover([self.root], side="names")
                self.assertEqual(found.integrations, [], bad)
                self.assertTrue(found.problems, bad)

    def test_load_module_runs_a_file_by_path(self):
        d = self.make()
        (d / "agent" / "session_view.py").write_text("ANSWER = 42\n")
        module = ci.load_module(d / "agent" / "session_view.py", "svc")
        self.assertEqual(module.ANSWER, 42)


class Status(Root):
    TOML = 'name = "demo"\ndescription = "Demo"\n[status]\nrun = "host/status"\n'

    def test_a_status_is_an_executable_in_the_integration(self):
        self.add("demo", self.TOML, files=("host/status",))
        found = self.discover()
        self.assertEqual(found.problems, [])
        self.assertEqual(found.integrations[0].status, self.root / "demo" / "host" / "status")

    def test_a_status_that_does_not_exist_is_a_problem(self):
        self.add("demo", self.TOML, files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("status", found.problems[0])

    def test_a_status_outside_the_integration_is_refused(self):
        self.add("demo", self.TOML.replace("host/status", "../x"), files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("status", found.problems[0])

    def test_unknown_status_keys_are_refused(self):
        self.add("demo", self.TOML + "foo = 1\n", files=("host/status",))
        found = self.discover()
        self.assertIn("unknown keys in [status]", found.problems[0])

    def test_the_agent_side_checks_the_name_only(self):
        self.add("demo", self.TOML, files=())
        found = ci.discover([self.root], side="agent")
        self.assertEqual(found.problems, [])
        self.assertIsNone(found.integrations[0].status)


class Meter(Root):
    HEAD = 'name = "alpha"\ndescription = "Alpha"\n'

    def test_meter_defaults_to_integration_name_and_essential(self):
        self.add("alpha", self.HEAD + "[meter]\n", files=())
        found = self.discover()
        self.assertEqual(found.problems, [])
        self.assertEqual(found.integrations[0].meter, ci.Meter("alpha", True))
        self.assertEqual(found.meters(), [ci.Meter("alpha", True)])

    def test_no_meter_table_means_no_meter(self):
        self.add("alpha", self.HEAD, files=())
        found = self.discover()
        self.assertIsNone(found.integrations[0].meter)
        self.assertEqual(found.meters(), [])

    def test_meter_essential_false(self):
        self.add("alpha", self.HEAD + '[meter]\nname = "gpu-time"\nessential = false\n', files=())
        self.assertEqual(self.discover().meters(), [ci.Meter("gpu-time", False)])

    def test_meter_bad_name_rejected(self):
        for bad in ('"Gpu"', '"a"', '3', '""', '"x y"'):
            self.add("alpha", self.HEAD + "[meter]\nname = %s\n" % bad, files=())
            found = self.discover()
            self.assertEqual(found.integrations, [], bad)
            self.assertIn("meter", found.problems[0], bad)
        self.add("alpha", self.HEAD + '[meter]\nessential = "yes"\n', files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("essential", found.problems[0])

    def test_duplicate_meter_names_rejected(self):
        self.add("alpha", self.HEAD + "[meter]\n", files=())
        self.add("beta", 'name = "beta"\ndescription = "B"\n[meter]\nname = "alpha"\n', files=())
        found = self.discover()
        self.assertEqual([i.name for i in found.integrations], ["alpha"])
        self.assertTrue(any("beta" in p and "already" in p for p in found.problems), found.problems)

    def test_the_core_meter_name_inference_is_reserved(self):
        self.add("alpha", self.HEAD + '[meter]\nname = "inference"\n', files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("the meter name 'inference' is reserved for the core", found.problems[0])

    def test_an_integration_cannot_be_named_inference(self):
        self.add("inference", 'name = "inference"\ndescription = "I"\n', files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("the name 'inference' is reserved for the core", found.problems[0])

    def test_unknown_meter_key_rejected(self):
        self.add("alpha", self.HEAD + "[meter]\nfoo = 1\n", files=())
        found = self.discover()
        self.assertEqual(found.integrations, [])
        self.assertIn("unknown keys in [meter]", found.problems[0])


class DefaultRoots(unittest.TestCase):
    def test_the_installed_tree_is_preferred_and_the_source_tree_is_the_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            libexec = Path(d) / "libexec"
            (libexec).mkdir()
            self.assertEqual(ci.default_roots(libexec), [Path(d) / "integrations"])
            (libexec / "integrations").mkdir()
            self.assertEqual(ci.default_roots(libexec), [libexec / "integrations"])

    def test_the_environment_may_name_extra_roots_after_the_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            libexec = Path(d) / "libexec"
            libexec.mkdir()
            roots = ci.default_roots(libexec, env={"NSIGHT_INTEGRATIONS": "/x/a:/y/b"})
            self.assertEqual(roots[-2:], [Path("/x/a"), Path("/y/b")])


if __name__ == "__main__":
    unittest.main()
