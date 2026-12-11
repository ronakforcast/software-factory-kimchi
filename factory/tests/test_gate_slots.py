import fcntl
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
import gate_slots


def hold(path):
    """Hold one flock slot from this process, like a running local gate."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.factory = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write_policy(self, raw):
        (self.factory / "gate.json").write_text(raw)

    def test_missing_policy_gives_two_slots(self):
        self.assertEqual(gate_slots.load_policy(self.factory), 2)
        self.assertFalse((self.factory / "gate.json").exists())

    def test_empty_policy_gives_two_slots(self):
        self.write_policy("{}")
        self.assertEqual(gate_slots.load_policy(self.factory), 2)

    def test_policy_without_the_key_gives_two_slots(self):
        self.write_policy('{"other": 1}')
        self.assertEqual(gate_slots.load_policy(self.factory), 2)

    def test_configured_slot_count_wins(self):
        self.write_policy('{"gate_slots": 1}')
        self.assertEqual(gate_slots.load_policy(self.factory), 1)
        self.write_policy('{"gate_slots": 5}')
        self.assertEqual(gate_slots.load_policy(self.factory), 5)

    def test_malformed_policy_is_rejected(self):
        self.write_policy('{"gate_slots": ')
        with self.assertRaises(gate_slots.GatePolicyError):
            gate_slots.load_policy(self.factory)

    def test_non_object_policy_is_rejected(self):
        self.write_policy('["gate_slots"]')
        with self.assertRaises(gate_slots.GatePolicyError):
            gate_slots.load_policy(self.factory)

    def test_invalid_slot_values_are_rejected(self):
        for value in ("0", "true", '"2"', "1.5", "-3", "null"):
            with self.subTest(value=value):
                self.write_policy(f'{{"gate_slots": {value}}}')
                with self.assertRaises(gate_slots.GatePolicyError):
                    gate_slots.load_policy(self.factory)

    def test_unreadable_policy_is_rejected(self):
        if os.geteuid() == 0:
            self.skipTest("root can read mode-000 files")
        path = self.factory / "gate.json"
        path.write_text('{"gate_slots": 2}')
        path.chmod(0)
        try:
            with self.assertRaises(gate_slots.GatePolicyError):
                gate_slots.load_policy(self.factory)
        finally:
            path.chmod(0o600)


class OccupancyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.factory = Path(self.temp.name)
        self.locks = self.factory / ".locks"
        self.addCleanup(self.temp.cleanup)
        self.fds = []
        self.addCleanup(self.release_all)

    def release_all(self):
        for fd in self.fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def hold(self, path):
        fd = hold(path)
        self.fds.append(fd)
        return fd

    def test_absent_pool_counts_zero_and_creates_nothing(self):
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        self.assertFalse(self.locks.exists())

    def test_held_slots_are_counted_and_free_slots_are_not(self):
        self.locks.mkdir()
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        self.hold(self.locks / "gate-slot-0.lock")
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 1)
        self.hold(self.locks / "gate-slot-1.lock")
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 2)

    def test_leftover_files_beyond_capacity_are_ignored(self):
        self.locks.mkdir()
        for index in range(4):
            (self.locks / f"gate-slot-{index}.lock").touch()
        self.hold(self.locks / "gate-slot-1.lock")
        self.assertEqual(gate_slots.occupancy(self.factory, 1), 0)
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 1)
        self.assertEqual(gate_slots.occupancy(self.factory, 4), 1)

    def test_unlocked_leftover_files_signal_no_occupancy(self):
        self.locks.mkdir()
        (self.locks / "gate-slot-0.lock").write_text("")
        (self.locks / "gate-slot-1.lock").write_text("")
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)


class AcquireTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.factory = Path(self.temp.name)
        self.locks = self.factory / ".locks"
        self.addCleanup(self.temp.cleanup)
        self.fds = []
        self.addCleanup(self.release_all)

    def release_all(self):
        for fd in self.fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def hold(self, path):
        fd = hold(path)
        self.fds.append(fd)
        return fd

    def test_acquire_holds_a_slot_and_releases_it_after_success(self):
        with gate_slots.acquire(self.factory, 2) as path:
            self.assertIn("gate-slot-", path.name)
            self.assertEqual(gate_slots.occupancy(self.factory, 2), 1)
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)
        # The lock file remains, but it never signals occupancy on its own.
        self.assertTrue((self.factory / ".locks").is_dir())

    def test_acquire_releases_the_slot_after_a_failing_body(self):
        with self.assertRaises(RuntimeError):
            with gate_slots.acquire(self.factory, 2):
                raise RuntimeError("check exploded")
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)

    def test_acquire_waits_when_the_pool_is_full_and_starts_on_a_release(self):
        self.locks.mkdir()
        self.hold(self.locks / "gate-slot-0.lock")
        self.hold(self.locks / "gate-slot-1.lock")
        acquired = {}
        done = threading.Event()

        def sleeper(seconds):
            # Freed by the "finished check": unlock one held slot.
            fcntl.flock(self.fds[0], fcntl.LOCK_UN)

        def run():
            with gate_slots.acquire(self.factory, 2, sleeper=sleeper) as path:
                acquired["path"] = path
                # The waiter holds one slot; this test still holds the other.
                self.assertEqual(gate_slots.occupancy(self.factory, 2), 2)
                done.set()

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(done.wait(5), "acquire must start once a slot is freed")
        thread.join(timeout=5)
        self.assertIn("gate-slot-0", str(acquired.get("path")))
        fcntl.flock(self.fds[1], fcntl.LOCK_UN)
        self.assertEqual(gate_slots.occupancy(self.factory, 2), 0)

    def test_acquire_never_takes_a_slot_others_hold(self):
        self.locks.mkdir()
        for index in range(2):
            self.hold(self.locks / f"gate-slot-{index}.lock")
        taken = threading.Event()

        def sleeper(seconds):
            taken.set()

        thread = threading.Thread(
            target=lambda: gate_slots.acquire(self.factory, 2, sleeper=sleeper).__enter__())
        thread.daemon = True
        thread.start()
        self.assertTrue(taken.wait(5), "the waiter must poll while the pool is full")
        self.assertTrue(thread.is_alive(), "no slot may be taken while both are held")


if __name__ == "__main__":
    unittest.main()
