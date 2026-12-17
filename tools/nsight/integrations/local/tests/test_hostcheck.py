#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsight_local.hostcheck: the fixes `nsight configure local` prescribes and the facts it reads.
"""
import sys
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[1] / "host"
sys.path[:0] = [str(HOST), str(Path(__file__).resolve().parents[3] / "libexec")]
from nsight_local import hostcheck  # noqa: E402


class HostCheck(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.units = self.tmp / "units"
        self.units.mkdir()

    def with_refresh(self):
        for unit in hostcheck.REFRESH_UNITS:
            (self.units / unit).write_text("[Unit]\n")

    def test_no_spec_with_the_refresh_service_enables_it(self):
        self.with_refresh()
        fix = hostcheck.spec_fix(None, (str(self.units),))
        self.assertEqual(fix[0], "$ sudo systemctl enable --now nvidia-cdi-refresh.service "
                                 "nvidia-cdi-refresh.path")

    def test_a_stale_spec_of_its_own_is_removed_before_the_refresh_service_is_enabled(self):
        self.with_refresh()
        fix = hostcheck.spec_fix("/etc/cdi/nvidia.json", (str(self.units),))
        self.assertEqual(fix[0], "$ sudo rm /etc/cdi/nvidia.json")
        self.assertIn("systemctl enable --now", fix[1])

    def test_a_stale_refresh_spec_restarts_the_service(self):
        self.with_refresh()
        self.assertEqual(hostcheck.spec_fix(hostcheck.REFRESH_SPEC, (str(self.units),)),
                         ("$ sudo systemctl restart nvidia-cdi-refresh.service",))

    def test_without_the_refresh_service_the_spec_is_generated(self):
        self.assertEqual(hostcheck.spec_fix(None, (str(self.units),))[0],
                         "$ sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml")
        self.assertEqual(hostcheck.spec_fix("/etc/cdi/nvidia.json", (str(self.units),))[0],
                         "$ sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.json")

    def test_the_spec_driver_is_read_from_json_or_yaml(self):
        spec = self.tmp / "nvidia.yaml"
        spec.write_text("- hostPath: /usr/lib/aarch64-linux-gnu/libcuda.so.580.142\n")
        self.assertEqual(hostcheck.spec_driver(spec), "580.142")
        spec.write_text('{"hostPath": "/lib/libcuda.so.575.57.08", "x": "libcuda.so.1"}')
        self.assertEqual(hostcheck.spec_driver(spec), "575.57.08")
        spec.write_text("{}")
        self.assertIsNone(hostcheck.spec_driver(spec))
        self.assertIsNone(hostcheck.spec_driver(self.tmp / "missing"))

    def test_a_spec_that_names_no_driver_is_taken_as_it_is(self):
        spec = self.tmp / "nvidia.json"
        spec.write_text("{}")
        self.assertEqual(hostcheck.check_spec("580.142", (str(spec),)).state, "ok")

    def test_jetson_library_versions_do_not_reject_the_running_driver(self):
        fixtures = (
            ("nvidia.yaml", "- hostPath: /usr/lib/aarch64-linux-gnu/nvidia/libcuda.so.1.1\n"),
            ("nvidia.json", '{"hostPath": "/usr/lib/aarch64-linux-gnu/nvidia/libcuda.so.1.1"}'),
        )
        for name, content in fixtures:
            with self.subTest(name=name):
                spec = self.tmp / name
                spec.write_text(content)
                self.assertIsNone(hostcheck.spec_driver(spec))
                result = hostcheck.check_spec("580.00", (str(spec),), (str(self.units),))
                self.assertEqual(result.state, "ok")
                self.assertEqual(result.fix, ())

    def test_driver_stamped_libraries_after_jetson_names_are_still_checked(self):
        spec = self.tmp / "nvidia.yaml"
        spec.write_text("- libcuda.so.1.1::/usr/lib/aarch64-linux-gnu/nvidia/libcuda.so.1\n"
                        "- hostPath: /usr/lib/x86_64-linux-gnu/libcuda.so.595.58.03\n")
        self.assertEqual(hostcheck.spec_driver(spec), "595.58.03")
        self.assertEqual(hostcheck.check_spec("595.58.03", (str(spec),)).state, "ok")
        stale = hostcheck.check_spec("600.01", (str(spec),), (str(self.units),))
        self.assertEqual(stale.state, "fail")
        self.assertIn("595.58.03", stale.summary)
        self.assertTrue(stale.fix)

    def test_driver_release_suffixes_are_compared_without_truncation(self):
        spec = self.tmp / "nvidia.yaml"
        for version in ("580.142", "595.58.03", "1000.01.02"):
            with self.subTest(version=version):
                spec.write_text("- hostPath: /usr/lib/libcuda.so.%s\n" % version)
                self.assertEqual(hostcheck.spec_driver(spec), version)
                self.assertEqual(hostcheck.check_spec(version, (str(spec),)).state, "ok")
                self.assertEqual(hostcheck.check_spec("999.99", (str(spec),)).state, "fail")

    def podman(self, version):
        fake = self.tmp / "podman"
        fake.write_text("#!/bin/sh\necho 'podman version %s'\n" % version)
        fake.chmod(0o755)
        return str(fake)

    def test_the_spec_version_is_read_from_json_or_yaml(self):
        spec = self.tmp / "nvidia.yaml"
        spec.write_text('---\ncdiVersion: 0.7.0\nkind: nvidia.com/gpu\n')
        self.assertEqual(hostcheck.spec_version(spec), (0, 7, 0))
        spec.write_text('{"cdiVersion":"0.5.0","kind":"nvidia.com/gpu"}')
        self.assertEqual(hostcheck.spec_version(spec), (0, 5, 0))
        spec.write_text("{}")
        self.assertIsNone(hostcheck.spec_version(spec))

    def test_a_spec_newer_than_podman_4_reads_fails_and_names_both_versions(self):
        spec = self.tmp / "nvidia.yaml"
        spec.write_text('cdiVersion: "0.7.0"\nkind: nvidia.com/gpu\n')
        result = hostcheck.check_spec(None, (str(spec),), (str(self.units),),
                                      self.podman("4.9.3"))
        self.assertEqual(result.state, "fail")
        self.assertIn("CDI spec version 0.7.0 and podman 4.9.3 reads up to 0.6.0", result.summary)
        self.assertEqual(result.fix[0], "$ sudo nvidia-ctk cdi generate --feature-flag "
                         "no-additional-gids-for-device-nodes --output=%s" % spec)
        self.assertIn("Or install podman 5.2 or newer", result.fix[-1])
        self.assertNotIn("apt-get", " ".join(result.fix))

    def test_with_the_refresh_service_the_older_spec_flag_goes_in_its_env_file(self):
        self.with_refresh()
        fix = hostcheck.older_spec_fix(hostcheck.REFRESH_SPEC, (str(self.units),))
        self.assertEqual(fix, (
            "$ echo NVIDIA_CTK_CDI_GENERATE_FEATURE_FLAGS=no-additional-gids-for-device-nodes "
            "| sudo tee -a /etc/nvidia-container-toolkit/nvidia-cdi-refresh.env",
            "$ sudo systemctl restart nvidia-cdi-refresh.service"))
        fix = hostcheck.older_spec_fix("/etc/cdi/nvidia.yaml", (str(self.units),))
        self.assertEqual(fix[1], "$ sudo rm /etc/cdi/nvidia.yaml")

    def test_a_spec_podman_reads_is_ok(self):
        spec = self.tmp / "nvidia.yaml"
        for text, podman in (('cdiVersion: "0.5.0"\n', "4.9.3"), ('cdiVersion: "0.6.0"\n', "4.9.3"),
                             ('cdiVersion: "0.7.0"\n', "5.4.2")):
            with self.subTest(spec=text, podman=podman):
                spec.write_text(text)
                self.assertEqual(hostcheck.check_spec(None, (str(spec),), (str(self.units),),
                                                      self.podman(podman)).state, "ok")

    def test_an_old_spec_never_asks_podman(self):
        spec = self.tmp / "nvidia.yaml"
        spec.write_text('cdiVersion: "0.5.0"\n')
        missing = str(self.tmp / "no-podman")
        self.assertEqual(hostcheck.check_spec(None, (str(spec),), podman=missing).state, "ok")

    def test_the_counter_setting(self):
        params = self.tmp / "params"
        params.write_text("ResmanDebugLevel: 4294967295\nRmProfilingAdminOnly: 1\n")
        self.assertTrue(hostcheck.counters_restricted(params))
        self.assertEqual(hostcheck.check_counters(params).fix, hostcheck.COUNTERS_FIX)
        params.write_text("RmProfilingAdminOnly: 0\n")
        self.assertFalse(hostcheck.counters_restricted(params))
        params.write_text("ResmanDebugLevel: 4294967295\n")
        self.assertIsNone(hostcheck.counters_restricted(params))
        self.assertIsNone(hostcheck.counters_restricted(self.tmp / "missing"))

    def test_the_probes_counters_answer(self):
        self.assertEqual(hostcheck.counters_answer("yes\n"), (True, ""))
        self.assertEqual(hostcheck.counters_answer("==ERROR== ERR_NVGPUCTRPERM - no\n"),
                         (False, "==ERROR== ERR_NVGPUCTRPERM - no"))
        self.assertEqual(hostcheck.counters_answer(None), (False, "ncu collected no counters"))
        self.assertEqual(len(hostcheck.counters_answer("x" * 1000)[1]), 300)
        self.assertEqual(hostcheck.counters_answer("bad\x1b[2Jterm\nnext"), (False, "bad[2Jterm next"))

    def test_a_busy_gpu_names_the_driver_reload(self):
        self.assertIn("reload", hostcheck.busy_fix("==ERROR== HARDWARE_BUSY")[0])
        self.assertEqual(hostcheck.busy_fix("other"), ())

    def test_no_tools_bundle_is_unset(self):
        self.assertEqual(hostcheck.check_job(None)[0].state, "unset")
        self.assertEqual(hostcheck.check_job(self.tmp)[0].fix, ("$ make build",))


if __name__ == "__main__":
    unittest.main()
