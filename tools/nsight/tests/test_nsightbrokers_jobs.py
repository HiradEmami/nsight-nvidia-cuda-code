#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsightbrokers' job pieces every kind shares: the request (request), a job's trees and their
build keys (trees), the session's kept builds (store), and the spec and summary around the
runtime (jobspec).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsightbrokers import jobspec, request, store, trees  # noqa: E402
from nsightbrokers.wire import BadRequest  # noqa: E402

GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")


class Clone(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.clone = self.base / "clone"
        self.git("init", "-q", str(self.clone))
        (self.clone / "src").mkdir()
        (self.clone / "src" / "a.c").write_text("int a;\n")
        (self.clone / "run.sh").write_text("#!/bin/sh\n")
        (self.clone / "run.sh").chmod(0o755)
        os.symlink("src/a.c", self.clone / "link")
        (self.clone / ".gitignore").write_text("out/\n")
        self.git("-C", str(self.clone), "add", "-A")
        self.git("-C", str(self.clone), "commit", "-qm", "c1")
        self.sha = self.git("-C", str(self.clone), "rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.run(["git", *args], env=GIT_ENV, check=True, capture_output=True,
                              text=True).stdout

    def dest(self, name):
        d = self.base / name
        d.mkdir()
        return d


class Request(Clone):
    def check(self, **fields):
        return request.check_request(dict({"trees": [{}], "run": {"argv": ["true"]}}, **fields),
                                     self.clone)

    def test_a_shell_command_runs_as_bash(self):
        job = self.check(run={"shell": "make test"}, build="make")
        self.assertEqual(job["argv"], ["bash", "-c", "make test"])
        self.assertEqual(job["build"], "make")
        self.assertEqual((job["rounds"], job["out"]), (1, "out"))

    def test_several_commits_and_the_same_one_twice(self):
        job = self.check(trees=[{"commit": self.sha}, {"commit": self.sha}], rounds=3)
        self.assertEqual(job["trees"], [{"commit": self.sha}, {"commit": self.sha}])

    def test_refused(self):
        for fields, needle in (
                ({"trees": []}, "1 to 8"),
                ({"trees": [{"commit": "HEAD"}]}, "full sha"),
                ({"trees": [{"commit": "0" * 40}]}, "not in the session"),
                ({"trees": [{}, {"commit": self.sha}]}, "only tree"),
                ({"trees": [{"workspace": "../x"}]}, "workspace"),
                ({"trees": [{"workspace": ".nsight"}]}, "workspace"),
                ({"trees": [{"commit": self.sha}], "inputs": ["x"]}, "working tree only"),
                ({"run": None}, "builds, runs or both"),
                ({"run": {"argv": []}}, "non-empty"),
                ({"run": None, "build": "make", "rounds": 2}, "rounds go with a run"),
                ({"rounds": 0}, "rounds"),
                ({"out": "src"}, "tracks"),
                ({"out": ".git"}, "--out"),
                ({"time_min": 0}, "time_min")):
            with self.subTest(fields):
                with self.assertRaises(BadRequest) as cm:
                    self.check(**fields)
                self.assertIn(needle, str(cm.exception))


class Trees(Clone):
    def test_side_names(self):
        self.assertEqual(trees.side_names([{"commit": "a" * 40}, {"commit": "b" * 40},
                                           {"commit": "a" * 40}]),
                         ["a" * 12, "b" * 12, "a" * 12 + "#2"])
        self.assertEqual(trees.side_names([{}]), ["tree"])

    def test_a_commit_and_its_working_tree_have_one_key(self):
        work = self.dest("work")
        trees.stage(self.clone, {}, work, "out", [], 1 << 20, 1000)
        committed = self.dest("committed")
        trees.stage(self.clone, {"commit": self.sha}, committed, "out", [], 1 << 20, 1000)
        from_work = trees.entries(work)
        self.assertEqual(from_work, trees.entries(committed))
        self.assertEqual(from_work, trees.commit_entries(self.clone, self.sha, "out"))
        key = trees.build_key(from_work, "img@sha256:1", "make", "90", "x86-64-v3")
        self.assertRegex(key, r"^[0-9a-f]{24}$")
        self.assertTrue(os.path.islink(work / "link"))
        self.assertTrue(os.access(committed / "run.sh", os.X_OK))

    def test_the_key_names_content_image_command_and_targets(self):
        e = trees.commit_entries(self.clone, self.sha, "out")
        base = trees.build_key(e, "img", "make", "90", "x")
        for changed in (trees.build_key(e[1:], "img", "make", "90", "x"),
                        trees.build_key(e, "img2", "make", "90", "x"),
                        trees.build_key(e, "img", "make -j", "90", "x"),
                        trees.build_key(e, "img", "make", "100", "x"),
                        trees.build_key(e, "img", "make", "90", "y")):
            self.assertNotEqual(base, changed)

    def test_an_edit_changes_the_working_trees_key(self):
        before = self.dest("before")
        trees.stage(self.clone, {}, before, "out", [], 1 << 20, 1000)
        (self.clone / "src" / "a.c").write_text("int b;\n")
        after = self.dest("after")
        trees.stage(self.clone, {}, after, "out", [], 1 << 20, 1000)
        self.assertNotEqual(trees.entries(before), trees.entries(after))

    def test_out_and_nsight_state_are_never_part_of_a_tree(self):
        (self.clone / ".nsight").mkdir()
        (self.clone / ".nsight" / "state").write_text("x")
        (self.clone / "out").mkdir()
        (self.clone / "out" / "r").write_text("x")
        work = self.dest("work")
        trees.stage(self.clone, {}, work, "out", [], 1 << 20, 1000)
        names = [e[0] for e in trees.entries(work)]
        self.assertNotIn(".nsight/state", names)
        self.assertNotIn("out/r", names)

    def test_a_symlinked_directory_is_never_followed(self):
        secret = self.base / "secret"
        secret.mkdir()
        (secret / "key").write_text("operator secret")
        os.symlink(secret, self.clone / "src" / "evil")
        work = self.dest("work")
        trees.stage(self.clone, {}, work, "out", [], 1 << 20, 1000)
        self.assertTrue(os.path.islink(work / "src" / "evil"))
        self.assertFalse((work / "src" / "evil").is_dir() and not os.path.islink(work / "src" / "evil"))

    def test_a_tree_past_its_size_is_refused(self):
        with self.assertRaises(BadRequest):
            trees.stage(self.clone, {}, self.dest("w"), "out", [], 4, 1000)
        with self.assertRaises(BadRequest):
            trees.stage(self.clone, {"commit": self.sha}, self.dest("c"), "out", [], 4, 1000)


class DirStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.store = store.DirStore(self.base / "builds", cap_bytes=1 << 30)

    def built(self, key, size, used=None):
        b = self.store.staging("j0001", 0, self.base)
        (b / "f").write_bytes(b"x" * size)
        self.store.keep(store.Plan(), {key: b})
        if used is not None:
            index = self.store.index.load()
            index[key]["used"] = used
            self.store.index.save(index)

    def test_keep_and_has(self):
        self.assertFalse(self.store.has("a" * 24))
        self.built("a" * 24, 10)
        self.assertTrue(self.store.has("a" * 24))
        self.assertEqual((self.store.path("a" * 24) / "f").read_bytes(), b"x" * 10)
        self.assertEqual(self.store.plan(["a" * 24, "b" * 24]).build, ["b" * 24])

    def test_evict_the_least_recently_used_first_never_one_in_use(self):
        for used, key in enumerate(("a" * 24, "b" * 24, "c" * 24)):
            self.built(key, 100000, used=100 + used)
        self.store.touch(None, ["a" * 24])
        self.store.cap = 250000
        removed = self.store.evict(None, ["b" * 24])
        self.assertEqual(removed, ["c" * 24])
        self.assertTrue(self.store.has("a" * 24) and self.store.has("b" * 24))

    def test_discard_job_removes_the_trees_a_job_was_staging_and_no_other_jobs(self):
        mine, more = (self.store.staging("j0002", i, self.base) for i in (0, 1))
        other = self.store.staging("j0003", 0, self.base)
        (mine / "half").write_text("x")
        self.store.discard_job("j0002")
        self.assertFalse(mine.exists() or more.exists())
        self.assertTrue(other.exists())


class Jobspec(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_spec_files(self):
        spec = self.base / "spec"
        jobspec.write_spec(spec, job="j0003", sides=[("a", "k1"), ("b", "k2")], build_keys=["k1"],
                           build="make", argv=["bash", "-c", "x y"], rounds=2, cuda_arch="90")
        self.assertEqual((spec / "sides").read_text(), "a k1\nb k2\n")
        self.assertEqual((spec / "argv").read_bytes(), b"bash\0-c\0x y\0")
        self.assertEqual((spec / "cuda_arch").read_text(), "90")
        self.assertFalse((spec / "cpu_arch").exists())

    def record(self, rel, text):
        path = self.base / "res" / ".nsight-job" / "j0003" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_the_summary_of_a_comparison(self):
        self.record("build/k2/rc", "0\n")
        self.record("build/k2/seconds", "12.5\n")
        self.record("build/k2/log", "built\n")
        for side, rcs in (("aaa", ("0", "0")), ("bbb", ("0", "1"))):
            for r, rc in enumerate(rcs, 1):
                self.record("runs/%s/r%d/rc" % (side, r), rc + "\n")
                self.record("runs/%s/r%d/seconds" % (side, r), "1.5\n")
                self.record("runs/%s/r%d/log" % (side, r), "line\x1b[31m red\n" * 9)
        self.record("ccache-stats-build", "direct_cache_hit\t4\ncache_miss\t2\n")
        self.record("ccache-stats-run", "direct_cache_hit\t1\n")
        self.record("omitted", "5000 big.bin\n")
        results = jobspec.Results(self.base / "res", "out", "j0003")
        s = jobspec.summarize("j0003", [("aaa", "k1", "a" * 40), ("bbb", "k2", "b" * 40)],
                              {"k1": "kept", "k2": "built"}, results, rounds=2, ran=True)
        self.assertEqual(s["outcome"], "code_failure")
        self.assertEqual(s["exit_code"], 1)
        self.assertEqual(s["failed"], {"side": "bbb", "phase": "run", "round": 2})
        self.assertEqual(s["sides"][0]["build"], {"state": "kept"})
        self.assertEqual(s["sides"][1]["build"]["state"], "built")
        self.assertEqual(s["sides"][1]["runs"][1]["log"], "out/.nsight-job/j0003/runs/bbb/r2/log")
        self.assertEqual(len(s["sides"][1]["runs"][1]["tail"]), 5)
        self.assertNotIn("\x1b", json.dumps(s))
        self.assertEqual(s["build_cache"], {"hits": 5, "misses": 2, "uncacheable": 0})
        self.assertEqual(s["omitted"], [{"path": "out/big.bin", "bytes": 5000}])

    def test_a_failed_build_is_the_first_failure(self):
        self.record("build/k1/rc", "2\n")
        self.record("build/k1/log", "error: x\n")
        results = jobspec.Results(self.base / "res", "out", "j0003")
        s = jobspec.summarize("j0003", [("tree", "k1", None)], {"k1": "built"}, results,
                              rounds=1, ran=False)
        self.assertEqual(s["failed"], {"side": "tree", "phase": "build"})
        self.assertEqual(s["exit_code"], 2)
        self.assertEqual(s["sides"][0]["build"]["tail"], ["error: x"])
        self.assertNotIn("runs", s["sides"][0])

    def test_a_session_without_a_build_command_shows_no_build(self):
        self.record("runs/tree/r1/rc", "0\n")
        results = jobspec.Results(self.base / "res", "out", "j0003")
        s = jobspec.summarize("j0003", [("tree", "k1", None)], {"k1": "none"}, results,
                              rounds=1, ran=True)
        self.assertNotIn("build", s["sides"][0])
        self.assertEqual(s["outcome"], "ok")

    def test_a_record_that_is_a_symlink_is_not_read(self):
        secret = self.base / "secret"
        secret.write_text("0\n")
        (self.base / "res" / ".nsight-job" / "j0003" / "build" / "k1").mkdir(parents=True)
        os.symlink(secret, self.base / "res" / ".nsight-job" / "j0003" / "build" / "k1" / "rc")
        results = jobspec.Results(self.base / "res", "out", "j0003")
        self.assertEqual(results.build("k1")["state"], "failed")

    def test_the_input_packs_to_the_same_bytes_whenever_it_is_made(self):
        spec = self.base / "spec"
        jobspec.write_spec(spec, job="j0003")
        tree = self.base / "tree"
        tree.mkdir()
        (tree / "f").write_text("x")
        one = jobspec.pack_input(self.base / "a.tgz", spec, {"k1": tree}).read_bytes()
        two = jobspec.pack_input(self.base / "b.tgz", spec, {"k1": tree}).read_bytes()
        self.assertEqual(one, two)

    def test_a_pack_keeps_files_dirs_and_links_as_roots_and_stops_past_its_bytes(self):
        import tarfile
        src = self.base / "src"
        (src / "d").mkdir(parents=True)
        (src / "d" / "f").write_text("12345")
        os.symlink("d/f", src / "link")
        os.mkfifo(src / "fifo")
        dest = self.base / "p.tgz"
        trees.pack(dest, [("x", src)], max_bytes=5)
        with tarfile.open(dest) as tar:
            self.assertEqual(sorted(m.name for m in tar), ["x", "x/d", "x/d/f", "x/link"])
            self.assertEqual({(m.uid, m.uname) for m in tar}, {(0, "")})
        with self.assertRaises(ValueError):
            trees.pack(dest, [("x", src)], max_bytes=4)

    def test_a_compilation_is_read_plain_or_behind_a_log_prefix(self):
        a, b = "a" * 24, "b" * 24
        out = ["nsight-build: started", "cc a.cu", "nsight-ccache: cache_miss 2",
               "nsight-build: failed " + b, "error: x", "nsight-build: done failed " + b]
        for prefix in ("", "#8 0.300 "):
            compiled = jobspec.Compiled([prefix + line for line in out])
            self.assertTrue(compiled.started)
            self.assertEqual(compiled.ended, [b])
            self.assertEqual(compiled.failed, {b: [prefix + "error: x"]})
            res = self.base / prefix.strip().replace(" ", "_") / "res"
            compiled.write_records(res, "j0003", [a, b], 2.0, {b: compiled.failed[b]})
            results = jobspec.Results(res, "out", "j0003")
            self.assertEqual(results.build(a)["state"], "built")
            self.assertEqual(results.build(b)["tail"], [prefix + "error: x"])
            self.assertEqual(results.build_cache(), {"hits": 0, "misses": 2, "uncacheable": 0})

    def test_a_compilations_logs_keep_their_tails_of_log_bytes(self):
        a = "a" * 24
        compiled = jobspec.Compiled(["nsight-build: started", "x" * 50, "nsight-build: done"])
        res = self.base / "res"
        compiled.write_records(res, "j0003", [a], 2.0, {}, log_bytes=19)
        log = (res / ".nsight-job" / "j0003" / "build" / a / "log").read_text()
        self.assertEqual(log, "[nsight: the first 73 bytes of this log are cut; its last 19 "
                              "follow]\nnsight-build: done\n")

    def test_a_compilation_without_its_closing_line_did_not_end(self):
        compiled = jobspec.Compiled(["nsight-build: started", "killed"])
        self.assertIsNone(compiled.ended)
        self.assertEqual(jobspec.Compiled(["nsight-build: done"]).ended, [])


if __name__ == "__main__":
    unittest.main()
