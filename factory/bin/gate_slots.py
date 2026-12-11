"""The local gate-slot pool: advisory flock slots under the main checkout's
factory/.locks/.

Both `factory/bin/gate` (which holds a slot while local checks run) and
`job queue` (which only observes occupancy) read the same optional
`factory/gate.json` policy. The capacity is `gate_slots`, a positive integer
that defaults to 2 when the file or the key is absent. A malformed policy
raises GatePolicyError, which the gate turns into an execution error (exit 2)
before any check starts and the queue turns into an "unavailable" status.

Slot occupancy is the set of slot files held by a live `flock`, never the
set of files on disk: leftover files don't count as occupancy, and a slot
freed by a finished check can be acquired again immediately. Remote gates
never touch this pool.
"""

import contextlib
import errno
import fcntl
import json
import os
import time
from pathlib import Path

POLICY_NAME = "gate.json"
LOCK_DIR_NAME = ".locks"
SLOT_PREFIX = "gate-slot"
SLOT_SUFFIX = ".lock"
DEFAULT_SLOTS = 2
# How long a full pool waits before re-probing every slot.
POLL_SECONDS = 0.05


class GatePolicyError(Exception):
    """A malformed gate.json or a slot the pool can't open or probe."""


def policy_path(factory_dir):
    return Path(factory_dir) / POLICY_NAME


def load_policy(factory_dir):
    """Return the configured local gate-slot capacity (default 2)."""
    path = policy_path(factory_dir)
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return DEFAULT_SLOTS
    except OSError as e:
        raise GatePolicyError(f"couldn't read {path}: {e}") from e
    try:
        policy = json.loads(raw)
    except (ValueError, TypeError) as e:
        raise GatePolicyError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(policy, dict):
        raise GatePolicyError(f"{path} must contain a JSON object")
    if "gate_slots" not in policy:
        return DEFAULT_SLOTS
    value = policy["gate_slots"]
    # bool is an int subclass: true must not count as slot capacity 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GatePolicyError(
            f"{path}: gate_slots must be a positive integer, got {value!r}")
    return value


def lock_dir(factory_dir):
    return Path(factory_dir) / LOCK_DIR_NAME


def slot_paths(factory_dir, capacity):
    return [lock_dir(factory_dir) / f"{SLOT_PREFIX}-{index}{SLOT_SUFFIX}"
            for index in range(capacity)]


def _open_slot(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:
        raise GatePolicyError(f"couldn't open gate slot {path}: {e}") from e


def _try_lock(fd):
    """Lock fd without waiting; return True when held, False when busy."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EAGAIN):
            raise GatePolicyError(f"couldn't probe gate slot: {e}") from e
        return False
    return True


def occupancy(factory_dir, capacity):
    """Count the slots another process currently holds, without waiting.

    Never creates the lock directory: an absent pool means nothing is held.
    Opening a slot file only creates an empty leftover, which never signals
    occupancy on its own.
    """
    if capacity < 1:
        raise GatePolicyError("gate slot capacity must be a positive integer")
    directory = lock_dir(factory_dir)
    if not directory.is_dir():
        return 0
    occupied = 0
    for path in slot_paths(factory_dir, capacity):
        fd = _open_slot(path)
        try:
            if not _try_lock(fd):
                occupied += 1
                continue
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return occupied


@contextlib.contextmanager
def acquire(factory_dir, capacity, sleeper=time.sleep):
    """Hold one gate slot for the body; wait while the pool is full.

    The slot is released on every outcome, including a failing check body.
    """
    if capacity < 1:
        raise GatePolicyError("gate slot capacity must be a positive integer")
    directory = lock_dir(factory_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise GatePolicyError(f"couldn't create {directory}: {e}") from e
    while True:
        for path in slot_paths(factory_dir, capacity):
            fd = _open_slot(path)
            try:
                if not _try_lock(fd):
                    continue
                try:
                    yield path
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                return
            finally:
                os.close(fd)
        sleeper(POLL_SECONDS)
