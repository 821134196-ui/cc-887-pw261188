"""Crash-atomicity: a process exit at any step leaves a consistent store.

The central claim: for every single-transaction operation, a crash at *any*
durability step leaves the store in **exactly** the state it had before the
operation, or exactly the state it has after a clean run - never a mixture.
For multi-transaction operations (a random overwrite loop) the per-block
property is checked instead: every block reads as one complete payload.

On every recovered store we also check ``verify()``: no live reference was
lost, every refcount agrees with the mapping tables, and every extent's
checksum and slot bounds are intact.
"""

import json
import os
import shutil
import tempfile
import unittest

from volsim import SimulatedCrash, VolumeManager
from volsim.content import describe
from volsim.manager import CRASH_POINTS

from .support import StoreTestCase


def build_store(manager):
    manager.create_volume("alpha")
    manager.write("alpha", 0, "b0")
    manager.write("alpha", 1, "b1")
    manager.snapshot("alpha", "s1")
    manager.write("alpha", 0, "b0-new")
    manager.clone("s1", "beta")
    manager.write("beta", 2, "b2")


def fingerprint(manager):
    """Everything observable about the store, for exact before/after compare."""
    stats = manager.stats()
    return {
        "views": {
            name: {
                str(block): describe(payload)
                for block, payload in manager.read_consistent(name).items()
            }
            for name in manager.views()
        },
        "edges": manager.edges(),
        "refs": dict(manager.refs["refs"]),
        "free": [[int(o), int(s)] for o, s in manager.refs["free"]],
        "data_bytes": stats["data_bytes"],
        "live_bytes": stats["live_bytes"],
        "free_bytes": stats["free_bytes"],
        "generation": stats["generation"],
    }


class CrashHarness(unittest.TestCase):
    """Builds three identical copies of a store: pre, crash, post."""

    block_size = 64
    block_count = 64

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="volsim-crash-")
        self.open_handles = []

    def tearDown(self):
        for handle in self.open_handles:
            try:
                handle.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_root(self, label: str) -> str:
        path = os.path.join(self.tmp, label)
        os.makedirs(path)
        return path

    def open(self, root: str, crash_at=None) -> VolumeManager:
        manager = VolumeManager(
            root, block_size=self.block_size,
            block_count=self.block_count, fsync=False, crash_at=crash_at,
        )
        self.open_handles.append(manager)
        return manager

    def snapshot_of(self, root: str, label: str) -> str:
        target = self.make_root(label)
        # Close cached handles so every byte is on disk before the copy.
        for handle in self.open_handles:
            handle.close()
        for name in os.listdir(root):
            shutil.copy2(os.path.join(root, name), os.path.join(target, name))
        return target

    def assert_valid(self, manager, context: str):
        report = manager.verify()
        self.assertTrue(report["ok"], f"{context}: {report['problems']}")
        stats = manager.stats()
        self.assertEqual(
            stats["live_bytes"] + stats["free_bytes"], stats["data_bytes"],
            f"{context}: live + free != committed bytes",
        )


class AtomicityTests(CrashHarness):
    ATOMIC_OPERATIONS = {
        "write": lambda m: m.write("beta", 0, "after-crash"),
        "snapshot": lambda m: m.snapshot("beta", "s2"),
        "clone": lambda m: m.clone("s1", "gamma"),
        "delete-snapshot": lambda m: m.delete_snapshot("s1"),
        "delete-volume": lambda m: m.delete_volume("beta"),
        "compact": lambda m: m.compact(),
    }

    # Operations that do not swap a data generation never reach this point.
    POINTS_WITHOUT_CLEANUP = tuple(
        point for point in CRASH_POINTS if point != "after-cleanup"
    )

    def test_crash_leaves_exactly_pre_or_exactly_post(self):
        for op_name, action in self.ATOMIC_OPERATIONS.items():
            for point in CRASH_POINTS:
                reachable = (
                    CRASH_POINTS if op_name == "compact"
                    else self.POINTS_WITHOUT_CLEANUP
                )
                if point not in reachable:
                    continue
                with self.subTest(operation=op_name, point=point):
                    self._check_operation(op_name, action, point)

    def _check_operation(self, op_name, action, point):
        pre_root = self.make_root(f"pre-{op_name}-{point}")
        pre = self.open(pre_root)
        build_store(pre)
        pre.close()
        pre_fp = fingerprint(self.open(pre_root))

        post_root = self.snapshot_of(pre_root, f"post-{op_name}-{point}")
        post = self.open(post_root)
        action(post)
        post_fp = fingerprint(post)
        post.close()
        crash_root = self.snapshot_of(pre_root, f"crash-{op_name}-{point}")
        crashed = self.open(crash_root, crash_at=point)
        raised = False
        try:
            action(crashed)
        except SimulatedCrash:
            raised = True
        crashed.close()

        if not raised:
            # The chosen point is not on this operation's write path, so the
            # run completed; it must match the clean post-state exactly.
            self.assertEqual(
                fingerprint(self.open(crash_root)), post_fp,
                f"{op_name}@{point}: completed run differs from clean run",
            )
            return

        recovered = self.open(crash_root)
        self.assert_valid(recovered, f"{op_name}@{point}")
        got = fingerprint(recovered)
        self.assertTrue(
            got == pre_fp or got == post_fp,
            f"{op_name}@{point}: recovered state is neither pre nor post\n"
            f"pre={json.dumps(pre_fp, sort_keys=True)}\n"
            f"got={json.dumps(got, sort_keys=True)}\n"
            f"post={json.dumps(post_fp, sort_keys=True)}",
        )
        # The two ends must genuinely differ for these operations, otherwise
        # the equality check would be vacuous.
        if op_name in ("write", "snapshot", "clone", "delete-snapshot",
                       "delete-volume"):
            self.assertNotEqual(
                pre_fp["views"], post_fp["views"],
                f"{op_name}: operation did not change the views",
            )

    def test_random_overwrite_crash_keeps_each_block_whole(self):
        pre_root = self.make_root("pre-random")
        pre = self.open(pre_root)
        build_store(pre)
        before = {
            name: {b: describe(p) for b, p in pre.read_consistent(name).items()}
            for name in ("alpha", "s1")
        }
        beta_before = sorted(pre.read_consistent("beta"))
        pre.close()
        for point in CRASH_POINTS:
            with self.subTest(point=point):
                root = self.snapshot_of(pre_root, f"crash-random-{point}")
                crashed = self.open(root, crash_at=point)
                try:
                    crashed.overwrite_random("beta", 3, seed=11)
                except SimulatedCrash:
                    pass
                recovered = self.open(root)
                self.assert_valid(recovered, f"random@{point}")
                for name in ("alpha", "s1"):
                    current = {
                        b: describe(p)
                        for b, p in recovered.read_consistent(name).items()
                    }
                    self.assertEqual(
                        current, before[name],
                        f"random@{point}: snapshot/volume {name} changed",
                    )
                blocks = recovered.read_consistent("beta")
                self.assertEqual(sorted(blocks), beta_before)
                for block, payload in blocks.items():
                    self.assertEqual(len(payload), self.block_size)
                    # Every written block is a complete generated tag or the
                    # original payload - never a partial overwrite.
                    text = describe(payload)
                    self.assertTrue(
                        text in ("b0", "b1", "b2") or text.startswith("beta/b"),
                        f"random@{point}: torn payload {payload!r}",
                    )


class RecoveryDetailTests(CrashHarness):
    def test_meta_ahead_of_refs_is_rolled_forward_by_the_journal(self):
        root = self.make_root("journal")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.close()
        crashed = self.open(root, crash_at="after-meta")
        try:
            crashed.write("alpha", 0, "x")
        except SimulatedCrash:
            pass
        crashed.close()
        journal_path = os.path.join(root, "journal.json")
        self.assertTrue(os.path.exists(journal_path))
        recovered = self.open(root)
        self.assert_valid(recovered, "journal replay")
        self.assertEqual(recovered.read("alpha", 0).rstrip(b" "), b"x")
        self.assertFalse(os.path.exists(journal_path))
        self.assertEqual(recovered.refs["refs"], {"0": 1})
        self.assertIn(
            "journal-replayed",
            {event["action"] for event in recovered.recovery_events},
        )

    def test_meta_written_but_refs_lost_is_rebuilt_from_mappings(self):
        root = self.make_root("lost-refs")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.write("alpha", 0, "old")
        manager.snapshot("alpha", "snap")
        manager.write("alpha", 0, "new")
        manager.close()
        meta_path = os.path.join(root, "meta.json")
        with open(meta_path, encoding="utf-8") as handle:
            meta = json.load(handle)
        # Pretend the refcount document never landed: drop it entirely.
        os.unlink(os.path.join(root, "refs.json"))
        os.unlink(os.path.join(root, "journal.json")) if os.path.exists(
            os.path.join(root, "journal.json")
        ) else None
        recovered = self.open(root)
        self.assert_valid(recovered, "refs rebuilt")
        self.assertEqual(recovered.preview("snap", 0)["refs"], 1)
        self.assertEqual(recovered.preview("alpha", 0)["refs"], 1)
        self.assertIn(
            "refcounts-rebuilt",
            {event["action"] for event in recovered.recovery_events},
        )
        self.assertEqual(meta["block_size"], 64)

    def test_uncommitted_data_tail_is_discarded(self):
        root = self.make_root("tail")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.write("alpha", 0, "safe")
        manager.close()
        generation = next(
            name for name in os.listdir(root) if name.startswith("data-")
        )
        with open(os.path.join(root, generation), "ab") as handle:
            handle.write(b"\x00torn-uncommitted-tail")
        recovered = self.open(root)
        self.assert_valid(recovered, "tail trim")
        stats = recovered.stats()
        self.assertEqual(stats["file_bytes"], stats["data_bytes"])
        self.assertEqual(recovered.read("alpha", 0).rstrip(b" "), b"safe")

    def test_corrupted_payload_is_detected_not_returned(self):
        root = self.make_root("checksum")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.write("alpha", 0, "checksum-me")
        manager.close()
        generation = next(
            name for name in os.listdir(root) if name.startswith("data-")
        )
        with open(os.path.join(root, generation), "r+b") as handle:
            handle.seek(20)
            handle.write(b"X")
        recovered = self.open(root)
        report = recovered.verify()
        self.assertFalse(report["ok"])
        self.assertTrue(any("checksum" in p for p in report["problems"]))
        with self.assertRaises(Exception):
            recovered.read("alpha", 0)

    def test_after_data_crash_leaves_no_visible_write(self):
        root = self.make_root("after-data")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.write("alpha", 0, "before")
        baseline = manager.stats()
        manager.close()
        crashed = self.open(root, crash_at="after-data")
        try:
            crashed.write("alpha", 0, "uncommitted")
        except SimulatedCrash:
            pass
        crashed.close()
        recovered = self.open(root)
        self.assert_valid(recovered, "after-data")
        self.assertEqual(recovered.read("alpha", 0).rstrip(b" "), b"before")
        self.assertEqual(recovered.stats()["data_bytes"], baseline["data_bytes"])
        self.assertEqual(recovered.stats()["file_bytes"], baseline["data_bytes"])

    def test_crashed_handle_refuses_further_use_until_reopened(self):
        root = self.make_root("dead-handle")
        manager = self.open(root)
        manager.create_volume("alpha")
        manager.write("alpha", 0, "one")
        crashed = self.open(root, crash_at="after-journal")
        with self.assertRaises(SimulatedCrash):
            crashed.write("alpha", 0, "two")
        with self.assertRaises(Exception):
            crashed.read("alpha", 0)
        with self.assertRaises(Exception):
            crashed.stats()
        crashed.reopen()
        self.assertEqual(crashed.read("alpha", 0).rstrip(b" "), b"two")
        self.assert_valid(crashed, "reopen")


if __name__ == "__main__":
    unittest.main()
