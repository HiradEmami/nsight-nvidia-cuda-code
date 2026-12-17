# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A job's files on the host: its trees' sides' names, their files listed and staged into a
broker-owned directory, their build keys, a gzip tar of files, and a job's results checked,
unpacked and brought home.

A tree is the working tree, a workspace directory or a commit of the session's clone. The
clone is the agent's: the working tree's and a workspace's files are copied from fds without
following a symlink (nsight_safefs), and only the copy is read again; a commit is read from the
clone's object store under the clone-git rules (nsight_clonegit.git_cmd), blob by blob, so no git
attribute (export-ignore, export-subst, eol, ident) changes what is staged from what is keyed,
and written without following a symlink. The same content keys the same in either form: a
commit and the working tree it was made from share a key when they hold the same files.
`key_job` keys a job's trees and `stage_keys` stages those a build needs; `extract_results`
unpacks a job's result tar and `copy_back` brings its results home. A leaf above wire and
validate.
"""
import gzip
import hashlib
import os
import stat
import subprocess
import tarfile
import threading
from pathlib import Path, PurePosixPath

import nsight_clonegit
import nsight_jobs
import nsight_safefs

from .wire import BadRequest

# Part of every build key: a new value retires every kept build made before it.
KEY_VERSION = "nsight-build 3"
KEY_LEN = 24
# Never part of a tree: the clone's git and Nsight AI Agent state.
SKIP = (".git", ".nsight")
# The most files one tree or one job's results may hold.
MAX_ENTRIES = 200000


def iter_files(root, rel_dir="."):
    """Files and symlinks under root/rel_dir, as paths relative to `root`, one at a time (a
    caller can stop early); a symlinked directory is not entered."""
    for dirpath, dirnames, filenames in os.walk(Path(root) / rel_dir):
        here = Path(dirpath).relative_to(root)
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_dir():
                yield str(here / name)


def too_many_files(max_entries):
    return ValueError("more than %d files; at most %d can be sent; use --input/--workspace "
                      "to narrow it" % (max_entries, max_entries))


def under(rel, directory):
    """True when the relative path `rel` is `directory` or inside it."""
    rel_parts, dir_parts = PurePosixPath(rel).parts, PurePosixPath(directory).parts
    return rel_parts[:len(dir_parts)] == dir_parts


def workspace_files(root, out, inputs=(), max_entries=None):
    """The files a session sends with a job.

    Every file git tracks or would track (untracked but not ignored), plus each
    `inputs` path (a file, or a directory sent whole, ignored files included).
    Never .git, .nsight, or anything inside the output directory `out`. With `max_entries`,
    more files than that is a ValueError, raised before the rest is listed."""
    root = Path(root)
    rels = set(nsight_clonegit.git_names(
        root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], max_entries))
    if max_entries is not None and len(rels) > max_entries:
        raise too_many_files(max_entries)
    for rel in inputs:
        rel = nsight_jobs.check_relpath(rel)
        nsight_jobs.check_no_symlink_dirs(root, rel)
        path = root / rel
        if not os.path.lexists(path):
            raise ValueError("input does not exist: %s" % rel)
        if path.is_dir() and not path.is_symlink():
            for found in iter_files(root, rel):
                rels.add(found)
                if max_entries is not None and len(rels) > max_entries:
                    raise too_many_files(max_entries)
        else:
            rels.add(rel)
    if max_entries is not None and len(rels) > max_entries:
        raise too_many_files(max_entries)
    return sorted(r for r in rels
                  if PurePosixPath(r).parts[0] not in (".git", ".nsight")
                  and not under(r, out) and os.path.lexists(root / r))


def tree_signature(root, files):
    """What a directory holds: every file by name, size and modification time."""
    entries = []
    for rel in files:
        st = (Path(root) / rel).lstat()
        entries.append("%s %d %d" % (rel, st.st_size, st.st_mtime_ns))
    return hashlib.sha256("\n".join(entries).encode()).hexdigest()


def pack(dest, members, max_bytes=None):
    """Write a gzip tar to `dest` of `members`, (arcname, path) pairs, streamed (a host mount
    can be larger than memory): a directory whole, symlinks kept as links, anything but a
    file, a directory or a symlink left out, every entry root's, and no time in the gzip
    header, so the same files pack to the same bytes. Raises ValueError past `max_bytes` of
    file content."""
    total = 0

    def entry(info):
        nonlocal total
        if not (info.isreg() or info.isdir() or info.issym()):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if info.isreg():
            total += info.size
            if max_bytes is not None and total > max_bytes:
                raise ValueError("the files hold more than %d bytes" % max_bytes)
        return info
    with open(dest, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                                                mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for arcname, path in members:
                tar.add(str(path), arcname=arcname, filter=entry)


def side_names(trees):
    """Each tree's side name: a commit's first 12 hex digits (`<sha>#2` for its second
    appearance), else "tree"."""
    names, seen = [], {}
    for tree in trees:
        base = tree["commit"][:12] if "commit" in tree else "tree"
        seen[base] = seen.get(base, 0) + 1
        names.append(base if seen[base] == 1 else "%s#%d" % (base, seen[base]))
    return names


def tree_files(clone, tree, out, inputs, max_entries):
    """The files a working tree or workspace tree sends, relative to its root."""
    if "workspace" in tree:
        files = []
        for rel in iter_files(Path(clone) / tree["workspace"]):
            if rel.split("/")[0] not in SKIP:
                files.append(rel)
                if len(files) > max_entries:
                    raise too_many_files(max_entries)
        return sorted(files)
    return workspace_files(clone, out, inputs, max_entries)


def stage_files(clone, root_rel, files, dest, max_bytes):
    """Copy `files` (relative to clone/root_rel) into the broker-owned `dest`; symlinks are
    recreated, never followed; FIFOs and devices are skipped. Returns the entries copied."""
    rels = [nsight_jobs.check_relpath(rel) for rel in files]
    prefix = root_rel + "/" if root_rel else ""
    for rel in rels:
        nsight_jobs.check_no_symlink_dirs(clone, prefix + rel)
    croot, dst = nsight_safefs.open_root(clone), nsight_safefs.open_root(dest)
    try:
        src = (nsight_safefs.walk_dir(croot, Path(nsight_jobs.check_relpath(root_rel)).parts)
               if root_rel else os.dup(croot))
        try:
            total = sum(nsight_safefs.lstat_entry(src, rel)[1] for rel in rels)
            if total > max_bytes:
                raise ValueError("the tree's files exceed %d bytes" % max_bytes)
            left, count = max_bytes, 0
            for rel in rels:
                n = nsight_safefs.copy_entry(src, rel, dst, rel, left)
                if n is not None:
                    left -= n
                    count += 1
            return count
        finally:
            os.close(src)
    finally:
        os.close(croot)
        os.close(dst)


def _skipped(rel, out):
    return rel.split("/")[0] in SKIP or (out and under(rel, out))


def _ls_tree(clone, sha, out, sizes=False):
    """[(path, mode, blob id)] of commit `sha`'s files and symlinks, each with its size last
    when `sizes`, without SKIP and `out` (a submodule, a commit entry, has no blob and is left
    out); `git ls-tree` gives the modes and blob ids entries() computes."""
    args = ["ls-tree", "-r", "-z"] + (["-l"] if sizes else []) + ["--full-tree", sha]
    proc = subprocess.run(nsight_clonegit.git_cmd(clone, *args),
                          env=nsight_clonegit.git_env(clone), stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=nsight_clonegit.GIT_TIMEOUT_S)
    if proc.returncode != 0:
        raise ValueError("git ls-tree %s failed: %s"
                         % (sha, proc.stderr.decode(errors="replace").strip()[-300:]))
    found = []
    for item in proc.stdout.split(b"\0"):
        if not item:
            continue
        meta, rel = item.split(b"\t", 1)
        mode, kind, blob, *size = meta.decode().split()
        rel = rel.decode("utf-8", "surrogateescape")
        if kind == "blob" and not _skipped(rel, out):
            found.append((rel, mode, blob, int(size[0])) if sizes else (rel, mode, blob))
    return found


def _write_entry(dst, rel, mode, data):
    """Write one staged entry below the broker-owned `dst` fd, never through a symlink."""
    parts = Path(rel).parts
    dfd = nsight_safefs.walk_dir(dst, parts[:-1], create=True)
    try:
        if mode == "120000":
            os.symlink(os.fsdecode(data), parts[-1], dir_fd=dfd)
            return
        fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o755 if mode == "100755" else 0o644, dir_fd=dfd)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    finally:
        os.close(dfd)


def stage_commit(clone, sha, dest, out, max_bytes):
    """Write commit `sha` of the clone into the broker-owned `dest`, without SKIP and `out`:
    each blob as the object store holds it (git cat-file applies no attribute or filter), so
    the staged tree is exactly the commit_entries its build is keyed by. Returns the entries
    written."""
    listing = [(nsight_jobs.check_relpath(rel), *rest)
               for rel, *rest in _ls_tree(clone, sha, out, sizes=True)]
    if sum(size for _, _, _, size in listing) > max_bytes:
        raise ValueError("commit %s holds more than %d bytes" % (sha, max_bytes))
    # Popen's exit closes both pipes (cat-file then ends) and reaps it, killed or not.
    with subprocess.Popen(nsight_clonegit.git_cmd(clone, "cat-file", "--batch"),
                          env=nsight_clonegit.git_env(clone), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(nsight_clonegit.GIT_TIMEOUT_S * 10, proc.kill)
        timer.start()
        dst = nsight_safefs.open_root(dest)
        try:
            for rel, mode, blob, size in listing:
                proc.stdin.write(blob.encode() + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[0].decode() != blob or header[1] != b"blob":
                    raise ValueError("git cat-file %s gave no blob for %s" % (sha, rel))
                data = proc.stdout.read(int(header[2]))
                if len(data) != int(header[2]) or proc.stdout.read(1) != b"\n":
                    raise ValueError("git cat-file %s ended inside %s" % (sha, rel))
                _write_entry(dst, rel, mode, data)
            return len(listing)
        finally:
            os.close(dst)
            timer.cancel()


def _git_mode(st):
    if stat.S_ISLNK(st.st_mode):
        return "120000"
    return "100755" if st.st_mode & 0o111 else "100644"


def _blob_id(path, st):
    """The git blob id of a file (of a symlink, its target), as `git hash-object` gives it."""
    h = hashlib.sha1()
    if stat.S_ISLNK(st.st_mode):
        data = os.readlink(path).encode("utf-8", "surrogateescape")
        h.update(b"blob %d\0" % len(data) + data)
        return h.hexdigest()
    h.update(b"blob %d\0" % st.st_size)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def entries(root):
    """[(path, git mode, git blob id)] of every file and symlink under the broker-owned
    `root`: what a tree holds, whatever its times and where it lies. The same as a commit's
    `git ls-tree -r` for the same files."""
    found = []
    for rel in iter_files(root):
        path = os.path.join(root, rel)
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            found.append((rel, _git_mode(st), _blob_id(path, st)))
    return sorted(found)


def commit_entries(clone, sha, out):
    """entries() of commit `sha` (without SKIP and `out`), read from git without extracting
    it (_ls_tree)."""
    return sorted(_ls_tree(clone, sha, out))


def build_key(tree_entries, image, build, cuda_arch, cpu_arch):
    """The key of a tree's build: its content, the image, the build command and the two
    targets."""
    h = hashlib.sha256()
    for part in (KEY_VERSION, image or "", build or "", cuda_arch or "", cpu_arch or ""):
        h.update(part.encode() + b"\0")
    for rel, mode, blob in tree_entries:
        h.update(("%s %s %s\0" % (mode, blob, rel)).encode("utf-8", "surrogateescape"))
    return h.hexdigest()[:KEY_LEN]


def stage(clone, tree, dest, out, inputs, max_bytes, max_entries):
    """Stage one tree into the empty broker-owned `dest`; BadRequest when it cannot be."""
    try:
        if "commit" in tree:
            return stage_commit(clone, tree["commit"], dest, out, max_bytes)
        files = tree_files(clone, tree, out, inputs, max_entries)
        return stage_files(clone, tree.get("workspace", ""), files, dest, max_bytes)
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        raise BadRequest("the tree %s could not be staged: %s"
                         % (tree.get("commit") or tree.get("workspace") or "(working tree)", e))


def key_job(clone, job, image, cuda_arch, cpu_arch, staging, max_bytes, max_entries):
    """Each of a job's sides, [(name, key, commit or None)], and {key: directory} of the trees
    staged to key them. A commit is keyed from git without staging it; the working tree or a
    workspace is staged into staging(i), a fresh broker-owned directory for the job's i-th
    tree, and keyed from that copy. BadRequest when a tree cannot be read or staged; what
    was staged stays for the caller, who owns every staging directory."""
    sides, staged = [], {}
    for i, (tree, name) in enumerate(zip(job["trees"], side_names(job["trees"]))):
        commit = tree.get("commit")
        if commit:
            try:
                found = commit_entries(clone, commit, job["out"])
            except (ValueError, OSError, subprocess.SubprocessError) as e:
                raise BadRequest("commit %s could not be read: %s" % (commit, e))
        else:
            building = staging(i)
            stage(clone, tree, building, job["out"], job["inputs"], max_bytes, max_entries)
            found = entries(building)
        key = build_key(found, image, job["build"], cuda_arch, cpu_arch)
        if not commit:
            if key in staged:
                nsight_safefs.remove_tree(building)
            else:
                staged[key] = building
        sides.append((name, key, commit))
    return sides, staged


def stage_keys(clone, job, sides, keys, staged, staging, max_bytes, max_entries):
    """{key: staged tree} for each of `keys`: the tree key_job staged for it, or its commit
    staged now into staging(i). The staged trees of the other keys are removed."""
    for key in [k for k in staged if k not in keys]:
        nsight_safefs.remove_tree(staged.pop(key))
    for i, (tree, (_, key, commit)) in enumerate(zip(job["trees"], sides)):
        if key in keys and key not in staged:
            staged[key] = staging(i)
            stage(clone, tree, staged[key], job["out"], [], max_bytes, max_entries)
    return {k: staged[k] for k in keys}


def copy_back(res, clone, rel, max_bytes):
    """Copy res/<rel>/** into clone/<rel>/**: what a job wrote, so untrusted. Never enters a
    symlinked directory, never opens a FIFO or device, never writes through a symlink, never
    keeps setuid bits. The size is checked before anything is written. Returns the written
    paths, relative to the clone; a ValueError partway carries the names already written as
    `.written`. `res` (broker scratch) and `clone` are the trusted roots; everything below
    them is walked with O_NOFOLLOW."""
    res, clone, rel = Path(res), Path(clone), nsight_jobs.check_relpath(rel)
    nsight_jobs.check_no_symlink_dirs(res, rel)
    top = res / rel
    if top.is_symlink() or not top.is_dir():
        return []
    names = []
    for name in iter_files(top):  # the job may keep creating files: capped
        names.append("%s/%s" % (rel, name))
        if len(names) > MAX_ENTRIES:
            raise too_many_files(MAX_ENTRIES)
    names.sort()
    for name in names:
        nsight_jobs.check_no_symlink_dirs(clone, name)
    src, dst = nsight_safefs.open_root(res), nsight_safefs.open_root(clone)
    try:
        todo, total = [], 0
        for name in names:
            kind, size = nsight_safefs.lstat_entry(src, name)
            if kind:
                todo.append(name)
                total += size
        if total > max_bytes:
            raise ValueError("job output exceeds %d bytes" % max_bytes)
        left, written = max_bytes, []
        try:
            for name in todo:
                n = nsight_safefs.copy_entry(src, name, dst, name, left)
                if n is not None:
                    left -= n
                    written.append(name)
        except ValueError as e:
            e.written = list(written)
            raise
        return written
    finally:
        os.close(src)
        os.close(dst)


# The most a result tar may unpack to: this many times the output limit, which bounds the tar
# itself.
UNPACK_FACTOR = 10


class ResultTooLarge(nsight_jobs.ProtocolError):
    """A result tar that unpacks to more bytes or more members than its unpacking takes."""


def result_members(tar_path, out, max_bytes):
    """Validate a result tar and return its members.

    Every member must be a regular file or directory at or under `out`, so unpacking can
    only touch the declared output directory. ResultTooLarge past MAX_ENTRIES members or
    `max_bytes` bytes of files, read no further."""
    out_parts = PurePosixPath(out).parts
    members, total = [], 0
    with tarfile.open(tar_path, mode="r:gz") as tar:
        for m in tar:
            if len(members) == MAX_ENTRIES:
                raise ResultTooLarge("the job's result holds more than %d files"
                                     % MAX_ENTRIES)
            total += m.size if m.isreg() else 0
            if total > max_bytes:
                raise ResultTooLarge("the job's result unpacks to more than %d bytes"
                                     % max_bytes)
            parts = PurePosixPath(m.name).parts
            if PurePosixPath(m.name).is_absolute() or ".." in parts:
                raise nsight_jobs.ProtocolError("result member outside %s: %r" % (out, m.name))
            if parts[:len(out_parts)] != out_parts:
                raise nsight_jobs.ProtocolError("result member outside %s: %r" % (out, m.name))
            elif not (m.isreg() or m.isdir()):
                raise nsight_jobs.ProtocolError("result member is not a file or directory: %r"
                                             % m.name)
            members.append(m)
    return members


def _extract_member(tar, m, dest_fd, name):
    """Write member `m` to name below the directory fd `dest_fd`: directories walked (and
    made) without following a symlink, the file written to a temp name and renamed over
    the final one, so a symlink there is replaced, never written through."""
    parts = PurePosixPath(name).parts
    try:
        dfd = nsight_safefs.walk_dir(dest_fd, parts if m.isdir() else parts[:-1], create=True)
    except ValueError as e:
        raise nsight_jobs.ProtocolError(str(e))
    try:
        if m.isdir():
            return False
        tmp = ".nsight-tmp-" + os.urandom(8).hex()
        try:
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                          dir_fd=dfd)
            with os.fdopen(out, "wb") as dst, tar.extractfile(m) as src:
                while True:
                    chunk = src.read(1 << 16)
                    if not chunk:
                        break
                    dst.write(chunk)
                dst.flush()
                os.fchmod(dst.fileno(), 0o644 | (m.mode & 0o111))
                os.utime(dst.fileno(), (m.mtime, m.mtime))
            os.rename(tmp, parts[-1], src_dir_fd=dfd, dst_dir_fd=dfd)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
        return True
    finally:
        os.close(dfd)


def extract_results(tar_path, dest, out, max_out):
    """Unpack a validated result tar into `dest` (files land under dest/out), refused with
    ResultTooLarge, before anything is written, when it unpacks to more than UNPACK_FACTOR
    times the output limit `max_out` or holds more than MAX_ENTRIES members. Returns the
    unpacked output paths, relative to `dest`."""
    members = result_members(tar_path, out, UNPACK_FACTOR * max_out)
    written = []
    try:
        dest_fd = os.open(dest, os.O_RDONLY | os.O_DIRECTORY)
    except (ValueError, OSError) as e:
        raise nsight_jobs.ProtocolError("cannot open %s: %s" % (dest, e))
    try:
        with tarfile.open(tar_path, mode="r:gz") as tar:
            for m in members:
                if _extract_member(tar, m, dest_fd, m.name):
                    written.append(m.name)
    finally:
        os.close(dest_fd)
    return written
