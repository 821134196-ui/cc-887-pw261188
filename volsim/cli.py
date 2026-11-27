"""Command-line interface: ``python -m volsim <command> [options]``."""

import argparse
import json
import os
import random
import sys

from . import CRASH_POINTS, CRASH_POINT_LABELS, VolumeManager, VolumeError
from .content import describe

DEFAULT_ROOT = os.environ.get("VOLSIM_ROOT", "data/volsim")


def _manager(args, **kwargs):
    return VolumeManager(
        args.root,
        block_size=args.block_size,
        block_count=args.block_count,
        fsync=not args.no_fsync,
        **kwargs,
    )


def _print(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_init(args):
    manager = _manager(args)
    try:
        _print(manager.stats())
    finally:
        manager.close()


def cmd_create(args):
    manager = _manager(args)
    try:
        _print(manager.create_volume(args.name))
    finally:
        manager.close()


def cmd_write(args):
    manager = _manager(args)
    try:
        result = manager.write(args.volume, args.block, args.text)
        _print(result)
    finally:
        manager.close()


def cmd_randwrite(args):
    manager = _manager(args)
    try:
        seed = args.seed if args.seed is not None else random.randrange(1 << 30)
        written = manager.overwrite_random(args.volume, args.count, seed=seed)
        _print({"seed": seed, "blocks": written})
    finally:
        manager.close()


def cmd_read(args):
    manager = _manager(args)
    try:
        payload = manager.read(args.view, args.block)
        print(describe(payload))
    finally:
        manager.close()


def cmd_snapshot(args):
    manager = _manager(args)
    try:
        print(manager.snapshot(args.volume, args.name))
    finally:
        manager.close()


def cmd_clone(args):
    manager = _manager(args)
    try:
        _print(manager.clone(args.snapshot, args.name))
    finally:
        manager.close()


def cmd_delete(args):
    manager = _manager(args)
    try:
        if args.snapshot:
            _print(manager.delete_snapshot(args.name))
        else:
            _print(manager.delete_volume(args.name))
    finally:
        manager.close()


def cmd_compare(args):
    manager = _manager(args)
    try:
        _print(manager.compare(args.a, args.b))
    finally:
        manager.close()


def cmd_stats(args):
    manager = _manager(args)
    try:
        _print(manager.stats())
    finally:
        manager.close()


def cmd_layout(args):
    manager = _manager(args)
    try:
        _print(manager.layout())
    finally:
        manager.close()


def cmd_verify(args):
    manager = _manager(args)
    try:
        report = manager.verify()
        _print(report)
        if not report["ok"]:
            sys.exit(1)
    finally:
        manager.close()


def cmd_compact(args):
    manager = _manager(args)
    try:
        _print(manager.compact())
    finally:
        manager.close()


def cmd_recover(args):
    manager = _manager(args, crash_at=args.crash_at)
    try:
        _print({
            "recovery_events": manager.recovery_events,
            "stats": manager.stats(),
        })
    finally:
        manager.close()


def cmd_demo(args):
    """Seed a small reproducible store for the web UI."""
    manager = _manager(args)
    try:
        if manager.views():
            print("store already has views; use --reset to start over", file=sys.stderr)
            _print(manager.stats())
            return
        manager.create_volume("alpha")
        for block in range(0, 12):
            manager.write("alpha", block, salt=f"{block:04x}"[:4])
        base = manager.snapshot("alpha", "alpha@base")
        manager.overwrite_random("alpha", 6, seed=42)
        mid = manager.snapshot("alpha", "alpha@mid")
        manager.write("alpha", 3, "edited-block-3")
        manager.write("alpha", 8, "edited-block-8")
        manager.clone(base, "beta")
        manager.write("beta", 0, "clone-edit-0")
        manager.write("beta", 11, "clone-edit-11")
        manager.overwrite_random("alpha", 4, seed=7)
        _print({
            "views": manager.views(),
            "snapshots": [base, mid],
            "stats": manager.stats(),
        })
    finally:
        manager.close()


def cmd_crash(args):
    """Run one operation and die at a named durability point."""
    manager = _manager(args, crash_at=args.point)
    try:
        if args.op == "write":
            manager.write(args.volume, args.block, args.text)
        elif args.op == "snapshot":
            manager.snapshot(args.volume, args.name)
        elif args.op == "clone":
            manager.clone(args.snapshot, args.name)
        elif args.op == "delete-snapshot":
            manager.delete_snapshot(args.name)
        elif args.op == "compact":
            manager.compact()
        else:  # pragma: no cover
            raise SystemExit(f"unknown operation {args.op}")
    except VolumeError as exc:
        print(f"crashed: {exc}", file=sys.stderr)
        sys.exit(2)
    finally:
        manager.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="volsim", description=__doc__)
    parser.add_argument("--root", default=DEFAULT_ROOT,
                        help=f"store directory (default: {DEFAULT_ROOT})")
    parser.add_argument("--block-size", type=int, default=64)
    parser.add_argument("--block-count", type=int, default=64)
    parser.add_argument("--no-fsync", action="store_true",
                        help="skip fsync (faster, less durable)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, handler, help_text):
        sub_parser = sub.add_parser(name, help=help_text)
        sub_parser.set_defaults(handler=handler)
        return sub_parser

    add("init", cmd_init, "create or inspect the store")
    p = add("create", cmd_create, "create a volume")
    p.add_argument("name")
    p = add("write", cmd_write, "write one block")
    p.add_argument("volume")
    p.add_argument("block", type=int)
    p.add_argument("text", nargs="?", default=None,
                   help="text payload; omitted means a generated tag")
    p = add("randwrite", cmd_randwrite, "overwrite random blocks")
    p.add_argument("volume")
    p.add_argument("--count", type=int, default=8)
    p.add_argument("--seed", type=int)
    p = add("read", cmd_read, "read one block")
    p.add_argument("view")
    p.add_argument("block", type=int)
    p = add("snapshot", cmd_snapshot, "snapshot a volume")
    p.add_argument("volume")
    p.add_argument("name", nargs="?")
    p = add("clone", cmd_clone, "clone a snapshot into a new volume")
    p.add_argument("snapshot")
    p.add_argument("name")
    p = add("delete", cmd_delete, "delete a snapshot or volume")
    p.add_argument("name")
    p.add_argument("--snapshot", action="store_true",
                   help="delete a snapshot instead of a volume")
    p = add("compare", cmd_compare, "compare two views block by block")
    p.add_argument("a")
    p.add_argument("b")
    add("stats", cmd_stats, "store statistics")
    add("layout", cmd_layout, "per-extent layout")
    add("verify", cmd_verify, "check checksums and refcounts")
    add("compact", cmd_compact, "rewrite live extents into a new generation")
    add("demo", cmd_demo, "seed a reproducible demo store")
    p = add("recover", cmd_recover, "open the store and report recovery actions")
    p.add_argument("--crash-at", choices=CRASH_POINTS)
    p = add("crash", cmd_crash, "perform one operation, crashing at a set point")
    p.add_argument("op", choices=["write", "snapshot", "clone",
                                  "delete-snapshot", "compact"])
    p.add_argument("--point", required=True, choices=CRASH_POINTS,
                   help="; ".join(
                       f"{p}: {CRASH_POINT_LABELS[p]}" for p in CRASH_POINTS
                   ))
    p.add_argument("--volume", default="alpha")
    p.add_argument("--block", type=int, default=0)
    p.add_argument("--text", default="crash-write")
    p.add_argument("--snapshot", default="alpha@base")
    p.add_argument("--name", default="new-view")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except VolumeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
