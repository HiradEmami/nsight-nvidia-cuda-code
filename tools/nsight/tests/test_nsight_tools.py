#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight-tools: the tools bundles for every architecture, from a fake devtools
repository and a fake ccache release served as file:// URLs, with a fake podman for the
agent image's Nsight versions and the static ccache build.
"""
import gzip
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tests.helpers import load_script

NSIGHT_TOOLS = Path(__file__).resolve().parent.parent / "libexec" / "nsight-tools"
sys.path.insert(0, str(NSIGHT_TOOLS.parent))
HOST = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
OTHER = "arm64" if HOST == "amd64" else "amd64"
CCACHE_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}

# `run ... nsight-agent-base` prints the agent's Nsight packages; `run ... ubuntu` (the static
# ccache build) writes /out/ccache.
FAKE_PODMAN = """\
#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if "nsight-agent-base" in args:
    print("nsight-systems-cli-2026.5.1\\nnsight-compute-2026.3.0")
    sys.exit(0)
out = args[args.index("-v") + 1].split(":")[0]
with open(os.path.join(out, "ccache"), "w") as f:
    f.write("#!/bin/sh\\necho built ccache\\n")
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "built"), "w") as f:
    f.write("yes")
"""


def tar_bytes(files, mode="w:xz"):
    """A tar of {path: bytes, or ('link', target)}."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tar:
        for path, body in files.items():
            info = tarfile.TarInfo(path)
            if isinstance(body, tuple):
                info.type, info.linkname = tarfile.SYMTYPE, body[1]
                tar.addfile(info)
            else:
                info.size, info.mode = len(body), 0o755
                tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def deb(data):
    """An ar archive holding a debian-binary member and data.tar.xz."""
    out = b"!<arch>\n"
    for name, body in (("debian-binary", b"2.0\n"), ("data.tar.xz", data)):
        out += ("%-16s%-12s%-6s%-6s%-8s%-10s`\n" % (name, 0, 0, 0, "100644", len(body))).encode()
        out += body + (b"\n" if len(body) % 2 else b"")
    return out


def nsys_tree(arch):
    target = "target-linux-x64" if arch == "amd64" else "target-linux-sbsa-armv8"
    base = "./opt/nvidia/nsight-systems-cli/2026.5.1/"
    return {base + "bin/nsys": ("link", "../%s/nsys" % target),
            base + target + "/nsys": b"#!/bin/sh\necho nsys-" + arch.encode() + b"\n",
            base + target + "/python/lib/stats.py": b"reports"}


def ncu_tree(arch):
    base = "./opt/nvidia/nsight-compute/2026.3.0/"
    return {base + "ncu": b"#!/bin/sh\necho ncu-" + arch.encode() + b"\n",
            base + "sections/SpeedOfLight.section": b"section",
            base + "host/linux-desktop/ncu-ui": b"gui"}


class NsightTools(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        repo, releases = base / "repo", base / "releases"
        for arch in ("amd64", "arm64"):
            d = repo / arch
            d.mkdir(parents=True)
            nsys = "nsight-systems-cli-2026.5.1_2026.5.1.161-1_%s.deb" % arch
            ncu = "nsight-compute-2026.3.0_2026.3.0.1-1_%s.deb" % arch
            (d / nsys).write_bytes(deb(tar_bytes(nsys_tree(arch))))
            (d / ncu).write_bytes(deb(tar_bytes(ncu_tree(arch))))
            index = ("Package: nsight-systems-cli-2026.3.1\nFilename: ./old.deb\n\n"
                     "Package: nsight-systems-cli-2026.5.1\nFilename: ./%s\n\n"
                     "Package: nsight-systems-cli\nFilename: ./unversioned.deb\n\n"
                     "Package: nsight-compute-2026.3.0\nFilename: ./%s\n\n" % (nsys, ncu))
            (d / "Packages.gz").write_bytes(gzip.compress(index.encode()))
        # Upstream publishes a static ccache for the host's architecture's sibling only, so
        # the host's own is built.
        rel = releases / "v4.10.2"
        rel.mkdir(parents=True)
        other = "ccache-4.10.2-linux-%s" % CCACHE_ARCH[OTHER]
        (rel / ("%s.tar.xz" % other)).write_bytes(
            tar_bytes({"%s/ccache" % other: b"#!/bin/sh\necho upstream ccache\n"}))
        self.bin = base / "bin"
        self.bin.mkdir()
        (self.bin / "podman").write_text(FAKE_PODMAN)
        (self.bin / "podman").chmod(0o755)
        self.home = base / "home"
        self.env = dict(os.environ, NSIGHT_HOME=str(self.home),
                        NSIGHT_TOOLS_PODMAN=str(self.bin / "podman"),
                        NSIGHT_TOOLS_DEVTOOLS_REPO="file://%s" % repo,
                        NSIGHT_TOOLS_CCACHE_RELEASES="file://%s" % releases)

    def run_(self, *args):
        p = subprocess.run([sys.executable, str(NSIGHT_TOOLS), *args], env=self.env,
                           capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout, p.stderr

    def test_builds_a_bundle_for_every_architecture(self):
        rc, _, err = self.run_("build")
        self.assertEqual(rc, 0, err)
        key = "nsys-2026.5.1-ncu-2026.3.0-ccache-4.10.2"
        cur = json.loads((self.home / "tools" / "current.json").read_text())
        self.assertEqual((cur["key"], cur["arches"], cur["nsys"], cur["ncu"]),
                         (key, ["amd64", "arm64"], "2026.5.1", "2026.3.0"))
        for arch in ("amd64", "arm64"):
            root = self.home / "tools" / key / arch
            self.assertEqual(subprocess.run([str(root / "bin" / "nsys")], capture_output=True,
                                            text=True).stdout.strip(), "nsys-%s" % arch)
            self.assertEqual(subprocess.run([str(root / "bin" / "ncu")], capture_output=True,
                                            text=True).stdout.strip(), "ncu-%s" % arch)
            # As the packages ship them, nothing removed.
            self.assertTrue(next(root.glob("nsight-systems-cli/target-*/python/lib/stats.py")))
            self.assertTrue((root / "nsight-compute" / "host" / "linux-desktop" / "ncu-ui").exists())
            self.assertTrue(os.access(root / "bin" / "ccache", os.X_OK))
            with tarfile.open(self.home / "tools" / key / ("%s.tar.gz" % arch)) as tar:
                self.assertIn("./bin/nsys", tar.getnames())
                self.assertIn("./bin/ncu", tar.getnames())
        ccache = {arch: subprocess.run([str(self.home / "tools" / key / arch / "bin" / "ccache")],
                                       capture_output=True, text=True).stdout.strip()
                  for arch in ("amd64", "arm64")}
        self.assertEqual(ccache[OTHER], "upstream ccache")
        self.assertEqual(ccache[HOST], "built ccache")

    def test_a_version_the_repository_lacks_is_refused(self):
        rc, _, err = self.run_("build", "--nsys", "2027.1.0", "--arch", HOST)
        self.assertEqual(rc, 1)
        self.assertIn("nsight-systems-cli 2027.1.0 is not in the %s devtools repository (it has "
                      "2026.5.1, 2026.3.1, ...)" % HOST, err)
        self.assertFalse((self.home / "tools" / "current.json").exists())

    def test_a_built_bundle_is_kept(self):
        self.assertEqual(self.run_("build", "--arch", HOST)[0], 0)
        key = "nsys-2026.5.1-ncu-2026.3.0-ccache-4.10.2"
        nsys = self.home / "tools" / key / HOST / "bin" / "nsys"
        before = nsys.resolve().stat().st_ino
        rc, _, err = self.run_("build", "--arch", HOST)
        self.assertEqual(rc, 0, err)
        self.assertIn("is built for %s (--force rebuilds it)" % HOST, err)
        self.assertEqual(nsys.resolve().stat().st_ino, before)

    def test_a_rebuild_reuses_the_kept_ccache(self):
        rc, _, err = self.run_("build", "--arch", HOST)
        self.assertEqual(rc, 0, err)
        (self.bin / "built").unlink()
        rc, _, err = self.run_("build", "--arch", HOST, "--force")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("building a static ccache", err)
        self.assertFalse((self.bin / "built").exists())
        key = "nsys-2026.5.1-ncu-2026.3.0-ccache-4.10.2"
        self.assertEqual(subprocess.run([str(self.home / "tools" / key / HOST / "bin" / "ccache")],
                                        capture_output=True, text=True).stdout.strip(),
                         "built ccache")

    def test_each_architectures_index_is_fetched_once(self):
        with mock.patch.dict(os.environ, self.env):
            tools = load_script(NSIGHT_TOOLS, "nsight_tools")
        fetched = []
        real = tools.fetch
        tools.fetch = lambda url: fetched.append(url) or real(url)
        for tool, version in (("nsys", "2026.5.1"), ("ncu", "2026.3.0")):
            tools.package(tool, HOST, version)
        self.assertEqual([u for u in fetched if u.endswith("Packages.gz")],
                         ["%s/%s/Packages.gz" % (self.env["NSIGHT_TOOLS_DEVTOOLS_REPO"], HOST)])


if __name__ == "__main__":
    unittest.main()
