# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local substrate's compiler cache: one directory per image in the broker's state dir
(outside the clone), made ready before a phase (reset first when it is over its cap) and reset
after a breach.
"""
import re
import threading
import time

import nsight_safefs
from nsight_local.log import log
from nsightbrokers.wire import BadRequest

# How long one measure of the cache may take before it counts as not measured in time.
MEASURE_S = 5.0


def cache_key(image):
    """The directory name of an image's build cache."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", image)[:96] or "default"


class BuildCache:
    def __init__(self, root, cap, max_entries):
        self.root, self.cap, self.max_entries = root, cap, max_entries

    def dir(self, image):
        """The session's build cache for an image: broker-owned, outside the clone."""
        path = self.root / cache_key(image)
        if path.is_symlink():
            raise ValueError("the build cache directory is a symlink: %s" % path)
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def over(self, cache, measure_s=MEASURE_S):
        """Why the cache must be reset before a phase, or None: over its cap, or not
        measurable in time (the walk runs on its own thread, so it cannot stall the job)."""
        result = []

        def measure():
            result.append(nsight_safefs.tree_usage(cache, self.max_entries,
                                                deadline=time.monotonic() + measure_s))
        t = threading.Thread(target=measure, daemon=True)
        t.start()
        t.join(measure_s + 1)
        if not result or result[0][2] == nsight_safefs.INCOMPLETE:
            return "the build cache could not be measured in time"
        used, _, problem = result[0]
        if problem:
            return "the build cache holds %s" % problem
        if used > self.cap:
            return "the build cache holds more than %d bytes" % self.cap
        return None

    def ensure(self, image, audit, measure_s=MEASURE_S):
        """The image's build cache, reset first when it is already over its cap; BadRequest
        when it must be reset and cannot be. A phase never starts with a cache over its cap."""
        cache = self.dir(image)
        why = self.over(cache, measure_s)
        if why:
            if self.reset(cache, why, audit):
                raise BadRequest("the build cache could not be reset (%s); the operator "
                                 "removes %s" % (why, cache))
            cache = self.dir(image)
        return cache

    def reset(self, cache, why, audit):
        """Remove the build cache (broker-owned and rebuildable; no job is using it). Returns
        what could not be removed (empty when the reset worked); the audit says which."""
        errors = nsight_safefs.remove_tree(cache)
        if errors:
            log("could not reset %s: %s" % (cache, "; ".join(errors[:5])))
        audit({"event": "cache_reset", "cache": str(cache), "reason": why, "ok": not errors,
               "leftovers": len(errors)})
        return errors
