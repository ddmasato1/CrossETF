"""HTTP路由边界回归；临时本地端口、模拟数据提供者，不启动采集线程。"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import server


class HttpRoutesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadedHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:" + str(cls.httpd.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        setting = patch.object(server.DashboardHandler, "log_message")
        setting.start()
        self.addCleanup(setting.stop)

    def request(self, path):
        try:
            response = urllib.request.urlopen(self.base + path, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, response.read()

    def test_homepage_serves_without_volume_entry(self):
        for path in ("/", "/index.html"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertIn("text/html", headers["Content-Type"])
                self.assertNotIn('href="/volume"', body.decode())

    def test_removed_a_share_volume_routes_return_404(self):
        removed_paths = (
            "/volume",
            "/volume/",
            "/a-share-volume.html",
            "/volume?view=daily",
            "/api/a-share-volume",
            "/api/a-share-volume/",
            "/api/a-share-volume?date=2026-11-06",
            "/api/a-share-volume/daily",
            "/api/a-share-volume/daily/",
            "/api/a-share-volume/dates",
            "/api/a-share-volume/dates/",
        )
        for path in removed_paths:
            with self.subTest(path=path):
                status, _, _ = self.request(path)
                self.assertEqual(status, 404)

    def test_history_reading_and_response_stay_separate(self):
        archive = {"2026-11-06": {"date": "2026-11-06", "etfs": []}}
        with patch.object(server, "read_history", return_value=archive) as history:
            status, headers, body = self.request("/api/history?days=30")
        history.assert_called_once_with(30)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"code": 200, "version": server.APP_VERSION,
                                         "total_days": 1, "data": archive})
        self.assertIn("no-store", headers["Cache-Control"])

    def test_history_download_preserves_original_bytes_and_missing_status(self):
        raw = b'{\n "2026-11-06": {}\n}\n'
        with patch.object(server, "read_history_bytes", return_value=raw):
            status, headers, body = self.request("/api/history/download")
        self.assertEqual((status, body), (200, raw))
        self.assertIn("attachment", headers["Content-Disposition"])
        with patch.object(server, "read_history_bytes", side_effect=FileNotFoundError):
            status, _, _ = self.request("/api/history/download")
        self.assertEqual(status, 404)

    def test_health_and_existing_quotes_are_independent(self):
        with patch.object(server, "get_market_data", return_value={"version": server.APP_VERSION, "etfs": []}):
            status, _, body = self.request("/api/quotes")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["version"], server.APP_VERSION)
        status, _, body = self.request("/health")
        self.assertEqual((status, json.loads(body)), (200, {"status": "ok"}))

    def test_signal_and_symbol_endpoints(self):
        fg_payload = {"code": 200, "status": "fresh", "data": {"score": 45.0}}
        val_payload = {"code": 200, "data": {"pe_percentile": 38.8, "stale": False}}
        dca_payload = {"code": 200, "action": "normal", "amount": 1.0}
        reg_payload = {
            "status": "online_fresh", "status_desc": "在线最新",
            "cached_date": "2026-11-06", "updated_at": "15:00:00",
            "last_log": "标的池刷新完成",
            "broad_etfs": [{"code": "513100"}], "sector_etfs": [], "sp500_etfs": [{"code": "513500"}],
        }
        with patch.object(server, "get_fear_greed_data", return_value=(200, fg_payload)), \
             patch.object(server, "get_valuation_data", return_value=(200, val_payload)), \
             patch.object(server, "get_nasdaq_dca_data", return_value=dca_payload), \
             patch.object(server, "refresh_symbols", return_value=reg_payload):
            status, headers, body = self.request("/api/fear-greed")
            self.assertEqual((status, json.loads(body)), (200, fg_payload))
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
            self.assertIn("no-store", headers["Cache-Control"])

            status, headers, body = self.request("/api/nasdaq-valuation/")
            self.assertEqual((status, json.loads(body)), (200, val_payload))
            self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
            self.assertEqual(headers["Cache-Control"], "no-store")

            status, headers, body = self.request("/api/nasdaq-dca")
            self.assertEqual((status, json.loads(body)), (200, dca_payload))
            self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
            self.assertEqual(headers["Cache-Control"], "no-store")

            status, headers, body = self.request("/api/refresh-symbols")
            parsed = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual((parsed["broad_count"], parsed["sector_count"], parsed["sp500_count"]), (1, 0, 1))
            self.assertIsNone(headers.get("Cache-Control"))

    def test_favicon_and_missing_static_routes(self):
        for path, expected_type in (("/favicon.ico", "image/png"), ("/favicon.svg", "image/svg+xml")):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], expected_type)
                self.assertEqual(headers["Cache-Control"], "public, max-age=86400")
                self.assertGreater(len(body), 0)

        for path in ("/nonexistent-static-file.txt", "/../server.py"):
            with self.subTest(path=path):
                status, _, _ = self.request(path)
                self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
