"""Concurrent readers never observe a mixed old/new version of a block."""

import threading
import unittest

from .support import StoreTestCase


class ConsistentReadTests(StoreTestCase):
    def test_readers_always_see_one_complete_version(self):
        """Writers flip block 0 between two full payloads; readers see only v1 or v2."""
        self.manager.create_volume("alpha")
        payload_a = ("A" * self.block_size).encode()
        payload_b = ("B" * self.block_size).encode()
        self.manager.write("alpha", 0, payload_a.decode())
        stop = threading.Event()
        observed = []
        errors = []

        def reader():
            while not stop.is_set():
                try:
                    block = self.manager.read("alpha", 0)
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)
                    return
                observed.append(block)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for thread in threads:
            thread.start()
        try:
            for index in range(40):
                payload = payload_a if index % 2 == 0 else payload_b
                self.manager.write("alpha", 0, payload.decode())
        finally:
            stop.set()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        self.assertGreater(len(observed), 0)
        for block in observed:
            self.assertIn(block, (payload_a, payload_b))
            self.assertEqual(len(block), self.block_size)

    def test_snapshot_is_immutable_under_concurrent_writes(self):
        """Once taken, a snapshot's content never changes while writes continue.

        Each block write is its own transaction, so a snapshot taken mid-loop
        legitimately captures blocks at different write epochs.  What must hold
        is that the snapshot is *stable*: reading it repeatedly (even as the
        volume underneath keeps changing) always yields the same payloads.
        """
        self.manager.create_volume("alpha")
        for block in range(8):
            self.manager.write("alpha", block, f"v1-{block}")
        stop = threading.Event()
        writes = [0]

        def writer():
            step = 2
            while not stop.is_set():
                for block in range(8):
                    if stop.is_set():
                        return
                    self.manager.write("alpha", block, f"v{step}-{block}")
                    writes[0] += 1
                step += 1

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(15):
                snap = self.manager.snapshot("alpha")
                first = self.manager.read_consistent(snap)
                self.assertEqual(len(first), 8)
                for payload in first.values():
                    self.assertEqual(len(payload), self.block_size)
                # Keep reading while the writer churns; content must not shift.
                for _ in range(3):
                    again = self.manager.read_consistent(snap)
                    self.assertEqual(again, first)
                self.manager.delete_snapshot(snap)
        finally:
            stop.set()
            thread.join()

        self.assertGreater(writes[0], 0)

    def test_reader_during_snapshot_delete_never_misses_a_live_reference(self):
        """Deleting a snapshot while reading it yields data or a clean error."""
        self.manager.create_volume("alpha")
        for block in range(6):
            self.manager.write("alpha", block, f"value-{block}")
        snap = self.manager.snapshot("alpha")
        self.manager.write("alpha", 0, "overwritten")

        results = []

        def reader():
            try:
                payload = self.manager.read(snap, 0)
            except Exception as exc:
                results.append(("error", type(exc).__name__))
                return
            results.append(("ok", payload.rstrip(b" ").decode()))

        thread = threading.Thread(target=reader)
        thread.start()
        self.manager.delete_snapshot(snap)
        thread.join()

        self.assertEqual(len(results), 1)
        kind, value = results[0]
        if kind == "ok":
            self.assertEqual(value, "value-0")
        else:
            self.assertEqual(value, "UnknownView")


if __name__ == "__main__":
    unittest.main()
