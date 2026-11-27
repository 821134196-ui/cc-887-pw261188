"""Snapshot, clone, compare, and space-reclamation semantics."""

import unittest

from volsim import SnapshotError, VolumeError

from .support import StoreTestCase


class SnapshotTests(StoreTestCase):
    def test_snapshot_preserves_old_data_through_overwrite(self):
        self.manager.create_volume("alpha")
        for block in range(6):
            self.manager.write("alpha", block, f"v1-{block}")
        snap = self.manager.snapshot("alpha", "take-1")
        for block in range(6):
            self.manager.write("alpha", block, f"v2-{block}")
        for block in range(6):
            old = self.manager.read(snap, block).rstrip(b" ").decode()
            new = self.manager.read("alpha", block).rstrip(b" ").decode()
            self.assertEqual(old, f"v1-{block}")
            self.assertEqual(new, f"v2-{block}")

    def test_overwrite_is_copy_on_write_not_in_place(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "old")
        snap = self.manager.snapshot("alpha")
        result = self.manager.write("alpha", 0, "new")
        snap_offset = self.manager.preview(snap, 0)["offset"]
        self.assertNotEqual(result["offset"], snap_offset)
        self.assertEqual(self.manager.preview("alpha", 0)["refs"], 1)
        self.assertEqual(self.manager.preview(snap, 0)["refs"], 1)

    def test_shared_extent_refcount_rises_and_falls(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "old")
        self.manager.write("alpha", 1, "keep")
        base = self.manager.preview("alpha", 1)["offset"]
        snaps = [self.manager.snapshot("alpha") for _ in range(3)]
        self.assertEqual(self.manager.preview("alpha", 1)["refs"], 4)
        self.manager.delete_snapshot(snaps[0])
        self.assertEqual(self.manager.preview("alpha", 1)["refs"], 3)
        # block 0 only ever existed before any snapshot: deleting all snapshots
        # drops it to just the volume
        for snap in snaps[1:]:
            self.manager.delete_snapshot(snap)
        self.assertEqual(self.manager.preview("alpha", 1)["refs"], 1)

    def test_clone_shares_extents_until_written(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "original")
        self.manager.write("alpha", 1, "other")
        snap = self.manager.snapshot("alpha")
        clone = self.manager.clone(snap, "beta")
        comparison = self.manager.compare(snap, "beta")
        self.assertEqual(comparison["summary"]["shared"], 2)
        self.assertEqual(comparison["summary"]["changed"], 0)
        # one physical extent per block, referenced by three views
        self.assertEqual(self.manager.preview("alpha", 0)["refs"], 3)
        self.manager.write("beta", 0, "forked")
        self.assertEqual(
            self.manager.read(snap, 0).rstrip(b" ").decode(), "original"
        )
        self.assertEqual(
            self.manager.read(clone["name"], 0).rstrip(b" ").decode(), "forked"
        )
        comparison = self.manager.compare(snap, clone["name"])
        self.assertEqual(comparison["blocks"][0]["relation"], "changed")
        self.assertEqual(comparison["blocks"][1]["relation"], "shared")

    def test_copy_with_identical_payload_is_reported_as_copied(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "same")
        snap = self.manager.snapshot("alpha")
        self.manager.write("alpha", 0, "same")
        comparison = self.manager.compare(snap, "alpha")
        self.assertEqual(comparison["blocks"][0]["relation"], "copied")

    def test_only_a_and_only_b_relations(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "a0")
        snap = self.manager.snapshot("alpha")
        self.manager.write("alpha", 5, "a5")
        comparison = self.manager.compare(snap, "alpha")
        self.assertEqual(comparison["summary"]["only_b"], 1)
        clone = self.manager.clone(snap, "beta")
        self.manager.write("beta", 9, "b9")
        comparison = self.manager.compare(snap, clone["name"])
        self.assertEqual(comparison["summary"]["only_b"], 1)
        self.assertEqual(comparison["summary"]["shared"], 1)

    def test_delete_volume_with_snapshots_is_rejected(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "x")
        snap = self.manager.snapshot("alpha")
        with self.assertRaises(SnapshotError):
            self.manager.delete_volume("alpha")
        self.manager.delete_snapshot(snap)
        self.manager.delete_volume("alpha")
        self.assertEqual(self.manager.volume_ids(), [])

    def test_delete_wrong_kind_is_rejected(self):
        self.manager.create_volume("alpha")
        snap = self.manager.snapshot("alpha")
        with self.assertRaises(SnapshotError):
            self.manager.delete_snapshot("alpha")
        with self.assertRaises(SnapshotError):
            self.manager.delete_volume(snap)

    def test_clone_requires_a_snapshot(self):
        self.manager.create_volume("alpha")
        with self.assertRaises(SnapshotError):
            self.manager.clone("alpha", "beta")

    def test_clone_name_conflict_rejected(self):
        self.manager.create_volume("alpha")
        snap = self.manager.snapshot("alpha")
        self.manager.create_volume("beta")
        with self.assertRaises(VolumeError):
            self.manager.clone(snap, "beta")


class SpaceTests(StoreTestCase):
    def test_deleting_snapshot_reclaims_only_unshared_extents(self):
        self.manager.create_volume("alpha")
        for block in range(4):
            self.manager.write("alpha", block, f"v1-{block}")
        snap = self.manager.snapshot("alpha")
        for block in range(4):
            self.manager.write("alpha", block, f"v2-{block}")
        before = self.manager.stats()
        self.assertEqual(before["live_bytes"], 8 * 80)
        self.manager.delete_snapshot(snap)
        after = self.manager.stats()
        self.assertEqual(after["live_bytes"], 4 * 80)
        self.assertEqual(after["free_bytes"], 4 * 80)
        # the file shrinks only if the freed extents were at the tail
        self.assertLessEqual(after["file_bytes"], before["file_bytes"])

    def test_free_slots_are_reused(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "0123456789")
        snap = self.manager.snapshot("alpha")
        self.manager.write("alpha", 0, "abcdefghij")
        file_before = self.manager.stats()["file_bytes"]
        self.manager.delete_snapshot(snap)
        self.manager.write("alpha", 1, "reused")
        after = self.manager.stats()
        self.assertEqual(after["file_bytes"], file_before)
        self.assertEqual(after["free_bytes"], 0)

    def test_compact_reclaims_interior_holes(self):
        self.manager.create_volume("alpha")
        for block in range(6):
            self.manager.write("alpha", block, f"v1-{block}")
        snap = self.manager.snapshot("alpha")
        for block in range(6):
            self.manager.write("alpha", block, f"v2-{block}")
        self.manager.delete_snapshot(snap)
        # freed extents sit before still-live ones: the file cannot shrink
        stats = self.manager.stats()
        self.assertEqual(stats["live_bytes"], 6 * 80)
        result = self.manager.compact()
        self.assertEqual(result["after_bytes"], 6 * 80)
        self.assertEqual(self.manager.stats()["free_bytes"], 0)
        for block in range(6):
            self.assertEqual(
                self.manager.read("alpha", block).rstrip(b" ").decode(),
                f"v2-{block}",
            )

    def test_layout_marks_free_and_shared_extents(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "shared")
        snap = self.manager.snapshot("alpha")
        self.manager.write("alpha", 1, "fresh")
        layout = self.manager.layout()
        self.assertEqual(layout["slot_bytes"], 80)
        shared = [e for e in layout["extents"] if e["refs"] == 2]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["holders"], sorted(["alpha", snap]))
        self.assertTrue(all(not e["free"] for e in layout["extents"]))

    def test_stats_and_verify_agree(self):
        self.manager.create_volume("alpha")
        for block in range(5):
            self.manager.write("alpha", block, f"data-{block}")
        snap = self.manager.snapshot("alpha")
        self.manager.overwrite_random("alpha", 3, seed=7)
        self.manager.clone(snap, "beta")
        self.assertTrue(self.manager.verify()["ok"])
        stats = self.manager.stats()
        self.assertEqual(
            stats["live_bytes"] + stats["free_bytes"], stats["data_bytes"]
        )


if __name__ == "__main__":
    unittest.main()
