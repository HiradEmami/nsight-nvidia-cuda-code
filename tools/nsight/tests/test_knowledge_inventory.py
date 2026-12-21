#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/knowledge-inventory.

SessionStart[startup|resume] hook. When an installed knowledge domain is unusable, injects
the domains installed in the session with each problem, as additionalContext; otherwise it
injects nothing. It writes no file and never exits non-zero.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import git

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "knowledge-inventory"


class InventoryHarness:
    """A temp git repo the hook runs in."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@t")
        git(self.root, "config", "user.name", "t")
        (self.root / "seed").write_text("seed\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "seed")

    def close(self):
        self._tmp.cleanup()

    def run(self, *, env_overrides=None, event=None):
        env = dict(os.environ)
        if env_overrides:
            env.update(env_overrides)
        payload = {}
        if event is not None:
            payload["hook_event_name"] = event
        proc = subprocess.run(
            [sys.executable, str(HOOK)], cwd=self.root,
            input=json.dumps(payload), capture_output=True, text=True, env=env,
        )
        return proc.stdout, proc.returncode

    @staticmethod
    def context(stdout):
        """The injected context; '' when the hook printed nothing."""
        if not stdout:
            return ""
        d = json.loads(stdout)
        return d["hookSpecificOutput"]["additionalContext"]


class InventoryTestCase(unittest.TestCase):
    def setUp(self):
        self.h = InventoryHarness()
        self.addCleanup(self.h.close)


class TestNoFacts(InventoryTestCase):
    def test_writes_no_file(self):
        _, rc = self.h.run()
        self.assertEqual(rc, 0)
        self.assertEqual(list((self.h.root / ".nsight").glob("*")) if (self.h.root / ".nsight").exists()
                         else [], [])


class TestKnowledgeInventory(InventoryTestCase):
    """The hook also reports which knowledge domains are installed — what a proposal can name,
    including any a project mounted into the knowledge root. Advisory only:
    a broken domain is reported, never fatal, because this is the one moment a human sees
    it (injection fails open for the rest of the session)."""

    def _root(self, domains):
        """Build a knowledge root. `domains` maps name → manifest dict (or a raw string to
        write verbatim); topic files named by a valid manifest are created automatically."""
        root = self.h.root / "kroot"
        root.mkdir(exist_ok=True)
        for name, manifest in domains.items():
            d = root / name
            d.mkdir()
            if manifest is None:
                continue                      # no manifest.json at all
            if isinstance(manifest, str):
                (d / "manifest.json").write_text(manifest)
                continue
            (d / "manifest.json").write_text(json.dumps(manifest))
            for topics in (manifest.get("roles") or {}).values():
                if isinstance(topics, list):
                    for t in topics:
                        if isinstance(t, str) and "/" not in t:  # cross-domain: not ours
                            (d / f"{t}.md").write_text(f"# {t}\n\nfacts\n")
        return root

    def _inventory(self, domains, drop=()):
        """Run the hook against a built root; optionally delete files to break it."""
        root = self._root(domains)
        for rel in drop:
            (root / rel).unlink()
        out, rc = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        return self.h.context(out), rc

    _GOOD = {"description": "Good domain selector.", "roles": {"apply": ["building"]}}

    def test_healthy_domains_inject_nothing(self):
        root = self._root({"alpha": self._GOOD})
        out, rc = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_no_domains_installed_injects_nothing(self):
        ctx, rc = self._inventory({})
        self.assertEqual(rc, 0)
        self.assertEqual(ctx, "")

    def test_missing_knowledge_root_is_not_fatal(self):
        out, rc = self.h.run(
            env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(self.h.root / "nope")})
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_a_problem_lists_every_installed_domain(self):
        ctx, rc = self._inventory({"alpha": self._GOOD}, drop=("alpha/building.md",))
        self.assertEqual(rc, 0)
        self.assertIn("knowledge domains installed", ctx)
        self.assertIn("- alpha: Good domain selector.", ctx)

    def test_event_name(self):
        root = self._root({"zeta": None})
        for event in (None, "SessionStart"):
            out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)}, event=event)
            with self.subTest(event=event):
                self.assertEqual(json.loads(out)["hookSpecificOutput"]["hookEventName"],
                                 "SessionStart")

    def test_flags_missing_topic_file(self):
        ctx, rc = self._inventory({"alpha": self._GOOD}, drop=("alpha/building.md",))
        self.assertEqual(rc, 0)
        self.assertIn("1 problem(s)", ctx)
        self.assertIn("names missing topic 'building'", ctx)

    def test_flags_unknown_role_key(self):
        # Silently ignored by the injection hook — a typo'd role means that role is never
        # seeded, with nothing anywhere reporting it.
        ctx, _ = self._inventory(
            {"alpha": {"description": "d", "roles": {"profile": ["building"]}}})
        self.assertIn("maps unknown role 'profile'", ctx)

    def test_flags_missing_description_as_unusable(self):
        # No description → propose has nothing to weigh, so the domain is unlikely to be picked.
        ctx, _ = self._inventory({"alpha": {"roles": {"apply": ["building"]}}})
        self.assertIn("- alpha: (unusable)", ctx)
        self.assertIn("no description", ctx)

    def test_flags_absent_manifest(self):
        ctx, _ = self._inventory({"alpha": None})
        self.assertIn("- alpha: (unusable)", ctx)
        self.assertIn("no manifest.json", ctx)

    def test_flags_unparseable_manifest(self):
        ctx, rc = self._inventory({"alpha": "{not json"})
        self.assertEqual(rc, 0)
        self.assertIn("unreadable", ctx)

    def test_flags_non_object_manifest(self):
        ctx, _ = self._inventory({"alpha": "[1,2,3]"})
        self.assertIn("not a JSON object", ctx)

    def test_flags_missing_roles_map(self):
        ctx, _ = self._inventory({"alpha": {"description": "d"}})
        self.assertIn("no roles map", ctx)

    def test_flags_non_list_role_value(self):
        ctx, _ = self._inventory({"alpha": {"description": "d", "roles": {"apply": "x"}}})
        self.assertIn("does not map to a list", ctx)

    def test_problem_note_explains_the_fail_open_consequence(self):
        # The note is the whole point: the operator must know silence afterwards is not OK.
        ctx, _ = self._inventory({"alpha": self._GOOD}, drop=("alpha/building.md",))
        self.assertIn("fails open", ctx)

    def test_flags_an_acting_role_over_the_injection_cap(self):
        root = self._root({"alpha": {"description": "d",
                                     "roles": {"apply": ["building"], "verify": ["small"]}}})
        (root / "alpha" / "building.md").write_text("x" * 12000)
        out, rc = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        ctx = self.h.context(out)
        self.assertEqual(rc, 0)
        self.assertIn("1 problem(s)", ctx)
        self.assertIn("role 'apply' topics total", ctx)
        self.assertIn("injection cap", ctx)
        self.assertNotIn("role 'verify' topics total", ctx)

    def test_flags_an_intent_that_pushes_a_role_over_the_cap(self):
        # Each hook is capped on its own: the domain block alone counts, including what the
        # manifest's intents map adds in that intent's cycles.
        root = self._root({"alpha": {"description": "d", "roles": {"apply": ["small"]},
                                     "intents": {"refactor": {"apply": ["big"]}}}})
        (root / "alpha" / "small.md").write_text("x" * 6000)
        (root / "alpha" / "big.md").write_text("y" * 6000)
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        ctx = self.h.context(out)
        self.assertIn("1 problem(s)", ctx)
        self.assertIn("in a refactor cycle", ctx)

    def test_flags_malformed_claim_evidence(self):
        good = [{"any_of": [".nsys-rep"], "describe": "an nsys capture"}]
        root = self._root({"alpha": {"description": "d", "roles": {"apply": ["small"]},
                                     "claim_evidence": {"objective": good, "speed": good,
                                                        "baseline": [{"any_of": ["nsys-rep"]}]}},
                           "beta": {"description": "d", "roles": {"apply": ["small"]},
                                    "claim_evidence": {"objective": good}}})
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        ctx = self.h.context(out)
        self.assertIn("2 problem(s)", ctx)
        self.assertIn("unknown claim kind 'speed'", ctx)
        self.assertIn("claim_evidence.baseline has an item", ctx)

    def test_flags_a_bad_intents_map(self):
        root = self._root({"alpha": {"description": "d", "roles": {"apply": ["small"]},
                                     "intents": {"speedup": {"apply": ["small"]},
                                                 "refactor": {"propose": ["small"],
                                                              "apply": ["gone"]}}}})
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        ctx = self.h.context(out)
        self.assertIn("unknown intent 'speedup'", ctx)
        self.assertIn("intents.refactor maps role 'propose'", ctx)
        self.assertIn("intents.refactor.apply names missing or malformed topic 'gone'", ctx)

    def _with_base(self, base, child=None):
        domains = {"core": base}
        if child is not None:
            domains["lang"] = child
        root = self._root(domains)
        (root / "core" / "shared.md").write_text("# shared\n\nfacts\n")
        out, rc = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertEqual(rc, 0)
        return self.h.context(out)

    _CHILD = {"description": "Lang selector.", "roles": {"apply": ["core/shared", "own"]}}

    def test_a_base_is_listed_with_the_domains_built_on_it(self):
        self.assertEqual(self._with_base({"abstract": True}, self._CHILD), "")
        root = self.h.root / "kroot"
        (root / "zeta").mkdir()                # a broken domain beside them: the list shows
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        ctx = self.h.context(out)
        self.assertIn("- core: (base, not selectable — built on by lang)", ctx)
        self.assertIn("1 problem(s)", ctx)

    def test_a_base_nothing_builds_on_is_a_problem(self):
        ctx = self._with_base({"abstract": True})
        self.assertIn("1 problem(s)", ctx)
        self.assertIn("nothing in it reaches a role", ctx)

    def test_a_bases_own_role_map_is_a_problem(self):
        ctx = self._with_base({"abstract": True, "roles": {"apply": ["shared"]}}, self._CHILD)
        self.assertIn("a base's roles map is never read", ctx)

    def test_a_non_boolean_abstract_is_a_problem(self):
        ctx = self._with_base({"abstract": "yes", "description": "d",
                               "roles": {"apply": ["shared"]}})
        self.assertIn("abstract is not true or false", ctx)

    def test_propose_topics_are_not_size_checked(self):
        # propose reads its topics itself; nothing is injected, so there is no cap to hit.
        root = self._root({"alpha": {"description": "d", "roles": {"propose": ["big"]}}})
        (root / "alpha" / "big.md").write_text("x" * 12000)
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertNotIn("injection cap", self.h.context(out))

    def test_cross_domain_topic_resolves(self):
        root = self._root({"alpha": self._GOOD,
                           "beta": {"description": "d", "roles": {"apply": ["alpha/building"]}}})
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertNotIn("problem(s)", self.h.context(out))

    def test_flags_missing_cross_domain_topic(self):
        root = self._root({"alpha": self._GOOD,
                           "beta": {"description": "d", "roles": {"apply": ["alpha/nope"]}}})
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertIn("names missing topic 'alpha/nope'", self.h.context(out))

    def test_flags_malformed_topic_name(self):
        root = self._root({"alpha": self._GOOD,
                           "beta": {"description": "d", "roles": {"apply": ["../alpha/building"]}}})
        out, _ = self.h.run(env_overrides={"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        self.assertIn("names malformed topic '../alpha/building'", self.h.context(out))

    def test_one_broken_domain_does_not_hide_the_others(self):
        ctx, _ = self._inventory({"alpha": self._GOOD, "zeta": None})
        self.assertIn("- alpha: Good domain selector.", ctx)
        self.assertIn("- zeta: (unusable)", ctx)



class ShippedKnowledgeFits(unittest.TestCase):
    """Every shipped domain's injection fits the cap for every role and intent, with headroom in
    the core's own domains. A domain that names another's topics (a port domain names
    gpu-port's) is measured with them, so an edit to a shared topic that pushes a dependent domain over fails here."""

    HEADROOM = 0.9

    def sizes(self):
        sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
        import _nsight_fold as F
        import _nsight_knowledge as K
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sources = [REPO_ROOT / "agent" / "knowledge"] + sorted(
                REPO_ROOT.glob("integrations/*/agent/knowledge"))
            for src in sources:
                for domain in src.iterdir():
                    if domain.is_dir():
                        os.symlink(domain, root / domain.name)
            core = {p.name for p in (REPO_ROOT / "agent" / "knowledge").iterdir() if p.is_dir()}
            saved = K.KNOWLEDGE_ROOT
            K.KNOWLEDGE_ROOT = root
            try:
                for domain in K.installed_domains():
                    manifest = K.read_manifest(domain)
                    if K.is_abstract(manifest):
                        continue
                    for role in K.ACTING_ROLES:
                        for intent in ("",) + tuple(F.INTENTS) + (F.CLOSEOUT_INTENT,):
                            texts = K.domain_topic_texts(domain, K.domain_topics(manifest, role, intent))
                            yield (domain.name, role, intent or "-", domain.name in core,
                                   K.domain_knowledge_len(domain.name, role, texts), K.CONTEXT_CAP)
            finally:
                K.KNOWLEDGE_ROOT = saved

    def test_every_injection_fits_and_the_core_domains_keep_headroom(self):
        over, sizes = [], list(self.sizes())
        self.assertTrue(any(core for _, _, _, core, _, _ in sizes))
        for name, role, intent, core, size, cap in sizes:
            limit = int(cap * self.HEADROOM) if core else cap
            if size > limit:
                over.append(f"{name} {role} ({intent}): {size:,} > {limit:,}")
        self.assertEqual(over, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
