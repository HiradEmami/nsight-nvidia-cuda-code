# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A session's kept builds, owned by the broker and evicted least recently used first.

Index is what every store keeps on the host: {key: {"bytes", "used", ...}} in one JSON file,
written whole and atomically, and which keys to evict to fit a cap. The broker's job runner
(nsightbrokers.broker) asks a store where a job stages its trees (staging), which of its build
keys it must build (plan), what to keep of the plan's keys that built (keep) and what a run
sees of them (view); it then touches and evicts (touch, evict), forgets the keys of a lost build (forget)
and discards an ended job's unkept trees (discard_job). A substrate
uses one of three stores:

  DirStore     kept builds are host directories (local, the core's tests):
                 <root>/<key>/            a built tree (a run gets a private view of it)
                 <root>/.building/<name>/ a tree being staged or built by the job in progress
                 <root>/index.json        its Index
               A tree with no build command is kept as staged, without a build phase.
  RemoteStore  kept builds are directories where the substrate runs (a cluster's scratch),
               one per key; the host keeps their Index, and `remove` deletes them there.
  ImageStore   kept builds are images, each holding the builds of a set of keys (at most
               max_keys); a build phase compiles the missing keys onto the image that holds the
               most of them (or the environment image), and `remove` deletes an image.
RemoteStore and ImageStore stage a job's trees in its scratch (ScratchStaged), and its build
phase sends them where they are kept.

clear() removes every kept build when the session is removed (substrate.forget) and returns what
it could not remove. A plan is a Plan: `build`, the keys the build phase builds (none: the job needs no build
phase), and for an ImageStore `base` (the image the build compiles on, None for the environment
image) and `image` (the image a run uses, when one already holds every key). One job runs at a
time per session, so nothing here locks. A leaf above wire and validate.
"""
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import nsight_credential
import nsight_safefs

KEY_RE = re.compile(r"^[0-9a-f]{24}$")
# A tree measured for the index: entries past this are a breach of its own, and its walk stops
# at the deadline with what it counted.
MAX_ENTRIES = 2000000
MEASURE_S = 60


class Index:
    """{key: {"bytes", "used", ...}} of a session's kept builds, in the JSON file `path`."""

    def __init__(self, path, cap):
        self.path = Path(path)
        self.cap = cap

    def load(self):
        try:
            index = json.loads(self.path.read_text())  # nsight-lint: ok broker-owned
        except (OSError, ValueError):
            return {}
        if not isinstance(index, dict):
            return {}
        return {k: v for k, v in index.items() if KEY_RE.fullmatch(k) and isinstance(v, dict)}

    def save(self, index):
        nsight_credential.write_atomic(self.path, json.dumps(index, indent=1, sort_keys=True), 0o600)

    def has(self, key):
        return KEY_RE.fullmatch(key) is not None and key in self.load()

    def add(self, key, size, **extra):
        """Record `key` kept, holding `size` (bytes, or images: 1); `extra` is the store's own."""
        index = self.load()
        index[key] = dict(extra, bytes=int(size), used=int(time.time()))
        self.save(index)

    def forget(self, keys):
        index = self.load()
        for key in keys:
            index.pop(key, None)
        self.save(index)

    def touch(self, keys):
        """Mark `keys` used now (a job uses them)."""
        index, now = self.load(), int(time.time())
        for key in keys:
            if key in index:
                index[key]["used"] = now
        self.save(index)

    def over(self, keep=()):
        """The keys to evict, least recently used first, until the rest fit the cap; never
        one in `keep`."""
        index = self.load()
        total = sum(int(v.get("bytes") or 0) for v in index.values())
        out = []
        for key in sorted(index, key=lambda k: index[k].get("used") or 0):
            if total <= self.cap:
                break
            if key not in keep:
                out.append(key)
                total -= int(index[key].get("bytes") or 0)
        return out


@dataclass
class Plan:
    build: list = field(default_factory=list)
    base: object = None
    image: object = None


class DirStore:
    """Kept builds as directories under `root`, with their Index (cap in bytes)."""

    keeps_staged = True

    def __init__(self, root, cap_bytes):
        self.root = Path(root)
        self.building_root = self.root / ".building"
        self.building_root.mkdir(parents=True, exist_ok=True)  # nsight-lint: ok broker-owned
        self.index = Index(self.root / "index.json", cap_bytes)

    @property
    def cap(self):
        return self.index.cap

    @cap.setter
    def cap(self, value):
        self.index.cap = value

    def has(self, key):
        return self.index.has(key) and self.path(key).is_dir()

    def path(self, key):
        return self.root / key

    def staging(self, job_id, i, scratch):
        """A fresh directory for the job's i-th tree, on the store's filesystem (keep renames
        it)."""
        path = self.building_root / ("%s-%d" % (job_id, i))
        nsight_safefs.remove_tree(path)
        path.mkdir()
        return path

    def plan(self, keys):
        return Plan(build=[k for k in keys if not self.has(k)])

    def keep(self, plan, built, made=None):
        """Make each staged tree of `built` ({key: directory}) the kept build of its key."""
        for key, building in built.items():
            dest = self.path(key)
            if dest.exists():
                nsight_safefs.remove_tree(dest)
            os.rename(building, dest)
            used, _, _ = nsight_safefs.tree_usage(dest, MAX_ENTRIES,
                                               deadline=time.monotonic() + MEASURE_S)
            self.index.add(key, used)

    def view(self, plan, keys):
        """What a run sees of the kept builds of `keys`: {key: directory}."""
        return {k: self.path(k) for k in keys}

    def touch(self, plan, keys):
        self.index.touch(keys)

    def evict(self, plan, keys):
        """Remove kept builds past the cap, least recently used first, never one of `keys`.
        Returns the keys removed."""
        removed = [key for key in self.index.over(set(keys))
                   if not nsight_safefs.remove_tree(self.path(key))]
        self.index.forget(removed)
        return removed

    def forget(self, keys):
        self.index.forget(keys)

    def clear(self):
        """Remove every kept build (the session is removed). Returns what is left: []."""
        removed = [key for key in self.index.load() if not nsight_safefs.remove_tree(self.path(key))]
        self.index.forget(removed)
        return sorted(set(self.index.load()))

    def discard_job(self, job_id):
        """The trees job `job_id` was staging or building: no other job's are touched."""
        for name in os.listdir(self.building_root):
            if name.startswith(job_id + "-"):
                nsight_safefs.remove_tree(self.building_root / name)


class ScratchStaged:
    """A store whose trees are staged in the job's scratch (which the broker removes) and kept
    by a build phase."""

    keeps_staged = False

    def staging(self, job_id, i, scratch):
        path = Path(scratch) / "trees" / str(i)
        path.mkdir(parents=True)
        return path

    def discard_job(self, job_id):
        pass


class RemoteStore(ScratchStaged):
    """Kept builds as directories where the substrate runs, one per key; the host keeps their
    Index (cap in bytes) and remove(keys) deletes them there, returning the keys it removed."""

    def __init__(self, index_path, cap_bytes, remove):
        self.index = Index(index_path, cap_bytes)
        self.remove = remove

    def plan(self, keys):
        return Plan(build=[k for k in keys if not self.index.has(k)])

    def keep(self, plan, built, made=None):
        """Record each key of `built` that the substrate says it kept (`made`: {key: bytes})."""
        for key in built:
            if key in (made or {}):
                self.index.add(key, made[key])

    def view(self, plan, keys):
        """What a run sees of the kept builds of `keys`: {key: None}, each kept where the
        substrate runs."""
        return dict.fromkeys(keys)

    def touch(self, plan, keys):
        self.index.touch(keys)

    def evict(self, plan, keys):
        over = self.index.over(set(keys))
        removed = self.remove(over) if over else []
        self.index.forget(removed)
        return removed

    def forget(self, keys):
        self.index.forget(keys)

    def clear(self):
        """Remove every kept build where the substrate runs (the session is removed). Returns
        the keys still there (a remove that failed)."""
        keys = sorted(self.index.load())
        removed = self.remove(keys) if keys else []
        self.index.forget(removed)
        return sorted(self.index.load())


def set_key(keys):
    """The key of the image that holds the builds of `keys`."""
    return hashlib.sha256(" ".join(sorted(set(keys))).encode()).hexdigest()[:24]


class ImageStore(ScratchStaged):
    """Kept builds as images, each holding the builds of a set of keys: an Index of
    {set key: {"image", "keys"}} capped at `cap` images, each holding at most `max_keys`
    builds (a build compiled on an image holds that image's builds too, so this also bounds
    how many compilations deep an image is). remove(image) deletes one where it is; it raises
    for a failure, and an image already gone is not one."""

    def __init__(self, index_path, cap, remove, max_keys=8):
        self.index = Index(index_path, cap)
        self.remove, self.max_keys = remove, max_keys

    def holding(self, keys):
        """The set key of the kept image that holds every one of `keys`, the most recently
        used; None when none does."""
        index = self.index.load()
        found = [k for k, v in index.items()
                 if v.get("image") and set(keys) <= set(v.get("keys") or ())]
        return max(found, key=lambda k: index[k].get("used") or 0, default=None)

    def base_for(self, keys):
        """The set key of the kept image to compile `keys` on: the one holding the most of
        them, that with the rest still holds at most max_keys; None (the environment image)
        when none holds any."""
        best, most = None, 0
        for k, v in self.index.load().items():
            held = set(v.get("keys") or ())
            shared = len(held & set(keys))
            if v.get("image") and shared > most and len(held | set(keys)) <= self.max_keys:
                best, most = k, shared
        return best

    def plan(self, keys):
        index = self.index.load()
        held = self.holding(keys)
        if held:
            return Plan(image=index[held]["image"], base=held)
        base = self.base_for(keys)
        have = set(index[base]["keys"]) if base else set()
        return Plan(build=[k for k in keys if k not in have], base=base)

    def image_of(self, set_key_):
        """The image a set key names, or None."""
        return (self.index.load().get(set_key_) or {}).get("image")

    def keep(self, plan, built, made):
        """Keep the image `made`, holding the builds of the plan's base image and of `built`,
        and make it the image the plan's run uses; only when every key of the plan built."""
        if set(built) != set(plan.build):
            return
        held = set((self.index.load().get(plan.base) or {}).get("keys") or ()) if plan.base \
            else set()
        keys = sorted(held | set(built))
        self.index.add(set_key(keys), 1, image=made, keys=keys)
        plan.image = made

    def view(self, plan, keys):
        return {}

    def touch(self, plan, keys):
        held = self.holding(keys)
        if held:
            self.index.touch([held])

    def evict(self, plan, keys):
        """Delete the kept images past the cap, least recently used first, never the one that
        holds `keys`. Returns the images removed; one whose delete failed is kept."""
        index = self.index.load()
        removed = []
        for key in self.index.over(keep={self.holding(keys)}):
            image = (index.get(key) or {}).get("image")
            if image:
                try:
                    self.remove(image)
                except Exception:
                    continue
            self.index.forget([key])
            removed.append(image)
        return removed

    def clear(self):
        """Delete every kept image (the session is removed). Returns the images still there (a
        delete that failed)."""
        left = []
        for key, entry in self.index.load().items():
            image = entry.get("image")
            try:
                if image:
                    self.remove(image)
            except Exception:
                left.append(image)
                continue
            self.index.forget([key])
        return sorted(left)

    def forget(self, keys):
        """Forget every kept image that holds any of `keys` (one the substrate found gone)."""
        index = self.index.load()
        self.index.forget([k for k, v in index.items() if set(keys) & set(v.get("keys") or ())])

