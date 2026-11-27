# volsim — a crash-safe copy-on-write block-volume simulator

A small block-volume simulator written in pure Python (stdlib only) with a
single-page web UI. Volumes are made of append-only, checksummed extents; a
snapshot or clone is just a second mapping table pointing at the same extents,
so nothing is copied until a block is overwritten (copy-on-write).

The two properties the design is built around:

1. **A process that exits between the mapping-table write and the refcount
   write never loses a reference.** Reference counts are never patched
   incrementally — they are *derived* from the mapping tables on every open.
   The commit is journal-first: `journal.json` holds the complete post-state of
   both metadata documents, and reopening rolls it forward. Whatever point the
   process dies at, the reopened store is exactly the pre-state or the
   post-state, and every extent that is still referenced still resolves.
2. **A read returns a whole version, never a torn mix.** Reads resolve the
   mapping table once, then verify each extent's blake2b checksum. A block
   overwrite lands in new extents and only becomes visible when the mapping
   table is swapped, so a reader sees all of the old version or all of the new.

## Layout on disk

```
<root>/
  meta.json        mapping tables for every view + generation + committed size
  refs.json        refcounts, allocation state, free list
  journal.json     present only mid-transaction: post-state of both documents
  data-<n>.bin     append-only generation file of immutable extents
```

Extents are 16-byte-header + payload + padding, aligned to 16 bytes with a
64-byte floor. `verify` checks checksums, that refcounts equal the number of
mappings (accounting for clones), that the free list covers no live extent and
stays in bounds, and that no committed byte is unaccounted for.

All commands print JSON to stdout.

## Quick start

```bash
# Seed a reproducible demo store and look around
python3 -m volsim --root /tmp/demo demo
python3 -m volsim --root /tmp/demo stats
python3 -m volsim --root /tmp/demo layout

# Snapshot, overwrite random blocks, compare, clone, delete
python3 -m volsim --root /tmp/demo snapshot alpha alpha@demo
python3 -m volsim --root /tmp/demo randwrite alpha --count 5
python3 -m volsim --root /tmp/demo compare alpha alpha@demo
python3 -m volsim --root /tmp/demo clone alpha@demo gamma
python3 -m volsim --root /tmp/demo delete --snapshot alpha@demo

# Reclaim space left behind by a deleted snapshot
python3 -m volsim --root /tmp/demo compact
python3 -m volsim --root /tmp/demo verify
```

Crash testing from the CLI — run one operation and kill the process at a named
point, then reopen:

```bash
python3 -m volsim --root /tmp/demo crash write --point after-meta
python3 -m volsim --root /tmp/demo recover
```

Reachable points: `after-data`, `after-journal`, `after-meta`, `after-refs`,
`before-journal-clear`, `after-journal-clear`, `after-cleanup`.

## Web UI

```bash
python3 -m volsim.web --root /tmp/demo --port 8793 --print-url
```

The page has three visual pieces:

- **Store space** — every allocated slot laid out by file offset, shaded by the
  number of views that reference it, with free (reusable) slots drawn as
  hatched gaps and the committed file end marked. Deleting a snapshot visibly
  opens holes; **Compact** rewrites live extents into a fresh generation and
  closes them (the file itself shrinks). A table view lists every extent.
- **Block comparison** — pick any two views and see per-block relations
  (same extent, changed, copied, only in one side, empty), with a detail panel
  showing both payloads and the extents behind them, plus refcounts.
- **Crash lab** — choose an operation and an exit point, run it, and watch the
  store reopen: the timeline shows which commit steps had landed and recovery
  reports whether the journal was rolled forward and whether every reference
  survived.

Controls for overwriting random blocks, snapshotting, cloning, deleting, and
compacting sit below; the header has a light/dark/system theme switch.

The UI is a single static `web/index.html` served by `volsim.web`; all data
comes from `/api/state`, `/api/compare`, `/api/workload`, and `/api/crash`.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

44 tests cover the engine, snapshots/clones/deletes, the journal and every
crash point (each asserting the recovered state is exactly the pre- or
post-state), concurrency, and the HTTP layer including a crash demo at every
reachable point.
