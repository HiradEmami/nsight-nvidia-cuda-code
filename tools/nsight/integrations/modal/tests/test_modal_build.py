#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The build phase of a Modal job (nsight_modal/substrate.py), through the broker: a CPU Sandbox
builds the job's trees and its filesystem is kept as an image (store.ImageStore); a job whose
trees an image already holds builds nothing.
"""
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import nsight_jobs  # noqa: E402
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_SECRET  # noqa: E402
from test_modal_run import COMPILED, JobBase  # noqa: E402


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def source_keys(sandbox):
    """The keys of the trees a build Sandbox was given."""
    with tarfile.open(fileobj=io.BytesIO(sandbox.files["/nsight/source.tgz"]), mode="r:gz") as tar:
        return sorted({n.split("/")[1] for n in tar.getnames()
                       if n.startswith("trees/") and n.count("/") >= 1})


class Base(JobBase):
    def setUp(self):
        super().setUp()
        self.env_image = json.loads((self.state / "pin.json").read_text())["image"]

    def commit(self, text):
        (self.clone / "k.cu").write_text(text)
        git(self.clone, "add", "k.cu")
        git(self.clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", text)
        return git(self.clone, "rev-parse", "HEAD")

    def head(self):
        return git(self.clone, "rev-parse", "HEAD")

    def build(self, *shas, **kw):
        return self.submit_and_wait(trees=[{"commit": s} for s in shas], run=None, **kw)

    def compiles(self):
        return [c for c in self.modal.names("Sandbox.create")
                if c["tags"].get("nsight-kind") == "build"]

    def source_names(self, index=0):
        data = self.sandboxes_of("build")[index].files["/nsight/source.tgz"]
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            return sorted(tar.getnames())

    def kept(self):
        return self.broker.substrate.builds.index.load()


class Compile(Base):
    def test_the_build_runs_on_the_environment_image_with_the_sessions_cache_volume(self):
        summary = self.build(self.head())
        (create,) = self.compiles()
        self.assertEqual(create["image"].object_id, self.env_image)
        self.assertEqual((create["cpu"], create["memory"], create.get("gpu")), (8, 16384, None))
        self.assertEqual(create["tags"], {"nsight-kind": "build", "nsight-session": "s1",
                                          "nsight-job": "j0001"})
        self.assertEqual(create["volumes"]["/nsight-cache"].name, "nsight-builds-s1")
        (entry,) = self.kept().values()
        self.assertEqual(summary["job"]["builds_image"], entry["image"])
        self.assertNotIn("builds_on", summary["job"])
        self.assertEqual(summary["sides"][0]["build"]["state"], "built")

    def test_the_source_holds_the_spec_the_runtime_and_each_tree_at_its_key(self):
        self.build(self.head())
        names = self.source_names()
        (key,) = source_keys(self.sandboxes_of("build")[0])
        for name in ("spec/build_keys", "runtime/build", "runtime/compile",
                     "trees/%s/k.cu" % key):
            self.assertIn(name, names)
        launch = [c for c in self.modal.names("Sandbox.exec")
                  if "runtime/compile" in " ".join(c["argv"])]
        self.assertEqual(launch[0]["argv"][3:6], ("nsight-launch", "/nsight/drive", "/nsight/src"))

    def test_the_compile_command_runs_the_runtimes_compile_in_the_cache_volume(self):
        from nsight_modal import wrapper
        from nsightbrokers import jobspec
        self.assertEqual(wrapper.COMPILE_COMMAND,
                         "CCACHE_DIR=/nsight-cache/ccache CCACHE_MAXSIZE=5G bash runtime/compile")
        self.assertTrue((jobspec.RUNTIME_DIR / "compile").is_file())

    def test_the_build_sizes_come_from_the_environment(self):
        with mock.patch.dict(os.environ, {"NSIGHT_MODAL_BUILD_CPUS": "2",
                                          "NSIGHT_MODAL_BUILD_MEM_MB": "4096"}):
            self.build(self.head())
        (create,) = self.compiles()
        self.assertEqual((create["cpu"], create["memory"]), (2, 4096))

    def test_a_second_job_with_the_same_trees_builds_nothing(self):
        self.build(self.head())
        summary = self.build(self.head())
        self.assertEqual(len(self.compiles()), 1)
        self.assertEqual(summary["sides"][0]["build"], {"state": "kept"})

    def test_a_job_without_a_build_command_still_makes_an_image_of_its_trees(self):
        self.submit_and_wait(build=None)
        self.assertEqual(len(self.compiles()), 1)
        self.assertNotIn("spec/build", self.source_names())
        self.assertEqual(len(self.kept()), 1)
        self.assertFalse(list((self.clone / "out" / ".nsight-job").glob("*/build")))

    def test_a_new_commit_builds_alone_on_the_image_that_holds_the_other(self):
        a = self.head()
        first = self.build(a)
        b = self.commit("kernel 2\n")
        summary = self.build(a, b)
        self.assertEqual(len(self.compiles()), 2)
        self.assertEqual(self.compiles()[1]["image"].object_id, first["job"]["builds_image"])
        self.assertEqual([s["build"]["state"] for s in summary["sides"]], ["kept", "built"])
        self.assertEqual(len(source_keys(self.sandboxes_of("build")[1])), 1)
        self.assertEqual(summary["job"]["builds_on"], first["job"]["builds_image"])

    def test_a_base_image_modal_expired_is_forgotten_and_every_tree_builds_again(self):
        a = self.head()
        first = self.build(a)
        self.modal.expired.add(first["job"]["builds_image"])
        b = self.commit("kernel 2\n")
        summary = self.build(a, b)
        self.assertEqual(summary["exit_code"], 0, summary)
        self.assertEqual(self.compiles()[-1]["image"].object_id, self.env_image)
        self.assertEqual([s["build"]["state"] for s in summary["sides"]], ["built", "built"])
        self.assertNotIn(first["job"]["builds_image"], [v["image"] for v in self.kept().values()])
        self.assertIn("gone from Modal", self.note_text())

    def test_an_image_holds_at_most_max_image_keys_builds(self):
        from nsight_modal import substrate
        shas = [self.head()] + [self.commit("kernel x%d\n" % i)
                                for i in range(substrate.MAX_IMAGE_KEYS)]
        self.build(*shas[:substrate.MAX_IMAGE_KEYS])
        # The full image plus the new key would hold nine: the new key is built on the
        # environment image, with the old one beside it.
        self.build(shas[0], shas[-1])
        self.assertEqual(self.compiles()[1]["image"].object_id, self.env_image)
        self.assertTrue(all(len(v["keys"]) <= substrate.MAX_IMAGE_KEYS
                            for v in self.kept().values()))


class Records(Base):
    def failing(self, keys_failed, log_after):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                keys = source_keys(sandbox)
                bad = keys[:keys_failed]
                lines = (["nsight-build: started", "line one"]
                         + ["nsight-build: failed %s\n%s" % (k, log_after) for k in bad]
                         + ["nsight-build: done failed " + " ".join(bad)])
                return 1, "\n".join(lines) + "\n"
            return 0, ""
        self.modal.exec_handler = handler

    def records(self, key):
        return self.clone / "out" / ".nsight-job" / "j0001" / "build" / key

    def test_a_failed_build_is_the_codes_failure_with_its_log_and_keeps_no_image(self):
        self.failing(1, "nvcc fatal: boom")
        summary = self.build(self.head())
        self.assertEqual((summary["outcome"], summary.get("cause")),
                         (nsight_jobs.CODE_FAILURE, nsight_jobs.CAUSE_CODE))
        (key,) = source_keys(self.sandboxes_of("build")[0])
        self.assertEqual(self.records(key).joinpath("rc").read_text(), "1\n")
        self.assertEqual(self.records(key).joinpath("log").read_text(), "nvcc fatal: boom\n")
        self.assertEqual(self.kept(), {})
        self.assertEqual(self.modal.names("Sandbox.snapshot_filesystem")[1:], [])  # the pin's

    def test_a_build_that_succeeded_has_the_whole_output_as_its_log(self):
        summary = self.build(self.head())
        self.assertEqual(summary["exit_code"], 0, summary)
        (key,) = source_keys(self.sandboxes_of("build")[0])
        self.assertEqual(self.records(key).joinpath("rc").read_text(), "0\n")
        self.assertEqual(self.records(key).joinpath("log").read_text(), COMPILED)

    def test_the_outcome_is_read_from_the_closing_line_however_long_the_output(self):
        from nsight_modal import sdk
        long = "x" * 200 + "\n"

        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                (key,) = source_keys(sandbox)
                return 0, "nsight-build: started\n" + long * 2000 + "nsight-build: done\n"
            return 0, ""
        self.modal.exec_handler = handler
        with mock.patch.object(sdk, "DETACH_TAIL_BYTES", 4096):  # only the end is read back
            summary = self.build(self.head())
        self.assertEqual((summary["outcome"], summary["exit_code"]), (nsight_jobs.OK, 0), summary)

    def test_a_compilation_that_did_not_run_to_its_end_is_an_infrastructure_failure(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                return 2, "bash: runtime/compile: no such file\n"
            return 0, ""
        self.modal.exec_handler = handler
        summary = self.build(self.head())
        self.assertEqual((summary["outcome"], summary["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_INFRA))
        self.assertIn("could not make the image of the job's trees", summary["reason"])
        self.assertIn("no such file", summary["reason"])

    def test_the_compiler_caches_counters_are_kept_beside_the_records(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                return 0, "nsight-build: started\nnsight-ccache: hits 3\nnsight-build: done\n"
            return 0, ""
        self.modal.exec_handler = handler
        self.build(self.head())
        self.assertEqual((self.clone / "out" / ".nsight-job" / "j0001" / "ccache-stats-build")
                         .read_text(), "hits\t3\n")

    def test_modal_refusing_the_build_sandbox_is_an_infrastructure_failure_without_the_token(self):
        self.modal.fail["Sandbox.create"] = modal_fakes.ResourceExhaustedError(
            "no capacity for %s" % TOKEN_SECRET)
        summary = self.build(self.head())
        self.assertEqual(summary["cause"], nsight_jobs.CAUSE_INFRA)
        self.assertIn("no capacity", summary["reason"])
        self.assertNotIn(TOKEN_SECRET, json.dumps(summary))

    def test_a_build_sandbox_modal_never_starts_is_never_started(self):
        from nsight_modal import sdk
        self.modal.create_gate = __import__("threading").Event()
        self.addCleanup(self.modal.create_gate.set)
        with mock.patch.object(sdk, "CREATE_WAIT_S", 0.5):
            summary = self.build(self.head())
        self.assertEqual(summary["cause"], nsight_jobs.CAUSE_NEVER_STARTED)
        self.assertIn("did not start a Sandbox within", summary["reason"])


class Eviction(Base):
    def cap(self, images):
        self.broker.substrate.builds.index.cap = images

    def test_the_default_cap_is_eight_images(self):
        from nsight_modal import substrate
        self.assertEqual((substrate.KEPT_IMAGES, self.broker.substrate.builds.index.cap), (8, 8))

    def test_forget_deletes_every_kept_image_and_the_cache_volume(self):
        image = self.build(self.head())["job"]["builds_image"]
        volume = "nsight-builds-%s" % self.broker.session
        self.assertIn(volume, self.modal.volumes)
        self.assertEqual(self.broker.substrate.forget(), [])
        self.assertEqual(self.modal.deleted_images, [image])
        self.assertEqual(self.kept(), {})
        self.assertNotIn(volume, self.modal.volumes)

    def test_forget_names_the_volume_modal_would_not_delete(self):
        self.build(self.head())
        sdk = self.broker.substrate.transport
        from nsight_modal.sdk import ModalError

        def refuse(name):
            raise ModalError("Modal is not answering")
        sdk.delete_volume = refuse
        left = self.broker.substrate.forget()
        self.assertEqual(len(left), 1)
        self.assertIn("nsight-builds-", left[0])
        self.assertIn("Modal is not answering", left[0])

    def test_forget_asks_nothing_about_a_volume_a_session_never_made(self):
        self.assertEqual(self.broker.substrate.forget(), [])
        self.assertNotIn("Volume.objects.delete", [what for what, _ in self.modal.calls])

    def test_images_past_the_cap_are_deleted_least_recently_used_first(self):
        self.cap(2)
        images = []
        for text in (None, "kernel b\n", "kernel c\n"):
            sha = self.head() if text is None else self.commit(text)
            images.append(self.build(sha)["job"]["builds_image"])
            time.sleep(1.1)  # `used` is whole seconds
        self.assertEqual(self.modal.deleted_images, [images[0]])
        self.assertEqual({v["image"] for v in self.kept().values()}, set(images[1:]))

    def test_a_delete_modal_refuses_is_noted_and_the_image_stays_kept(self):
        self.cap(1)
        first = self.build(self.head())["job"]["builds_image"]
        self.modal.fail["image_delete"] = modal_fakes.Error("nope")
        self.build(self.commit("kernel b\n"))
        self.assertIn(first, [v["image"] for v in self.kept().values()])
        self.assertIn("nope", self.note_text())

    def test_an_image_modal_no_longer_has_is_forgotten_when_its_delete_says_not_found(self):
        self.cap(1)
        first = self.build(self.head())["job"]["builds_image"]
        self.modal.fail["image_delete"] = modal_fakes.NotFoundError("gone")
        self.build(self.commit("kernel b\n"))
        self.assertNotIn(first, [v["image"] for v in self.kept().values()])

    def test_the_kept_images_survive_a_broker_restart(self):
        self.build(self.head())
        self.broker = self.make_broker()
        self.assertEqual(self.build(self.head())["sides"][0]["build"], {"state": "kept"})
        self.assertEqual(len(self.compiles()), 1)


if __name__ == "__main__":
    unittest.main()
