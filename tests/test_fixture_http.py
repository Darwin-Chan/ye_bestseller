import http.client
import json
import threading
import unittest
from pathlib import Path

from bestseller_monitor.analysis_http import create_server
from bestseller_monitor.fixture import load_fixture
from bestseller_monitor.fixture_analysis import FixtureAnalysisService


FIXTURE = Path(__file__).resolve().parent.parent / ".scratch" / "tool-output" / "sku-ui-test-fixture-20261101"


class FixtureHttpTests(unittest.TestCase):
    def setUp(self):
        self.service = FixtureAnalysisService(load_fixture(FIXTURE))
        self.server = create_server(self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, value=None, *, headers=None):
        body = None
        request_headers = {}
        if value is not None:
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            request_headers.update({"Content-Type": "application/json", "Origin": self.origin})
        if headers:
            request_headers.update(headers)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            payload = response.read()
            content_type = response.getheader("Content-Type", "")
            return response.status, payload, content_type
        finally:
            connection.close()

    def json_request(self, method, path, value=None, *, headers=None):
        status, payload, content_type = self.request(method, path, value, headers=headers)
        self.assertIn("json", content_type)
        return status, json.loads(payload)

    def test_settings_start_and_snapshot_use_fixture_contract(self):
        status, settings = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(settings["test_mode"])
        self.assertFalse(settings["llm_allowed"])
        self.assertFalse(settings["production_write_allowed"])
        self.assertEqual(settings["sku_count"], 600)
        self.assertEqual(settings["default_test_date"], "2026-10-25")

        status, accepted = self.json_request(
            "POST", "/api/analysis", {"start": "2030-01-01", "end": "2030-01-31"})
        self.assertEqual(status, 200)
        self.assertEqual(accepted["state"], "ready")
        analysis_id = accepted["id"]
        status, snapshot = self.json_request("GET", f"/api/analysis?id={analysis_id}")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["start"], "2030-01-01")
        self.assertEqual(snapshot["end"], "2030-01-31")
        self.assertEqual(len(snapshot["members"]), 600)
        self.assertEqual(sum(group["confirmed"] for group in snapshot["groups"]), 305)
        self.assertEqual(set(snapshot["incomplete_candidate_sets"]),
                         {"SET-020", "SET-022", "SET-027", "SET-032", "SET-033"})

    def test_asset_route_and_path_boundaries(self):
        relative = self.service.bundle.page_snapshot["sku_records"][0]["product"]["asset_path"]
        status, payload, content_type = self.request("GET", f"/assets/{relative}")
        self.assertEqual(status, 200)
        self.assertTrue(payload)
        self.assertTrue(content_type.startswith("image/"))

        status, body = self.json_request("GET", "/assets/../fixture-manifest.json")
        self.assertEqual(status, 400)
        self.assertIn("图片", body["error"])

    def test_origin_host_and_production_write_guards(self):
        status, body = self.json_request("POST", "/api/analysis", {"start": "2026-10-01", "end": "2026-10-25"},
                                         headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("来源", body["error"])

        status, body = self.json_request("POST", "/api/analysis", {"action": "save", "id": "missing"})
        self.assertEqual(status, 403)
        self.assertIn("不会写入", body["error"])

        status, body = self.json_request("GET", "/api/settings", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("本机", body["error"])

    def test_retry_replays_model_state_without_llm_or_production_store(self):
        status, accepted = self.json_request(
            "POST", "/api/analysis", {"start": "2026-10-01", "end": "2026-10-25"})
        self.assertEqual(status, 200)
        analysis_id = accepted["id"]
        status, replay = self.json_request(
            "POST", "/api/analysis", {"action": "retry_matching", "id": analysis_id})
        self.assertEqual(status, 200)
        self.assertEqual(replay["state"], "ready")
        status, snapshot = self.json_request("GET", f"/api/analysis?id={analysis_id}")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["fixture_state"], "model-replay")
        self.assertEqual(len(snapshot["members"]), 600)
        self.assertEqual(snapshot["limitations"], ["测试模式不调用 LLM；模型 / 程序结果来自 fixture 回放"])


if __name__ == "__main__":
    unittest.main()
