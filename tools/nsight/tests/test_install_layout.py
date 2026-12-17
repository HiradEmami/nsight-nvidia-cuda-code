#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The installed layout works: what `make install` puts in INSTALL_LIBEXEC is enough for
every launcher to import and start.

A module the Makefile forgets to install fails only on the operator's machine, where the
repo's own libexec/ is not on the path. The tests here install into a temporary directory and
run from the copy:

  * the `_stage-files` recipe of harness/Makefile is parsed and replayed (copy + mode, and `rm -rf`)
    into the temporary INSTALL_BIN / INSTALL_LIBEXEC / NSIGHT_HOME / SESSIONS_DIR; the same
    recipe is also run through real `make` with those four variables overridden, and the two
    results must agree;
  * every file of libexec/ the agent image does not carry is installed, and so is every file
    of the host package libexec/nsightbrokers/ (nested directories too), and each integration's
    descriptor and host/ directory (`_install-integrations`);
  * every import statement of every installed Python launcher resolves to a module in the
    copy (never in the repo's libexec/), and every installed `nsight_*.py` imports;
  * each Python launcher answers `--help` from the copy without an import error;
  * every file a shell launcher names that exists in libexec/ is installed.

Nothing touches ~/.nsight, ~/.local or a real prefix: every destination is checked to be under
the temp directory, and children run with HOME, NSIGHT_HOME and NSIGHT_LIBEXEC pointing into it.
"""
import glob
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
# Packages of an integration's own venv ($NSIGHT_HOME/<integration>/venv): a launcher imports them
# where it runs under that interpreter, so a stdlib-only run cannot resolve them.
# They are named by the integrations that need them: each host/requirements.txt's distribution
# names (as module names), and the modules a `# modules: a, b` line in it adds.


def host_venv_modules():
    out = []
    for f in sorted((REPO / "integrations").glob("*/host/requirements.txt")):
        for line in f.read_text().splitlines():
            line = line.strip()
            m = re.match(r"#\s*modules:\s*(.+)", line)
            if m:
                out += [x.strip() for x in m[1].split(",") if x.strip()]
            elif line and not line.startswith("#"):
                name = re.match(r"[A-Za-z0-9._-]+", line)
                if name:
                    out.append(re.sub(r"[-.]+", "_", name[0]).lower())
    return tuple(dict.fromkeys(out))


HOST_VENV_MODULES = host_venv_modules()

MAKEFILE = REPO / "harness" / "Makefile"
# Carried by the agent image (harness/images/agent/Dockerfile), not installed on the host.
AGENT_ONLY = {"nsight-run", "nsight-notify-send", "nsight_substrate.py"}


def recipe_lines(target):
    """The logical recipe lines (continuations joined, leading tab removed) of a target."""
    lines = MAKEFILE.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith(target + ":"))
    out, current = [], None
    for line in lines[start + 1:]:
        if current is None:
            if not line.startswith("\t"):
                break
            current = line[1:]
        else:
            current += " " + line.strip()
        if current.endswith("\\"):
            current = current[:-1].rstrip()
            continue
        out.append(current)
        current = None
    return out


def replay(target, variables):
    """Run the `install` and `rm -rf` lines of a recipe by copying and removing. Returns
    {dest path: mode}."""
    root = Path(variables["INSTALL_BIN"]).parent
    made = {}

    def sub(text):
        for name, value in variables.items():
            text = text.replace("$(%s)" % name, str(value))
        assert "$(" not in text, "unexpanded make variable in %r" % text
        return text

    def inside(path):
        path = Path(os.path.abspath(path))
        assert root in path.parents or path == root, "%s is outside %s" % (path, root)
        return path

    for line in recipe_lines(target):
        words = shlex.split(sub(line))  # the recipe quotes its paths
        if words[:2] == ["@rm", "-rf"]:
            for d in words[2:]:
                shutil.rmtree(inside(d), ignore_errors=True)
                made = {p: m for p, m in made.items() if inside(d) not in p.parents}
            continue
        if words[:1] != ["install"]:
            raise AssertionError("not an install line: %r" % line)
        if words[1] == "-d":
            for d in words[2:]:
                inside(d).mkdir(parents=True, exist_ok=True)
            continue
        assert words[1] == "-m", line
        mode, args = int(words[2], 8), words[3:]
        sources = [s for a in args[:-1] for s in (sorted(glob.glob(a)) or [a])]
        dest = args[-1]
        into_dir = dest.endswith("/") or len(args) > 2 or Path(dest).is_dir()
        for src in sources:
            assert Path(src).is_file(), "the Makefile installs %s, which is not a file" % src
            to = inside(Path(dest) / Path(src).name if into_dir else dest)
            assert to.parent.is_dir(), "install into a directory that was never made: %s" % to
            shutil.copyfile(src, to)
            to.chmod(mode)
            made[to] = mode
    return made


def tree(root):
    root = Path(root)
    return {str(p.relative_to(root)): stat.S_IMODE(p.stat().st_mode)
            for p in sorted(root.rglob("*")) if p.is_file()}


class InstallLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name).resolve()
        cls.variables = {"REPO_ROOT": str(REPO), "INSTALL_BIN": str(cls.root / "bin"),
                         "INSTALL_LIBEXEC": str(cls.root / "libexec"),
                         "NSIGHT_HOME": str(cls.root / "nsight"),
                         "SESSIONS_DIR": str(cls.root / "sessions")}
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.libexec = Path(cls.variables["INSTALL_LIBEXEC"])
        cls.made = replay("_stage-files", cls.variables)
        make = shutil.which("make")
        cls.integrations_installed = False
        if make:
            done = run_limited([make, "-C", str(REPO / "harness"), "_install-integrations",
                                "INSTALL_BIN=%s/bin" % cls.root,
                                "INSTALL_LIBEXEC=%s" % cls.libexec,
                                "NSIGHT_HOME=%s/nsight" % cls.root, "SESSIONS_DIR=%s/sessions" % cls.root],
                               timeout=120, cwd=str(cls.root))
            assert done.returncode == 0, done.stderr
            cls.integrations_installed = True
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        cls.env.update(HOME=str(cls.home), NSIGHT_HOME=cls.variables["NSIGHT_HOME"],
                       NSIGHT_LIBEXEC=str(cls.libexec), PYTHONDONTWRITEBYTECODE="1")
        cls.env.pop("PYTHONPATH", None)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def launchers(self, python=None):
        for p in sorted(self.libexec.iterdir()):
            if not p.is_file() or p.suffix == ".py":
                continue
            head = p.read_text(errors="replace").split("\n", 1)[0]
            if python is None or ("python" in head) == python:
                yield p

    def test_the_replay_agrees_with_make(self):
        make = shutil.which("make")
        if not make:
            self.skipTest("no make")
        other = self.root / "by-make"
        r = run_limited([make, "-C", str(REPO / "harness"), "_install-files",
                         "INSTALL_BIN=%s/bin" % other, "INSTALL_LIBEXEC=%s/libexec" % other,
                         "NSIGHT_HOME=%s/nsight" % other, "SESSIONS_DIR=%s/sessions" % other],
                        timeout=120, env=self.env, cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stderr)
        mine = {str(p.relative_to(self.root)): m for p, m in self.made.items()}
        theirs = tree(other)
        self.assertEqual(mine, theirs)
        self.assertEqual(sorted(p.name for p in other.iterdir()),
                         ["bin", "libexec", "nsight", "sessions"])
        shutil.rmtree(other)

    def test_nothing_outside_the_temp_directory(self):
        for path in self.made:
            self.assertIn(self.root, path.parents)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()
                                if p.name not in ("by-make",)),
                         ["bin", "home", "libexec", "nsight", "sessions"])

    def test_every_host_file_of_libexec_is_installed(self):
        for p in sorted((REPO / "libexec").iterdir()):
            if p.is_file() and p.name not in AGENT_ONLY:
                with self.subTest(file=p.name):
                    self.assertTrue((self.libexec / p.name).is_file(),
                                    "libexec/%s is not in the Makefile's _stage-files" % p.name)
        self.assertFalse((self.libexec / "nsight-run").exists(), "nsight-run is the agent's")

    def test_the_provider_presets_are_installed_whole(self):
        for p in sorted((REPO / "libexec" / "providers").rglob("*.toml")):
            rel = p.relative_to(REPO / "libexec")
            with self.subTest(file=str(rel)):
                self.assertTrue((self.libexec / rel).is_file(),
                                "libexec/%s is not installed" % rel)
                self.assertEqual(stat.S_IMODE((self.libexec / rel).stat().st_mode), 0o644)

    def test_the_notify_package_and_its_presets_are_installed_whole(self):
        pkg = REPO / "libexec" / "nsight_notify"
        for p in sorted(pkg.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                rel = p.relative_to(REPO / "libexec")
                with self.subTest(file=str(rel)):
                    self.assertTrue((self.libexec / rel).is_file(), "libexec/%s is not installed" % rel)

    def test_the_broker_package_is_installed_whole(self):
        pkg = REPO / "libexec" / "nsightbrokers"
        if not pkg.is_dir():
            self.skipTest("libexec/nsightbrokers does not exist yet")
        for p in sorted(pkg.rglob("*.py")):
            rel = p.relative_to(REPO / "libexec")
            with self.subTest(file=str(rel)):
                self.assertTrue((self.libexec / rel).is_file(),
                                "libexec/%s is not installed (the Makefile installs only "
                                "the directories it names)" % rel)
                self.assertEqual(stat.S_IMODE((self.libexec / rel).stat().st_mode), 0o644)
        self.assertTrue((self.libexec / "nsightbrokers" / "__init__.py").is_file())

    def test_modes(self):
        for p in self.launchers():
            with self.subTest(file=p.name):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755)
        for p in sorted(self.libexec.glob("*.py")):
            with self.subTest(file=p.name):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)

    def test_every_import_of_every_launcher_resolves_in_the_copy(self):
        script = (
            "import ast, importlib, sys\n"
            "libexec, path, pkg = sys.argv[1:4]\n"
            "venv_modules = sys.argv[4].split(',')\n"
            "sys.path[:0] = sys.argv[5:] + [libexec]\n"
            "tree = ast.parse(open(path).read())\n"
            "bad = []\n"
            "for node in ast.walk(tree):\n"
            "    if isinstance(node, ast.Import):\n"
            "        mods = [a.name for a in node.names]\n"
            "    elif isinstance(node, ast.ImportFrom) and not node.level:\n"
            "        mods = [node.module]\n"
            "    elif isinstance(node, ast.ImportFrom):\n"
            "        parts = pkg.split('.') if pkg else []\n"
            "        base = '.'.join(parts[:len(parts) - (node.level - 1)]) if parts else ''\n"
            "        if not base:\n"
            "            bad.append('%s:%d: a relative import outside a package' % (path,\n"
            "                                                                    node.lineno))\n"
            "            continue\n"
            "        mods = [base + ('.' + node.module if node.module else '')]\n"
            "    else:\n"
            "        continue\n"
            "    for name in mods:\n"
            "        if name.split('.')[0] in venv_modules:\n"
            "            continue\n"
            "        try:\n"
            "            m = importlib.import_module(name)\n"
            "        except Exception as e:\n"
            "            bad.append('%s:%d: import %s: %s: %s' % (path, node.lineno, name,\n"
            "                                                  type(e).__name__, e))\n"
            "            continue\n"
            "        f = getattr(m, '__file__', None) or ''\n"
            "        if name.split('.')[0].startswith('nsight') and not f.startswith(libexec):\n"
            "            bad.append('%s:%d: %s came from %s, not the copy' % (path, node.lineno,\n"
            "                                                              name, f))\n"
            "        for a in getattr(node, 'names', []):\n"
            "            if isinstance(node, ast.ImportFrom) and a.name != '*' and \\\n"
            "                    not hasattr(m, a.name):\n"
            "                try:\n"
            "                    importlib.import_module(name + '.' + a.name)\n"
            "                except Exception:\n"
            "                    bad.append('%s:%d: %s has no %s' % (path, node.lineno, name,\n"
            "                                                     a.name))\n"
            "print('\\n'.join(bad))\n"
            "sys.exit(1 if bad else 0)\n")
        files = list(self.launchers(python=True)) + sorted(self.libexec.glob("*.py")) + \
            sorted(self.libexec.glob("nsightbrokers/**/*.py")) + self.integration_files()
        for p in files:
            with self.subTest(file=str(p.relative_to(self.libexec))):
                base = self.integration_host(p) or self.libexec
                rel = p.relative_to(base)
                pkg = ".".join(rel.parent.parts)
                extra = [str(base)] if base != self.libexec else []
                r = run_limited([sys.executable, "-I", "-B", "-c", script, str(self.libexec),
                                 str(p), pkg, ",".join(HOST_VENV_MODULES), *extra],
                                timeout=60, env=self.env, cwd=str(self.root))
                self.assertFalse(r.stopped, r.stderr)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, ""), r.stderr)

    def integration_host(self, path):
        """The installed host/ directory an integration's file is in, or None."""
        for parent in Path(path).parents:
            if parent.name == "host" and parent.parent.parent == self.libexec / "integrations":
                return parent
        return None

    def integration_files(self):
        """Every installed Python file of every integration: modules, and launchers (a first line
        naming python)."""
        out = []
        for p in sorted((self.libexec / "integrations").glob("*/host/**/*")):
            if p.is_file() and "__pycache__" not in p.parts and (
                    p.suffix == ".py" or "python" in p.read_text(errors="replace")
                    .split("\n", 1)[0]):
                out.append(p)
        return out

    def test_every_integration_is_installed_whole_with_its_modes(self):
        if not self.integrations_installed:
            self.skipTest("no make")
        for d in sorted((REPO / "integrations").iterdir()):
            if not (d / "integration.toml").is_file():
                continue
            wanted = [d / "integration.toml"] + [
                p for p in sorted((d / "host").rglob("*")) if p.is_file()
                and "__pycache__" not in p.parts] if (d / "host").is_dir() \
                else [d / "integration.toml"]
            for src in wanted:
                rel = src.relative_to(REPO)
                with self.subTest(file=str(rel)):
                    installed = self.libexec / rel
                    self.assertTrue(installed.is_file(), "%s is not installed" % rel)
                    self.assertEqual(stat.S_IMODE(installed.stat().st_mode),
                                     stat.S_IMODE(src.stat().st_mode))
            self.assertFalse((self.libexec / "integrations" / d.name / "tests").exists())

    def test_integration_launchers_start_from_the_copy(self):
        for p in self.integration_files():
            if p.suffix == ".py":
                continue
            with self.subTest(file=str(p.relative_to(self.libexec))):
                # with the installed libexec on PYTHONPATH, as their callers run them
                # (nsight_integrations.host_env)
                env = dict(self.env, PYTHONPATH=str(self.libexec))
                r = run_limited([str(p), "--help"], timeout=60, env=env, cwd=str(self.root))
                self.assertFalse(r.stopped, r.stderr)
                text = r.stdout + r.stderr
                for needle in ("Traceback", "ModuleNotFoundError", "ImportError"):
                    self.assertNotIn(needle, text)
                self.assertTrue(text.strip(), "no output at all")

    def test_python_launchers_start_from_the_copy(self):
        for p in self.launchers(python=True):
            with self.subTest(file=p.name):
                r = run_limited([str(p), "--help"], timeout=60, env=self.env,
                                cwd=str(self.root))
                self.assertFalse(r.stopped, r.stderr)
                text = r.stdout + r.stderr
                for needle in ("Traceback", "ModuleNotFoundError", "ImportError"):
                    self.assertNotIn(needle, text)
                self.assertIn(r.returncode, (0, 1, 2), text)
                self.assertTrue(text.strip(), "no output at all")

    def test_the_operator_cli_starts_with_the_copy_as_libexec(self):
        r = run_limited(["bash", str(Path(self.variables["INSTALL_BIN"]) / "nsight"), "--help"],
                        timeout=60, env=self.env, cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nsight session create", r.stdout)

    def test_shell_launchers_parse_and_find_their_files(self):
        names = {p.name for p in (REPO / "libexec").iterdir() if p.is_file()}
        for p in self.launchers(python=False):
            with self.subTest(file=p.name):
                r = run_limited(["bash", "-n", str(p)], timeout=30, env=self.env)
                if "bash" in p.read_text().split("\n", 1)[0]:
                    self.assertEqual(r.returncode, 0, r.stderr)
                text = p.read_text(errors="replace")
                for name in sorted(names - AGENT_ONLY):
                    if re.search(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), text):
                        self.assertTrue((self.libexec / name).is_file(),
                                        "%s names %s, which is not installed" % (p.name, name))


class NoSharedVenv(unittest.TestCase):
    """`make install` and `make reinstall` install no Python packages: an integration that needs
    some makes its own environment when it is configured (`nsight configure <integration>`)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.make = shutil.which("make")
        if not self.make:
            self.skipTest("no make")

    def make_args(self, *targets):
        return [self.make, "-C", str(REPO / "harness"), *targets,
                "INSTALL_BIN=%s/bin" % self.root, "INSTALL_LIBEXEC=%s/libexec" % self.root,
                "NSIGHT_HOME=%s/nsight" % self.root, "SESSIONS_DIR=%s/sessions" % self.root]

    def test_install_and_reinstall_make_no_venv_and_install_no_packages(self):
        for target in ("install", "reinstall"):
            r = run_limited(self.make_args("-n", target), timeout=120, cwd=str(self.root))
            self.assertEqual(r.returncode, 0, r.stderr)
            for word in ("venv", "requirements.txt", "pip install", "uv "):
                self.assertNotIn(word, r.stdout, "%s: %s" % (target, word))

    def test_the_core_installs_the_module_that_makes_an_integrations_environment(self):
        r = run_limited(self.make_args("-n", "install"), timeout=120, cwd=str(self.root))
        self.assertIn("nsight_hostenv.py", r.stdout)


class NotRoot(unittest.TestCase):
    """`make install`, `reinstall` and `build` stop at once as root, with the sentence
    `nsight configure` uses; `uninstall` does not."""

    SENTENCE = "do not run as root; what it stores goes in root's home, not yours."

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.make = shutil.which("make")
        if not self.make:
            self.skipTest("no make")
        bin_ = self.root / "fakebin"
        bin_.mkdir()
        (bin_ / "id").write_text("#!/bin/sh\necho ${FAKE_UID:-0}\n")
        (bin_ / "id").chmod(0o755)
        self.env = dict(os.environ, PATH=str(bin_) + os.pathsep + os.environ["PATH"])

    def run_make(self, *args, uid="0"):
        return run_limited([self.make, "-C", str(REPO / "harness"), *args,
                            "INSTALL_BIN=%s/bin" % self.root, "INSTALL_LIBEXEC=%s/libexec" % self.root,
                            "NSIGHT_HOME=%s/nsight" % self.root, "SESSIONS_DIR=%s/sessions" % self.root],
                           timeout=60, cwd=str(self.root), env=dict(self.env, FAKE_UID=uid))

    def test_install_reinstall_and_build_are_refused_before_anything_runs(self):
        for target in ("install", "reinstall", "build"):
            with self.subTest(target=target):
                r = self.run_make(target)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)  # make's status for a failed recipe
                self.assertIn(self.SENTENCE, r.stderr)
                for ran in ("apt-get", "brew", "podman build", "install -d", "nsight-tools"):
                    self.assertNotIn(ran, r.stdout)
                self.assertFalse(list(self.root.glob("libexec*")) + list(self.root.glob("bin")))

    def test_the_sentence_is_the_one_configure_uses(self):
        self.assertIn(self.SENTENCE, (REPO / "libexec" / "nsight-configure").read_text())

    def test_another_user_is_not_refused(self):
        r = self.run_make("-n", "install", uid="1000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(self.SENTENCE, r.stderr)

    def test_uninstall_is_not_refused(self):
        r = self.run_make("-n", "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("id -u", r.stdout)


class PathsWithASpace(unittest.TestCase):
    """A path with a space (a home directory, a checkout) works: the Makefile quotes its paths."""

    TARGETS = ("_install-files", "_install-integrations", "_install-completions")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.make = shutil.which("make")
        if not self.make:
            self.skipTest("no make")
        fake = self.root / "fake-bin"  # uninstall asks podman to remove images: a stand-in
        fake.mkdir()
        (fake / "podman").write_text("#!/bin/sh\nexit 0\n")
        (fake / "podman").chmod(0o755)
        self.env = dict(os.environ, PATH="%s:%s" % (fake, os.environ["PATH"]))

    def prefix(self, name):
        return [name + "/bin", name + "/libexec", name + "/nsight", name + "/sessions",
                name + "/completions"]

    def make_args(self, home, *targets, harness=None):
        return [self.make, "-s", "-C", str(harness or REPO / "harness"), *targets,
                "INSTALL_BIN=%s/%s/bin" % (self.root, home),
                "INSTALL_LIBEXEC=%s/%s/libexec" % (self.root, home),
                "NSIGHT_HOME=%s/%s/nsight" % (self.root, home),
                "SESSIONS_DIR=%s/%s/sessions" % (self.root, home),
                "COMPLETIONS_DIR=%s/%s/completions" % (self.root, home),
                "IMAGE_PROXY=test-proxy", "IMAGE_AGENT=test-agent"]

    def install(self, home, harness=None):
        r = run_limited(self.make_args(home, *self.TARGETS, harness=harness), timeout=180,
                        env=self.env, cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_an_install_into_a_path_with_a_space_matches_one_without(self):
        self.install("plain")
        self.install("my home")
        self.assertEqual(tree(self.root / "my home"), tree(self.root / "plain"))
        self.assertTrue((self.root / "my home" / "bin" / "nsight").is_file())
        # nothing was made at the pieces the path splits into
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ["fake-bin", "my home", "plain"])

    def test_an_install_from_a_checkout_with_a_space_matches_one_without(self):
        copy = self.root / "my checkout"
        shutil.copytree(REPO, copy, ignore=shutil.ignore_patterns(".git", ".venv", "tests", "__pycache__"))
        self.install("plain")
        self.install("installed", harness=copy / "harness")
        self.assertEqual(tree(self.root / "installed"), tree(self.root / "plain"))

    def test_the_installed_command_runs_from_a_home_with_a_space(self):
        self.install("my home")
        home = self.root / "my home"
        env = dict(self.env, HOME=str(home), NSIGHT_HOME=str(home / "nsight"),
                   NSIGHT_SESSIONS=str(home / "sessions"), NSIGHT_LIBEXEC=str(home / "libexec"))
        for args in (["--help"], ["session", "ls"]):
            r = run_limited([str(home / "bin" / "nsight"), *args], timeout=60, env=env, cwd=str(home))
            self.assertEqual(r.returncode, 0, (args, r.stdout + r.stderr))
            self.assertNotIn("No such file", r.stderr)

    def test_uninstall_removes_the_install_and_nothing_beside_it(self):
        victim = self.root / "my"  # what `rm -rf <root>/my home/...` would remove if it split
        victim.mkdir()
        (victim / "keep").write_text("x")
        self.install("my home")
        r = run_limited(self.make_args("my home", "uninstall"), timeout=60, env=self.env,
                        cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.root / "my home" / "libexec").exists())
        self.assertFalse((self.root / "my home" / "bin" / "nsight").exists())
        self.assertTrue((victim / "keep").is_file())
        self.assertIn('rm -rf "%s/my home/nsight"' % self.root, r.stdout)  # the hint, quoted


class PresetsDirectory(unittest.TestCase):
    """The install replaces each presets directory (the providers' and notify's), so each holds
    exactly the shipped presets."""

    DIRS = ("providers", "nsight_notify/presets")

    def test_a_preset_the_repo_does_not_ship_is_removed(self):
        make = shutil.which("make")
        if not make:
            self.skipTest("no make")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            stale = [root / "libexec" / "providers" / "claude" / "hub.toml",
                     root / "libexec" / "nsight_notify" / "presets" / "old.toml"]
            for f in stale:
                f.parent.mkdir(parents=True)
                f.write_text("old")
            r = run_limited([make, "-C", str(REPO / "harness"), "_install-files",
                             "INSTALL_BIN=%s/bin" % root, "INSTALL_LIBEXEC=%s/libexec" % root,
                             "NSIGHT_HOME=%s/nsight" % root, "SESSIONS_DIR=%s/sessions" % root],
                            timeout=120, cwd=str(root))
            self.assertEqual(r.returncode, 0, r.stderr)
            for f in stale:
                self.assertFalse(f.exists(), f)
            for sub in self.DIRS:
                shipped = REPO / "libexec" / sub
                self.assertEqual(tree(root / "libexec" / sub),
                                 {str(p.relative_to(shipped)): 0o644
                                  for p in shipped.rglob("*.toml")}, sub)


class StaleFiles(unittest.TestCase):
    """`_install-files` leaves INSTALL_LIBEXEC holding what this version ships and nothing an
    older one did (the directory is the install's alone: `uninstall` removes it whole)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.libexec = self.root / "libexec"
        self.make = shutil.which("make")
        if not self.make:
            self.skipTest("no make")

    def install_files(self):
        r = run_limited([self.make, "-C", str(REPO / "harness"), "_install-files",
                         "INSTALL_BIN=%s/bin" % self.root, "INSTALL_LIBEXEC=%s" % self.libexec,
                         "NSIGHT_HOME=%s/nsight" % self.root, "SESSIONS_DIR=%s/sessions" % self.root],
                        timeout=120, cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_files_an_older_version_shipped_are_removed(self):
        self.install_files()
        shipped = tree(self.libexec)
        stale = [self.libexec / "nsight-inference", self.libexec / "nsight_old.py",
                 self.libexec / "retired" / "broker", self.libexec / "nsight_notify" / "old.py",
                 self.libexec / "nsightbrokers" / "old.py", self.libexec / "__pycache__" / "x.pyc"]
        for f in stale:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("old")
        self.install_files()
        for f in stale:
            self.assertFalse(f.exists(), f)
        self.assertFalse((self.libexec / "retired").exists())  # nor the directory it left
        self.assertEqual(tree(self.libexec), shipped)

    def test_an_install_over_a_changed_file_installs_the_shipped_one(self):
        self.install_files()
        target = self.libexec / "nsight-summary"
        target.write_text("edited")
        self.install_files()
        self.assertEqual(target.read_bytes(), (REPO / "libexec" / "nsight-summary").read_bytes())

    def test_the_first_install_and_the_leftovers_of_an_interrupted_one(self):
        (self.root / "libexec.new").mkdir()
        (self.root / "libexec.new" / "half").write_text("x")
        (self.root / "libexec.old").mkdir()
        self.install_files()
        self.assertTrue((self.libexec / "nsight-summary").is_file())
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name.startswith("libexec")),
                         ["libexec"])

    def test_the_installed_integrations_stay_for_the_step_that_replaces_them(self):
        self.install_files()
        kept = self.libexec / "integrations" / "demo" / "descriptor"
        kept.parent.mkdir(parents=True)
        kept.write_text("kept")
        self.install_files()
        self.assertEqual(kept.read_text(), "kept")


class ReplayCatchesMistakes(unittest.TestCase):
    """The replay itself: a missing install line or a real prefix must fail loudly."""

    def test_a_destination_outside_the_temp_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            variables = {"REPO_ROOT": str(REPO), "INSTALL_BIN": d + "/bin",
                         "INSTALL_LIBEXEC": "/nonexistent-prefix/libexec",
                         "NSIGHT_HOME": d + "/c", "SESSIONS_DIR": d + "/s"}
            with self.assertRaises(AssertionError):
                replay("_stage-files", variables)
            self.assertFalse(Path("/nonexistent-prefix").exists())


class Uninstall(unittest.TestCase):
    """`make uninstall` removes what install put outside NSIGHT_HOME and the sessions: the
    launcher, libexec and the bash completion. podman is a stand-in that logs its calls."""

    def test_uninstall_removes_the_launcher_libexec_and_the_completion(self):
        make = shutil.which("make")
        if not make:
            self.skipTest("no make")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            fake = root / "fake-bin"
            fake.mkdir()
            (fake / "podman").write_text('#!/bin/sh\necho "$*" >> "%s/podman.log"\n' % root)
            (fake / "podman").chmod(0o755)
            args = ["INSTALL_BIN=%s/bin" % root, "INSTALL_LIBEXEC=%s/libexec" % root,
                    "NSIGHT_HOME=%s/nsight" % root, "SESSIONS_DIR=%s/sessions" % root,
                    "COMPLETIONS_DIR=%s/completions" % root, "IMAGE_PROXY=test-proxy",
                    "IMAGE_AGENT=test-agent"]
            env = dict(os.environ, PATH="%s:%s" % (fake, os.environ["PATH"]), HOME=str(root))
            for target in ("_install-completions", "uninstall"):
                r = run_limited([make, "-s", "-C", str(REPO / "harness"), target, *args],
                                timeout=120, env=env, cwd=str(root))
                self.assertEqual(r.returncode, 0, r.stderr)
                if target == "_install-completions":
                    self.assertTrue((root / "completions" / "nsight").is_file())
            self.assertFalse((root / "completions" / "nsight").exists())
            self.assertIn("rmi test-proxy test-agent", (root / "podman.log").read_text())


if __name__ == "__main__":
    unittest.main()
