"""Errors raised by the volume simulator."""


class VolumeError(Exception):
    """Base class for simulator errors."""


class UnknownView(VolumeError):
    """The requested volume or snapshot does not exist."""


class MissingBlock(VolumeError):
    """The block has never been written in this view."""


class SnapshotError(VolumeError):
    """A snapshot operation was rejected."""


class PayloadTooLarge(VolumeError):
    """The payload does not fit in one block."""


class StoreCorruption(VolumeError):
    """A stored extent failed its length or checksum validation."""


class SimulatedCrash(VolumeError):
    """Injected crash used to prove recovery; the process would exit here."""

    def __init__(self, point: str):
        self.point = point
        super().__init__(f"simulated crash at {point}")
