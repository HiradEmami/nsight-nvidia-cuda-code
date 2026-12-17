# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Copy, read, measure and remove trees without ever following a symlink or trusting a path
string.

The agent may rewrite a tree while one of these runs. Every path is therefore
walked one component at a time from a directory file descriptor (O_NOFOLLOW), so a
component swapped for a symlink fails the walk instead of redirecting it. Sources are
opened O_NOFOLLOW|O_NONBLOCK and checked with fstat on the open descriptor: only
regular files are read, never a FIFO or device, and at most the fstat size is copied.
Destinations are written to a temp name and renamed into place, which replaces a
symlink at the final name rather than writing through it, and the mode is reduced to
rwx bits (no setuid, setgid or sticky). Stdlib only. A failed copy or read raises
ValueError; remove_tree and tree_usage return what went wrong instead.
"""
import errno
import os
import stat
import time
from pathlib import PurePosixPath

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CHUNK = 1 << 20


def open_root(path):
    """A directory fd for a TRUSTED tree root: only the operator-owned session clone and the
    broker-owned scratch dir. The path may be reached through symlinks (e.g. /var on macOS).
    Anything inside an agent-writable tree, a workspace directory included, must instead
    be reached with walk_dir from a root fd."""
    try:
        return os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        raise ValueError("cannot open %s: %s" % (path, e.strerror))


def _parts(rel):
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or ".." in p.parts or "." in p.parts:
        raise ValueError("not a relative path inside the tree: %r" % rel)
    return p.parts


def walk_dir(root_fd, parts, create=False):
    """An fd for the directory `parts` below root_fd; a symlink on the way is an error."""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError as e:
                    raise ValueError("cannot create %s: %s" % (part, e.strerror))
            try:
                nfd = os.open(part, _DIR, dir_fd=fd)
            except OSError as e:
                raise ValueError("path component %r is not a plain directory: %s"
                                 % (part, e.strerror))
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def lstat_entry(root_fd, rel):
    """(kind, size) of root/rel: kind is "file", "link" or None (anything else)."""
    parts = _parts(rel)
    dfd = walk_dir(root_fd, parts[:-1])
    try:
        try:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
        except OSError as e:
            raise ValueError("cannot stat %s: %s" % (rel, e.strerror))
    finally:
        os.close(dfd)
    if stat.S_ISREG(st.st_mode):
        return "file", st.st_size
    if stat.S_ISLNK(st.st_mode):
        return "link", 0
    return None, 0


def _tmpname():
    return ".nsight-tmp-" + os.urandom(8).hex()


def copy_entry(src_fd, src_rel, dst_fd, dst_rel, budget):
    """Copy a regular file or recreate a symlink. Returns the bytes copied, or None when
    the source is neither (skipped, never opened). Raises ValueError if the file is
    larger than `budget`."""
    sparts, dparts = _parts(src_rel), _parts(dst_rel)
    sdir = walk_dir(src_fd, sparts[:-1])
    ddir = None
    tmp = None
    try:
        name = sparts[-1]
        try:
            st = os.stat(name, dir_fd=sdir, follow_symlinks=False)
        except OSError as e:
            raise ValueError("cannot stat %s: %s" % (src_rel, e.strerror))
        if stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(name, dir_fd=sdir)
            except OSError as e:
                raise ValueError("cannot read link %s: %s" % (src_rel, e.strerror))
            ddir = walk_dir(dst_fd, dparts[:-1], create=True)
            tmp = _tmpname()
            os.symlink(target, tmp, dir_fd=ddir)
            _rename(tmp, dparts[-1], ddir)
            tmp = None
            return 0
        if not stat.S_ISREG(st.st_mode):
            return None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sdir)
        except OSError as e:
            raise ValueError("cannot open %s: %s" % (src_rel, e.strerror))
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return None
            if fst.st_size > budget:
                raise ValueError("%s exceeds the %d byte limit" % (src_rel, budget))
            ddir = walk_dir(dst_fd, dparts[:-1], create=True)
            tmp = _tmpname()
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=ddir)
            try:
                left = fst.st_size  # growth after the fstat is never copied
                while left > 0:
                    data = os.read(fd, min(_CHUNK, left))
                    if not data:
                        break
                    left -= len(data)
                    view = memoryview(data)
                    while view:
                        view = view[os.write(out, view):]
                os.fchmod(out, stat.S_IMODE(fst.st_mode) & 0o777)
                os.utime(out, ns=(fst.st_atime_ns, fst.st_mtime_ns))
            finally:
                os.close(out)
            _rename(tmp, dparts[-1], ddir)
            tmp = None
            return fst.st_size - left
        finally:
            os.close(fd)
    finally:
        if tmp is not None and ddir is not None:
            try:
                os.unlink(tmp, dir_fd=ddir)
            except OSError:
                pass
        if ddir is not None:
            os.close(ddir)
        os.close(sdir)


def _rename(tmp, name, dirfd):
    try:
        os.rename(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
    except OSError as e:
        raise ValueError("cannot place %s: %s" % (name, e.strerror))


_MAX_COPY_DEPTH = 128
_MAX_COPY_ENTRIES = 200_000
_ENTRY_COST = 4096      # what an entry costs besides its bytes (tree_usage's overhead)


def copy_tree(src_fd, dst_fd, budget, rel=(), links=True, skip=(), _entries=None):
    """Copy the directory src_fd/rel into dst_fd/rel (created as needed): directories
    recursively, regular files and (with `links`) symlinks as copy_entry does; anything
    else, a symlink without `links`, and an entry named in `skip` are left out. Returns
    the bytes copied plus _ENTRY_COST for every file, link and directory (an empty one costs
    an inode and time, as tree_usage counts it); ValueError past `budget` in total, past
    _MAX_COPY_ENTRIES entries, or below _MAX_COPY_DEPTH levels (each level is walked from the
    root: a deeper tree would take quadratic time)."""
    if _entries is None:
        _entries = [0]
    if len(rel) > _MAX_COPY_DEPTH:
        raise ValueError("the tree is too deep to copy (more than %d levels)" % _MAX_COPY_DEPTH)
    sdir = walk_dir(src_fd, rel)
    try:
        names = sorted(os.listdir(sdir))
        modes = {}
        for n in names:
            try:
                modes[n] = os.stat(n, dir_fd=sdir, follow_symlinks=False).st_mode
            except OSError:
                pass
    finally:
        os.close(sdir)
    os.close(walk_dir(dst_fd, rel, create=True))
    total = 0
    for name in names:
        mode = modes.get(name)
        if mode is None or name in skip or (stat.S_ISLNK(mode) and not links):
            continue
        _entries[0] += 1
        if _entries[0] > _MAX_COPY_ENTRIES:
            raise ValueError("the tree has more than %d entries" % _MAX_COPY_ENTRIES)
        total += _ENTRY_COST
        if total > budget:
            raise ValueError("the tree exceeds the %d byte limit (counting %d bytes an entry)"
                             % (budget, _ENTRY_COST))
        sub = rel + (name,)
        if stat.S_ISDIR(mode):
            total += copy_tree(src_fd, dst_fd, budget - total, sub, links, skip, _entries)
        elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            if not links and lstat_entry(src_fd, "/".join(sub))[0] != "file":
                continue  # replaced by a symlink since: left out
            total += copy_entry(src_fd, "/".join(sub), dst_fd, "/".join(sub),
                                budget - total) or 0
    return total


def open_file(root_fd, rel):
    """A read-only fd (O_NONBLOCK) for the regular file root/rel; ValueError for anything else."""
    parts = _parts(rel)
    dfd = walk_dir(root_fd, parts[:-1])
    try:
        try:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("%s is not a regular file" % rel)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError as e:
            raise ValueError("cannot open %s: %s" % (rel, e.strerror))
    finally:
        os.close(dfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("%s is not a regular file" % rel)
    return fd


def read_small(root_fd, rel, limit):
    """Up to `limit` bytes of the regular file root/rel; ValueError for anything else."""
    fd = open_file(root_fd, rel)
    try:
        return os.read(fd, limit)
    finally:
        os.close(fd)


# -- trees a job wrote: measuring and removing them ---------------------------------

_MAX_RM_DEPTH = 64
# How long remove_tree keeps going while it makes progress.
_RM_BUDGET_S = 120
# tree_usage's problem when its deadline came first: what it counted is a lower bound.
INCOMPLETE = "the walk ran out of time"


def _chmod_dir(dir_fd, name):
    """Give the directory `name` (below dir_fd) mode 0700 without following a symlink: by
    fchmodat(AT_SYMLINK_NOFOLLOW), else (Linux without it) through an O_PATH descriptor
    checked to be a directory. Returns False when neither is possible."""
    try:
        os.chmod(name, 0o700, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except (NotImplementedError, OSError):
        pass
    o_path = getattr(os, "O_PATH", None)
    if o_path is None:
        return False
    try:
        fd = os.open(name, o_path | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return False
        os.chmod("/proc/self/fd/%d" % fd, 0o700)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _open_dir(dir_fd, name, writable=False):
    """An fd for the real directory `name` below dir_fd, made readable first if it must be
    (and with `writable`, always given 0700, so its entries can be removed)."""
    if writable:
        _chmod_dir(dir_fd, name)
    try:
        return os.open(name, _DIR | os.O_NONBLOCK, dir_fd=dir_fd)
    except PermissionError:
        if not _chmod_dir(dir_fd, name):
            raise
    return os.open(name, _DIR | os.O_NONBLOCK, dir_fd=dir_fd)


def _empty_dir(top_fd, dfd, depth, errors):
    """Remove everything in dfd. Directories deeper than _MAX_RM_DEPTH are moved up to the
    top (so no more than that many descriptors are open); returns how many were moved."""
    moved = 0
    with os.scandir(dfd) as it:
        entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in it]
    for name, is_dir in entries:
        if not is_dir:
            try:
                os.unlink(name, dir_fd=dfd)
            except FileNotFoundError:
                pass
            except OSError as e:
                errors.append("cannot remove %s: %s" % (name, e.strerror))
            continue
        if depth >= _MAX_RM_DEPTH:
            try:
                os.rename(name, _tmpname(), src_dir_fd=dfd, dst_dir_fd=top_fd)
                moved += 1
            except OSError as e:
                errors.append("cannot move %s up: %s" % (name, e.strerror))
            continue
        try:
            sub = _open_dir(dfd, name, writable=True)
        except OSError as e:
            errors.append("cannot open %s: %s" % (name, e.strerror))
            continue
        try:
            moved += _empty_dir(top_fd, sub, depth + 1, errors)
        except OSError as e:
            errors.append("cannot list %s: %s" % (name, e.strerror))
        finally:
            os.close(sub)
        try:
            os.rmdir(name, dir_fd=dfd)
        except OSError as e:
            if e.errno != errno.ENOTEMPTY or not moved:
                errors.append("cannot remove %s: %s" % (name, e.strerror))
    return moved


def remove_tree(path, budget_s=None):
    """Remove `path` and everything below it, as a job left it: modes restored on real
    directories only, symlinks removed and never followed, every step from a directory fd.
    A chain deeper than _MAX_RM_DEPTH is moved up and removed in further rounds, as long as
    a round makes progress and the time budget (default _RM_BUDGET_S) lasts. The parent of
    `path` must be trusted (the broker's own state). Returns the errors (an empty list when
    the tree is gone); never raises for what the tree holds."""
    deadline = time.monotonic() + (_RM_BUDGET_S if budget_s is None else budget_s)
    parent, name = os.path.split(os.path.abspath(str(path)))
    try:
        pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        return ["cannot open %s: %s" % (parent, e.strerror)]
    errors = []
    try:
        try:
            st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError:
            return []
        if not stat.S_ISDIR(st.st_mode):
            os.unlink(name, dir_fd=pfd)
            return []
        top = _open_dir(pfd, name, writable=True)
        try:
            while True:
                errors = []
                if not _empty_dir(top, top, 0, errors):
                    break
                if time.monotonic() >= deadline:
                    return errors + ["ran out of time removing %s; the rest is left" % path]
        finally:
            os.close(top)
        os.rmdir(name, dir_fd=pfd)
        return []
    except OSError as e:
        return errors + ["cannot remove %s: %s" % (path, e.strerror)]
    finally:
        os.close(pfd)


def tree_usage(root, max_entries, max_depth=128, deadline=None, overhead=4096):
    """(bytes, entries, problem) for a tree a job is writing: every entry's
    max(size, allocated blocks) plus `overhead` (an inode costs disk too). Never follows a
    symlink: each directory is opened O_NOFOLLOW from its parent's fd (an unreadable one
    is given mode 0700 first, without following). `problem` names a breach: more than
    `max_entries` entries, or deeper than `max_depth`. Past `deadline` (time.monotonic())
    the walk stops early with what it counted, and `problem` is INCOMPLETE."""
    total = entries = 0
    try:
        rfd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return 0, 0, None
    stack = []
    try:
        try:
            stack.append((rfd, os.scandir(rfd)))
        except OSError:
            os.close(rfd)
            return 0, 0, None
        while stack:
            fd, it = stack[-1]
            try:
                entry = next(it)
            except (StopIteration, OSError):
                it.close()
                os.close(fd)
                stack.pop()
                continue
            if deadline is not None and time.monotonic() > deadline:
                return total, entries, INCOMPLETE
            entries += 1
            if entries > max_entries:
                return total, entries, "more than %d files and directories" % max_entries
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            total += max(st.st_size, getattr(st, "st_blocks", 0) * 512) + overhead
            if not stat.S_ISDIR(st.st_mode):
                continue
            if len(stack) >= max_depth:
                return total, entries, "directories nested deeper than %d" % max_depth
            try:
                sub = _open_dir(fd, entry.name)
            except OSError:
                continue
            try:
                stack.append((sub, os.scandir(sub)))
            except OSError:
                os.close(sub)
        return total, entries, None
    finally:
        for fd, it in stack:
            it.close()
            os.close(fd)
