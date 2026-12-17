#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Source-text guards for host code that touches what the agent writes.

Rule A (argv as text): host shell code never turns an argument array into newline-separated
text and back (`printf '%s\\n' "${arr[@]}"`, or a `while read` loop over a command's output
that appends to an array): a name with a newline in it (a skill directory the agent made)
became extra podman arguments that way. Fill the caller's array in place, or use NUL
separators (`read -r -d ''`). Allowed: ARGV_TEXT_OK below, each with its reason.

Rule B (paths under agent-writable roots): host code does not open, read, write, copy, move,
remove or redirect into a path under an agent-writable root (the session clone, the
transcripts) with a plain call — read_text, write_text, read_bytes, open(, os.replace, and in
shell cat, >, >>, cp, mv, rm, sed -i, tee — because each follows a symlink the agent planted.
Use nsight_safefs (fd walks with O_NOFOLLOW) or nsight-clone-git; a line that is
safe for another reason carries `# nsight-lint: ok <reason>` (the reason is required).

Rules A, B and D match source text, line by line; rule C follows names within one function.
They are guards against regressions of the kinds already fixed, not proofs. Known gaps of
rule C (interprocedural): a path returned by another function, kept in an instance attribute
(other than self.clone), or passed as a parameter is not followed; roots under other names
(`root`, `dest`, `session`: too common to taint) are not seen; subprocess argv is not a sink.
"""
import ast
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# Host-side programs: bin/nsight and libexec (nsight-run and nsight_jobs' container use aside).
HOST_SHELL = [REPO / "bin" / "nsight"] + sorted(
    p for p in (REPO / "libexec").iterdir()
    if p.is_file() and p.read_text(errors="replace").startswith(
        ("#!/usr/bin/env bash", "#!/bin/bash", "#!/bin/sh", "#!/usr/bin/env sh")))
# The broker package's modules (libexec/nsightbrokers/**) are host code too: scanned as the
# flat libexec files are, so code moved into the package is not silently out of scope. (The
# scratchpad replay scripts, r4 astlint.py/taintlint.py, need the same scope check.)
HOST_PYTHON = sorted(
    [p for p in (REPO / "libexec").iterdir()
     if p.is_file() and p.name != "nsight-run" and (p.suffix == ".py" or p.read_text(
         errors="replace").startswith("#!/usr/bin/env python3"))]
    + list((REPO / "libexec" / "nsightbrokers").rglob("*.py")))

MARKER = re.compile(r"#\s*nsight-lint:\s*ok\s+\S")

# Rule A exceptions: (file name, a substring of the line), each justified.
ARGV_TEXT_OK = {
    ("nsight", 'got+=("$line"); done < <("$LIBEXEC_DIR/nsight-agent-flags"'):
        "nsight-agent-flags is the operator's own program printing fixed flags, no agent data",
    ("nsight", 'limit_flags+=("$line"); fi; done <<<"$out"'):
        "nsight-pod-limits is the operator's own program printing flags from fixed defaults and "
        "the operator's $NSIGHT_HOME/config.json (outside the agent's reach), each value validated",
    ("nsight-skill-list", '"${entries[@]}"'):
        "display lines for the operator, not arguments to a command",
    ("nsight", "for i in $(seq 1 25); do"):
        "a fixed count, no agent data",
}

PRINTF_ARRAY = re.compile(r"""printf\s+['"]%s\\n['"]\s+"?\$\{[A-Za-z_][A-Za-z0-9_]*\[@\][+}]""")
ARRAY_FROM_OUTPUT = re.compile(r"""\w+=\(\s*"?\$\(|\bfor\s+\w+\s+in\s+"?\$\(|\b(mapfile|readarray)\b""")
# a shell `read` (as a command) without -r, or without IFS= in a while loop
LOOSE_READ = re.compile(r"""(?:^|[;&|{(!]|\bwhile|\bif|\buntil|\bthen|\bdo)\s*(?:IFS=\S*\s+)?read\s+(?![^;|]*-r)"""
                        r"""|\bwhile\s+read\b""")
READ_INTO_ARRAY = re.compile(r"""while\s+IFS=\s+read\s+-r\s+(?!-d)\w+.*\+=\(""")

# Rule B: an agent-writable root on the line, and a plain file operation.
SHELL_ROOT = re.compile(r"""\$\{?(SESSIONS_DIR|SESSION_DIR|session_dir|DEST)\b|\.nsight/""")
SHELL_OP = re.compile(r"""(^|[\s;(])(cat|cp|mv|rm|tee|chmod|chown|mkdir|ln|touch|head|tail|ls|find|tar|rsync|install)\s"""
                      r"""|sed\s+-i|[^0-9&<>=]>>?\s*"\$|<\s*"\$""")
PY_ROOT = re.compile(r"""(clone|session_dir|SESSIONS|PROJECT_BASE|project_dir)\b\s*/|['"]\.nsight/"""
                     r"""|os\.path\.join\(\s*(self\.)?(clone|session_dir|nsight)\b""")
PY_OP = re.compile(r"""\.(read_text|write_text|read_bytes|write_bytes|unlink|rename|chmod|mkdir)\(|\bopen\("""
                   r"""|os\.(replace|unlink|remove|rename|chmod|mkdir|makedirs)\(|shutil\.\w+\(""")


def lines(path):
    for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        yield n, line


# Rule C (taint, Python, by AST): within a function (or a module's top level), a name assigned
# from an expression that mentions an agent-writable root (self.clone, clone, session_dir,
# SESSIONS*, PROJECT_BASE, project_dir, nsight: the heredoc's .nsight) is tainted, and so is what is
# assigned from it; a plain file operation on a tainted value (a Path method that opens,
# writes, lists, creates, renames or removes; os.* and shutil.* on it as first argument) is a
# finding unless it passes dir_fd= or its line carries the marker. This catches what rule B
# cannot: a path built on one line and used on another (the remote broker's record of a job
# that did not run to its end).
ROOT_ATTRS = {"clone"}
ROOT_NAMES = {"clone", "session_dir", "SESSIONS", "SESSIONS_DIR", "PROJECT_BASE", "project_dir",
              "nsight", "sess", "session_path", "clone_dir"}
SINK_METH = {"read_text", "write_text", "read_bytes", "write_bytes", "open", "unlink", "mkdir",
             "rename", "replace", "chmod", "touch", "symlink_to", "rmdir", "iterdir", "glob",
             "rglob", "exists", "is_file", "stat"}
SINK_FUNC = {("os", f) for f in ("open", "unlink", "remove", "rename", "replace", "chmod",
                                 "mkdir", "makedirs", "listdir", "stat", "lstat", "scandir",
                                 "walk", "rmdir", "symlink", "link")} | \
            {("shutil", f) for f in ("copy", "copy2", "copyfile", "copytree", "move", "rmtree")} \
            | {("os", "utime"), ("os", "truncate"), ("tarfile", "open"), (None, "open")}


def _mentions(node, tainted):
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and (n.id in tainted or n.id in ROOT_NAMES):
            return True
        if isinstance(n, ast.Attribute) and n.attr in ROOT_ATTRS:
            return True
    return False


def taint_findings(source, name):
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["%s: does not parse" % name]
    lines = source.splitlines()
    scopes = [tree] + [n for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    out = []
    for scope in scopes:
        body = scope.body if scope is not tree else [
            n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.ClassDef,
                                                       ast.AsyncFunctionDef))]
        nodes = [x for stmt in body for x in ast.walk(stmt)]
        tainted = set()
        for _ in range(3):
            for n in nodes:
                if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and n.value is not None \
                        and _mentions(n.value, tainted):
                    targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                    for t in targets:
                        for x in ast.walk(t):
                            if isinstance(x, ast.Name):
                                tainted.add(x.id)
                if isinstance(n, ast.For) and _mentions(n.iter, tainted):
                    for x in ast.walk(n.target):
                        if isinstance(x, ast.Name):
                            tainted.add(x.id)
        for n in nodes:
            if not isinstance(n, ast.Call):
                continue
            f, hit = n.func, False
            if isinstance(f, ast.Attribute) and f.attr in SINK_METH and _mentions(f.value, tainted):
                hit = True
            mod = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                else None
            fname = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
            if (mod, fname) in SINK_FUNC and n.args and _mentions(n.args[0], tainted) \
                    and not any(k.arg == "dir_fd" for k in n.keywords):
                hit = True
            if hit and not MARKER.search(lines[n.lineno - 1]):
                out.append("%s:%d: %s" % (name, n.lineno, lines[n.lineno - 1].strip()))
    return sorted(set(out))


def heredocs(path):
    """The Python of a shell script: heredocs (python3 - ... <<'PYEOF' ... PYEOF, the
    command possibly continued over several lines) and python3 -c '...' snippets."""
    text = path.read_text(errors="replace")
    for m in re.finditer(r"python3 -(?:[^\n]*\\\n)*[^\n]*<<'(\w+)'[^\n]*\n(.*?)\n\1\n", text, re.S):
        yield m.group(2)
    for m in re.finditer(r"python3 -c '([^']*)'", text, re.S):
        yield m.group(1)


def heredoc_count(path):
    return sum(1 for _ in heredocs(path))


TAINT_FILES = HOST_PYTHON + [REPO / "agent" / "hooks" / "nsight-session-config",
                             REPO / "agent" / "hooks" / "_nsight_session_config.py"]

# The remote broker's code before 31974fa, in miniature: rule C must flag it.
C1_SHAPE = """
class Broker:
    def run_job(self, job_id, summary, reason):
        path = self.clone / summary["job_log"]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("nsight-run: the job did not run its command.\\n%s\\n" % reason)
"""


# Rule D (host records): a session's host record ($NSIGHT_HOME/sessions/<name>/host.json) is
# read only through nsight_hostrec (load/field; from shell `nsight-hostrec field NAME KEY` via
# bin/nsight's _host_field). A line that names a host
# record and reads or parses it elsewhere fails, unless it carries a marker (a writer that
# updates the record in place, or a parse handed straight to nsight_hostrec.load).
HOSTREC_NAME = re.compile(r"""host\.json|host_json|HOST_JSON|\bsj\b""")
HOSTREC_READ = re.compile(r"""json\.loads?\(|\.read_text\(|\.read_bytes\(|\bopen\(|(^|[\s;(])cat\s""")


class HostLint(unittest.TestCase):
    def test_rule_a_no_argv_through_text(self):
        bad = []
        for path in HOST_SHELL:
            for n, line in lines(path):
                if not (PRINTF_ARRAY.search(line) or READ_INTO_ARRAY.search(line)
                        or ARRAY_FROM_OUTPUT.search(line) or LOOSE_READ.search(line)):
                    continue
                if any(path.name == f and s in line for f, s in ARGV_TEXT_OK):
                    continue
                bad.append("%s:%d: %s" % (path.relative_to(REPO), n, line.strip()))
        self.assertEqual(bad, [], "argv built through newline-separated text:\n" + "\n".join(bad))

    def test_rule_b_no_plain_file_ops_under_agent_roots(self):
        bad = []
        for paths, root, op in ((HOST_SHELL, SHELL_ROOT, SHELL_OP),
                                (HOST_PYTHON + TAINT_FILES[len(HOST_PYTHON):], PY_ROOT, PY_OP)):
            for path in paths:
                for n, line in lines(path):
                    if root.search(line) and op.search(line) and not MARKER.search(line):
                        bad.append("%s:%d: %s" % (path.relative_to(REPO), n, line.strip()))
        self.assertEqual(bad, [], "plain file operation under an agent-writable root (use "
                         "nsight_safefs/nsight-clone-git, or mark `# nsight-lint: ok <reason>`):\n"
                         + "\n".join(bad))

    def test_rule_c_no_tainted_plain_file_ops(self):
        bad = []
        for path in TAINT_FILES:
            bad += taint_findings(path.read_text(errors="replace"), str(path.relative_to(REPO)))
        for path in HOST_SHELL:
            for i, src in enumerate(heredocs(path)):
                bad += taint_findings(src, "%s (heredoc %d)" % (path.relative_to(REPO), i + 1))
        self.assertEqual(bad, [], "a plain file operation on a path derived from an "
                         "agent-writable root (use nsight_safefs/dir_fd, or mark it):\n"
                         + "\n".join(bad))

    def test_rule_d_host_records_only_through_the_accessor(self):
        bad = []
        files = HOST_SHELL + TAINT_FILES + [REPO / "libexec" / "nsight-summary"]
        for path in files:
            if path.name == "nsight_hostrec.py":
                continue
            for n, line in lines(path):
                if HOSTREC_NAME.search(line) and HOSTREC_READ.search(line) \
                        and not MARKER.search(line):
                    bad.append("%s:%d: %s" % (path.relative_to(REPO), n, line.strip()))
        self.assertEqual(sorted(set(bad)), [], "a host record read without nsight_hostrec:\n"
                         + "\n".join(sorted(set(bad))))

    def test_the_scanned_python_includes_every_heredoc_and_snippet(self):
        # Every `python3 -c` snippet and `python3 -` heredoc of a host script is scanned.
        for path in (REPO / "libexec" / "nsight-session-share", REPO / "bin" / "nsight"):
            with self.subTest(path=path.name):
                self.assertEqual(heredoc_count(path), len(re.findall(r"python3 -c? ", path.read_text())))

    def test_rule_c_flags_the_remote_unfinished_job_record_bug(self):
        found = taint_findings(C1_SHAPE, "c1")
        self.assertTrue(any("write_text" in f for f in found), found)
        self.assertTrue(any("mkdir" in f for f in found), found)

    def test_the_rules_catch_what_they_are_for(self):
        self.assertTrue(PRINTF_ARRAY.search("""    printf '%s\\n' "${args[@]}\""""))
        self.assertTrue(READ_INTO_ARRAY.search(
            """while IFS= read -r line; do vol_args+=("$line"); done < <(f)"""))
        self.assertFalse(READ_INTO_ARRAY.search(
            """while IFS= read -r -d '' m; do vol_args+=(-v "$m"); done"""))
        line = """        > "${SESSIONS_DIR}/${name}/.nsight/main-agent-id\""""
        self.assertTrue(SHELL_ROOT.search(line) and SHELL_OP.search(line))
        line = """            path = self.clone / summary["job_log"]; path.write_text(x)"""
        self.assertTrue(PY_ROOT.search(line) and PY_OP.search(line))


if __name__ == "__main__":
    unittest.main()
