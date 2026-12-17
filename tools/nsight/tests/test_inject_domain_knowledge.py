#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for the SubagentStart injection hooks: agent/hooks/
inject-intent-contract, inject-domain-knowledge and inject-session-findings. Harness.run seeds
a role from all three, as Claude Code does; Harness.run_hook runs one.

inject-domain-knowledge seeds a role with its CYCLE's domain knowledge. One rule: the
cycle's domain is whatever its proposal named (folded from .nsight/events.jsonl). An acting
role (apply/verify/adversary) gets that domain's role-mapped <topic>.md files as factual
additionalContext; a proposal naming none means a generic cycle with nothing injected.

propose is the exception: it CHOOSES the domain, so it is handed the means to choose
(selectors, where the knowledge lives, the previous cycle's domain) and no topic files.

Fail-open: unknown domain/role, no cycle domain, or missing files inject nothing and never
block the role's start. The exception is a cycle domain that does not resolve — the acting
role is warned, since silence there is indistinguishable from a domain with nothing to say.

The hooks read domains from NSIGHT_KNOWLEDGE_ROOT and intent packs from NSIGHT_INTENTS_ROOT (baked
paths in production); the harness points the latter at the repo's agent/intents/. run_hook runs
a hook in this process, as a script with a fresh _nsight_knowledge (it reads both at import);
test_malformed_payload_is_safe runs each as its own process. Tests that
characterize a SHIPPED domain's content point it at the repo's agent/knowledge/ tree; the
multi-domain MECHANISM tests point it at tests/fixtures/knowledge/ (synthetic domains
alpha + beta, with deliberately differing role→topics maps), so they neither break when
real knowledge is reworded nor require any particular domain to ship.
"""
import contextlib
import io
import json
import os
import re
import runpy
import subprocess
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import event, git

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "agent" / "hooks"
# The SubagentStart injection hooks, in agent/settings.json order. Claude Code runs them in
# parallel and delivers each one's additionalContext; a role is seeded with all of them.
INJECTORS = ("inject-intent-contract", "inject-domain-knowledge", "inject-session-findings")
KNOWLEDGE = REPO_ROOT / "agent" / "knowledge"
INTENTS_DIR = REPO_ROOT / "agent" / "intents"
# Synthetic two-domain tree for the multi-domain MECHANISM tests (survey, per-cycle
# override, per-domain role→topics map). Those need two domains with differing role maps;
# pointing them at fixtures rather than shipped knowledge keeps them passing when real
# domains are reworded, added, or moved into a project's own repo.
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "knowledge"


def run_hook(hook, cwd, stdin, knowledge=KNOWLEDGE, intents=INTENTS_DIR):
    """(stdout, exit code) of agent/hooks/<hook> run as `python3 <hook>` in `cwd`, in this
    process: every module from agent/hooks/ is imported afresh under the given roots, and the
    process's modules, environment, cwd and std streams are put back after."""
    saved_modules = {name: mod for name, mod in sys.modules.items()
                     if str(getattr(mod, "__file__", "") or "").startswith(str(HOOKS_DIR))}
    saved_env, saved_cwd, saved_path = dict(os.environ), os.getcwd(), list(sys.path)
    saved_stdin, out = sys.stdin, io.StringIO()
    for name in saved_modules:
        del sys.modules[name]
    os.environ.update(NSIGHT_KNOWLEDGE_ROOT=str(knowledge), NSIGHT_INTENTS_ROOT=str(intents))
    sys.path.insert(0, str(HOOKS_DIR))
    sys.stdin = io.StringIO(stdin)
    code = 0
    try:
        os.chdir(cwd)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            runpy.run_path(str(HOOKS_DIR / hook), run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except Exception:
        code = 1
    finally:
        os.chdir(saved_cwd)
        sys.stdin, sys.path[:] = saved_stdin, saved_path
        os.environ.clear()
        os.environ.update(saved_env)
        for name in [n for n, m in sys.modules.items()
                     if str(getattr(m, "__file__", "") or "").startswith(str(HOOKS_DIR))]:
            del sys.modules[name]
        sys.modules.update(saved_modules)
    return out.getvalue(), code


def _payload(role):
    return json.dumps({"hook_event_name": "SubagentStart", "agent_type": role})


class Harness:
    """A temp git repo with an optional .nsight/events.jsonl whose fold supplies the CYCLE
    domain — the only thing that selects knowledge."""

    def __init__(self, cycle_domain=None, knowledge=KNOWLEDGE, intents=INTENTS_DIR):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.knowledge = knowledge
        self.intents = intents
        git(self.root, "init", "-q")
        (self.root / ".nsight").mkdir()
        if cycle_domain is not None:
            self.propose(cycle_domain)

    def propose(self, cycle_domain, intent="advance"):
        """Append a propose event naming a cycle domain and intent — the real path the values
        travel (proposal → fold cycle_domain/cycle_intent → this hook), not a stubbed fold."""
        proposal = {"requires_confirmation": False, "intent": intent}
        if cycle_domain:
            proposal["domain"] = cycle_domain
        log = self.root / ".nsight" / "events.jsonl"
        if log.exists():
            # Close the cycle in flight, so this propose has a propose_required to drain.
            events = [event("apply", {"outcome": "reset"})]
        else:
            events = [event("seed", {})]
            if intent != "baseline":
                # The session's first proposal is the baseline: put one ahead, so this proposal
                # runs under the intent it names.
                events += [event("propose", {"proposal": {"intent": "baseline"}}),
                           event("apply", {"outcome": "reset"})]
        events.append(event("propose", {"proposal": proposal}))
        self.append(events)

    def append(self, events):
        with (self.root / ".nsight" / "events.jsonl").open("a") as f:
            f.writelines(json.dumps(ev) + "\n" for ev in events)

    def close(self):
        self._tmp.cleanup()

    def run_hook(self, hook, agent_type):
        """One injection hook's (stdout, returncode)."""
        return run_hook(hook, self.root, _payload(agent_type), self.knowledge, self.intents)

    def run(self, agent_type):
        """What the role is seeded with: every injection hook's context, as one hook output
        ('' when none injects anything), and the worst return code."""
        contexts, rc = [], 0
        for hook in INJECTORS:
            out, code = self.run_hook(hook, agent_type)
            rc = rc or code
            ctx = self.context(out)
            if ctx:
                contexts.append(ctx)
        if not contexts:
            return "", rc
        return json.dumps({"hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": "\n\n".join(contexts)}}), rc

    @staticmethod
    def context(stdout):
        if not stdout.strip():
            return None
        return json.loads(stdout)["hookSpecificOutput"]["additionalContext"]


class InjectTestCase(unittest.TestCase):
    def _harness(self, cycle_domain=None, knowledge=KNOWLEDGE, intents=INTENTS_DIR):
        h = Harness(cycle_domain, knowledge, intents)
        self.addCleanup(h.close)
        return h

    def _fixture(self, cycle_domain=None):
        """A harness over the synthetic two-domain fixture tree."""
        return self._harness(cycle_domain, knowledge=FIXTURES)


def sources(ctx):
    """The files the injected blocks of CTX were read from, as each block's Sources line names
    them."""
    return [f for line in re.findall(r"^Sources, under [^:]*: (.*)$", ctx or "", re.M)
            for f in line.split(", ")]


class TestDomainCuda(InjectTestCase):
    """cuda content, reached the only way a role gets facts: its cycle's proposal named it."""

    def test_each_acting_role_is_handed_its_manifest_topics(self):
        roles = json.loads((KNOWLEDGE / "cuda" / "manifest.json").read_text())["roles"]
        for role in ("apply", "verify", "adversary"):
            with self.subTest(role=role):
                h = self._harness(cycle_domain="cuda")
                ctx = h.context(h.run(role)[0])
                self.assertIn("cuda domain knowledge", ctx)
                self.assertIn("for the %s role" % role, ctx)
                self.assertEqual(sources(ctx), ["cuda/%s.md" % t for t in roles[role]])

    def test_propose_is_handed_no_topic_files(self):
        # propose CHOOSES the domain, so it is seeded with none of any domain's facts —
        # pre-loading one would bias the choice. It gets selectors + where to read instead.
        h = self._harness(cycle_domain="cuda")
        ctx = h.context(h.run("propose")[0])
        self.assertEqual(sources(ctx), [])
        self.assertIn("knowledge domains available", ctx)

    def test_checks_for_some_changes_are_named_to_the_measuring_roles_not_injected(self):
        # A fusion, a phase claim and added NVTX ranges each have their own checks; verify and
        # adversary are named the file on every intent and read it for a change of that kind.
        baked = "/usr/local/share/nsight/knowledge/cuda/"
        files = ("reference/fusion.md", "reference/attribution.md", "instrumentation.md")
        for f in files:
            self.assertTrue((KNOWLEDGE / "cuda" / f).is_file(), f)
        for intent in ("advance", "refactor", "harden"):
            for role in ("verify", "adversary"):
                h = self._harness()
                h.propose("cuda", intent=intent)
                ctx = h.context(h.run(role)[0])
                for f in files:
                    self.assertIn(baked + f, ctx, f"{intent}/{role}")
                for f in files:
                    self.assertNotIn("cuda/" + f, sources(ctx), f"{intent}/{role}")

    def test_instrumentation_is_injected_into_apply_on_refactor_cycles_only(self):
        h = self._harness()
        h.propose("cuda", intent="refactor")
        self.assertIn("cuda/instrumentation.md", sources(h.context(h.run("apply")[0])))
        h = self._harness()
        h.propose("cuda", intent="advance")
        self.assertNotIn("cuda/instrumentation.md", sources(h.context(h.run("apply")[0])))


class _PortDomain:
    """A language domain built on the gpu-port base: every acting role gets gpu-port's overview
    and the role's brief from there, then the language's overview. The reference/ files of both,
    and the targeting and residency topics, are named by absolute path and never injected.
    Subclasses name the domain, its overview heading, its reference files and how its overview
    states silent failures."""

    BASE = KNOWLEDGE / "gpu-port"
    BASE_BAKED = "/usr/local/share/nsight/knowledge/gpu-port/"
    BRIEFS = {"apply": "# Applying a port step", "verify": "# Verifying a port step",
              "adversary": "# Auditing a port step"}

    @property
    def DIR(self):
        return KNOWLEDGE / self.DOMAIN

    @property
    def BAKED(self):
        return f"/usr/local/share/nsight/knowledge/{self.DOMAIN}/"

    def _ctx(self, role):
        h = self._harness(cycle_domain=self.DOMAIN)
        return h.context(h.run(role)[0])

    def test_every_acting_role_gets_both_overviews(self):
        for role in self.BRIEFS:
            ctx = self._ctx(role)
            for heading in self.OVERVIEWS:
                self.assertIn(heading, ctx, role)
            self.assertLess(ctx.index(self.OVERVIEWS[0]), ctx.index(self.OVERVIEWS[1]), role)

    def test_each_role_gets_only_its_own_brief(self):
        for role in self.BRIEFS:
            ctx = self._ctx(role)
            for other, heading in self.BRIEFS.items():
                (self.assertIn if other == role else self.assertNotIn)(heading, ctx, role)

    def test_apply_is_named_the_reference_for_each_kind_of_change(self):
        ctx = self._ctx("apply")
        for baked, d, files in (
                (self.BASE_BAKED, self.BASE, ("device-code", "building", "correctness",
                                              "comparison", "refactoring", "directives")),
                (self.BAKED, self.DIR, self.REFERENCES)):
            self.assertIn(f"{baked}reference/", ctx)
            for f in files:
                self.assertIn(f"`{f}.md`", ctx)
                self.assertTrue((d / "reference" / f"{f}.md").is_file(), f)

    def test_every_acting_role_is_told_how_the_language_fails_silently(self):
        for role in self.BRIEFS:
            ctx = self._ctx(role)
            for marker in self.SILENT:
                self.assertIn(marker, ctx, role)

    def test_verify_and_adversary_can_judge_a_regressing_step(self):
        # A partial port is expected to be slower until its data is resident; both roles that
        # measure and adjudicate a regression are told the mechanism and where its detail is.
        for role in ("verify", "adversary"):
            ctx = self._ctx(role)
            self.assertIn("residency cost", ctx.lower(), role)
            self.assertIn(f"{self.BASE_BAKED}residency.md", ctx, role)
            self.assertIn(f"{self.BASE_BAKED}reference/measurement.md", ctx, role)

    def test_unmapped_files_are_never_injected(self):
        injected = "".join(self._ctx(r) or "" for r in self.BRIEFS)
        unmapped = (list((self.DIR / "reference").glob("*.md"))
                    + list((self.BASE / "reference").glob("*.md"))
                    + [self.BASE / "residency.md", self.BASE / "targeting.md",
                       self.DIR / "targeting.md"])
        for f in unmapped:
            self.assertNotIn(f.read_text().splitlines()[0], injected, f.name)

    def test_acting_roles_get_the_text_under_every_intent(self):
        # Every intent's cycle hands each acting role the overviews themselves, not the file list.
        for intent in ("advance", "refactor", "harden"):
            h = self._harness()
            h.propose(self.DOMAIN, intent=intent)
            for role in self.BRIEFS:
                ctx = h.context(h.run(role)[0])
                self.assertIn(self.OVERVIEWS[1], ctx, f"{intent}/{role}")
                self.assertNotIn("too large to inject", ctx, f"{intent}/{role}")

    def test_propose_is_pointed_to_the_base_and_the_language_topics(self):
        h = self._harness(cycle_domain=self.DOMAIN)
        ctx = h.context(h.run("propose")[0])
        for path in (self.BASE / "strategies.md", self.BASE / "targeting.md",
                     self.BASE / "residency.md", self.DIR / "targeting.md"):
            self.assertIn(f"Read in full before proposing under it: {path}", ctx)
        self.assertNotIn("- gpu-port:", ctx)

    def test_no_relative_reference_paths(self):
        # Acting roles are not told the knowledge root; a relative path does not resolve.
        for f in sorted(list(self.DIR.rglob("*.md")) + list(self.BASE.rglob("*.md"))):
            self.assertNotRegex(f.read_text(), r"(?<![/\w])`reference/",
                                f"{f.name} has a relative reference/ path")


class TestDomainFortranGpu(_PortDomain, InjectTestCase):
    DOMAIN = "fortran-gpu"
    OVERVIEWS = ("# A GPU port cycle", "# Porting Fortran to the GPU")
    REFERENCES = ("translation", "building", "focused-test", "refactoring", "device-memory",
                  "other-routes")
    SILENT = ("## What fails silently in Fortran", "`-cpp`")


class TestDomainCppGpu(_PortDomain, InjectTestCase):
    DOMAIN = "cpp-gpu"
    OVERVIEWS = ("# A GPU port cycle", "# Porting C and C++ to the GPU")
    REFERENCES = ("device-code", "data", "building", "focused-test", "refactoring",
                  "other-routes", "kokkos")
    SILENT = ("## What fails silently in C and C++", "`__host__ __device__`")

    def test_both_language_domains_share_the_base_files(self):
        fortran = self._harness(cycle_domain="fortran-gpu")
        cpp = self._harness(cycle_domain="cpp-gpu")
        for role in self.BRIEFS:
            f, c = fortran.context(fortran.run(role)[0]), cpp.context(cpp.run(role)[0])
            for marker in (self.OVERVIEWS[0], self.BRIEFS[role]):
                self.assertIn(marker, f, role)
                self.assertIn(marker, c, role)
            self.assertNotIn("Porting Fortran", c, role)
            self.assertNotIn("Porting C and C++", f, role)


class TestReferenceLinks(unittest.TestCase):
    """The shipped knowledge, the core's and every integration's domains in one tree as the image
    bakes it: every absolute path into the baked knowledge tree names a file the tree ships, and
    every topic a manifest names exists. Acting roles are not told the knowledge root, so a
    relative path in a topic does not resolve for them."""

    BAKED = "/usr/local/share/nsight/knowledge/"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "knowledge"
        cls.root.mkdir()
        for src in [KNOWLEDGE] + sorted(REPO_ROOT.glob("integrations/*/agent/knowledge")):
            for domain in sorted(src.iterdir()):
                if domain.is_dir():
                    shutil.copytree(domain, cls.root / domain.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_bare_names_resolve_in_a_directory_the_file_names(self):
        # A brief names a directory once, then its files by bare name; each such name resolves
        # in one of the directories the file names (or its own). OTHER names files that are not
        # knowledge: an integration's problem prompt.
        import re
        OTHER = {"prompt.md"}
        for f in sorted(self.root.rglob("*.md")):
            text = f.read_text()
            dirs = [self.root / d[len(self.BAKED):]
                    for d in re.findall(re.escape(self.BAKED) + r"[\w/.-]+/", text)]
            if not dirs:
                continue
            for name in re.findall(r"`([\w-]+\.md)`", text):
                if name not in OTHER:
                    self.assertTrue(any((d / name).is_file() for d in dirs + [f.parent]),
                                    f"{f.relative_to(self.root)} names {name} in no directory "
                                    "it names")

    def test_absolute_links_resolve(self):
        import re
        for f in sorted(self.root.rglob("*.md")):
            for path in re.findall(re.escape(self.BAKED) + r"[\w/.-]+\.md", f.read_text()):
                self.assertTrue((self.root / path[len(self.BAKED):]).is_file(),
                                f"{f.relative_to(self.root)} points to missing {path}")

    def test_every_topic_a_manifest_names_exists(self):
        sys.path.insert(0, str(HOOKS_DIR))
        self.addCleanup(sys.path.remove, str(HOOKS_DIR))
        import _nsight_knowledge as K
        for domain in sorted(d for d in self.root.iterdir() if d.is_dir()):
            manifest = K.read_manifest(domain)
            maps = [manifest.get("roles")] + list((manifest.get("intents") or {}).values())
            for mapping in maps:
                for role in (mapping or {}):
                    for topic in K.manifest_topics(mapping, role):
                        path = K.topic_path(domain, topic)
                        self.assertTrue(path is not None and path.is_file(),
                                        f"{domain.name}/manifest.json: {role} names {topic}")


class TestCycleDomainIsTheOnlySelector(InjectTestCase):
    """One rule: the cycle's domain is whatever its proposal named. The roles ACTING on that
    proposal are seeded with it; a proposal that named none means a generic cycle. There is
    no session-level default — a domain guessed at FRONT would govern every later cycle,
    which is the rigidity per-cycle domains exist to remove."""

    def test_acting_roles_get_the_cycle_domain(self):
        h = self._fixture(cycle_domain="beta")
        for role in ("apply", "verify", "adversary"):
            ctx = h.context(h.run(role)[0])
            self.assertIn(f"===== BEGIN beta domain knowledge — facts for the {role} role "
                          "this cycle =====", ctx, role)
            self.assertNotIn("alpha domain knowledge", ctx, role)

    def test_cycle_domain_supplies_that_domains_topic_map(self):
        # beta maps verify→[three]; alpha maps verify→[two]. The cycle's domain owns the
        # role→topics mapping, not just the topic files.
        h = self._fixture(cycle_domain="beta")
        ctx = h.context(h.run("verify")[0])
        self.assertIn("BETA-THREE-MARKER", ctx)
        self.assertNotIn("ALPHA-TWO-MARKER", ctx)

    def test_proposal_naming_none_yields_a_generic_cycle(self):
        # A proposal with no domain field: the acting roles get NOTHING, not a default.
        h = self._harness(cycle_domain="")
        out, rc = h.run("verify")
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

    def test_later_proposal_replaces_the_domain(self):
        h = self._fixture(cycle_domain="beta")
        h.propose("alpha")
        ctx = h.context(h.run("apply")[0])
        self.assertIn("BEGIN alpha domain knowledge", ctx)
        self.assertIn("ALPHA-ONE-MARKER", ctx)
        self.assertNotIn("BEGIN beta domain knowledge", ctx)
        self.assertNotIn("BETA-THREE-MARKER", ctx)


class TestProposeDecisionKit(InjectTestCase):
    """propose CHOOSES the cycle's domain, so it is handed the means to choose rather than
    any domain's facts: selectors, where the knowledge lives, and the previous cycle's
    domain stated prominently. Pre-loading one domain would bias the very choice it makes."""

    def test_no_topic_files_are_injected(self):
        h = self._fixture(cycle_domain="beta")
        ctx = h.context(h.run("propose")[0])
        self.assertNotIn("domain knowledge —", ctx)
        self.assertNotIn("ALPHA-ONE-MARKER", ctx)
        self.assertNotIn("BETA-THREE-MARKER", ctx)

    def test_lists_every_installed_domain_with_its_selector(self):
        h = self._fixture()
        ctx = h.context(h.run("propose")[0])
        self.assertIn("knowledge domains available", ctx)
        self.assertIn("- alpha: ", ctx)
        self.assertIn("- beta: ", ctx)
        self.assertIn("ALPHA-SELECTOR", ctx)
        self.assertIn("BETA-SELECTOR", ctx)

    def test_says_where_the_knowledge_lives(self):
        # propose has Read/Glob/Grep; it needs the path and the layout to read deeper.
        h = self._fixture()
        ctx = h.context(h.run("propose")[0])
        self.assertIn(str(FIXTURES), ctx)
        self.assertIn("manifest.json", ctx)

    def test_previous_cycle_is_its_own_line(self):
        h = self._fixture(cycle_domain="beta")
        ctx = h.context(h.run("propose")[0])
        self.assertIn("PREVIOUS CYCLE: beta", ctx)

    def test_previous_cycle_after_a_reseed_is_the_last_proposals(self):
        # The close-out sets the cycle in flight aside; propose after a reseed is still told
        # the domain and intent the last proposal named.
        h = self._fixture(cycle_domain="beta")
        verified = {"verdict": "verified", "evidence_level": "mechanical",
                    "claim": {"kind": "objective", "material": 1.0}}
        h.append([event("apply", {"outcome": "committed", "commit": "c1"}),
                  event("verify", verified), event("adversary", {"verdict": "PASS"}),
                  event("propose", {"outcome": "goal-met"}), event("verify", verified),
                  event("nsight-review", {"verdict": "accept"}), event("reseed", {})])
        ctx = h.context(h.run("propose")[0])
        self.assertIn("PREVIOUS CYCLE: beta", ctx)
        self.assertIn("PREVIOUS CYCLE INTENT: advance", ctx)

    def test_previous_cycle_reported_as_none_at_turn_zero(self):
        h = self._fixture()
        self.assertIn("PREVIOUS CYCLE: none", h.context(h.run("propose")[0]))

    def test_acting_roles_get_no_decision_kit(self):
        # Depth, not breadth: an acting role has no domain decision to make.
        h = self._fixture(cycle_domain="beta")
        for role in ("apply", "verify", "adversary"):
            self.assertNotIn("knowledge domains available", h.context(h.run(role)[0]), role)


class TestUnresolvableCycleDomain(InjectTestCase):
    """A proposal naming a domain that is not installed is an error state, distinct from
    naming none. Warn the role that is about to act without facts — the fail-open path
    would otherwise be indistinguishable from a domain that has nothing to say."""

    def test_warns_the_acting_role(self):
        h = self._harness(cycle_domain="acme-dsp")
        ctx = h.context(h.run("apply")[0])
        self.assertIn("WARNING: no knowledge available for domain 'acme-dsp'", ctx)
        self.assertIn("not installed", ctx)

    def test_exit_zero_never_blocks_the_spawn(self):
        h = self._harness(cycle_domain="acme-dsp")
        _, rc = h.run("apply")
        self.assertEqual(rc, 0)

    def test_propose_is_not_warned_by_a_stale_name(self):
        # propose reads the prior cycle as signal only; an unknown prior name is not its
        # error to answer for. It still gets its decision kit.
        h = self._harness(cycle_domain="acme-dsp")
        ctx = h.context(h.run("propose")[0])
        self.assertNotIn("WARNING", ctx)
        self.assertIn("knowledge domains available", ctx)


class TestMalformedDomainNames(InjectTestCase):
    """A proposal's domain is model-authored text used to locate a directory, so it is
    validated before it becomes a path, and every way it can fail to deliver facts is
    reported rather than silently yielding an unseeded role."""

    def _tree(self, domains, extra=None):
        """Build a knowledge root; `extra` writes dirs OUTSIDE it (traversal targets)."""
        root = self.h.root / "kroot"
        for name, manifest in domains.items():
            d = root / name
            d.mkdir(parents=True)
            (d / "manifest.json").write_text(manifest if isinstance(manifest, str)
                                             else json.dumps(manifest))
            if isinstance(manifest, dict):
                for topics in (manifest.get("roles") or {}).values():
                    for t in topics:
                        (d / f"{t}.md").write_text(f"MARKER-{name}-{t}\n")
        for name, manifest in (extra or {}).items():
            d = self.h.root / name
            d.mkdir(parents=True)
            (d / "manifest.json").write_text(json.dumps(manifest))
            for topics in (manifest.get("roles") or {}).values():
                for t in topics:
                    (d / f"{t}.md").write_text("OUT-OF-TREE-CONTENT\n")
        return root

    def _run(self, root, domain, role="apply"):
        self.h.propose(domain)
        return run_hook("inject-domain-knowledge", self.h.root, _payload(role), root)

    _OK = {"description": "d", "roles": {"apply": ["t"]}}

    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_traversal_out_of_the_knowledge_root_is_refused(self):
        # The name reaches the hook from a proposal. Naive path joining would resolve
        # '../outside' to a real sibling directory holding a valid manifest; the validated
        # lookup must refuse it and report no facts instead of injecting the other tree.
        root = self._tree({"good": self._OK},
                          extra={"outside": {"description": "x", "roles": {"apply": ["leak"]}}})
        # Prove the traversal target really is reachable by naive joining, so the test would
        # fail loudly if the validation were dropped.
        self.assertTrue((root / ".." / "outside" / "manifest.json").is_file())
        out, rc = self._run(root, "../outside")
        self.assertEqual(rc, 0)
        ctx = Harness.context(out)
        self.assertNotIn("OUT-OF-TREE-CONTENT", ctx)
        self.assertIn("WARNING: no knowledge available", ctx)

    def test_a_nested_path_name_cannot_reach_a_subdirectory(self):
        # 'good/sub' must not resolve: only a single plain name directly under the root is a
        # domain. Naive joining would find it, so this pins the separator check itself.
        root = self._tree({"good": self._OK})
        sub = root / "good" / "sub"
        sub.mkdir()
        (sub / "manifest.json").write_text(json.dumps({"description": "s",
                                                       "roles": {"apply": ["t"]}}))
        (sub / "t.md").write_text("OUT-OF-TREE-CONTENT\n")
        self.assertTrue((root / "good/sub" / "manifest.json").is_file())
        ctx = Harness.context(self._run(root, "good/sub")[0])
        self.assertNotIn("OUT-OF-TREE-CONTENT", ctx)
        self.assertIn("WARNING: no knowledge available", ctx)

    def test_absolute_looking_and_dot_names_are_refused(self):
        root = self._tree({"good": self._OK})
        for bad in ("/etc", "..", ".", "a/b"):
            with self.subTest(name=bad):
                h = Harness()
                self.addCleanup(h.close)
                h.propose(bad)
                out, rc = run_hook("inject-domain-knowledge", h.root, _payload("apply"), root)
                self.assertEqual(rc, 0)
                self.assertIn("WARNING: no knowledge available", Harness.context(out))

    def test_a_domain_directory_is_reachable_regardless_of_case(self):
        # A proposal's domain is lowercased when recorded, so a domain shipped as MixedCase
        # would otherwise be unusable — and unusable SILENTLY, via the fail-open path.
        root = self._tree({"MixedCase": {"description": "d", "roles": {"apply": ["t"]}}})
        ctx = Harness.context(self._run(root, "MixedCase")[0])
        self.assertIn("MARKER-MixedCase-t", ctx)

    def test_unparseable_manifest_warns_rather_than_injecting_nothing(self):
        root = self._tree({"bad": "{not json"})
        ctx = Harness.context(self._run(root, "bad")[0])
        self.assertIn("WARNING: no knowledge available for domain 'bad'", ctx)

    def test_manifest_not_mapping_this_role_warns(self):
        # The domain exists and is readable, but has nothing for this role: the role would
        # otherwise start with no facts and no way to tell that from an empty domain.
        root = self._tree({"onlyapply": {"description": "d", "roles": {"apply": ["t"]}}})
        ctx = Harness.context(self._run(root, "onlyapply", role="verify")[0])
        self.assertIn("WARNING: no knowledge available for domain 'onlyapply'", ctx)

    def test_a_domain_with_no_description_is_still_offered_to_propose(self):
        # It IS selectable — the acting roles get its facts — so hiding it from propose
        # would make propose unable to name a domain that works.
        root = self._tree({"nodesc": {"roles": {"apply": ["t"]}}})
        self.h.propose("")
        out, _ = run_hook("inject-domain-knowledge", self.h.root, _payload("propose"), root)
        ctx = Harness.context(out)
        self.assertIn("- nodesc:", ctx)
        self.assertIn("no description", ctx)

    def test_propose_gets_only_the_intent_menu_when_no_domains_are_installed(self):
        # Every proposal names an intent, so the menu is owed even with nothing to choose
        # among for the domain.
        root = self.h.root / "empty"
        root.mkdir()
        self.h.propose("")
        self.h.knowledge = root
        out, rc = self.h.run("propose")
        self.assertEqual(rc, 0)
        ctx = Harness.context(out)
        self.assertIn("cycle intents", ctx)
        self.assertNotIn("knowledge domains available", ctx)


class TestCrossDomainTopics(InjectTestCase):
    """A manifest topic `<domain>/<topic>` is another installed domain's topic: shared, not
    copied. Both segments are plain names and the other domain is a sibling, so a manifest
    cannot reach outside the knowledge root."""

    def _root(self, roles, extra_files=()):
        h = self._harness(cycle_domain="mine")
        self.h = h
        root = h.root / "kroot"
        (root / "mine").mkdir(parents=True)
        (root / "theirs").mkdir()
        (root / "mine" / "own.md").write_text("MARKER-mine-own\n")
        (root / "theirs" / "shared.md").write_text("MARKER-theirs-shared\n")
        (h.root / "outside.md").write_text("OUT-OF-TREE\n")
        (root / "mine" / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": roles}))
        h.knowledge = root
        return h

    def test_another_domains_topic_is_injected_in_order(self):
        h = self._root({"apply": ["own", "theirs/shared"]})
        ctx = h.context(h.run("apply")[0])
        self.assertLess(ctx.index("MARKER-mine-own"), ctx.index("MARKER-theirs-shared"))

    def test_a_file_named_twice_is_injected_once(self):
        h = self._root({"apply": ["own", "mine/own", "theirs/shared", "own"]})
        ctx = h.context(h.run("apply")[0])
        self.assertEqual(ctx.count("MARKER-mine-own"), 1)
        self.assertEqual(ctx.count("MARKER-theirs-shared"), 1)

    def test_malformed_and_escaping_names_are_skipped(self):
        for bad in ("../outside", "theirs/../../outside", "/abs/x",
                    "theirs/", "/shared", "a/b/c"):
            h = self._root({"apply": ["own", bad]})
            ctx = h.context(h.run("apply")[0]) or ""
            self.assertIn("MARKER-mine-own", ctx, bad)
            self.assertNotIn("OUT-OF-TREE", ctx, bad)


class TestNoInjection(InjectTestCase):
    """The paths that legitimately inject nothing. Each drives the condition it names — a
    harness with no cycle domain returns empty before any other branch is reached, so a test
    that omits `cycle_domain` proves only that the no-domain path works."""

    def test_no_cycle_domain_injects_nothing(self):
        # No proposal has named a domain: a generic cycle.
        h = self._harness()
        out, rc = h.run("verify")
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

    def test_proposal_naming_none_literally_injects_nothing(self):
        h = self._harness(cycle_domain="none")   # 'none' is an explicit no-domain
        out, _ = h.run("verify")
        self.assertEqual(out.strip(), "")

    def test_role_outside_the_four_injects_nothing(self):
        # nsight-notify is not a loop role: no obligation, no domain facts, even under a live
        # cycle domain that maps every real role.
        h = self._harness(cycle_domain="cuda")
        out, _ = h.run("nsight-notify")
        self.assertEqual(out.strip(), "")

    def test_malformed_payload_is_safe(self):
        h = self._harness()
        for hook in INJECTORS:
            proc = subprocess.run(
                [sys.executable, str(HOOKS_DIR / hook)], cwd=h.root, input="not json",
                capture_output=True, text=True,
                env=dict(os.environ, NSIGHT_KNOWLEDGE_ROOT=str(KNOWLEDGE)),
            )
            self.assertEqual(proc.returncode, 0, hook)
            self.assertEqual(proc.stdout.strip(), "", hook)



class TestInjectionCap(InjectTestCase):
    """Claude Code replaces an over-cap additionalContext with a 2,000-character preview and a
    path the role is never told to read. Over the cap, the hook hands over the topic files
    instead."""

    CAP = 10_000

    def _domain(self, sizes):
        """A one-domain tree whose apply role maps topics t0..tN of the given sizes."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        d = root / "big"
        d.mkdir()
        names = [f"t{i}" for i in range(len(sizes))]
        (d / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": {"apply": names}}))
        for n, size in zip(names, sizes):
            body = f"MARKER-{n}\n"
            (d / f"{n}.md").write_text(body + "x" * (size - len(body)))
        return root, d

    def _ctx(self, root):
        h = self._harness(cycle_domain="big", knowledge=root)
        out, rc = h.run("apply")
        self.assertEqual(rc, 0)
        return h.context(out)

    def test_under_the_cap_injects_the_text(self):
        root, _ = self._domain([3000, 3000])
        ctx = self._ctx(root)
        self.assertIn("MARKER-t0", ctx)
        self.assertIn("MARKER-t1", ctx)
        self.assertLessEqual(len(ctx), self.CAP)

    def test_over_the_cap_injects_the_files_to_read(self):
        root, d = self._domain([6000, 6000])
        ctx = self._ctx(root)
        self.assertLessEqual(len(ctx), self.CAP)
        self.assertNotIn("MARKER-t0", ctx)
        self.assertIn("too large to inject", ctx)
        self.assertIn("Read each of these files in full", ctx)
        self.assertLess(ctx.index(str(d / "t0.md")), ctx.index(str(d / "t1.md")))

    def test_missing_topic_is_not_listed(self):
        root, d = self._domain([6000, 6000])
        (d / "t1.md").unlink()
        (d / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": {"apply": ["t0", "t1", "t2"]}}))
        (d / "t2.md").write_text("MARKER-t2\n" + "y" * 6000)
        ctx = self._ctx(root)
        self.assertNotIn(str(d / "t1.md"), ctx)
        self.assertIn(str(d / "t2.md"), ctx)

    def test_cap_is_measured_in_utf16_units(self):
        # Claude Code measures JavaScript string length: a character outside the BMP counts 2.
        root, d = self._domain([10])
        (d / "t0.md").write_text("MARKER-t0\n" + "\U0001F600" * 5000)
        ctx = self._ctx(root)
        self.assertIn("too large to inject", ctx)



class TestCycleIntent(InjectTestCase):
    """Every cycle runs under an intent: the acting roles are handed its contract from
    agent/intents/<intent>/, ahead of the domain's facts; propose is handed the menu."""

    def _with_intent(self, cycle_domain, intent, knowledge=KNOWLEDGE):
        h = self._harness(knowledge=knowledge)
        h.propose(cycle_domain, intent)
        return h

    def test_every_intent_has_a_pack_with_a_description(self):
        sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
        from _nsight_fold import INTENTS
        for intent in INTENTS:
            manifest = json.loads((INTENTS_DIR / intent / "manifest.json").read_text())
            self.assertTrue(manifest.get("description", "").strip(), intent)
            for role, topics in manifest.get("roles", {}).items():
                for topic in topics:
                    self.assertTrue((INTENTS_DIR / intent / f"{topic}.md").is_file(),
                                    f"{intent}/{role}/{topic}")

    def test_acting_roles_get_the_intent_contract_and_the_domain(self):
        h = self._with_intent("cuda", "refactor")
        for role in ("apply", "verify", "adversary"):
            ctx = h.context(h.run(role)[0])
            self.assertIn("cycle intent: refactor", ctx, role)
            self.assertIn("## Intent: refactor", ctx, role)
            self.assertIn("cuda domain knowledge", ctx, role)

    def test_harden_hands_each_role_its_own_part(self):
        h = self._with_intent("cuda", "harden")
        ctx = {r: h.context(h.run(r)[0]) for r in ("apply", "verify", "adversary")}
        own = {"apply": ("## Applying a harden", "## Writing a gate check"),
               "verify": ("## Verifying a harden", "## Running the witness"),
               "adversary": ("## Auditing a harden",)}
        every = {heading for headings in own.values() for heading in headings}
        for role, c in ctx.items():
            self.assertIn("## Intent: harden", c)
            for heading in every:
                (self.assertIn if heading in own[role] else self.assertNotIn)(heading, c, role)
            self.assertNotIn("## Proposing a harden", c, role)
        # The adversary judges the witness run; verify's method is named, not injected.
        self.assertIn("harden/witness.md", ctx["adversary"])

    def test_propose_is_pointed_to_how_to_propose_a_harden(self):
        h = self._with_intent("cuda", "advance")
        ctx = h.context(h.run("propose")[0])
        path = INTENTS_DIR / "harden" / "propose.md"
        self.assertIn(f"Read before proposing it: {path}", ctx)
        self.assertNotIn("## Proposing a harden", ctx)
        self.assertIn("requires_confirmation: true", path.read_text())

    def test_closeout_measurement_hands_verify_its_contract(self):
        h = self._harness()
        events = [
            {"role": "seed", "outcome": {}},
            {"role": "propose", "outcome": {"proposal": {"intent": "baseline"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": "o1"}},
            {"role": "verify", "outcome": {"verdict": "verified", "claim": {"kind": "baseline"}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}},
            {"role": "propose", "outcome": {"proposal": {"intent": "advance", "domain": "cuda"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": "c1"}},
            {"role": "verify", "outcome": {"verdict": "verified", "claim": {"kind": "objective"}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}},
            {"role": "propose", "outcome": {"outcome": "no-move"}},
        ]
        h.append([event(ev["role"], ev["outcome"]) for ev in events])
        ctx = h.context(h.run("verify")[0])
        self.assertIn("cycle intent: e2e", ctx)
        self.assertIn("## Close-out: origin against HEAD", ctx)
        self.assertNotIn("cuda domain knowledge", ctx)
        # It is not on propose's menu.
        self.assertNotIn("- e2e:", h.context(h.run("propose")[0]))

    def test_intent_contract_reaches_a_cycle_with_no_domain(self):
        h = self._with_intent("", "baseline")
        ctx = h.context(h.run("apply")[0])
        self.assertIn("## Intent: baseline", ctx)
        self.assertNotIn("domain knowledge", ctx)

    def test_advance_adds_no_contract_block(self):
        # advance is the role bodies' own default: its pack maps no role.
        h = self._with_intent("cuda", "advance")
        self.assertNotIn("cycle intent:", h.context(h.run("verify")[0]))

    def test_propose_gets_the_menu_and_no_contract(self):
        h = self._with_intent("cuda", "refactor")
        ctx = h.context(h.run("propose")[0])
        for intent in ("baseline", "advance", "refactor"):
            self.assertIn(f"- {intent}: ", ctx)
        self.assertIn("PREVIOUS CYCLE INTENT: refactor", ctx)
        self.assertNotIn("## Intent:", ctx)

    def test_propose_is_told_why_its_last_proposal_was_refused(self):
        h = self._with_intent("cuda", "advance")
        # The advance cycle ended in an apply reset: propose_required is open again.
        h.append([event("apply", {"outcome": "reset"}), event("propose", {
            "refused": "proposal intent 'speedup' is not one of baseline, advance, refactor"})])
        ctx = h.context(h.run("propose")[0])
        self.assertIn("YOUR LAST PROPOSAL WAS NOT RECORDED: proposal intent 'speedup'", ctx)

    def test_menu_at_turn_zero(self):
        h = self._harness()
        self.assertIn("PREVIOUS CYCLE INTENT: none", h.context(h.run("propose")[0]))

    def test_an_intent_pack_in_the_knowledge_tree_is_a_domain_not_an_intent(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        (root / "refactor").mkdir()
        (root / "refactor" / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": {"apply": ["contract"]}}))
        (root / "refactor" / "contract.md").write_text("SHADOW-CONTRACT\n")
        empty = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(lambda: __import__("shutil").rmtree(empty))
        h = self._harness(knowledge=root, intents=empty)
        h.propose("", "refactor")
        self.assertEqual(h.run_hook("inject-intent-contract", "apply")[0].strip(), "")


class TestDomainIntentTopics(InjectTestCase):
    """A domain manifest's `intents` map adds that domain's own topics for one intent and
    role, after the domain's role topics. Fixture domain beta maps refactor → apply → four."""

    def _beta(self, intent):
        h = self._harness(knowledge=FIXTURES)
        h.propose("beta", intent)
        return h

    def test_added_for_the_mapped_intent_and_role(self):
        h = self._beta("refactor")
        ctx = h.context(h.run("apply")[0])
        self.assertIn("BETA-FOUR-MARKER", ctx)
        self.assertLess(ctx.index("BETA-THREE-MARKER"), ctx.index("BETA-FOUR-MARKER"))

    def test_absent_for_another_intent_or_role(self):
        h = self._beta("advance")
        self.assertNotIn("BETA-FOUR-MARKER", h.context(h.run("apply")[0]))
        h = self._beta("refactor")
        self.assertNotIn("BETA-FOUR-MARKER", h.context(h.run("verify")[0]))


class TestFindingsInjection(InjectTestCase):
    """propose sees every open finding; an acting role sees the process findings addressed to it."""

    def _with_findings(self):
        h = self._harness()
        h.propose("cuda", "advance")
        h.append([
            event("apply", {"outcome": "committed", "commit": "x1"}),
            event("verify", {"verdict": "verified", "claim": {"material": 1}}),
            event("adversary", {"verdict": "FLAG", "findings": [
                {"type": "coverage", "text": "COVERAGE-GAP-MARKER"},
                {"type": "process", "text": "VERIFY-LESSON-MARKER", "roles": ["verify"]}]}),
        ])
        return h

    def test_propose_sees_all_open_findings(self):
        h = self._with_findings()
        ctx = h.context(h.run("propose")[0])
        self.assertIn("F-1 [coverage] COVERAGE-GAP-MARKER", ctx)
        self.assertIn("F-2 [process] VERIFY-LESSON-MARKER", ctx)

    def test_acting_roles_see_only_their_process_findings(self):
        h = self._with_findings()
        verify = h.context(h.run("verify")[0])
        self.assertIn("VERIFY-LESSON-MARKER", verify)
        self.assertNotIn("COVERAGE-GAP-MARKER", verify)
        self.assertNotIn("VERIFY-LESSON-MARKER", h.context(h.run("apply")[0]) or "")

    def test_adversary_sees_every_open_finding_to_cite(self):
        h = self._with_findings()
        ctx = h.context(h.run("adversary")[0])
        self.assertIn("F-1 [coverage] COVERAGE-GAP-MARKER", ctx)
        self.assertIn("F-2 [process] VERIFY-LESSON-MARKER", ctx)
        self.assertIn("cite one by id", ctx)


class TestSplitInjection(InjectTestCase):
    """Intent contract, domain facts and session findings come from three hooks. Claude Code caps
    each hook's additionalContext on its own and delivers all of them, in no promised order, so
    each hook carries one kind of content in a block framed to read on its own."""

    def _cycle_with_findings(self, knowledge=KNOWLEDGE, domain="cuda", intent="refactor"):
        h = self._harness(knowledge=knowledge)
        h.propose(domain, intent)
        h.append([
            event("apply", {"outcome": "committed", "commit": "x1"}),
            event("verify", {"verdict": "verified", "claim": {"material": 1}}),
            event("adversary", {"verdict": "FLAG", "findings": [
                {"type": "process", "text": "LESSON-MARKER",
                 "roles": ["apply", "verify", "adversary"]}]}),
            event("propose", {"proposal": {"intent": intent, "domain": domain}}),
        ])
        return h

    def test_registered_for_the_loop_roles(self):
        settings = json.loads((REPO_ROOT / "agent" / "settings.json").read_text())
        entry = next(e for e in settings["hooks"]["SubagentStart"]
                     if e["matcher"] == "propose|apply|verify|adversary")
        commands = [hk["command"] for hk in entry["hooks"]]
        for hook in INJECTORS:
            self.assertIn(f"/usr/local/libexec/nsight/hooks/{hook}", commands, hook)
            self.assertTrue(os.access(HOOKS_DIR / hook, os.X_OK), hook)

    def test_each_hook_carries_one_kind_of_content(self):
        h = self._cycle_with_findings()
        markers = {"inject-intent-contract": "## Intent: refactor",
                   "inject-domain-knowledge": "cuda domain knowledge",
                   "inject-session-findings": "LESSON-MARKER"}
        for role in ("apply", "verify", "adversary"):
            for hook in INJECTORS:
                ctx = h.context(h.run_hook(hook, role)[0])
                for other, marker in markers.items():
                    (self.assertIn if other == hook else self.assertNotIn)(
                        marker, ctx, f"{hook}/{role}")

    def test_propose_gets_each_menu_from_its_own_hook(self):
        h = self._cycle_with_findings()
        markers = {"inject-intent-contract": "cycle intents",
                   "inject-domain-knowledge": "knowledge domains available",
                   "inject-session-findings": "LESSON-MARKER"}
        for hook in INJECTORS:
            ctx = h.context(h.run_hook(hook, "propose")[0])
            for other, marker in markers.items():
                (self.assertIn if other == hook else self.assertNotIn)(marker, ctx, hook)

    def test_every_block_is_framed(self):
        import re
        h = self._cycle_with_findings()
        for role in ("propose", "apply", "verify", "adversary"):
            for hook in INJECTORS:
                ctx = h.context(h.run_hook(hook, role)[0])
                begins = re.findall(r"^===== BEGIN (.+?) — .+ =====$", ctx, re.M)
                ends = re.findall(r"^===== END (.+) =====$", ctx, re.M)
                self.assertEqual(len(begins), 1, f"{hook}/{role}")
                self.assertEqual(begins, ends, f"{hook}/{role}")
                self.assertTrue(ctx.startswith("===== BEGIN "), f"{hook}/{role}")
                self.assertTrue(ctx.endswith(f"===== END {ends[0]} ====="), f"{hook}/{role}")

    def test_injected_topics_name_their_files(self):
        h = self._cycle("cuda", "refactor")
        ctx = h.context(h.run_hook("inject-domain-knowledge", "verify")[0])
        self.assertIn(f"Sources, under {KNOWLEDGE}/: cuda/measurement.md, ", ctx)
        ctx = h.context(h.run_hook("inject-intent-contract", "verify")[0])
        self.assertIn(f"Sources, under {INTENTS_DIR}/: refactor/contract.md", ctx)

    def _cycle(self, domain, intent, knowledge=KNOWLEDGE, intents=INTENTS_DIR):
        h = self._harness(knowledge=knowledge, intents=intents)
        h.propose(domain, intent)
        return h

    def _sized_tree(self, contract, facts):
        """A root holding a knowledge tree (knowledge/) with a domain `big` and an intents tree
        (intents/) with a refactor contract, apply's topic in each the given size."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        pack = root / "intents" / "refactor"
        pack.mkdir(parents=True)
        (pack / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": {"apply": ["contract"]}}))
        (pack / "contract.md").write_text("CONTRACT-MARKER\n" + "c" * contract)
        big = root / "knowledge" / "big"
        big.mkdir(parents=True)
        (big / "manifest.json").write_text(json.dumps(
            {"description": "d", "roles": {"apply": ["facts"]}}))
        (big / "facts.md").write_text("FACTS-MARKER\n" + "f" * facts)
        return root

    def test_each_hook_has_its_own_cap(self):
        # Together over the cap, each under it: both are injected in full.
        root = self._sized_tree(6000, 6000)
        h = self._cycle("big", "refactor", root / "knowledge", root / "intents")
        ctx = h.context(h.run("apply")[0])
        self.assertGreater(len(ctx), 10_000)
        self.assertIn("CONTRACT-MARKER", ctx)
        self.assertIn("FACTS-MARKER", ctx)
        self.assertNotIn("too large to inject", ctx)

    def test_an_over_cap_contract_is_handed_as_files_to_read(self):
        root = self._sized_tree(12000, 100)
        h = self._cycle("big", "refactor", root / "knowledge", root / "intents")
        ctx = h.context(h.run_hook("inject-intent-contract", "apply")[0])
        self.assertLessEqual(len(ctx), 10_000)
        self.assertNotIn("CONTRACT-MARKER", ctx)
        self.assertIn("refactor contract is too large to inject", ctx)
        self.assertIn(str(root / "intents" / "refactor" / "contract.md"), ctx)
        self.assertIn("FACTS-MARKER", h.context(h.run_hook("inject-domain-knowledge", "apply")[0]))

    def test_shipped_intent_contracts_fit_under_every_intent(self):
        # The domain blocks' fit is tests/test_knowledge_inventory.py ShippedKnowledgeFits.
        sys.path.insert(0, str(HOOKS_DIR))
        from _nsight_fold import INTENTS
        domains = sorted(d.name for d in KNOWLEDGE.iterdir() if d.is_dir())
        for domain in domains:
            for intent in INTENTS:
                h = self._cycle(domain, intent)
                for role in ("apply", "verify", "adversary"):
                    ctx = h.context(h.run_hook("inject-intent-contract", role)[0]) or ""
                    self.assertNotIn("too large to inject", ctx, f"{domain}/{intent}/{role}")


class TestBaseDomains(InjectTestCase):
    """A base (`"abstract": true`) holds topics that selectable domains name as
    `<base>/<topic>`. No cycle runs under it: propose is never offered it, and a cycle that
    names it is warned toward the domains built on it."""

    def _tree(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        for name, manifest, files in (
                ("core", {"abstract": True, "description": "CORE-SELECTOR"},
                 {"shared": "MARKER-core-shared", "pick": "MARKER-core-pick"}),
                ("lang", {"description": "LANG-SELECTOR",
                          "roles": {"propose": ["core/pick", "pick", "missing"],
                                    "apply": ["core/shared", "own"]}},
                 {"own": "MARKER-lang-own", "pick": "MARKER-lang-pick"})):
            (root / name).mkdir()
            (root / name / "manifest.json").write_text(json.dumps(manifest))
            for topic, text in files.items():
                (root / name / f"{topic}.md").write_text(text + "\n")
        return root

    def _cycle(self, domain):
        h = self._harness(knowledge=self._tree())
        h.propose(domain, "advance")
        return h

    def test_propose_is_not_offered_a_base(self):
        h = self._cycle("lang")
        ctx = h.context(h.run("propose")[0])
        self.assertIn("- lang: LANG-SELECTOR", ctx)
        self.assertNotIn("- core:", ctx)
        self.assertNotIn("CORE-SELECTOR", ctx)

    def test_propose_is_shown_each_domains_propose_topics_as_files(self):
        h = self._cycle("lang")
        ctx = h.context(h.run("propose")[0])
        self.assertIn(f"  Read in full before proposing under it: {h.knowledge / 'core' / 'pick.md'}", ctx)
        self.assertIn(f"  Read in full before proposing under it: {h.knowledge / 'lang' / 'pick.md'}", ctx)
        self.assertNotIn("missing.md", ctx)
        self.assertNotIn("MARKER-core-pick", ctx)        # named, never injected

    def test_a_domain_built_on_a_base_injects_the_bases_topics(self):
        h = self._cycle("lang")
        ctx = h.context(h.run("apply")[0])
        self.assertLess(ctx.index("MARKER-core-shared"), ctx.index("MARKER-lang-own"))

    def test_a_cycle_naming_a_base_is_warned_toward_its_domains(self):
        h = self._cycle("core")
        for role in ("apply", "verify", "adversary"):
            ctx = h.context(h.run(role)[0])
            self.assertIn("WARNING: no knowledge available for domain 'core'", ctx, role)
            self.assertIn("Name one of the domains built on it: lang.", ctx, role)
            self.assertNotIn("MARKER-core", ctx, role)

    def test_only_a_true_abstract_makes_a_base(self):
        root = self._tree()
        (root / "core" / "manifest.json").write_text(json.dumps(
            {"abstract": "yes", "description": "CORE-SELECTOR", "roles": {"apply": ["shared"]}}))
        h = self._harness(knowledge=root)
        h.propose("core", "advance")
        self.assertIn("- core: CORE-SELECTOR", h.context(h.run("propose")[0]))
        self.assertIn("MARKER-core-shared", h.context(h.run("apply")[0]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
