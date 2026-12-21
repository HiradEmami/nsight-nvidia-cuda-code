#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsightbrokers/runtime: the scripts every job runs, in its container. Run here outside
one, with the container's paths moved into a temporary directory (NSIGHT_RT_*).
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import fake_clock

REPO = Path(__file__).resolve().parent.parent
RUNTIME = REPO / "libexec" / "nsightbrokers" / "runtime"


class Runtime(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.spec, self.builds, self.out = base / "spec", base / "builds", base / "out"
        self.cache, self.tools, self.bin = base / "cache", base / "tools", base / "bin"
        for d in (self.spec, self.builds, self.out, self.cache, self.tools / "bin", self.bin):
            d.mkdir(parents=True)
        self.base = base
        self.write("job", "j0007")

    def write(self, name, text):
        (self.spec / name).write_text(text)

    def tree(self, key, files=None):
        d = self.builds / key
        d.mkdir()
        for rel, text in (files or {}).items():
            (d / rel).write_text(text)
        return d

    def run_script(self, script, path_extra=(), **extra):
        env = {"PATH": ":".join([str(p) for p in path_extra] + ["/usr/bin", "/bin"]),
               "NSIGHT_RT_SPEC": str(self.spec), "NSIGHT_RT_BUILDS": str(self.builds),
               "NSIGHT_RT_OUT": str(self.out), "NSIGHT_RT_CACHE": str(self.cache),
               "NSIGHT_RT_TOOLS": str(self.tools), "NSIGHT_RT_CCACHE_BIN": str(self.base / "ccache-bin"),
               "HOME": str(self.base), **extra}
        return subprocess.run(["bash", str(RUNTIME / script)], env=env, capture_output=True,
                              text=True, timeout=60)

    def record(self, *parts):
        return (self.out / ".nsight-job" / "j0007").joinpath(*parts)

    # -- build ----------------------------------------------------------------------

    def test_build_records_each_tree_and_goes_on_past_a_failure(self):
        self.tree("aaa", {"ok": "1"})
        self.tree("bbb")
        self.write("build", 'test -f ok && echo built in "$PWD" && touch product')
        self.write("build_keys", "bbb\naaa\n")
        r = self.run_script("build")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.record("build", "aaa", "rc").read_text().strip(), "0")
        self.assertNotEqual(self.record("build", "bbb", "rc").read_text().strip(), "0")
        self.assertIn("built in %s/aaa" % self.builds, self.record("build", "aaa", "log").read_text())
        self.assertTrue((self.builds / "aaa" / "product").exists())
        self.assertGreaterEqual(float(self.record("build", "aaa", "seconds").read_text()), 0)

    def test_a_command_sees_the_substrates_facts_and_nothing_of_the_internals(self):
        self.tree("aaa")
        self.write("cpus", "12")
        self.write("cuda_arch", "90")
        self.write("cpu_arch", "neoverse-v2")
        self.write("build", "env | sort")
        self.write("build_keys", "aaa\n")
        self.run_script("build")
        env = self.record("build", "aaa", "log").read_text()
        for line in ("NSIGHT_JOB_CPUS=12", "NSIGHT_CUDA_ARCH=90", "NSIGHT_CPU_ARCH=neoverse-v2"):
            self.assertIn(line, env)
        for name in ("NSIGHT_BUILD_SRC", "NSIGHT_BUILD_DIR", "NSIGHT_COMMIT", "NSIGHT_ROUND", "NSIGHT_LABEL"):
            self.assertNotIn(name + "=", env)

    def test_compilers_run_through_ccache_keeping_their_own_time(self):
        tools_bin = self.tools / "bin"
        (tools_bin / "ccache").write_text('#!/bin/sh\necho "ccache $*" >> "%s/calls"\n'
                                          '[ "$1" = --print-stats ] && echo hits 3 && exit 0\n'
                                          '[ "$1" = -z ] && exit 0\nexec "$@"\n' % self.base)
        (self.bin / "gcc").write_text("#!/bin/sh\necho compiled\n")
        for f in (tools_bin / "ccache", self.bin / "gcc"):
            f.chmod(0o755)
        os.utime(self.bin / "gcc", (1000000000, 1000000000))
        self.tree("aaa")
        self.write("build", 'gcc -c x.c; g=$(command -v gcc); '
                            'stat -c %Y "$g" 2>/dev/null || stat -f %m "$g"; '
                            'echo "base=$CCACHE_BASEDIR nohash=$CCACHE_NOHASHDIR dir=$CCACHE_DIR"')
        self.write("build_keys", "aaa\n")
        self.run_script("build", path_extra=[self.bin])
        log = self.record("build", "aaa", "log").read_text()
        self.assertIn("compiled", log)
        self.assertIn("1000000000", log)  # the wrapper has the real compiler's time
        self.assertIn("base=%s nohash=1 dir=%s/ccache" % (self.builds, self.cache), log)
        self.assertIn("-c x.c", (self.base / "calls").read_text())
        self.assertIn("hits 3", self.record("ccache-stats-build").read_text())

    def test_a_substrates_own_cache_keeps_its_place_and_the_compilers_go_through_it_once(self):
        tools_bin = self.tools / "bin"
        (tools_bin / "ccache").write_text('#!/bin/sh\n[ "$1" = -z ] && exit 0\nexec "$@"\n')
        (self.bin / "gcc").write_text("#!/bin/sh\necho compiled\n")
        for f in (tools_bin / "ccache", self.bin / "gcc"):
            f.chmod(0o755)
        self.tree("aaa")
        self.write("build", 'command -v gcc; echo "dir=$CCACHE_DIR"; '
                            'echo "launcher=${CMAKE_CUDA_COMPILER_LAUNCHER-none}"')
        self.write("build_keys", "aaa\n")
        self.run_script("build", path_extra=[self.bin], NSIGHT_RT_CCACHE="provided",
                        CCACHE_DIR="/substrate/cache", CMAKE_CUDA_COMPILER_LAUNCHER="ccache")
        log = self.record("build", "aaa", "log").read_text()
        self.assertIn(str(self.base / "ccache-bin" / "gcc"), log)  # the wrapper, not the compiler
        self.assertIn("dir=/substrate/cache", log)
        self.assertIn("launcher=none", log)

    # -- run ------------------------------------------------------------------------

    def argv(self, *args):
        (self.spec / "argv").write_bytes(b"".join(a.encode() + b"\0" for a in args))

    def test_one_side_and_one_round_writes_to_out_itself(self):
        self.tree("aaa", {"data": "x"})
        self.write("sides", "3f2a9c1d7e0b aaa\n")
        self.argv("bash", "-c", 'cat data > "$NSIGHT_OUT/got"; echo "in $PWD"; exit 3')
        r = self.run_script("run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.out / "got").read_text(), "x")
        run = self.record("runs", "3f2a9c1d7e0b", "r1")
        self.assertEqual(run.joinpath("rc").read_text().strip(), "3")
        self.assertIn("in %s/aaa" % self.builds, run.joinpath("log").read_text())

    def test_rounds_alternate_the_order_and_each_run_has_its_own_out(self):
        self.tree("aaa")
        self.tree("bbb")
        self.write("sides", "floor aaa\ncand bbb\n")
        self.write("rounds", "3")
        order = self.base / "order"
        self.argv("bash", "-c", 'echo "$(basename "$PWD") $NSIGHT_OUT" >> %s' % order)
        self.run_script("run")
        lines = order.read_text().split("\n")[:-1]
        self.assertEqual([line.split()[0] for line in lines],
                         ["aaa", "bbb", "bbb", "aaa", "aaa", "bbb"])
        self.assertEqual(lines[1].split()[1], "%s/cand/r1" % self.out)
        for side in ("floor", "cand"):
            for r in (1, 2, 3):
                self.assertTrue(self.record("runs", side, "r%d" % r, "rc").exists())

    def test_the_same_tree_twice_is_two_sides(self):
        self.tree("aaa")
        self.write("sides", "3f2a aaa\n3f2a#2 aaa\n")
        self.argv("true")
        self.run_script("run")
        self.assertTrue(self.record("runs", "3f2a", "r1", "rc").exists())
        self.assertTrue(self.record("runs", "3f2a#2", "r1", "rc").exists())

    def test_results_past_the_limit_lose_their_largest_files_never_the_record(self):
        self.tree("aaa")
        self.write("sides", "s aaa\n")
        self.write("limit_bytes", "3000")
        self.argv("bash", "-c", 'head -c 5000 /dev/zero > "$NSIGHT_OUT/big"; '
                                'head -c 2000 /dev/zero > "$NSIGHT_OUT/mid"; '
                                'head -c 100 /dev/zero > "$NSIGHT_OUT/small"; echo done')
        self.run_script("run")
        self.assertFalse((self.out / "big").exists())
        self.assertTrue((self.out / "mid").exists())
        self.assertTrue((self.out / "small").exists())
        self.assertTrue(self.record("runs", "s", "r1", "log").exists())
        self.assertEqual(self.record("omitted").read_text(), "5000 big\n")

    def test_the_record_counts_toward_the_limit_but_is_never_removed(self):
        self.tree("aaa")
        self.write("sides", "s aaa\n")
        self.write("limit_bytes", "1000")
        self.argv("bash", "-c", 'head -c 500 /dev/zero > "$NSIGHT_OUT/a"; head -c 4000 /dev/zero')
        self.run_script("run")
        self.assertFalse((self.out / "a").exists())
        self.assertEqual(self.record("runs", "s", "r1", "log").stat().st_size, 4000)
        self.assertEqual(self.record("omitted").read_text(), "500 a\n")

    def test_a_log_past_log_bytes_keeps_its_tail_behind_a_line_saying_so(self):
        self.tree("aaa")
        self.write("sides", "s aaa\n")
        self.write("log_bytes", "100")
        self.argv("bash", "-c", 'head -c 4000 /dev/zero; echo the end')
        self.run_script("run")
        log = self.record("runs", "s", "r1", "log").read_bytes()
        self.assertEqual(log.split(b"\n", 1)[0],
                         b"[nsight: the first 3908 bytes of this log are cut; its last 100 follow]")
        self.assertEqual(log.split(b"\n", 1)[1], b"\0" * 92 + b"the end\n")

    def test_a_build_log_past_log_bytes_keeps_its_tail(self):
        self.tree("aaa")
        self.write("build", "seq 1000")
        self.write("build_keys", "aaa\n")
        self.write("log_bytes", "4")
        self.run_script("build")
        log = self.record("build", "aaa", "log").read_text()
        self.assertTrue(log.startswith("[nsight: the first 3889 bytes of this log are cut"), log)
        self.assertTrue(log.endswith("]\n000\n"), log)

    def run_on_the_clock(self, rounds, command):
        """runtime/run with stop_s 30 on a fake clock at 1000 (FAKE_CLOCK is its file)."""
        clock = self.base / "clock"
        fake_clock(self.bin, clock)
        self.tree("aaa")
        self.write("sides", "s aaa\n")
        self.write("rounds", str(rounds))
        self.write("stop_s", "30")
        self.argv("bash", "-c", command)
        r = self.run_script("run", path_extra=[self.bin], FAKE_CLOCK=str(clock))
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.base / "clock.calls"
        return calls.read_text().split() if calls.exists() else []

    def test_a_command_past_stop_s_is_stopped_and_only_the_record_stays(self):
        calls = self.run_on_the_clock(2, 'echo started; echo x > "$NSIGHT_OUT/x"; '
                                         'echo 5000 > "$FAKE_CLOCK"')
        self.assertEqual(calls, ["30"])
        run = self.record("runs", "s", "r1")
        self.assertEqual(run.joinpath("rc").read_text().strip(), "124")
        self.assertIn("started", run.joinpath("log").read_text())
        self.assertEqual(self.record("time_limit").read_text().strip(), "30")
        self.assertFalse(self.record("runs", "s", "r2").exists())
        self.assertEqual(os.listdir(self.out), [".nsight-job"])

    def test_each_run_has_the_time_left_and_one_in_time_keeps_its_results(self):
        calls = self.run_on_the_clock(2, 'echo x > "$NSIGHT_OUT/x"; '
                                         'echo $(($(cat "$FAKE_CLOCK") + 10)) > "$FAKE_CLOCK"; '
                                         'exit 124')
        self.assertEqual(calls, ["30", "20"])
        self.assertEqual(self.record("runs", "s", "r2", "rc").read_text().strip(), "124")
        self.assertFalse(self.record("time_limit").exists())
        self.assertTrue((self.out / "s" / "r2" / "x").exists())

    def test_runs_left_when_the_time_is_up_do_not_run(self):
        calls = self.run_on_the_clock(3, 'echo $(($(cat "$FAKE_CLOCK") + 15)) > "$FAKE_CLOCK"')
        self.assertEqual(calls, ["30", "15"])
        self.assertEqual(self.record("runs", "s", "r2", "rc").read_text().strip(), "0")
        self.assertFalse(self.record("runs", "s", "r3").exists())
        self.assertEqual(self.record("time_limit").read_text().strip(), "30")

    def test_without_stop_s_the_command_runs_without_a_limit_of_the_runtimes(self):
        clock = self.base / "clock"
        fake_clock(self.bin, clock)
        self.tree("aaa")
        self.write("sides", "s aaa\n")
        self.argv("true")
        self.run_script("run", path_extra=[self.bin], FAKE_CLOCK=str(clock))
        self.assertFalse((self.base / "clock.calls").exists())
        self.assertEqual(self.record("runs", "s", "r1", "rc").read_text().strip(), "0")
        self.assertFalse(self.record("time_limit").exists())

    # -- compile --------------------------------------------------------------------

    def archive(self, trees=("aaa",), build=None, keys=None):
        """A compilation's working directory: spec/, runtime/ and the trees to build."""
        arch = self.base / "archive"
        (arch / "spec").mkdir(parents=True)
        (arch / "spec" / "job").write_text("j0007")
        if build is not None:
            (arch / "spec" / "build").write_text(build)
            (arch / "spec" / "build_keys").write_text("".join(k + "\n" for k in (keys or trees)))
        shutil.copytree(RUNTIME, arch / "runtime")
        for key in trees:
            (arch / "trees" / key).mkdir(parents=True)
            (arch / "trees" / key / "src.c").write_text("int main;")
        return arch

    def compile(self, arch, path_extra=(), **extra):
        env = {"PATH": ":".join([str(p) for p in path_extra] + ["/usr/bin", "/bin"]),
               "NSIGHT_RT_RUNTIME": str(self.base / "opt-runtime"),
               "NSIGHT_RT_SPEC": str(self.base / "nsight-spec"),
               "NSIGHT_RT_BUILDS": str(self.builds), "NSIGHT_RT_BUILD_OUT": str(self.base / "build-out"),
               "NSIGHT_RT_TOOLS": str(self.tools), "NSIGHT_RT_CCACHE_BIN": str(self.base / "ccache-bin"),
               "HOME": str(self.base), **extra}
        return subprocess.run(["bash", "runtime/compile"], cwd=arch, env=env,
                              capture_output=True, text=True, timeout=60)

    def built(self, *parts):
        return (self.base / "build-out" / ".nsight-job" / "j0007").joinpath(*parts)

    def test_compile_places_the_runtime_the_spec_and_each_tree_where_the_job_finds_them(self):
        arch = self.archive(trees=("aaa", "bbb"))
        (self.base / "nsight-spec").mkdir()
        (self.base / "nsight-spec" / "stale").write_text("from an earlier compilation")
        r = self.compile(arch)
        self.assertEqual((r.returncode, r.stdout), (0, "nsight-build: done\n"), r.stderr)
        self.assertTrue((self.base / "opt-runtime" / "build").is_file())
        self.assertEqual((self.base / "nsight-spec" / "job").read_text(), "j0007")
        self.assertFalse((self.base / "nsight-spec" / "stale").exists())
        self.assertEqual((self.builds / "aaa" / "src.c").read_text(), "int main;")
        self.assertTrue((self.builds / "bbb" / "src.c").is_file())
        self.assertFalse((arch / "trees" / "aaa").exists())  # moved, not copied

    def test_compile_builds_each_tree_in_place_and_keeps_the_records(self):
        arch = self.archive(trees=("aaa", "bbb"), build="touch product && echo built")
        r = self.compile(arch)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "nsight-build: started")
        self.assertEqual(r.stdout.splitlines()[-1], "nsight-build: done")
        for key in ("aaa", "bbb"):
            self.assertTrue((self.builds / key / "product").is_file())
            self.assertEqual(self.built("build", key, "rc").read_text().strip(), "0")

    def test_compile_fails_after_naming_the_tree_that_failed_with_the_end_of_its_log(self):
        arch = self.archive(trees=("aaa", "bbb"),
                            build='if [ "${PWD##*/}" = bbb ]; then seq 1 60; exit 3; fi; true')
        r = self.compile(arch)
        self.assertEqual(r.returncode, 1)
        lines = r.stdout.splitlines()
        self.assertIn("nsight-build: failed bbb", lines)
        self.assertNotIn("nsight-build: failed aaa", lines)
        tail = lines[lines.index("nsight-build: failed bbb") + 1:]
        self.assertEqual(tail, [str(n) for n in range(21, 61)]  # the last 40 lines
                         + ["nsight-build: done failed bbb"])
        self.assertEqual(self.built("build", "aaa", "rc").read_text().strip(), "0")

    def test_compile_reports_the_compiler_caches_counters_as_lines(self):
        (self.tools / "bin" / "ccache").write_text(
            '#!/bin/sh\n[ "$1" = --print-stats ] && printf "hits\\t3\\n" && exit 0\n'
            '[ "$1" = -z ] && exit 0\nexec "$@"\n')
        (self.tools / "bin" / "ccache").chmod(0o755)
        arch = self.archive(build="true")
        r = self.compile(arch)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nsight-ccache: hits 3", r.stdout.splitlines())

    def test_compile_builds_in_the_cache_the_substrate_provides_and_makes_its_directory(self):
        cache = self.base / "volume" / "ccache"
        arch = self.archive(build='echo "mode=$NSIGHT_RT_CCACHE dir=$CCACHE_DIR max=$CCACHE_MAXSIZE"')
        r = self.compile(arch, CCACHE_DIR=str(cache), CCACHE_MAXSIZE="5G")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(cache.is_dir())
        self.assertIn("mode=provided dir=%s max=5G" % cache, self.built("build", "aaa", "log").read_text())

    def test_compile_without_a_build_places_everything_and_builds_nothing(self):
        arch = self.archive()
        r = self.compile(arch)
        self.assertEqual((r.returncode, r.stdout), (0, "nsight-build: done\n"), r.stderr)
        self.assertEqual(list((self.base / "build-out").iterdir()), [])  # nothing was built

    # -- finish ---------------------------------------------------------------------

    def finish(self, name, result, rc):
        env = {"PATH": "/usr/bin:/bin", "NSIGHT_RT_OUT": str(self.out), "HOME": str(self.base)}
        return subprocess.run(["bash", str(RUNTIME / "finish"), name, str(result), str(rc)],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_finish_packs_the_results_under_the_name_and_exits_with_the_runs_status(self):
        (self.out / "a.txt").write_text("result")
        r = self.finish(".nsight/artifacts/0005/res", self.base / "result.tgz", 7)
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertFalse(self.out.exists())  # moved into the archive's staging area
        listing = subprocess.run(["tar", "-tzf", str(self.base / "result.tgz")],
                                 capture_output=True, text=True).stdout.split()
        self.assertIn(".nsight/artifacts/0005/res/a.txt", listing)

    def test_finish_with_a_status_of_zero_exits_zero(self):
        (self.out / "a.txt").write_text("result")
        self.assertEqual(self.finish("res", self.base / "result.tgz", 0).returncode, 0)

    def test_finish_that_cannot_write_the_result_exits_94_whatever_the_runs_status(self):
        (self.out / "a.txt").write_text("result")
        (self.base / "afile").write_text("x")
        self.assertEqual(self.finish("res", self.base / "afile" / "result.tgz", 0).returncode, 94)

    def test_scripts_parse_and_pass_shellcheck_where_it_is_installed(self):
        scripts = ("common.sh", "build", "run", "compile", "finish")
        for script in scripts:
            r = subprocess.run(["bash", "-n", str(RUNTIME / script)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        if shutil.which("shellcheck"):
            r = subprocess.run(["shellcheck", "-x", "-s", "bash", *[str(RUNTIME / s) for s in scripts]],
                               capture_output=True, text=True, cwd=RUNTIME)
            self.assertEqual(r.returncode, 0, r.stdout)


if __name__ == "__main__":
    unittest.main()
