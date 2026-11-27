"""Shared fixtures for the volume simulator tests."""

import shutil
import tempfile
import unittest

from volsim import VolumeManager


class StoreTestCase(unittest.TestCase):
    block_size = 64
    block_count = 64

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="volsim-test-")
        self.manager = VolumeManager(
            self.root,
            block_size=self.block_size,
            block_count=self.block_count,
            fsync=False,
        )
        self.managers = [self.manager]

    def tearDown(self):
        for manager in self.managers:
            try:
                manager.close()
            except Exception:
                pass
        shutil.rmtree(self.root, ignore_errors=True)

    def reopen(self, **kwargs):
        self.manager.close()
        self.manager = VolumeManager(
            self.root,
            block_size=self.block_size,
            block_count=self.block_count,
            fsync=False,
            **kwargs,
        )
        self.managers.append(self.manager)
        return self.manager
