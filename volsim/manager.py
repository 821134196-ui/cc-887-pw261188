"""Copy-on-write block volumes with crash-atomic metadata.

Durability model
----------------
Block bytes live in an append-only generation file (``store.py``).  Metadata is
two documents:

``meta.json``  mapping tables (volume/snapshot -> block -> extent), the live
               data generation and the committed data size.
``refs.json``  reference counts per referenced extent, allocation records for
               every slot (referenced or free), and the free list.

A transaction may need to change both documents, and they cannot be renamed in
one atomic step.  So each transaction first publishes a *journal* holding the
complete post-state of both documents, then writes meta, then refs, and only
then removes the journal.  Opening a store with a journal rolls the transaction
forward; opening without one but with a refs document that is behind re-derives
every reference count from the mapping tables.

Reference counts are always *derived* from the mappings, never incrementally
patched, so no ordering of durability steps can drop a live reference: an extent
that any view still points at is counted at least once.  A stale refs document
can only delay reclamation, never free something in use.

Reads resolve one view's block to one immutable, checksummed extent under the
manager lock, so a reader sees the complete old payload or the complete new
payload - never a mix.
"""

import copy
import glob
import os
import random
import re
import threading
from contextlib import contextmanager

from . import content
from .errors import (
    MissingBlock,
    SimulatedCrash,
    SnapshotError,
    StoreCorruption,
    UnknownView,
    VolumeError,
)
from .store import ALIGN, HEADER_SIZE, Store, generation_path, slot_for
from .util import atomic_write_json, now_iso, read_json, unlink_quiet

META_FILE = "meta.json"
REFS_FILE = "refs.json"
JOURNAL_FILE = "journal.json"

_GENERATION_RE = re.compile(r"data-(\d+)\.bin$", re.ASCII)
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.@-]{0,31}", re.ASCII)
_TAG_OVERHEAD = len("/b00/v000/0000")  # fixed characters in a generated tag

# Crash-injection points: each one is a state a process exit can leave behind.
POINT_AFTER_DATA = "after-data"
POINT_AFTER_JOURNAL = "after-journal"
POINT_AFTER_META = "after-meta"
POINT_AFTER_REFS = "after-refs"
POINT_BEFORE_JOURNAL_CLEAR = "before-journal-clear"
POINT_AFTER_JOURNAL_CLEAR = "after-journal-clear"
POINT_AFTER_CLEANUP = "after-cleanup"

CRASH_POINTS = (
    POINT_AFTER_DATA,
    POINT_AFTER_JOURNAL,
    POINT_AFTER_META,
    POINT_AFTER_REFS,
    POINT_BEFORE_JOURNAL_CLEAR,
    POINT_AFTER_JOURNAL_CLEAR,
    POINT_AFTER_CLEANUP,
)

CRASH_POINT_LABELS = {
    POINT_AFTER_DATA: "copied block bytes written, no metadata yet",
    POINT_AFTER_JOURNAL: "journal published, no document replaced yet",
    POINT_AFTER_META: "mapping table written, refcounts still stale",
    POINT_AFTER_REFS: "both documents written, journal not cleared",
    POINT_BEFORE_JOURNAL_CLEAR: "both documents written, journal not cleared",
    POINT_AFTER_JOURNAL_CLEAR: "transaction fully published, old files not cleaned",
    POINT_AFTER_CLEANUP: "everything published and cleaned",
}


def crash_points_for(operation: str) -> tuple:
    """The durability points an operation actually passes through."""
    return {
        "write": (
            POINT_AFTER_DATA, POINT_AFTER_JOURNAL, POINT_AFTER_META,
            POINT_AFTER_REFS, POINT_BEFORE_JOURNAL_CLEAR,
            POINT_AFTER_JOURNAL_CLEAR,
        ),
        "snapshot": (
            POINT_AFTER_JOURNAL, POINT_AFTER_META, POINT_AFTER_REFS,
            POINT_BEFORE_JOURNAL_CLEAR, POINT_AFTER_JOURNAL_CLEAR,
        ),
        "clone": (
            POINT_AFTER_JOURNAL, POINT_AFTER_META, POINT_AFTER_REFS,
            POINT_BEFORE_JOURNAL_CLEAR, POINT_AFTER_JOURNAL_CLEAR,
        ),
        "delete-snapshot": (
            POINT_AFTER_JOURNAL, POINT_AFTER_META, POINT_AFTER_REFS,
            POINT_BEFORE_JOURNAL_CLEAR, POINT_AFTER_JOURNAL_CLEAR,
        ),
        "compact": CRASH_POINTS,
    }.get(operation, CRASH_POINTS)


class VolumeManager:
    """A handle over one crash-safe volume store directory.

    ``crash_at`` simulates a process exit at one of ``CRASH_POINTS``.
    ``crash_action`` runs at that point (used by tests to inspect the on-disk
    state); a ``SimulatedCrash`` is raised afterwards regardless.  A crashed
    handle is unusable until ``reopen()``.
    """

    def __init__(self, root, block_size: int = 64, block_count: int = 64,
                 fsync: bool = True, crash_at: str | None = None,
                 crash_action=None):
        self.root = os.fspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.block_size = block_size
        self.block_count = block_count
        self.fsync = fsync
        self.crash_at = crash_at
        self.crash_action = crash_action
        self.meta_path = os.path.join(self.root, META_FILE)
        self.refs_path = os.path.join(self.root, REFS_FILE)
        self.journal_path = os.path.join(self.root, JOURNAL_FILE)
        self.recovery_events = []
        self.meta = {}
        self.refs = {}
        self.store = None
        self._dead = False
        self._lock = threading.RLock()
        self._open()

    # ------------------------------------------------------------------ open

    def _open(self) -> None:
        journal = read_json(self.journal_path)
        if journal is not None:
            self._replay_journal(journal)
        meta = read_json(self.meta_path)
        if meta is None:
            meta = self._initial_meta()
            atomic_write_json(self.meta_path, meta)
        if (meta["block_size"] != self.block_size
                or meta["block_count"] != self.block_count):
            raise VolumeError(
                "store was created with block_size=%d block_count=%d"
                % (meta["block_size"], meta["block_count"])
            )
        self.meta = meta
        events_before = len(self.recovery_events)
        refs = read_json(self.refs_path)
        self.store = Store(generation_path(self.root, meta["generation"]),
                           self.fsync)
        self.store.discard_tail(meta["data_bytes"])
        self.refs = self._derive_refs(meta, refs)
        had_state = bool(meta["volumes"] or meta["snapshots"])
        if (refs is None
                or refs.get("seq") != meta["seq"]
                or refs.get("refs") != self.refs["refs"]
                or refs.get("free") != self.refs["free"]):
            atomic_write_json(self.refs_path, self.refs)
            # A missing refs document on a store that has views means a
            # metadata write was lost; on a brand-new store it is just the
            # initial write and not worth reporting as recovery.
            if had_state and len(self.recovery_events) == events_before:
                self._event(
                    "refcounts-rebuilt",
                    "reference counts re-derived from the mapping tables",
                )
        self._drop_stray_generations()
        unlink_quiet(self.journal_path)

    def _initial_meta(self) -> dict:
        return {
            "seq": 0,
            "generation": 0,
            "data_bytes": 0,
            "block_size": self.block_size,
            "block_count": self.block_count,
            "volumes": {},
            "snapshots": {},
            "created": now_iso(),
        }

    def _replay_journal(self, journal) -> None:
        """Install the journal's post-state, then clear the journal."""
        new_meta = journal["meta"]
        new_refs = journal["refs"]
        current_meta = read_json(self.meta_path)
        current_refs = read_json(self.refs_path)
        if current_meta is None or current_meta.get("seq") != new_meta["seq"]:
            path = generation_path(self.root, new_meta["generation"])
            if self._file_size(path) < new_meta["data_bytes"]:
                raise StoreCorruption(
                    "journal requires data generation %d with %d bytes"
                    % (new_meta["generation"], new_meta["data_bytes"])
                )
            atomic_write_json(self.meta_path, new_meta)
        if current_refs is None or current_refs.get("seq") != new_refs["seq"]:
            atomic_write_json(self.refs_path, new_refs)
        unlink_quiet(self.journal_path)
        self._event(
            "journal-replayed",
            "transaction %d (%s) rolled forward"
            % (new_meta["seq"], journal.get("reason", "?")),
        )

    @staticmethod
    def _file_size(path) -> int:
        try:
            return os.path.getsize(path)
        except FileNotFoundError:
            return 0

    def _drop_stray_generations(self) -> None:
        keep = self.meta["generation"]
        for path in glob.glob(os.path.join(self.root, "data-*.bin")):
            match = _GENERATION_RE.search(os.path.basename(path))
            if match and int(match.group(1)) != keep:
                unlink_quiet(path)

    def reopen(self) -> None:
        """Reload from disk after a simulated crash."""
        with self._lock:
            self.close()
            self._dead = False
            self._open()

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None

    def _event(self, action: str, detail: str) -> None:
        self.recovery_events.append(
            {"at": now_iso(), "action": action, "detail": detail}
        )
        self.recovery_events = self.recovery_events[-64:]

    # ------------------------------------------------------------- derivation

    @staticmethod
    def _mappings(meta) -> list:
        return [v["blocks"] for v in meta["volumes"].values()] + [
            s["blocks"] for s in meta["snapshots"].values()
        ]

    def _derive_refs(self, meta, previous) -> dict:
        """Rebuild refs/alloc/free from the mapping tables plus prior free slots.

        The mapping tables alone determine what is referenced.  Slot sizes of
        unreferenced extents are not recoverable from mappings, so they are
        carried over from the previous refs document (or, during recovery, from
        whatever refs document was last durable).
        """
        previous = previous or {}
        counts, referenced = {}, {}
        for blocks in self._mappings(meta):
            for entry in blocks.values():
                offset, length = int(entry["o"]), int(entry["l"])
                referenced[offset] = {"len": length, "slot": slot_for(length)}
                key = str(offset)
                counts[key] = counts.get(key, 0) + 1

        free = []
        seen_free = set()
        for offset, slot in previous.get("free", []):
            offset, slot = int(offset), int(slot)
            if str(offset) not in counts and offset not in seen_free:
                free.append([offset, slot])
                seen_free.add(offset)
        for key, info in previous.get("alloc", {}).items():
            offset = int(key)
            if str(offset) not in counts and offset not in seen_free:
                free.append([offset, int(info["slot"])])
                seen_free.add(offset)
        free.sort()

        return self._refs_from(meta, counts, referenced, free)

    def _refs_from(self, meta, counts, referenced, free) -> dict:
        alloc = dict(referenced)
        for offset, slot in free:
            alloc[offset] = {"len": max(0, slot - HEADER_SIZE), "slot": slot}
        limit = int(meta["data_bytes"])
        for offset, info in alloc.items():
            if offset + int(info["slot"]) > limit:
                raise StoreCorruption(
                    "extent at %d extends past the committed size %d"
                    % (offset, limit)
                )
        # Committed bytes not covered by any allocation record predate a lost
        # metadata update.  They are unreferenced by construction, so fold the
        # holes into the free list; nothing live is handed out twice.
        for offset, slot in self._holes_in(alloc, limit):
            alloc[offset] = {"len": max(0, slot - HEADER_SIZE), "slot": slot}
            free.append([offset, slot])
        free.sort()
        return {
            "seq": meta["seq"],
            "refs": counts,
            "alloc": {str(offset): info for offset, info in alloc.items()},
            "free": free,
        }

    def _take_slot(self, meta, refs, needed: int) -> int:
        """Best-fit reuse of a free slot (splitting if larger), else append."""
        best_index, best_slot = None, None
        for index, (_, slot) in enumerate(refs["free"]):
            if slot >= needed and (best_slot is None or slot < best_slot):
                best_index, best_slot = index, slot
        if best_index is None:
            offset = meta["data_bytes"]
            meta["data_bytes"] += needed
            return offset
        offset, slot = refs["free"][best_index]
        if slot == needed:
            del refs["free"][best_index]
        else:
            refs["free"][best_index] = [offset + needed, slot - needed]
        return offset

    @staticmethod
    def _trim_free_list(meta, refs) -> int:
        """Shrink the data file over unreferenced extents at its very end."""
        reclaimed = 0
        alloc = refs["alloc"]
        while True:
            tail = [
                int(offset) for offset, info in alloc.items()
                if int(offset) + int(info["slot"]) == meta["data_bytes"]
            ]
            if not tail:
                break
            offset = tail[0]
            if str(offset) in refs["refs"]:
                break
            slot = int(alloc.pop(str(offset))["slot"])
            meta["data_bytes"] -= slot
            reclaimed += slot
        refs["free"] = [
            [offset, slot] for offset, slot in refs["free"]
            if str(offset) in alloc
        ]
        return reclaimed

    @staticmethod
    def _holes_in(alloc, limit: int) -> list:
        """Ranges of ``[0, limit)`` not covered by any allocation record."""
        spans = sorted((int(offset), int(offset) + int(info["slot"]))
                       for offset, info in alloc.items())
        holes, cursor = [], 0
        for start, end in spans:
            start = max(start, cursor)
            if start > cursor:
                holes.append((cursor, start - cursor))
            cursor = max(cursor, end)
        if cursor < limit:
            holes.append((cursor, limit - cursor))
        return holes

    # --------------------------------------------------------------- commit

    def _crash(self, point: str) -> None:
        if self.crash_at != point:
            return
        self.crash_at = None
        self._dead = True
        # A process exit closes every file descriptor; emulate that so a
        # simulated crash leaves exactly the bytes a real one would.
        self.close()
        try:
            if self.crash_action is not None:
                self.crash_action(point)
        finally:
            raise SimulatedCrash(point)

    def _commit(self, meta, refs, reason: str, *, new_store=None,
                old_generation=None) -> None:
        """Publish both metadata documents, journal-first."""
        seq = self.meta["seq"] + 1
        meta["seq"] = seq
        refs["seq"] = seq
        try:
            atomic_write_json(
                self.journal_path,
                {"seq": seq, "reason": reason, "meta": meta, "refs": refs},
            )
            self._crash(POINT_AFTER_JOURNAL)
            atomic_write_json(self.meta_path, meta)
            self._crash(POINT_AFTER_META)
            atomic_write_json(self.refs_path, refs)
            self._crash(POINT_AFTER_REFS)
            self._crash(POINT_BEFORE_JOURNAL_CLEAR)
            unlink_quiet(self.journal_path)
            self._crash(POINT_AFTER_JOURNAL_CLEAR)

            # Durable.  Bring memory and file handles in line with the disk.
            if new_store is not None:
                if self.store is not None:
                    self.store.close()
                self.store = new_store
            self.meta = meta
            self.refs = refs
            self.store.discard_tail(meta["data_bytes"])
            if old_generation is not None:
                unlink_quiet(generation_path(self.root, old_generation))
                self._crash(POINT_AFTER_CLEANUP)
        except BaseException:
            # The simulated exit happens mid-transaction: release the open
            # handle on any replacement data file that never became current.
            if new_store is not None and new_store is not self.store:
                new_store.close()
            raise

    def _check_alive(self) -> None:
        if self._dead:
            raise VolumeError(
                "handle simulated a crash; call reopen() before using it again"
            )

    @contextmanager
    def _txn(self):
        self._check_alive()
        with self._lock:
            self._check_alive()
            yield

    # ---------------------------------------------------------------- views

    def _resolve(self, meta, view: str):
        if view in meta["volumes"]:
            return "volume", meta["volumes"][view]
        if view in meta["snapshots"]:
            return "snapshot", meta["snapshots"][view]
        raise UnknownView(f"no volume or snapshot named {view!r}")

    @staticmethod
    def _check_name(name: str, what: str) -> None:
        if not _NAME_RE.fullmatch(name or ""):
            raise VolumeError(
                f"{what} must start with a letter/digit and use only "
                "lowercase letters, digits, '.', '-', '_' (max 32)"
            )

    def create_volume(self, name: str) -> dict:
        with self._txn():
            self._check_name(name, "volume name")
            if len(name) + _TAG_OVERHEAD > self.block_size:
                raise VolumeError(
                    f"name {name!r} is too long for {self.block_size}-byte blocks"
                )
            if name in self.meta["volumes"] or name in self.meta["snapshots"]:
                raise VolumeError(f"{name!r} already exists")
            meta = copy.deepcopy(self.meta)
            meta["volumes"][name] = {
                "blocks": {},
                "version": 0,
                "created": now_iso(),
            }
            refs = self._derive_refs(meta, self.refs)
            self._commit(meta, refs, "create-volume")
            return self._view_info(name)

    # -------------------------------------------------------------- writing

    def write(self, volume: str, block_id: int, text: str | None = None,
              salt: str | None = None) -> dict:
        """Write one block copy-on-write; returns the extent it now uses."""
        with self._txn():
            kind, _ = self._resolve(self.meta, volume)
            if kind != "volume":
                raise SnapshotError(f"{volume!r} is a snapshot; it is read-only")
            self._validate_block(block_id)
            meta = copy.deepcopy(self.meta)
            refs = copy.deepcopy(self.refs)
            vol = meta["volumes"][volume]
            version = vol["version"] + 1
            if text is None:
                payload = content.generated(
                    volume, block_id, version, self.block_size,
                    salt or content.random_salt(random.Random()),
                )
            else:
                payload = content.text_payload(text, self.block_size)
            offset = self._take_slot(meta, refs, slot_for(len(payload)))
            self.store.write(offset, payload)
            self._crash(POINT_AFTER_DATA)

            vol["blocks"][str(block_id)] = {"o": offset, "l": len(payload)}
            vol["version"] = version
            refs = self._derive_refs(meta, refs)
            self._commit(meta, refs, "write")
            return {
                "volume": volume,
                "block": block_id,
                "offset": offset,
                "version": version,
                "payload": content.describe(payload),
            }

    def overwrite_random(self, volume: str, count: int = 8,
                         seed: int | None = None) -> list:
        """Overwrite random existing blocks (topping up fresh ones if needed)."""
        with self._lock:
            self._check_alive()
            _, doc = self._resolve(self.meta, volume)
            existing = [int(key) for key in doc["blocks"]]
        rng = random.Random(seed)
        targets = rng.sample(existing, min(count, len(existing)))
        spare = [b for b in range(self.block_count) if b not in existing]
        targets += rng.sample(spare, min(count - len(targets), len(spare)))
        written = []
        for block_id in targets:
            self.write(volume, block_id, salt=content.random_salt(rng))
            written.append(block_id)
        return written

    def _validate_block(self, block_id: int) -> None:
        if not 0 <= block_id < self.block_count:
            raise VolumeError(
                f"block {block_id} is outside 0..{self.block_count - 1}"
            )

    # ----------------------------------------------------------- snapshots

    def snapshot(self, volume: str, name: str | None = None) -> str:
        with self._txn():
            kind, _ = self._resolve(self.meta, volume)
            if kind != "volume":
                raise SnapshotError("cannot snapshot a snapshot")
            meta = copy.deepcopy(self.meta)
            if name is None:
                name = self._next_snapshot_name(meta, volume)
            else:
                self._check_name(name, "snapshot name")
            if name in meta["snapshots"] or name in meta["volumes"]:
                raise VolumeError(f"{name!r} already exists")
            source = meta["volumes"][volume]
            meta["snapshots"][name] = {
                "source": volume,
                "blocks": copy.deepcopy(source["blocks"]),
                "created": now_iso(),
                "version": source["version"],
            }
            refs = self._derive_refs(meta, self.refs)
            self._commit(meta, refs, "snapshot")
            return name

    @staticmethod
    def _next_snapshot_name(meta, volume: str) -> str:
        index = 1
        while f"{volume}@{index}" in meta["snapshots"]:
            index += 1
        return f"{volume}@{index}"

    def clone(self, snapshot: str, new_volume: str) -> dict:
        """Create a writable volume sharing every extent with a snapshot."""
        with self._txn():
            kind, snap = self._resolve(self.meta, snapshot)
            if kind != "snapshot":
                raise SnapshotError(
                    f"{snapshot!r} is a volume; clone needs a snapshot"
                )
            self._check_name(new_volume, "clone target name")
            if new_volume in self.meta["volumes"] or new_volume in self.meta["snapshots"]:
                raise VolumeError(f"{new_volume!r} already exists")
            meta = copy.deepcopy(self.meta)
            meta["volumes"][new_volume] = {
                "blocks": copy.deepcopy(snap["blocks"]),
                "version": snap["version"],
                "created": now_iso(),
                "cloned_from": snapshot,
            }
            refs = self._derive_refs(meta, self.refs)
            self._commit(meta, refs, "clone")
            return self._view_info(new_volume)

    def _delete(self, view: str, expected: str, reason: str) -> dict:
        with self._txn():
            kind, _ = self._resolve(self.meta, view)
            if kind != expected:
                raise SnapshotError(
                    f"{view!r} is a {kind}; {reason} expects a {expected}"
                )
            if expected == "volume" and any(
                s["source"] == view for s in self.meta["snapshots"].values()
            ):
                raise SnapshotError(
                    f"{view!r} still has snapshots; delete them first"
                )
            meta = copy.deepcopy(self.meta)
            container = meta["volumes"] if kind == "volume" else meta["snapshots"]
            del container[view]
            refs = self._derive_refs(meta, self.refs)
            freed_before = self._free_bytes(refs)
            reclaimed = self._trim_free_list(meta, refs)
            freed_after = self._free_bytes(refs) + reclaimed
            before_file = self.store.size()
            self._commit(meta, refs, reason)
            return {
                "view": view,
                "kind": kind,
                "newly_free_bytes": freed_after - freed_before,
                "tail_reclaimed_bytes": reclaimed,
                "file_trimmed_bytes": max(0, before_file - self.store.size()),
            }

    @staticmethod
    def _free_bytes(refs) -> int:
        return sum(int(slot) for _, slot in refs["free"])

    def delete_snapshot(self, snapshot: str) -> dict:
        return self._delete(snapshot, "snapshot", "delete-snapshot")

    def delete_volume(self, volume: str) -> dict:
        return self._delete(volume, "volume", "delete-volume")

    # -------------------------------------------------------------- reading

    def read(self, view: str, block_id: int) -> bytes:
        with self._lock:
            self._check_alive()
            _, doc = self._resolve(self.meta, view)
            self._validate_block(block_id)
            entry = doc["blocks"].get(str(block_id))
            if entry is None:
                raise MissingBlock(f"block {block_id} was never written in {view!r}")
            return self.store.read(int(entry["o"]), int(entry["l"]))

    def read_consistent(self, view: str) -> dict:
        """Read every written block of a view under one lock: one version."""
        with self._lock:
            self._check_alive()
            _, doc = self._resolve(self.meta, view)
            return {
                int(block): self.store.read(int(entry["o"]), int(entry["l"]))
                for block, entry in doc["blocks"].items()
            }

    # -------------------------------------------------------------- compare

    def compare(self, view_a: str, view_b: str) -> dict:
        with self._lock:
            self._check_alive()
            _, doc_a = self._resolve(self.meta, view_a)
            _, doc_b = self._resolve(self.meta, view_b)
            blocks = []
            for key in sorted(set(doc_a["blocks"]) | set(doc_b["blocks"]),
                              key=int):
                blocks.append(self._compare_block(int(key), doc_a, doc_b))
            summary = {"shared": 0, "copied": 0, "changed": 0,
                       "only_a": 0, "only_b": 0}
            for item in blocks:
                summary[item["relation"]] += 1
            return {
                "a": view_a,
                "b": view_b,
                "block_size": self.block_size,
                "block_count": self.block_count,
                "blocks": blocks,
                "summary": summary,
            }

    def _compare_block(self, block: int, doc_a, doc_b) -> dict:
        entry_a = doc_a["blocks"].get(str(block))
        entry_b = doc_b["blocks"].get(str(block))
        payload_a = payload_b = None
        if entry_a is not None:
            payload_a = self.store.read(int(entry_a["o"]), int(entry_a["l"]))
        if entry_b is not None:
            payload_b = self.store.read(int(entry_b["o"]), int(entry_b["l"]))
        if entry_a is None and entry_b is None:
            relation = "empty"
        elif entry_a is None:
            relation = "only_b"
        elif entry_b is None:
            relation = "only_a"
        elif int(entry_a["o"]) == int(entry_b["o"]):
            relation = "shared"
        elif payload_a == payload_b:
            relation = "copied"
        else:
            relation = "changed"
        return {"block": block, "relation": relation,
                "a": self._side(entry_a, payload_a),
                "b": self._side(entry_b, payload_b)}

    def _side(self, entry, payload) -> dict | None:
        if entry is None:
            return None
        offset = int(entry["o"])
        return {
            "offset": offset,
            "length": int(entry["l"]),
            "refs": self.refs["refs"].get(str(offset), 0),
            "tag": content.describe(payload),
        }

    # ---------------------------------------------------------------- state

    def views(self) -> list:
        return list(self.meta["volumes"]) + list(self.meta["snapshots"])

    def volume_ids(self) -> list:
        return list(self.meta["volumes"])

    def snapshot_ids(self) -> list:
        return list(self.meta["snapshots"])

    def edges(self) -> list:
        edges = []
        for name, doc in self.meta["volumes"].items():
            if doc.get("cloned_from"):
                edges.append({"from": doc["cloned_from"], "to": name,
                              "kind": "clone"})
        for name, doc in self.meta["snapshots"].items():
            edges.append({"from": doc["source"], "to": name, "kind": "snapshot"})
        return edges

    def _view_info(self, name: str) -> dict:
        kind, doc = self._resolve(self.meta, name)
        live = sum(slot_for(int(entry["l"])) for entry in doc["blocks"].values())
        info = {
            "name": name,
            "kind": kind,
            "source": doc.get("source"),
            "cloned_from": doc.get("cloned_from"),
            "blocks": len(doc["blocks"]),
            "version": doc.get("version", 0),
            "created": doc.get("created"),
            "live_bytes": live,
            "child_clones": 0,
        }
        if kind == "snapshot":
            info["child_clones"] = sum(
                1 for v in self.meta["volumes"].values()
                if v.get("cloned_from") == name
            )
        return info

    def info(self, name: str) -> dict:
        with self._lock:
            self._check_alive()
            return self._view_info(name)

    def stats(self) -> dict:
        with self._lock:
            self._check_alive()
            alloc = {int(offset): info
                     for offset, info in self.refs["alloc"].items()}
            counts = {int(offset): count
                      for offset, count in self.refs["refs"].items()}
            live = sum(int(alloc[offset]["slot"]) for offset in counts)
            free = sum(slot for _, slot in self.refs["free"])
            return {
                "seq": self.meta["seq"],
                "generation": self.meta["generation"],
                "block_size": self.block_size,
                "block_count": self.block_count,
                "data_bytes": self.meta["data_bytes"],
                "file_bytes": self.store.size(),
                "live_bytes": live,
                "free_bytes": free,
                "free_extents": len(self.refs["free"]),
                "extents": len(alloc),
                "live_extents": len(counts),
                "shared_extents": sum(1 for c in counts.values() if c > 1),
                "max_refs": max(counts.values(), default=0),
                "views": {name: self._view_info(name) for name in self.views()},
                "edges": self.edges(),
            }

    def layout(self) -> dict:
        """Per-extent layout plus free slots, ordered by file offset."""
        with self._lock:
            self._check_alive()
            holders = {}
            for name in self.views():
                _, doc = self._resolve(self.meta, name)
                for entry in doc["blocks"].values():
                    holders.setdefault(int(entry["o"]), []).append(name)
            extents = []
            for key, info in sorted(
                self.refs["alloc"].items(), key=lambda item: int(item[0])
            ):
                offset = int(key)
                slots = holders.get(offset, [])
                extents.append({
                    "offset": offset,
                    "slot": int(info["slot"]),
                    "length": int(info["len"]),
                    "refs": len(slots),
                    "holders": sorted(set(slots)),
                    "free": offset not in holders,
                })
            return {
                "data_bytes": self.meta["data_bytes"],
                "file_bytes": self.store.size(),
                "block_size": self.block_size,
                "slot_bytes": slot_for(self.block_size),
                "extents": extents,
            }

    # ----------------------------------------------------------- compaction

    def compact(self) -> dict:
        """Rewrite only referenced extents into a fresh data generation."""
        with self._txn():
            meta = copy.deepcopy(self.meta)
            file_before = self.store.size()
            new_generation = meta["generation"] + 1
            new_store = Store(generation_path(self.root, new_generation),
                              self.fsync)
            try:
                if new_store.size() > 0:
                    new_store.truncate_to(0)
                remap = {}
                cursor = 0
                for offset in sorted(int(key) for key in self.refs["refs"]):
                    length = int(self.refs["alloc"][str(offset)]["len"])
                    payload = self.store.read(offset, length)
                    slot = slot_for(length)
                    new_store.write(cursor, payload)
                    remap[offset] = (cursor, length, slot)
                    cursor += slot
                self._crash(POINT_AFTER_DATA)

                for blocks in self._mappings(meta):
                    for entry in blocks.values():
                        moved, length, _ = remap[int(entry["o"])]
                        entry["o"], entry["l"] = moved, length
                meta["generation"] = new_generation
                meta["data_bytes"] = cursor
                previous = {
                    "alloc": {
                        str(new_offset): {"len": length, "slot": slot}
                        for new_offset, length, slot in remap.values()
                    }
                }
                refs = self._derive_refs(meta, previous)
                old_generation = self.meta["generation"]
                self._commit(
                    meta, refs, "compact",
                    new_store=new_store, old_generation=old_generation,
                )
            except BaseException:
                if new_store is not self.store:
                    new_store.close()
                raise
            return {
                "before_bytes": file_before,
                "after_bytes": self.store.size(),
                "reclaimed_bytes": max(0, file_before - self.store.size()),
                "kept_extents": len(remap),
            }

    # ------------------------------------------------------------- payloads

    def preview(self, view: str, block_id: int) -> dict:
        with self._lock:
            self._check_alive()
            payload = self.read(view, block_id)
            _, doc = self._resolve(self.meta, view)
            entry = doc["blocks"][str(block_id)]
            offset = int(entry["o"])
            return {
                "view": view,
                "block": block_id,
                "offset": offset,
                "length": int(entry["l"]),
                "refs": self.refs["refs"].get(str(offset), 0),
                "tag": content.describe(payload),
            }

    # ---------------------------------------------------------- verification

    def verify(self) -> dict:
        """Check checksums, refcount-vs-mapping agreement, and slot bounds."""
        with self._lock:
            self._check_alive()
            problems = []
            mapped = {}
            for name in self.views():
                _, doc = self._resolve(self.meta, name)
                for block, entry in doc["blocks"].items():
                    mapped.setdefault(int(entry["o"]), []).append(f"{name}:{block}")
            for offset, holders in mapped.items():
                info = self.refs["alloc"].get(str(offset))
                if info is None:
                    problems.append(f"extent {offset} has no allocation record")
                    continue
                if self.refs["refs"].get(str(offset), 0) != len(holders):
                    problems.append(
                        f"extent {offset}: refcount "
                        f"{self.refs['refs'].get(str(offset), 0)} "
                        f"!= {len(holders)} mapping(s)"
                    )
                try:
                    self.store.read(offset, int(info["len"]))
                except StoreCorruption as exc:
                    problems.append(str(exc))
            free_offsets = {offset for offset, _ in self.refs["free"]}
            for offset in mapped:
                if offset in free_offsets:
                    problems.append(f"referenced extent {offset} is in the free list")
            for offset, info in self.refs["alloc"].items():
                if int(offset) + int(info["slot"]) > self.meta["data_bytes"]:
                    problems.append(f"extent {offset} exceeds the committed size")
            gap = self._unaccounted_bytes()
            if gap:
                problems.append(f"{gap} byte(s) of committed data are unaccounted for")
            return {"ok": not problems, "problems": problems}

    def _unaccounted_bytes(self) -> int:
        covered = sum(int(info["slot"]) for info in self.refs["alloc"].values())
        return max(0, int(self.meta["data_bytes"]) - covered)
