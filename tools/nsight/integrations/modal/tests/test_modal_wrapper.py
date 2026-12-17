#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a Modal job phase runs (nsight_modal/wrapper.py): the command, its arguments and the input
prelude, and the ncu shim the pin installs (nsight_modal/ncu-shim), run by real bash on this host in
a temporary directory.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE.parent / "host"), str(REPO / "libexec")]
from nsight_modal import sdk, wrapper  # noqa: E402

SHIM = HERE.parent / "host" / "nsight_modal" / "ncu-shim"


class Command(unittest.TestCase):
    def test_the_container_paths_are_the_real_ones_by_default(self):
        self.assertEqual(wrapper.Paths(), wrapper.Paths(
            in_dir="/nsight/in", in_tar="/nsight/in.tgz", result="/nsight/result.tgz",
            tools="/opt/nsight-tools"))

    def test_the_script_gets_its_paths_as_arguments_in_order(self):
        paths = wrapper.Paths(in_dir="/mnt/in with space", in_tar="/mnt/in.tgz",
                              result="/out/it's.tgz", tools="/opt/t")
        cmd = wrapper.command(paths, 'printf "[%s]\\n" "$0" "$@"', "out dir", "j0001")
        done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), [
            "[nsight-job]", "[/mnt/in with space]", "[/opt/t]", "[out dir]", "[j0001]",
            "[/out/it's.tgz]", "[/mnt/in.tgz]"])

    def test_the_command_holds_no_part_of_the_job(self):
        cmd = wrapper.command(wrapper.Paths(), wrapper.RUN, ".nsight/artifacts/0005-verify/res",
                              "j0001")
        self.assertLess(len(cmd), 8192)
        self.assertNotIn("argv", cmd.replace("spec/argv", ""))



def make_tools(base):
    """A tools directory as the bundle makes it: bin/ncu is a relative symlink to the launcher."""
    tools = base / "tools"
    (tools / "bin").mkdir(parents=True)
    (tools / "nsight-compute").mkdir()
    ncu = tools / "nsight-compute" / "ncu"
    ncu.write_text('#!/bin/sh\necho "real ncu: $*"\n')
    ncu.chmod(0o755)
    os.symlink("../nsight-compute/ncu", tools / "bin" / "ncu")
    nsys = tools / "bin" / "nsys"
    nsys.write_text('#!/bin/sh\necho "real nsys: $*"\n')
    nsys.chmod(0o755)
    return tools


class InputPrelude(unittest.TestCase):
    """The prelude RUN starts with unpacks the job's input; the image's tools are as the pin
    left them."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        tools = make_tools(self.base)
        (self.base / "in-src" / "spec").mkdir(parents=True)
        (self.base / "in-src" / "spec" / "job").write_text("j0001")
        subprocess.run(["tar", "-czf", str(self.base / "in.tgz"), "-C", str(self.base / "in-src"),
                        "."], check=True)
        self.paths = wrapper.Paths(in_dir=str(self.base / "in"), in_tar=str(self.base / "in.tgz"),
                                   result=str(self.base / "result.tgz"), tools=str(tools))

    def prelude(self):
        cmd = wrapper.command(self.paths, wrapper.PREP, "out", "j0001")
        done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_input_is_unpacked(self):
        self.prelude()
        self.assertEqual((self.base / "in" / "spec" / "job").read_text(), "j0001")

    def test_the_tools_directory_is_left_as_the_pin_made_it(self):
        self.prelude()
        ncu = self.base / "tools" / "bin" / "ncu"
        self.assertTrue(ncu.is_symlink())
        self.assertFalse((self.base / "tools" / "ncu-real").exists())
        self.assertFalse((self.base / "tools" / "bin" / "ncu-real").exists())

    def test_the_run_script_knows_nothing_of_ncu(self):
        self.assertNotIn("ncu", wrapper.RUN)
        self.assertNotIn("ncu", wrapper.PREP)


class NcuShim(unittest.TestCase):
    """nsight_modal/ncu-shim, installed over bin/ncu as the pin does (sdk.add_tools): the real
    ncu is bin/ncu-real, still a relative symlink to the launcher."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.bin = make_tools(self.base) / "bin"
        os.rename(self.bin / "ncu", self.bin / "ncu-real")
        shutil.copyfile(SHIM, self.bin / "ncu")
        os.chmod(self.bin / "ncu", 0o755)

    def tool(self, name, *args):
        done = subprocess.run([str(self.bin / name), *args], capture_output=True, text=True,
                              timeout=30)
        return done.returncode, done.stdout.strip()

    def test_the_shim_is_where_the_sdk_installs_it_from(self):
        self.assertEqual(SHIM, Path(sdk.NCU_SHIM))
        self.assertTrue(SHIM.is_file())

    def test_ncu_runs_with_clock_control_none(self):
        self.assertEqual(self.tool("ncu", "--set", "full", "./k"),
                         (0, "real ncu: --clock-control none --set full ./k"))

    def test_ncu_with_an_explicit_clock_control_is_left_as_it_is(self):
        self.assertEqual(self.tool("ncu", "--clock-control", "base", "./k"),
                         (0, "real ncu: --clock-control base ./k"))
        self.assertEqual(self.tool("ncu", "--clock-control=none", "./k"),
                         (0, "real ncu: --clock-control=none ./k"))

    def test_the_shim_keeps_every_argument_exactly(self):
        self.assertEqual(self.tool("ncu", "-k", "regex:a b", "--", "./k", "x y"),
                         (0, "real ncu: --clock-control none -k regex:a b -- ./k x y"))

    def test_the_rest_of_the_tools_directory_is_untouched(self):
        self.assertEqual(self.tool("nsys", "--version"), (0, "real nsys: --version"))
        launcher = self.base / "tools" / "nsight-compute" / "ncu"
        self.assertIn("real ncu", launcher.read_text())  # the launcher, not the shim

    def test_the_shim_is_the_tools_ncu_on_path(self):
        path = os.pathsep.join([str(self.bin), os.environ["PATH"]])
        done = subprocess.run(["bash", "-c", "command -v ncu"], capture_output=True, text=True,
                              env=dict(os.environ, PATH=path))
        self.assertEqual(done.stdout.strip(), str(self.bin / "ncu"))

    def test_the_real_ncu_is_run_by_the_path_the_symlink_names(self):
        """The launcher is run as the file the symlink resolves to, as before the shim."""
        launcher = self.base / "tools" / "nsight-compute" / "ncu"
        launcher.write_text('#!/bin/sh\necho "$0"\n')
        done = subprocess.run([str(self.bin / "ncu")], capture_output=True, text=True, timeout=30)
        self.assertEqual(Path(done.stdout.strip()).resolve(), launcher.resolve())


if __name__ == "__main__":
    unittest.main()
