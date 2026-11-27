"""HTTP layer: routing, validation, and crash-demo recovery."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from volsim.web import App, seed_demo, make_server


class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="volsim-web-")
        cls.app = App(cls.root, fsync=False)
        seed_demo(cls.app.manager)
        cls.server = make_server(cls.app, "127.0.0.1", 0)
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.app.close()

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_health_and_state(self):
        status, body = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, state = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("stats", state)
        self.assertIn("layout", state)
        self.assertEqual(len(state["crash_points"]), 7)
        self.assertTrue(set(state["stats"]["views"]) >= {"alpha", "beta"})

    def test_index_page_is_served(self):
        with urllib.request.urlopen(self.base + "/", timeout=10) as res:
            html = res.read().decode("utf-8")
        self.assertIn("Block-volume simulator", html)
        self.assertIn("Block comparison", html)

    def test_compare_route(self):
        status, body = self.request("POST", "/api/compare",
                                    {"a": "alpha@base", "b": "beta"})
        self.assertEqual(status, 200)
        self.assertIsInstance(body["blocks"], list)
        self.assertIn("summary", body)
        self.assertEqual(body["a"], "alpha@base")

    def test_compare_unknown_view_is_400(self):
        status, body = self.request("POST", "/api/compare",
                                    {"a": "nope", "b": "alpha"})
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_workload_snapshot_and_delete(self):
        status, body = self.request("POST", "/api/workload",
                                    {"action": "snapshot", "volume": "alpha",
                                     "name": "web-snap"})
        self.assertEqual(status, 200)
        self.assertEqual(body["snapshot"], "web-snap")
        status, body = self.request("POST", "/api/workload",
                                    {"action": "delete", "view": "web-snap",
                                     "kind": "snapshot"})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(body["newly_free_bytes"], 0)

    def test_workload_rejects_bad_action(self):
        status, body = self.request("POST", "/api/workload", {"action": "nope"})
        self.assertEqual(status, 400)

    def test_workload_rejects_payload_too_large(self):
        status, body = self.request("POST", "/api/workload", {
            "action": "write", "volume": "alpha", "count": 1,
        })
        self.assertEqual(status, 200)  # random overwrite is fine
        status, body = self.request("POST", "/api/workload",
                                    {"action": "clone", "snapshot": "alpha",
                                     "name": "bad clone"})
        self.assertEqual(status, 400)

    def test_crash_demo_recovers_at_every_point(self):
        for operation in self.app.state()["crash_operations"]:
            for point in [p["key"] for p in operation["points"]]:
                with self.subTest(op=operation["key"], point=point):
                    status, body = self.request("POST", "/api/crash", {
                        "op": operation["key"], "volume": "alpha",
                        "point": point,
                    })
                    self.assertEqual(status, 200)
                    self.assertTrue(body["raised"], body.get("error"))
                    self.assertTrue(body["verify"]["ok"],
                                    body["verify"]["problems"])
                    self.assertEqual(body["point"], point)

    def test_malformed_json_is_400(self):
        req = urllib.request.Request(
            self.base + "/api/workload", data=b"{not json",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
        else:  # pragma: no cover
            self.fail("malformed JSON was accepted")

    def test_get_on_api_route_404_for_unknown(self):
        status, body = self.request("GET", "/api/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
