"""Exercise real dispatch with temporary history and generated query strings."""
import json
import os
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import patch

import server
from app.core import storage
from app.market import history
from tests.benchmark import local


class HttpProperties(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "history.json"
        self.enterContext(patch.object(history, "HISTORY_FILE", self.path))
        self.enterContext(patch.object(server, "_history_response", (None, None, None)))
        self.enterContext(patch.object(server, "_quotes_response", (None, None)))

    def test_query_order_and_cache_isolation(self):
        rows = {f"2026-10-{i}": {"day": i} for i in range(10, 20)}
        storage.write_json(self.path, rows)
        for days, slash, count, suffix in product(("", "0", "-2", "1", "5", "40", "bad"),
                                                  ("", "/"), (False, True), ("", "&t=42", "&t=a%26b")):
            url = f"/api/history{slash}?days={days}{suffix}" + ("&view=count" if count else "")
            response = json.loads(local(url))
            limit = int(days) if days in ("1", "5") else len(rows)
            self.assertEqual(response["total_days"], limit)
            if count:
                self.assertNotIn("data", response)
            else:
                self.assertEqual(list(response["data"]), list(rows)[::-1][:limit])
        with patch.object(server, "get_market_data") as get:
            for i in range(10):
                get.return_value = {"id": i}
                for suffix in ("", "?t=123", "?a=1&t=2", "?t=%2F", "?t="):
                    self.assertEqual(json.loads(local("/api/quotes" + suffix)), {"id": i})
                    self.assertEqual(json.loads(local("/health" + suffix)), {"status": "ok"})

    def test_replacement_removal_corruption_and_recovery(self):
        for value in range(5):
            data = {"2026-11-05": {"value": value}}
            storage.write_json(self.path, data)
            os.utime(self.path, (100, 100))
            with patch.object(server, "read_history", wraps=history.read_history) as read:
                self.assertEqual(json.loads(local("/api/history?view=count"))["total_days"], 1)
                self.assertEqual(json.loads(local("/api/history"))["data"], data)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(local("/api/history/download"), self.path.read_bytes())
        self.path.unlink()
        self.assertEqual(json.loads(local("/api/history"))["data"], {})
        with patch("builtins.print"):
            for raw in (b"", b"{", b"[]", b"null", b'{"unfinished":', b"\xff"):
                self.path.write_bytes(raw)
                history.record_daily_history({"sector_etfs": [{"trade_time": "20261106150000", "price": 1}]})
                self.assertEqual(self.path.read_bytes(), raw)
                self.assertEqual(json.loads(local("/api/history"))["total_days"], 0)
            self.path.unlink()
            for i, group in enumerate(("nasdaq100_etfs", "sector_etfs", "sp500_etfs"), 1):
                for flag in (True, False):
                    history.record_daily_history({group: [{"trade_time": f"2026110{i + 1}150000",
                                                           "is_suspended": flag, "price": 1 + flag}]})
                body = json.loads(local("/api/history"))
                self.assertEqual(body["total_days"], i)
                latest = next(iter(body["data"].values()))["etfs"][0]
                self.assertEqual(latest["close"], 2)
                self.assertNotIn("is_suspended", latest)

    def test_close_requires_consensus_independent_of_order(self):
        good = {"price": 1, "trade_time": "20261106150000"}
        bad = ("", None, "junk", "20261106", "20261106145959", "20261106156000", "20261106150060",
               "20261105150100", "20261107160000", "20261340159000", "20260229150000")
        with patch("builtins.print"):
            for price in (None, 0, -1, float("nan"), float("inf")):
                history.record_daily_history({"sector_etfs": [{**good, "price": price}]})
                self.assertFalse(self.path.exists())
            for stamp, reverse in product(bad, (False, True)):
                rows = [good, {**good, "trade_time": stamp}]
                history.record_daily_history({"nasdaq100_etfs": rows[::-1] if reverse else rows})
                self.assertFalse(self.path.exists(), (stamp, reverse))
            for reverse in (False, True):
                rows = [good, {**good, "trade_time": "202611061502"}, {"price": None}]
                history.record_daily_history({"sector_etfs": rows[::-1] if reverse else rows})
                self.assertTrue(history.has_archived_date("2026-11-06"))
                self.assertEqual(len(history.read_history()["2026-11-06"]["etfs"]), 3)
                self.path.unlink()
                self.assertFalse(history.has_archived_date("2026-11-06"))
