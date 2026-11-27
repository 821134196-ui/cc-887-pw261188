"""Local web UI for the block-volume simulator.

Run ``python -m volsim.server`` (or ``python -m volsim.web``) and open the URL
it prints.  The server is stdlib-only and speaks JSON over HTTP; the page is a
single static file under ``web/``.
"""

import argparse
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import CRASH_POINTS, CRASH_POINT_LABELS, SimulatedCrash, VolumeError
from .manager import VolumeManager, crash_points_for

WEB_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "web",
)
INDEX_FILE = os.path.join(WEB_DIR, "index.html")
DEFAULT_ROOT = os.environ.get("VOLSIM_ROOT", "data/volsim")


class App:
    """One store + one serialized list of mutations for the HTTP layer."""

    def __init__(self, root: str, block_size: int = 64, block_count: int = 64,
                 fsync: bool = False):
        self.root = os.fspath(root)
        self.block_size = block_size
        self.block_count = block_count
        self.fsync = fsync
        self.lock = threading.Lock()
        self.manager = self._open()
        self.last_recovery = []

    def _open(self, **kwargs):
        return VolumeManager(
            self.root,
            block_size=self.block_size,
            block_count=self.block_count,
            fsync=self.fsync,
            **kwargs,
        )

    def _reopen(self):
        self.manager.close()
        self.manager = self._open()

    def close(self):
        self.manager.close()

    # -- state ----------------------------------------------------------

    def state(self) -> dict:
        with self.lock:
            stats = self.manager.stats()
            layout = self.manager.layout()
            compare_ready = len(self.manager.views()) >= 2
            return {
                "stats": stats,
                "layout": layout,
                "recovery_events": self.manager.recovery_events,
                "last_recovery": self.last_recovery,
                "crash_points": [
                    {"key": point, "label": CRASH_POINT_LABELS[point]}
                    for point in CRASH_POINTS
                ],
                "crash_operations": [
                    {
                        "key": op,
                        "points": [
                            {"key": point, "label": CRASH_POINT_LABELS[point]}
                            for point in crash_points_for(op)
                        ],
                    }
                    for op in ("write", "snapshot", "clone", "delete-snapshot",
                               "compact")
                ],
                "compare_ready": compare_ready,
            }

    def workload(self, action: str, params: dict) -> dict:
        with self.lock:
            manager = self.manager
            if action == "write":
                volume = params["volume"]
                count = int(params.get("count", 4))
                seed = params.get("seed")
                blocks = manager.overwrite_random(volume, count, seed=seed)
                return {"blocks": blocks, "volume": volume}
            if action == "snapshot":
                name = manager.snapshot(params["volume"], params.get("name") or None)
                return {"snapshot": name}
            if action == "clone":
                info = manager.clone(params["snapshot"], params["name"])
                return {"clone": info}
            if action == "delete":
                if params.get("kind") == "snapshot":
                    return manager.delete_snapshot(params["view"])
                return manager.delete_volume(params["view"])
            if action == "compact":
                return manager.compact()
            if action == "reset":
                self.manager.close()
                shutil.rmtree(self.root, ignore_errors=True)
                os.makedirs(self.root, exist_ok=True)
                self.manager = self._open()
                self.last_recovery = []
                seed_demo(self.manager)
                return {"reset": True}
            raise ValueError(f"unknown action {action!r}")

    def compare(self, a: str, b: str) -> dict:
        with self.lock:
            return self.manager.compare(a, b)

    def crash_demo(self, params: dict) -> dict:
        """Run one operation with a simulated exit, then reopen and report.

        The main handle is closed while the doomed handle runs, exactly like a
        process exit: no in-memory state survives to paper over the disk state.
        """
        with self.lock:
            op = params["op"]
            point = params["point"]
            self.manager.close()
            crashed = self._open(crash_at=point)
            outcome = {"op": op, "point": point, "raised": False}
            try:
                if op == "write":
                    crashed.write(params.get("volume", "alpha"),
                                  int(params.get("block", 0)),
                                  params.get("text") or "crash-write")
                elif op == "snapshot":
                    name = params.get("name") or self._unique_name(
                        crashed, "crash-snap"
                    )
                    outcome["name"] = name
                    crashed.snapshot(params.get("volume", "alpha"), name)
                elif op == "clone":
                    target = params.get("name") or self._unique_name(
                        crashed, "crash-clone"
                    )
                    outcome["name"] = target
                    crashed.clone(params.get("snapshot", "alpha@base"), target)
                elif op == "delete-snapshot":
                    name = params.get("name")
                    if not name or name not in crashed.snapshot_ids():
                        snaps = crashed.snapshot_ids()
                        if not snaps:
                            raise VolumeError("there is no snapshot to delete")
                        name = snaps[0]
                    outcome["name"] = name
                    crashed.delete_snapshot(name)
                elif op == "compact":
                    crashed.compact()
                else:
                    raise ValueError(f"unknown crash operation {op!r}")
            except SimulatedCrash as exc:
                outcome["raised"] = True
                outcome["message"] = str(exc)
            except VolumeError as exc:
                outcome["raised"] = False
                outcome["error"] = str(exc)
            finally:
                crashed.close()
                self.manager = self._open()
            report = self.manager.verify()
            outcome["events"] = self.manager.recovery_events
            outcome["verify"] = report
            outcome["stats"] = self.manager.stats()
            self.last_recovery = outcome
            return outcome

    @staticmethod
    def _unique_name(manager: VolumeManager, base: str) -> str:
        """A name that does not collide with any volume or snapshot."""
        taken = set(manager.views())
        index = 1
        while f"{base}-{index}" in taken:
            index += 1
        return f"{base}-{index}"


def seed_demo(manager: VolumeManager) -> None:
    """Seed the reproducible demo store used by the UI."""
    if manager.volume_ids() or manager.snapshot_ids():
        return
    manager.create_volume("alpha")
    for block in range(0, 12):
        manager.write("alpha", block, salt=f"{block * 37 + 1:04x}"[-4:])
    base = manager.snapshot("alpha", "alpha@base")
    manager.overwrite_random("alpha", 6, seed=42)
    mid = manager.snapshot("alpha", "alpha@mid")
    manager.write("alpha", 3, "edited-block-3")
    manager.write("alpha", 8, "edited-block-8")
    manager.clone(base, "beta")
    manager.write("beta", 0, "clone-edit-0")
    manager.write("beta", 11, "clone-edit-11")
    manager.overwrite_random("alpha", 4, seed=7)
    return base


class Handler(BaseHTTPRequestHandler):
    app: App = None

    def log_message(self, fmt, *args):  # quieter than the default
        if os.environ.get("VOLSIM_HTTP_LOG"):
            super().log_message(fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload):
        self._send(status, json.dumps(payload).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_FILE, "rb") as handle:
                    body = handle.read()
            except FileNotFoundError:
                self._json(500, {"error": "web/index.html is missing"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(200, self.app.state())
            return
        if path == "/api/health":
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": f"no route {path}"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._read_body()
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        try:
            if path == "/api/workload":
                result = self.app.workload(body.get("action"), body)
            elif path == "/api/compare":
                result = self.app.compare(body["a"], body["b"])
            elif path == "/api/crash":
                result = self.app.crash_demo(body)
            else:
                self._json(404, {"error": f"no route {path}"})
                return
        except (VolumeError, ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc), "error_type": type(exc).__name__})
            return
        except Exception as exc:  # pragma: no cover - defensive
            self._json(500, {"error": repr(exc)})
            return
        self._json(200, result)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("request body too large")
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"bad JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload


def make_server(app: App, host: str = "127.0.0.1", port: int = 0):
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="volsim.server",
                                     description="serve the simulator UI")
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--block-size", type=int, default=64)
    parser.add_argument("--block-count", type=int, default=64)
    parser.add_argument("--no-seed", action="store_true")
    parser.add_argument("--print-url", action="store_true")
    args = parser.parse_args(argv)

    app = App(args.root, block_size=args.block_size,
              block_count=args.block_count)
    if not args.no_seed:
        seed_demo(app.manager)
    server = make_server(app, args.host, args.port)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    if args.print_url:
        print(url, flush=True)
    else:
        print(f"volsim UI on {url}  (store: {os.path.abspath(args.root)})",
              flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
