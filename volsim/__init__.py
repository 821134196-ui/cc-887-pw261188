"""Crash-safe block-volume simulator with copy-on-write snapshots."""

from .errors import (
    MissingBlock,
    PayloadTooLarge,
    SimulatedCrash,
    SnapshotError,
    StoreCorruption,
    UnknownView,
    VolumeError,
)
from .manager import (
    CRASH_POINTS,
    CRASH_POINT_LABELS,
    VolumeManager,
    crash_points_for,
)

__all__ = [
    "VolumeManager",
    "VolumeError",
    "UnknownView",
    "MissingBlock",
    "SnapshotError",
    "SimulatedCrash",
    "StoreCorruption",
    "PayloadTooLarge",
    "CRASH_POINTS",
    "CRASH_POINT_LABELS",
    "crash_points_for",
]
