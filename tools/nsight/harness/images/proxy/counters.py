# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-session token counters for credproxy: updated from many request threads, persisted to
`counts.json` in a directory that another container polls read-only. Stdlib only.

File shape: {"version": 1, "models": {model: {bucket: int}}, "incomplete": int,
"unparsed": int, "updated": float}. At most MAX_MODELS model keys (names cut to MAX_MODEL_LEN)
plus OTHER, where any further model's counts go. Writes are atomic (temp file in the same directory, fsync,
rename), so a reader never sees a torn or empty file. Nothing here raises except `probe`.
"""
import json
import os
import tempfile
import threading
import time

FILE = "counts.json"
MAX_MODELS = 64        # distinct model keys kept; any further model folds into OTHER
MAX_MODEL_LEN = 128    # a model name is cut to this many characters
OTHER = "_other"       # priced through the preset's "*" row
# Meta buckets, kept only for routes that report cost: responses seen, responses that carried a
# cost, and the sum of those costs in integer nano-dollars.
RESPONSES = "responses"
COST_N = "cost_n"
COST_NUSD = "cost_nusd"


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _key(models, model):
    """The key MODEL's counts go under in MODELS: its name cut to MAX_MODEL_LEN, or OTHER once
    MAX_MODELS other models are kept. The file stays small whatever the upstream reports."""
    model = str(model)[:MAX_MODEL_LEN]
    if model in models or len(models) - (OTHER in models) < MAX_MODELS:
        return model
    return OTHER


class Counters:
    def __init__(self, directory, flush_every=1.0):
        self.dir = directory
        self.path = os.path.join(directory, FILE)
        self.flush_every = flush_every
        self._lock = threading.Lock()        # guards the in-memory state below
        self._write_lock = threading.Lock()  # serialises file writes so an older snapshot never lands last
        self._models = {}
        self._incomplete = 0
        self._unparsed = 0
        self._dirty = False
        self._started = False
        self._stopping = threading.Event()
        self._thread = None
        try:
            self._load()
        except Exception:
            self._models, self._incomplete, self._unparsed = {}, 0, 0

    # ---- load ----

    def _load(self):
        try:
            with open(self.path, "rb") as f:
                data = json.loads(f.read())
            if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
                raise ValueError("shape")
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass
            return
        models = {}
        for model, buckets in data["models"].items():
            if not isinstance(model, str) or not isinstance(buckets, dict):
                continue
            kept = {k: n for k, v in buckets.items() if isinstance(k, str) and (n := _count(v)) is not None}
            if kept:
                dest = models.setdefault(_key(models, model), {})
                for k, n in kept.items():
                    dest[k] = dest.get(k, 0) + n
        self._models = models
        self._incomplete = _count(data.get("incomplete")) or 0
        self._unparsed = _count(data.get("unparsed")) or 0

    # ---- update ----

    def add(self, measured, fmt, report_cost=False):
        try:
            with self._lock:
                dest = self._models.setdefault(_key(self._models, measured.model), {})
                for bucket, n in measured.buckets.items():
                    dest[bucket] = dest.get(bucket, 0) + int(n)
                if report_cost:
                    dest[RESPONSES] = dest.get(RESPONSES, 0) + 1
                    if measured.cost is not None:
                        dest[COST_N] = dest.get(COST_N, 0) + 1
                        dest[COST_NUSD] = dest.get(COST_NUSD, 0) + round(measured.cost * 1e9)
                if not measured.complete:
                    self._incomplete += 1
                self._dirty = True
        except Exception:
            pass

    def add_incomplete(self):
        """A response cut off before any usage was seen: it may have been billed, so the counts
        are partial."""
        with self._lock:
            self._incomplete += 1
            self._dirty = True

    def add_unparsed(self):
        with self._lock:
            self._unparsed += 1
            self._dirty = True

    def snapshot(self):
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self):
        return {"version": 1,
                "models": {m: dict(b) for m, b in self._models.items()},
                "incomplete": self._incomplete, "unparsed": self._unparsed,
                "updated": time.time()}

    # ---- persist ----

    def probe(self):
        """Create and remove a temp file in the directory; raises OSError when it cannot."""
        fd, tmp = tempfile.mkstemp(prefix=".counts.", suffix=".probe", dir=self.dir)
        os.close(fd)
        os.unlink(tmp)

    def flush(self):
        try:
            with self._write_lock:
                with self._lock:
                    snap = self._snapshot_locked()
                    self._dirty = False
                try:
                    self._write(snap)
                except OSError:
                    with self._lock:
                        self._dirty = True
        except Exception:
            pass

    def _write(self, snap):
        fd, tmp = tempfile.mkstemp(prefix=".counts.", suffix=".tmp", dir=self.dir)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(snap))
                f.flush()
                os.fchmod(f.fileno(), 0o644)
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def start(self):
        with self._lock:
            if self._started or self._stopping.is_set():
                return
            self._started = True
            self._thread = threading.Thread(target=self._loop, name="counters-flusher", daemon=True)
        self._thread.start()

    def stop(self, wait=2.0):
        """End the flusher (waiting up to WAIT seconds for it) and write any pending counts a last
        time; the flusher writes nothing after. Idempotent; never raises."""
        try:
            self._stopping.set()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(wait)
            self.flush()  # serialises on the write lock: waits for a write still in flight
        except Exception:
            pass

    def _loop(self):
        while not self._stopping.wait(self.flush_every):
            try:
                with self._lock:
                    dirty = self._dirty
                if dirty:
                    self.flush()
            except Exception:
                pass
