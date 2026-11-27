"""Basic write/read, copy-on-write, and validation behaviour."""

import unittest

from volsim import MissingBlock, SnapshotError, UnknownView, VolumeError

from .support import StoreTestCase


class WriteReadTests(StoreTestCase):
    def test_create_write_read(self):
        self.manager.create_volume("alpha")
        result = self.manager.write("alpha", 3, "hello")
        self.assertEqual(result["block"], 3)
        self.assertEqual(self.manager.read("alpha", 3).rstrip(b" "), b"hello")

    def test_generated_payload_fits_and_is_deterministic(self):
        self.manager.create_volume("alpha")
        r1 = self.manager.write("alpha", 5, salt="abcd")
        self.manager.create_volume("beta")
        r2 = self.manager.write("beta", 5, salt="abcd")
        payload = self.manager.read("alpha", 5)
        self.assertEqual(len(payload), 64)
        self.assertIn("ab", payload.decode())
        self.assertNotEqual(r1["offset"], r2["offset"])

    def test_snapshot_is_read_only(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "one")
        snap = self.manager.snapshot("alpha")
        with self.assertRaises(SnapshotError):
            self.manager.write(snap, 0, "two")
        with self.assertRaises(SnapshotError):
            self.manager.snapshot(snap)

    def test_missing_block_and_unknown_view(self):
        self.manager.create_volume("alpha")
        with self.assertRaises(MissingBlock):
            self.manager.read("alpha", 7)
        with self.assertRaises(UnknownView):
            self.manager.read("nope", 0)

    def test_block_range_and_payload_limits(self):
        self.manager.create_volume("alpha")
        with self.assertRaises(VolumeError):
            self.manager.write("alpha", -1)
        with self.assertRaises(VolumeError):
            self.manager.write("alpha", self.block_count)
        with self.assertRaises(VolumeError):
            self.manager.write("alpha", 0, "x" * 65)

    def test_name_validation(self):
        with self.assertRaises(VolumeError):
            self.manager.create_volume("Bad Name")
        with self.assertRaises(VolumeError):
            self.manager.create_volume("")
        with self.assertRaises(VolumeError):
            self.manager.create_volume("a" * 40)

    def test_duplicate_names_rejected(self):
        self.manager.create_volume("alpha")
        with self.assertRaises(VolumeError):
            self.manager.create_volume("alpha")
        self.manager.write("alpha", 0, "x")
        # volumes and snapshots share one namespace
        with self.assertRaises(VolumeError):
            self.manager.snapshot("alpha", "alpha")

    def test_written_blocks_are_counted(self):
        self.manager.create_volume("alpha")
        self.manager.write("alpha", 1)
        self.manager.write("alpha", 9)
        info = self.manager.info("alpha")
        self.assertEqual(info["blocks"], 2)
        self.assertEqual(info["version"], 2)
        self.assertEqual(info["live_bytes"], 160)


if __name__ == "__main__":
    unittest.main()
