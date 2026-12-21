#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Platform-scoped local GPU launch and injected CUDA driver selection."""

import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "libexec"), str(ROOT / "integrations/local/host")]
from nsight_local import gpu, podman, hostcheck, image
from nsightbrokers.wire import BadRequest


class TegraGPU(unittest.TestCase):
    def options(self, **extra):
        return dict(
            podman="/usr/bin/podman",
            name="test-gpu",
            image="env:pin",
            device=podman.DEVICE,
            mounts=[],
            pids_limit=64,
            memory="1g",
            timeout_s=30,
            home_kib=0,
            entry="run",
            **extra,
        )

    def test_non_tegra_uses_existing_command_without_runtime_lookup(self):
        with (
            mock.patch.object(gpu, "is_tegra", return_value=False),
            mock.patch.object(gpu.shutil, "which") as which,
        ):
            self.assertEqual(
                gpu.phase_command(**self.options()),
                podman.phase_command(**self.options()),
            )
        which.assert_not_called()

    def test_cpu_builds_do_not_change_even_on_tegra(self):
        opts = self.options()
        opts.update(device=None, entry="build")
        with (
            mock.patch.object(gpu, "is_tegra", return_value=True),
            mock.patch.object(gpu.shutil, "which") as which,
        ):
            self.assertEqual(gpu.phase_command(**opts), podman.phase_command(**opts))
        which.assert_not_called()

    def test_tegra_gpu_probe_and_run_keep_existing_security_and_mounts(self):
        for entry in ("probe", "run"):
            opts = self.options()
            opts["entry"] = entry
            with (
                self.subTest(entry=entry),
                mock.patch.object(gpu, "is_tegra", return_value=True),
                mock.patch.object(gpu.shutil, "which", return_value="/usr/bin/crun"),
            ):
                cmd = gpu.phase_command(**opts)
            self.assertEqual(
                cmd[:4], ["/usr/bin/podman", "--runtime", "/usr/bin/crun", "run"]
            )
            self.assertEqual(cmd[cmd.index("--group-add") + 1], "keep-groups")
            self.assertIn("NSIGHT_RT_TEGRA=1", cmd)
            for flag in (
                "--network=none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--http-proxy=false",
                "--pids-limit",
                "--memory",
                "--timeout",
            ):
                self.assertIn(flag, cmd)
            self.assertNotIn("--privileged", cmd)
            self.assertNotIn("-v", cmd)
            self.assertEqual(cmd[-2:], ["env:pin", "/opt/nsight-runtime/" + entry])

    def test_missing_crun_is_actionable_and_never_falls_back(self):
        with (
            mock.patch.object(gpu, "is_tegra", return_value=True),
            mock.patch.object(gpu.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(gpu.GpuSetupError, "crun"):
                gpu.phase_command(**self.options())

    def test_pure_builder_refuses_tegra_settings_without_a_gpu(self):
        opts = self.options()
        opts["device"] = None
        with self.assertRaises(ValueError):
            podman.phase_command(**opts, tegra_runtime="/usr/bin/crun")

    def test_configuration_returns_setup_guidance_when_crun_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bin").mkdir()
            with (
                mock.patch.object(hostcheck, "_run", return_value=(0, "12 /root", "")),
                mock.patch.object(gpu, "is_tegra", return_value=True),
                mock.patch.object(gpu.shutil, "which", return_value=None),
            ):
                result = hostcheck.check_job(tmp, say=lambda _: None)
        self.assertEqual(result[0].state, "unset")
        self.assertIn("crun", result[0].summary)
        self.assertTrue(result[0].fix)


class DriverLibrary(unittest.TestCase):
    def driver_dirs(self, root):
        """NSIGHT_RT_DRIVER_DIRS naming the three injected layouts under ROOT, in the runtime's order."""
        return ":".join(str(root / layout) for layout in ("nvidia", "tegra", "openrm"))

    def source_runtime(self, *driver_dirs, **extra):
        env = {"PATH": "/usr/bin:/bin", **extra}
        script = '. "$1"; shift; if [ "$#" -gt 0 ]; then setup_cuda_driver "$@" || exit; fi; '
        script += 'printf "%s" "${LD_LIBRARY_PATH-<unset>}"'
        return subprocess.run(
            [
                "bash",
                "-uc",
                script,
                "test",
                str(ROOT / "libexec/nsightbrokers/runtime/common.sh"),
                *driver_dirs,
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_no_marker_preserves_image_library_path(self):
        r = self.source_runtime(LD_LIBRARY_PATH="/image/lib:/image/compat")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "/image/lib:/image/compat")

    def test_selected_driver_precedes_image_compat_without_dropping_other_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "libcuda.so.1").touch()
            r = self.source_runtime(tmp, LD_LIBRARY_PATH="/image/lib:/image/compat")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, tmp + ":/image/lib:/image/compat")

    def test_empty_image_library_path_does_not_add_current_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "libcuda.so.1").touch()
            for extra in ({}, {"LD_LIBRARY_PATH": ""}):
                r = self.source_runtime(tmp, **extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout, tmp)

    def test_missing_selected_driver_fails_before_any_workload(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.source_runtime(tmp)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("libcuda.so.1", r.stderr)

    def test_alternate_injected_layout_is_selected_when_first_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            alternate = Path(tmp) / "tegra"
            alternate.mkdir()
            (alternate / "libcuda.so.1").touch()
            r = self.source_runtime(
                str(Path(tmp) / "nvidia"),
                str(alternate),
                LD_LIBRARY_PATH="/image/compat",
            )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, str(alternate) + ":/image/compat")

    def test_marker_activates_driver_selection_when_common_is_sourced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = root / "nvidia"
            driver.mkdir()
            (driver / "libcuda.so.1").touch()
            dirs = self.driver_dirs(root)
            r = self.source_runtime(
                NSIGHT_RT_TEGRA="1", NSIGHT_RT_DRIVER_DIRS=dirs, LD_LIBRARY_PATH="/image/compat"
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, str(driver) + ":/image/compat")
            r = self.source_runtime(NSIGHT_RT_DRIVER_DIRS=dirs, LD_LIBRARY_PATH="/image/compat")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "/image/compat")

    def test_marker_selects_openrm_when_legacy_layouts_are_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = root / "openrm"
            driver.mkdir()
            (driver / "libcuda.so.1.1").touch()
            (driver / "libcuda.so.1").symlink_to("libcuda.so.1.1")
            r = self.source_runtime(
                NSIGHT_RT_DRIVER_DIRS=self.driver_dirs(root),
                NSIGHT_RT_TEGRA="1",
                LD_LIBRARY_PATH="/image/compat:/image/lib",
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, str(driver) + ":/image/compat:/image/lib")

    def test_existing_driver_layout_keeps_priority_when_openrm_also_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for layout in ("nvidia", "openrm"):
                driver = root / layout
                driver.mkdir()
                (driver / "libcuda.so.1").touch()
            r = self.source_runtime(
                NSIGHT_RT_DRIVER_DIRS=self.driver_dirs(root), NSIGHT_RT_TEGRA="1"
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, str(root / "nvidia"))

    def test_broken_legacy_driver_link_falls_back_to_openrm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "nvidia"
            legacy.mkdir()
            (legacy / "libcuda.so.1").symlink_to("missing-driver")
            driver = root / "openrm"
            driver.mkdir()
            (driver / "libcuda.so.1").touch()
            r = self.source_runtime(
                NSIGHT_RT_DRIVER_DIRS=self.driver_dirs(root), NSIGHT_RT_TEGRA="1"
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, str(driver))


class HardwareDriverAdmission(unittest.TestCase):
    def run_driver(
        self, *, rootless_error=None, limits_error=None, image_missing=False
    ):
        def run(cmd, **kwargs):
            missing = image_missing and cmd[1:3] == ["image", "inspect"]
            return subprocess.CompletedProcess(
                cmd, 1 if missing else 0, "crun", "missing"
            )

        with tempfile.TemporaryDirectory() as tmp:
            argv = [
                "gpu-compat-test.py",
                "--source",
                str(ROOT),
                "--tools",
                tmp,
                "--work",
                str(Path(tmp) / "work"),
                "--configure",
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(subprocess, "run", side_effect=run),
                mock.patch.object(image, "check_rootless", side_effect=rootless_error),
                mock.patch.object(image, "check_limits", side_effect=limits_error),
                mock.patch.object(
                    hostcheck,
                    "check_job",
                    side_effect=AssertionError(
                        "configure workload reached before admission"
                    ),
                ) as workload,
            ):
                try:
                    runpy.run_path(
                        str(ROOT / "integrations/local/tests/gpu-compat-test.py"),
                        run_name="__main__",
                    )
                finally:
                    workload.assert_not_called()

    def test_rootful_podman_is_refused_before_configure_probe(self):
        with self.assertRaisesRegex(BadRequest, "rootless"):
            self.run_driver(rootless_error=BadRequest("rootless required"))

    def test_unenforced_limits_are_refused_before_configure_probe(self):
        with self.assertRaisesRegex(BadRequest, "limits"):
            self.run_driver(limits_error=BadRequest("limits not enforced"))

    def test_missing_image_has_pre_pull_guidance(self):
        with self.assertRaisesRegex(RuntimeError, "podman pull"):
            self.run_driver(image_missing=True)


if __name__ == "__main__":
    unittest.main()
