#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Layering rules of the core, the brokers and the integrations, checked on the AST (R-a to R-h).

libexec/nsightbrokers/ holds the host-only broker code. These rules keep it separable and keep
the tests' patches effective:

R-a  The agent side (every Python file the agent image's Dockerfile copies into
     /usr/local/libexec/nsight/; the image has neither nsightbrokers nor nsight_clonegit) never imports
     `nsightbrokers` or the host's `nsight_clonegit`, nor names either in a string (importlib,
     SourceFileLoader, sys.path tricks), and every `nsight_*` module its body imports
     unconditionally is one the image bakes (a host-only import sits in a function or behind
     a branch the agent never takes).
R-b  Inside nsightbrokers: `wire` and `validate` are leaves (the stdlib, nsight_jobs and each
     other only); each module imports only the siblings below it; the package holds the
     framework alone (wire, validate, records, server, lifecycle, request,
     trees, store, jobspec, budget, substrate, broker): a substrate is an integration's,
     never a module here.
R-c  nsightbrokers calls the flat leaves module-qualified: no `from nsight_safefs import x` and no
     `from nsight_jobs import x`. Tests patch `nsight_safefs.<name>` and `nsight_jobs.<name>`; a
     name copied into another module's globals would never see the patch, and the test
     would pass without testing anything.

R-d  The core never imports an integration: nothing in libexec/ (modules, launchers, the
     nsightbrokers package) or agent/hooks/ imports a package an `integrations/<name>/host/`
     directory holds, and bin/nsight names none after `import` or `from`, so a tree without an
     integration's directory runs. The core's files never name an integration (but those
     whose names are ordinary words, R-g), except the internal agent image layer, which
     installs an integration's tool and is not in the public tree.
R-e  An integration's host code imports the core only through its stable parts: the flat
     nsight_* modules and, of nsightbrokers, broker, substrate, wire, validate, records,
     lifecycle, request, trees, store, jobspec and budget (server only in a launcher or a function named *main); never another integration's
     package.

R-f  An integration's agent/ files (baked into the agent image, which has neither nsightbrokers
     nor any host/ code) import neither nsightbrokers nor a host package of any integration.
R-g  An integration's own files (everything but its tests) never name another integration:
     no message, comment or docstring of one says what another is called. The names `hub`
     and `local` are ordinary words and cannot be checked by name. Operator email (notify) is
     the core's, not an integration: the core and every integration may name it.

R-h  The hook library (agent/hooks/: _nsight_hookio, _nsight_events, _nsight_session_config, _nsight_fold, _nsight_limits,
     _nsight_knowledge, _nsight_session_block, _nsight_hooklib, bottom to top) imports downward only,
     and module-qualified: a test's patch of a name on its module reaches every caller.

Until the package exists these checks pass with nothing to look at; the self-tests at the
bottom build small violating trees in a temp directory and show each rule does fail on
them, so "vacuously green" is distinguishable from "broken".
"""
import ast
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGE = "nsightbrokers"
DOCKERFILE = "harness/images/agent/Dockerfile"
ENGINE = "/usr/local/libexec/nsight/"
LEAVES = {"wire", "validate"}
FLAT_LEAVES = ("nsight_safefs", "nsight_jobs", "nsight_clonegit")
HOST_ONLY = (PACKAGE, "nsight_clonegit")


def package_files(root):
    pkg = Path(root) / "libexec" / PACKAGE
    return sorted(pkg.rglob("*.py")) if pkg.is_dir() else []


def parse(path):
    return ast.parse(Path(path).read_text(), filename=str(path))


def imports(tree):
    """(top, sibling, from_names, lineno, function) for every import. `top` is the first
    component of the absolute module (None for a relative one); `sibling` is the package
    module a relative or `nsightbrokers.x` import names (None otherwise); `from_names` are the
    names after `from ... import`; `function` is the innermost enclosing def's name."""
    found = []

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            fn = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                else function
            if isinstance(child, ast.Import):
                for alias in child.names:
                    parts = alias.name.split(".")
                    sibling = parts[1] if parts[0] == PACKAGE and len(parts) > 1 else None
                    found.append((parts[0], sibling, (), child.lineno, function))
            elif isinstance(child, ast.ImportFrom):
                names = tuple(a.name for a in child.names)
                mod = (child.module or "").split(".") if child.module else []
                if child.level:  # relative: `from . import x`, `from .x import y`
                    sibling = [mod[0]] if mod else list(names)
                    for s in sibling:
                        found.append((None, s, names, child.lineno, function))
                else:
                    if mod and mod[0] == PACKAGE:
                        sib = [mod[1]] if len(mod) > 1 else list(names)
                        for s in sib:
                            found.append((PACKAGE, s, names, child.lineno, function))
                    else:
                        found.append((mod[0] if mod else None, None, names,
                                      child.lineno, function))
            walk(child, fn)

    walk(tree, None)
    return found


def agent_side(root):
    """The Python files (repository paths) the agent image's Dockerfile copies into ENGINE: each
    COPY source there, a directory's files included."""
    files = []
    for line in (Path(root) / DOCKERFILE).read_text().splitlines():
        words = line.split()
        if len(words) < 3 or words[0] != "COPY" or not words[-1].startswith(ENGINE):
            continue
        for src in words[1:-1]:
            path = Path(root) / src
            for f in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if f.is_file() and "__pycache__" not in f.parts and (
                        f.suffix == ".py" or f.read_bytes().startswith(b"#!/usr/bin/env python3")):
                    files.append(f.relative_to(root).as_posix())
    return files


def unconditional(tree):
    """The top-level module names the module body imports itself, outside any def, if or try."""
    tops = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            tops.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            tops.add(node.module.split(".")[0])
    return tops


def check_agent_side(root):
    """R-a: the files the agent image carries do not reach for nsightbrokers or nsight_clonegit, and
    import only the nsight_* modules it bakes."""
    bad = []
    files = agent_side(root)
    baked = {Path(f).stem for f in files if f.endswith(".py")}
    for name in files:
        tree = parse(Path(root) / name)
        for top, sibling, _, line, _ in imports(tree):
            if top in HOST_ONLY:
                bad.append("R-a %s:%d imports %s" % (name, line, top))
        for top in unconditional(tree):
            if top.startswith("nsight_") and top not in baked and top not in HOST_ONLY:
                bad.append("R-a %s imports %s, which the image does not bake" % (name, top))
        for node in ast.walk(tree):
            for host in HOST_ONLY:
                if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                        and host in node.value:
                    bad.append("R-a %s:%d names %s in a string" % (name, node.lineno, host))
    return bad


# What each module of the package may import from its siblings: wire/validate are leaves;
# records sits on them; server on the two leaves; broker on the job modules and never on
# server; lifecycle builds on the leaves.
ALLOWED = {
    "wire": set(),
    "validate": {"wire"},
    "records": {"wire", "validate"},
    "server": {"wire", "validate"},
    "lifecycle": {"wire", "validate", "records"},
    "request": {"wire", "validate"},
    "trees": {"wire", "validate"},
    "store": {"wire", "validate"},
    "jobspec": {"wire", "validate", "trees"},
    "budget": {"wire"},
    "substrate": {"wire"},
    "broker": {"wire", "validate", "records", "request", "trees", "store", "jobspec",
               "substrate"},
}
# Only the stdlib and nsight_jobs for the two leaves.
LEAVES_EXTERNAL = {"wire", "validate"}


def check_layers(root):
    """R-b: the dependency direction between the package's modules."""
    bad = []
    for path in package_files(root):
        stem = path.stem
        tree = parse(path)
        if stem not in ALLOWED and stem != "__init__":
            bad.append("R-b %s: %s is not part of the framework (%s); a substrate is an "
                       "integration's" % (path.relative_to(root), stem, ", ".join(sorted(ALLOWED))))
        for top, sibling, names, line, function in imports(tree):
            where = "%s:%d" % (path.relative_to(root), line)
            if sibling is not None and stem in ALLOWED and sibling not in ALLOWED[stem] \
                    and sibling != stem:
                bad.append("R-b %s: %s imports %s (it may import only: %s)"
                           % (where, stem, sibling, ", ".join(sorted(ALLOWED[stem])) or "none"))
            elif sibling is None and stem in LEAVES_EXTERNAL and top is not None \
                    and top not in _allowed_leaf_tops():
                bad.append("R-b %s: leaf %s imports %s (only the stdlib and nsight_jobs)"
                           % (where, stem, top))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in ("import_module", "__import__"):
                    bad.append("R-b %s:%d: %s imports by string, which the layering check "
                               "cannot see" % (path.relative_to(root), node.lineno, stem))
    return bad


def _allowed_leaf_tops():
    names = getattr(sys, "stdlib_module_names", None)  # Python 3.10+
    if names is None:  # older: any module that is not one of the repo's or a known third party
        return _NotRepo()
    return set(names) | {"nsight_jobs", "__future__"}


class _NotRepo:
    """For interpreters without sys.stdlib_module_names: everything is allowed but the
    repo's own modules (nsight_*, nsightbrokers) other than nsight_jobs, and `requests`."""

    def __contains__(self, name):
        return name == "nsight_jobs" or not (name.startswith(("nsight", "requests")))


def _leaf_attr(node):
    """`nsight_safefs.name` / `nsight_jobs.name` with a function-like (not CONSTANT) name."""
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id in FLAT_LEAVES and not node.attr.isupper())


def _bindings(body):
    """Statements that run when the module (or a class) is defined: module/class-level
    assignments, and the default values of the defs among them."""
    for node in body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            yield node.lineno, node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                yield node.lineno, default
        elif isinstance(node, ast.ClassDef):
            yield from _bindings(node.body)
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for field in ("body", "orelse", "finalbody"):
                yield from _bindings(getattr(node, field, []))


def check_qualified_leaves(root):
    """R-c: neither `from nsight_safefs import x` nor `x = nsight_safefs.x` (at module or class
    level, or as a default argument): either copies the function at import time, so a test's
    patch of `nsight_safefs.x` never reaches the copy."""
    bad = []
    for path in package_files(root):
        tree = parse(path)
        for top, sibling, names, line, _ in imports(tree):
            if top in FLAT_LEAVES and names:
                bad.append("R-c %s:%d: from %s import %s (call it module-qualified)"
                           % (path.relative_to(root), line, top, ", ".join(names)))
        for line, value in _bindings(tree.body):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value]
            for v in values:
                if _leaf_attr(v):
                    bad.append("R-c %s:%d: %s.%s bound at import time (call it where it is "
                               "used)" % (path.relative_to(root), line, v.value.id, v.attr))
    return bad


INTEGRATION_CORE_ALLOWED = {"broker", "substrate", "wire", "validate", "records",
                            "lifecycle", "request", "trees", "store", "jobspec", "budget"}


def integration_packages(root):
    """{package name: integration name} for every package under integrations/*/host/."""
    found = {}
    base = Path(root) / "integrations"
    for init in sorted(base.glob("*/host/*/__init__.py")) if base.is_dir() else []:
        found[init.parent.name] = init.parent.parent.parent.name
    return found


def python_files(directory):
    """Python files below `directory`: *.py, and launchers (no suffix, a python first line)."""
    out = []
    for path in sorted(Path(directory).rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix == ".py":
            out.append(path)
        elif not path.suffix:
            try:
                head = path.read_text().split("\n", 1)[0]
            except (OSError, UnicodeDecodeError):
                continue
            if head.startswith("#!") and "python" in head:
                out.append(path)
    return out


def check_integrations(root):
    """R-d and R-e."""
    root = Path(root)
    packages = integration_packages(root)
    bad = []
    for core in (root / "libexec", root / "agent" / "hooks"):
        for path in python_files(core) if core.is_dir() else []:
            for top, sibling, names, line, _ in imports(parse(path)):
                if top in packages:
                    bad.append("R-d %s:%d imports %s, a package of the %s integration"
                               % (path.relative_to(root), line, top, packages[top]))
    launcher = root / "bin" / "nsight"
    if packages and launcher.is_file():
        pattern = re.compile(r"\b(?:import|from)\s+(%s)\b" % "|".join(map(re.escape, packages)))
        for number, text in enumerate(launcher.read_text().splitlines(), 1):
            found = pattern.search(text)
            if found:
                bad.append("R-d bin/nsight:%d imports %s, a package of the %s integration"
                           % (number, found.group(1), packages[found.group(1)]))
    base = root / "integrations"
    for path in python_files(base) if base.is_dir() else []:
        rel = path.relative_to(base)
        if len(rel.parts) < 3 or rel.parts[1] != "host":
            continue
        mine = rel.parts[0]
        for top, sibling, names, line, function in imports(parse(path)):
            where = "%s:%d" % (path.relative_to(root), line)
            if top in packages and packages[top] != mine:
                bad.append("R-e %s imports %s, a package of the %s integration"
                           % (where, top, packages[top]))
            if top == PACKAGE and sibling is not None:
                if sibling == "server":  # launchers (no suffix) are the launch glue
                    if path.suffix == ".py" and not (function or "").endswith("main"):
                        bad.append("R-e %s imports server outside a *main function" % where)
                elif sibling not in INTEGRATION_CORE_ALLOWED:
                    bad.append("R-e %s imports nsightbrokers.%s (an integration may import only: %s)"
                               % (where, sibling, ", ".join(sorted(INTEGRATION_CORE_ALLOWED))))
    for path in python_files(base) if base.is_dir() else []:
        rel = path.relative_to(base)
        if len(rel.parts) < 3 or rel.parts[1] != "agent":
            continue
        for top, sibling, names, line, function in imports(parse(path)):
            if top == PACKAGE or top in packages:
                bad.append("R-f %s:%d imports %s, which the agent image does not carry"
                           % (path.relative_to(root), line, top))
    return bad


# Integration names that are also ordinary words: not checkable by name.
COMMON_WORDS = {"hub", "local"}


def check_naming(root):
    """R-g: an integration's files outside tests/ do not name another integration."""
    base = Path(root) / "integrations"
    if not base.is_dir():
        return []
    names = sorted(p.parent.name for p in base.glob("*/integration.toml"))
    bad = []
    for mine in names:
        others = [n for n in names if n != mine and n not in COMMON_WORDS]
        if not others:
            continue
        pattern = re.compile(r"\b(%s)\b" % "|".join(map(re.escape, others)), re.IGNORECASE)
        for path in sorted((base / mine).rglob("*")):
            rel = path.relative_to(base / mine)
            if not path.is_file() or "tests" in rel.parts or "__pycache__" in rel.parts:
                continue
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                found = pattern.search(line)
                if found:
                    bad.append("R-g %s:%d names the %s integration"
                               % (path.relative_to(root), number, found.group(1).lower()))
    return bad


CORE_DIRS = ("libexec", "agent", "bin", "completions", "harness")
# The internal agent Dockerfile ends with the layer that installs an integration's tool; it is not in
# the public tree (Dockerfile.public, which is, is scanned like any core file).
CORE_NAMING_EXEMPT = ("harness/images/agent/Dockerfile",)


def check_core_naming(root):
    """R-d: the core's own files never name an integration."""
    root = Path(root)
    base = root / "integrations"
    names = sorted(p.parent.name for p in base.glob("*/integration.toml")
                   if p.parent.name not in COMMON_WORDS) if base.is_dir() else []
    if not names:
        return []
    pattern = re.compile(r"\b(%s)\b" % "|".join(map(re.escape, names)), re.IGNORECASE)
    bad = []
    for top in CORE_DIRS:
        base = root / top
        for path in sorted(base.rglob("*")) if base.is_dir() else []:
            if not path.is_file() or "__pycache__" in path.parts \
                    or str(path.relative_to(root)) in CORE_NAMING_EXEMPT:
                continue
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                found = pattern.search(line)
                if found:
                    bad.append("%s:%d names the %s integration"
                               % (path.relative_to(root), number, found.group(1).lower()))
    return bad


# The hook library (agent/hooks/), bottom to top: each module imports only those before it.
HOOK_LIBRARY = ("_nsight_hookio", "_nsight_events", "_nsight_session_config", "_nsight_fold", "_nsight_limits",
                "_nsight_knowledge", "_nsight_session_block", "_nsight_hooklib")


def check_hook_library(root):
    """R-h: a hook-library module imports no module above it, and names another's attributes
    module-qualified (no `from _nsight_fold import x` inside the library), so a test's patch of a
    name on its module reaches every caller."""
    bad = []
    for i, name in enumerate(HOOK_LIBRARY):
        path = Path(root) / "agent" / "hooks" / (name + ".py")
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
                if node.module in HOOK_LIBRARY:
                    bad.append("%s:%d imports names from %s" % (path.name, node.lineno, node.module))
            else:
                continue
            for mod in mods:
                if mod in HOOK_LIBRARY and HOOK_LIBRARY.index(mod) >= i:
                    bad.append("%s:%d imports %s, which is not below it" % (path.name, node.lineno, mod))
    return bad


class Layering(unittest.TestCase):
    def test_the_hook_library_imports_downward_only(self):
        self.assertEqual(check_hook_library(REPO), [])

    def test_an_upward_or_from_import_in_the_hook_library_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks = Path(tmp) / "agent" / "hooks"
            hooks.mkdir(parents=True)
            (hooks / "_nsight_fold.py").write_text("import _nsight_limits\n")
            (hooks / "_nsight_knowledge.py").write_text("from _nsight_fold import git_root\n")
            (hooks / "_nsight_session_config.py").write_text("import _nsight_session_block\n")
            self.assertEqual(len(check_hook_library(tmp)), 3)

    def test_an_integration_does_not_name_another(self):
        self.assertEqual(check_naming(REPO), [])

    def test_no_core_file_names_an_integration(self):
        self.assertEqual(check_core_naming(REPO), [])

    def test_budget_imports_no_integration(self):
        packages = integration_packages(REPO)
        tops = {top for top, _, _, _, _ in imports(parse(REPO / "libexec/nsightbrokers/budget.py"))}
        self.assertEqual(sorted(tops & set(packages)), [])
        siblings = {sib for top, sib, _, _, _ in imports(parse(REPO / "libexec/nsightbrokers/budget.py"))
                    if top == PACKAGE}
        self.assertLessEqual(siblings, ALLOWED["budget"])

    def test_the_core_never_imports_an_integration_and_integrations_use_the_core_stably(self):
        self.assertEqual(check_integrations(REPO), [])

    def test_agent_side_does_not_import_the_package(self):
        self.assertEqual(check_agent_side(REPO), [])

    def test_package_layers(self):
        self.assertEqual(check_layers(REPO), [])

    def test_flat_leaves_are_called_module_qualified(self):
        self.assertEqual(check_qualified_leaves(REPO), [])


class RulesCanFail(unittest.TestCase):
    """The checks above are vacuous while the package is absent; these show they bite."""

    def test_r_d_and_r_e(self):
        pkg = {"integrations/demo/host/nsight_demo/__init__.py": "",
               "integrations/other/host/nsight_other/__init__.py": ""}
        core_bad = ("import nsight_demo\n", "from nsight_demo import sdk\n", "from nsight_demo.sdk import X\n",
                    "def f():\n    import nsight_other.x\n")
        for text in core_bad:
            for where in ("libexec/nsight-thing", "libexec/nsight_thing.py", "libexec/nsightbrokers/broker.py",
                          "agent/hooks/stop-thing", "agent/hooks/_nsight_thing.py"):
                with self.subTest(text=text, where=where):
                    body = ("#!/usr/bin/env python3\n" if where.endswith("thing") else "") + text
                    self.assertTrue(check_integrations(self.tree(dict(pkg, **{where: body}))))
        for text in ("python3 -c 'import nsight_demo'\n", "python3 - <<EOF\nfrom nsight_other.x import y\n"):
            with self.subTest(text=text, where="bin/nsight"):
                self.assertTrue(check_integrations(self.tree(dict(pkg, **{"bin/nsight": text}))))
        self.assertEqual(check_integrations(self.tree(dict(pkg, **{
            "bin/nsight": "# the demo integration\npython3 -c 'import nsight_hostrec'\n"}))), [])
        mine = "integrations/demo/host/nsight_demo/run.py"
        for text in ("from nsightbrokers import local\n", "from nsightbrokers.other import X\n",
                     "import nsightbrokers.local_podman\n", "import nsight_other\n",
                     "from nsight_other.sdk import X\n",
                     "from nsightbrokers.server import bind\n"):
            with self.subTest(text=text):
                self.assertTrue(check_integrations(self.tree(dict(pkg, **{mine: text}))))
        launcher = "integrations/demo/host/broker"
        self.assertEqual(check_integrations(self.tree(dict(pkg, **{
            launcher: "#!/usr/bin/env python3\nimport nsightbrokers.server\n"}))), [])
        for text in ("import json\nimport nsight_jobs\nfrom nsightbrokers import broker, wire\n"
                     "from nsightbrokers.lifecycle import spawn\nfrom nsight_demo import sdk\n"
                     "import httpx\n",
                     "def main():\n    from nsightbrokers.server import bind\n"):
            with self.subTest(text=text):
                self.assertEqual(check_integrations(self.tree(dict(pkg, **{mine: text}))), [])
        self.assertEqual(check_integrations(self.tree({"libexec/nsight_x.py": "import json\n"})), [])
        agent = "integrations/demo/agent/session_view.py"
        for text in ("import nsightbrokers\n", "from nsightbrokers.wire import X\n",
                     "from nsight_demo import sdk\n", "import nsight_other\n"):
            with self.subTest(text=text):
                self.assertTrue(check_integrations(self.tree(dict(pkg, **{agent: text}))))
        self.assertEqual(check_integrations(self.tree(dict(pkg, **{
            agent: "import os\nfrom nsight_substrate import BrokerClient\n"}))), [])

    def test_r_g(self):
        toml = {"integrations/demo/integration.toml": "", "integrations/other/integration.toml": "",
                "integrations/local/integration.toml": ""}
        for text in ("pin other, or ask\n", "# as Other's do\n", "x = 'OTHER'\n"):
            for where in ("integrations/demo/host/nsight_demo/run.py", "integrations/demo/host/status",
                          "integrations/demo/README.md"):
                with self.subTest(text=text, where=where):
                    self.assertEqual(len(check_naming(self.tree(dict(toml, **{where: text})))), 1)
        for where, text in (("integrations/demo/host/nsight_demo/run.py", "demo, local files, another\n"),
                            ("integrations/demo/tests/test_run.py", "other\n"),
                            ("integrations/other/host/nsight_other/run.py", "other\n")):
            with self.subTest(text=text, where=where):
                self.assertEqual(check_naming(self.tree(dict(toml, **{where: text}))), [])

    def test_core_naming_finds_a_name(self):
        toml = {"integrations/demo/integration.toml": "", "integrations/local/integration.toml": ""}
        tree = self.tree(dict(toml, **{"libexec/nsightbrokers/budget.py": "# the Demo meter\n",
                                       "libexec/nsight_x.py": "local files\n",
                                       "harness/images/agent/Dockerfile.public": "demo\n",
                                       "harness/images/agent/Dockerfile": "demo\n"}))
        self.assertEqual(len(check_core_naming(tree)), 2)  # the Dockerfile with the layer is exempt

    def tree(self, files):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return root

    def test_r_a(self):
        copy = {DOCKERFILE: "COPY libexec/nsight-run libexec/nsight_jobs.py %s\nCOPY agent/hooks/ %shooks/\n"
                            % (ENGINE, ENGINE)}
        ok = {"libexec/nsight-run": "#!/usr/bin/env python3\nimport json\nimport nsight_jobs\n",
              "libexec/nsight_jobs.py": "def f():\n    import nsight_hostrec\nif x:\n    import nsight_session\n",
              "agent/hooks/_nsight_x.py": "import json\n"}
        self.assertEqual(agent_side(self.tree(dict(copy, **ok))),
                         ["libexec/nsight-run", "libexec/nsight_jobs.py", "agent/hooks/_nsight_x.py"])
        self.assertEqual(check_agent_side(self.tree(dict(copy, **ok))), [])
        for text in ("import nsightbrokers\n", "from nsightbrokers import local\n",
                     "from nsightbrokers.wire import BadRequest\n",
                     "import nsightbrokers.wire as w\n",
                     "def f():\n    import nsightbrokers.local\n",
                     "import importlib\nm = importlib.import_module('nsightbrokers.local')\n",
                     "import nsight_clonegit\n", "def f():\n    from nsight_clonegit import git_env\n",
                     "m = __import__('nsight_clonegit')\n", "import nsight_hostrec\n",
                     "from nsight_session import y\n"):
            for name in ok:
                with self.subTest(name=name, text=text):
                    tree = self.tree(dict(copy, **dict(ok, **{name: "#!/usr/bin/env python3\n" + text})))
                    self.assertTrue(check_agent_side(tree))

    def test_r_b(self):
        base = "libexec/nsightbrokers/"
        cases = {
            "wire": ("from . import broker\n", "from .server import Server\n",
                     "import nsightbrokers.broker\n", "import nsight_safefs\n", "import requests\n"),
            "validate": ("from nsightbrokers import records\n", "from .broker import Broker\n"),
            "broker": ("from . import server\n", "from .server import Handler\n",
                     "import nsightbrokers.server\n"),
        }
        for stem, texts in cases.items():
            for text in texts:
                with self.subTest(stem=stem, text=text):
                    self.assertTrue(check_layers(self.tree({base + stem + ".py": text})))

    def test_r_b_allowed(self):
        base = "libexec/nsightbrokers/"
        root = self.tree({
            base + "wire.py": "import json, re\nimport nsight_jobs\nfrom __future__ import x\n",
            base + "validate.py": "from .wire import BadRequest\nimport nsight_jobs\n",
            base + "server.py": "from .wire import BadRequest\n",
            base + "broker.py": "from .wire import ok\nfrom .validate import X\n"
                              "from . import records\n",
            base + "records.py": "from .wire import BadRequest\nfrom .validate import X\n",
            base + "lifecycle.py": "from . import records\n",
        })
        self.assertEqual(check_layers(root), [])

    def test_r_b_the_other_modules(self):
        base = "libexec/nsightbrokers/"
        for stem, text in (("records", "from .broker import Broker\n"),
                           ("store", "from .server import bind\n"),
                           ("server", "from .broker import Broker\n"),
                           ("lifecycle", "from .server import bind\n"),
                           ("broker", "from .server import Handler\n"),
                           ("broker", "import importlib\nm = importlib.import_module("
                                    "'nsightbrokers.server')\n"),
                           ("broker", "m = __import__('nsightbrokers.server')\n")):
            with self.subTest(stem=stem, text=text):
                self.assertTrue(check_layers(self.tree({base + stem + ".py": text})))

    def test_r_b_the_package_holds_the_framework_alone(self):
        """A substrate is an integration's: a module of it in the package is refused, whatever
        it imports."""
        base = "libexec/nsightbrokers/"
        for stem in ("local", "local_cache", "remote", "remote_gateway", "anything"):
            with self.subTest(stem=stem):
                bad = check_layers(self.tree({base + stem + ".py": "import json\n"}))
                self.assertEqual(len(bad), 1, bad)
                self.assertIn("not part of the framework", bad[0])
        self.assertEqual(check_layers(self.tree({base + "__init__.py": ""})), [])

    def test_r_b_through_absolute_names(self):
        """`nsightbrokers.server` by its absolute name is the same module as `.server`, so the
        rules apply to it alike."""
        base = "libexec/nsightbrokers/"
        for stem, text in (("broker", "import nsightbrokers.server\n"),
                           ("records", "import nsightbrokers.broker\n"),
                           ("validate", "from nsightbrokers.server import bind\n")):
            with self.subTest(stem=stem, text=text):
                self.assertTrue(check_layers(self.tree({base + stem + ".py": text})))

    def test_r_c_aliases(self):
        base = "libexec/nsightbrokers/"
        for text in ("import nsight_safefs\ntree_usage = nsight_safefs.tree_usage\n",
                     "import nsight_jobs\na, b = nsight_jobs.iter_files, nsight_jobs.check_relpath\n",
                     "import nsight_safefs\nclass K:\n    walk = nsight_safefs.walk\n",
                     "import nsight_safefs\ndef f(x=nsight_safefs.tree_usage):\n    pass\n",
                     "import nsight_jobs\ntry:\n    f = nsight_jobs.iter_files\nexcept E:\n"
                     "    pass\n"):
            with self.subTest(text=text):
                self.assertTrue(check_qualified_leaves(self.tree({base + "local.py": text})))
        # read where it is used, or a CONSTANT: patching reaches both
        self.assertEqual(check_qualified_leaves(self.tree({
            base + "local.py": "import nsight_safefs, nsight_jobs\nOUT_RE = nsight_jobs.OUT_RE\n"
                               "def f():\n    g = nsight_safefs.tree_usage\n    return g\n"})),
                         [])

    def test_r_c(self):
        base = "libexec/nsightbrokers/"
        for text in ("from nsight_safefs import tree_usage\n", "from nsight_jobs import iter_files\n",
                     "from nsight_jobs import *\n"):
            with self.subTest(text=text):
                self.assertTrue(check_qualified_leaves(self.tree({base + "local.py": text})))
        self.assertEqual(check_qualified_leaves(self.tree({
            base + "local.py": "import nsight_safefs\nimport nsight_jobs as jobs\n"
                               "from nsight_hostrec import valid_base\n"})), [])
        # nested module directories are scanned too
        self.assertTrue(check_qualified_leaves(self.tree({
            base + "sub/x.py": "from nsight_safefs import remove_tree\n"})))


if __name__ == "__main__":
    unittest.main()
