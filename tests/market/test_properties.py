"""Finite products over the real quote parsers, aggregator and refresh lock."""
import json
import threading
import unittest
from itertools import product
from unittest.mock import patch

from app.market import quotes as q
from tests.acceptance.test_review_criteria import _build_tc_quote, _run_market_payload

ITEMS = q.DEFAULT_BROAD_ETFS + q.DEFAULT_SECTOR_ETFS + q.DEFAULT_SP500_ETFS
BAD = ("", "--", "NaN", "inf", "-inf", "1e309")


def fields(**values):
    row = [""] * 82
    for k, v in values.items():
        row[int(k)] = v
    return row


class QuoteProperties(unittest.TestCase):
    def test_premium_precedence_and_field_isolation(self):
        for price, io, nav, official, flag in product(
                ("2", "0", "-1", *BAD), ("1.6", "0", *BAD), ("1", "-1", *BAD),
                ("0", "-3", "9", *BAD), ("", " S ", "s")):
            row = fields(**{"3": price, "78": io, "81": nav, "77": official, "40": flag})
            item = q._parse_etf(ITEMS[0], row)
            if price != "2":
                expected = "missing_quote", None
            elif io == "1.6":
                expected = "official_iopv", 25 if official in BAD else float(official)
            elif nav == "1":
                expected = "nav_fallback", 100
            else:
                expected = "missing_nav", None
            self.assertEqual((item["val_status"], item["est_premium"]), expected, row)
            self.assertEqual(item["is_suspended"], bool(flag))
        for pos, value in product((5, 31, 32, 33, 34, 36, 37, 62, 81), BAD):
            row = fields(**{"3": "1", "78": "2", "77": "5", str(pos): value})
            self.assertEqual(q._parse_etf(ITEMS[0], row)["est_premium"], 5, (pos, value))

    def test_stable_order_and_valid_statistics(self):
        for values in product((None, -1, 0, 1), repeat=5):
            items = ITEMS[:len(values)]
            rows = {x["code"]: fields(**{"3": "2", "78": "1", "77": str(v)})
                    for x, v in zip(items, values) if v is not None}
            result, avg, lo, hi = q._group(items, rows)
            valid = [i for target in (-1, 0, 1) for i, v in enumerate(values) if v == target]
            order = valid + [i for i, v in enumerate(values) if v is None]
            self.assertEqual([r["code"] for r in result], [items[i]["code"] for i in order])
            self.assertEqual(avg, round(sum(values[i] for i in valid) / len(valid), 2) if valid else None)
            self.assertEqual(lo, result[0] if valid else None)
            self.assertEqual(hi, result[len(valid)-1] if valid else None)

    def test_macro_baselines_and_noninterference(self):
        lines = [_build_tc_quote(x["symbol"], "2", "1", "3") for x in ITEMS]
        reference = _run_market_payload(ITEMS, lines)["nasdaq100_etfs"]
        for nq, es, fx in product(("1", "", "0", "-1", "nan", "inf", "--"), repeat=3):
            raw = (f'var hq_str_hf_NQ="2,,,,,,t,{nq},x";var hq_str_hf_ES="3,,,,,,t,{es},x";'
                   f'var hq_str_fx_susdcnh="t,4,,{fx}";var hq_str_gb_$ndx="NDX,{nq},{es}";'
                   f'var hq_str_globalbd_us10yt="T,4,,,,,,{es},{fx}";')
            macro = q._parse_macro(raw)
            self.assertEqual(macro["scale_factor"], 8 if nq == fx == "1" else None)
            self.assertEqual(macro["sp500_scale_factor"], 12 if es == fx == "1" else None)
            json.dumps(macro, allow_nan=False)
            if nq == es or fx == nq:
                self.assertEqual(_run_market_payload(ITEMS, lines, sina_raw=raw)["nasdaq100_etfs"], reference)

    def test_fees_match_online_offline_and_categories(self):
        expected = {"1.00%": "159941 513110 159513 159509", "0.80%": "159632 513300 513100 513500",
                    "0.75%": "159612 159655 513650", "0.65%": "513390 159659 159660 513290",
                    "0.60%": "513870 159696 159501"}
        self.assertEqual({code: fee for fee, codes in expected.items() for code in codes.split()}, q.ETF_TOTAL_FEES)
        for x in ITEMS:
            self.assertEqual(x["symbol"], ("sh" if x["code"].startswith("513") else "sz") + x["code"])
        raw = ",".join(f'["{x["code"]}","","{x["name"]}","ETF","x"]' for x in ITEMS)
        with patch.object(q, "symbols_registry", {}), patch.object(q, "fetch_url", return_value=raw), \
                patch.object(q, "write_json"), patch("builtins.print"):
            registry = q.discover_etfs_online(force=True)
        for key, items in (("broad_etfs", q.DEFAULT_BROAD_ETFS), ("sector_etfs", q.DEFAULT_SECTOR_ETFS),
                           ("sp500_etfs", q.DEFAULT_SP500_ETFS)):
            self.assertEqual([(x["code"], x["index_name"], x["fee"]) for x in registry[key]],
                             [(x["code"], x["index_name"], x["fee"]) for x in items])

    def test_overlap_and_ttl_at_refresh_completion(self):
        for elapsed, age in product((0, 5, 30), (0, 2.99, 3, 4)):
            barrier = threading.Barrier(2, timeout=2)
            now = [100]
            def fetch(url, **kwargs):
                if barrier.wait() == 0:
                    now[0] += elapsed
                return ""
            with patch.object(q, "cache_data", {"timestamp": 0, "payload": None}), \
                    patch.object(q, "discover_etfs_online", return_value=q.symbols_registry), \
                    patch.object(q, "record_daily_history"), patch.object(q.time, "time", lambda: now[0]), \
                    patch.object(q, "fetch_url", fetch):
                first = q.get_market_data()
                now[0] += age
                self.assertEqual(q.get_market_data() is first, age < 3)
                self.assertIsNot(q.get_market_data(force=True), first)

    def test_one_refresh_per_burst_even_after_errors(self):
        from concurrent.futures import ThreadPoolExecutor
        for workers, failing in product((1, 2, 6, 12), ("gtimg", "sinajs")):
            ready = threading.Barrier(workers, timeout=3)
            def request():
                ready.wait()
                return q.get_market_data()

            def fail(url, **kwargs):
                if failing in url:
                    raise RuntimeError(failing)
                return ""

            with patch.object(q, "cache_data", {"timestamp": 0, "payload": None}), \
                    patch.object(q, "discover_etfs_online", return_value=q.symbols_registry), \
                    patch.object(q, "record_daily_history") as archive:
                with patch.object(q, "fetch_url", fail), self.assertRaises(RuntimeError):
                    q.get_market_data()
                self.assertFalse(q.market_data_lock.locked())
                with patch.object(q, "fetch_url", return_value="") as fetch, ThreadPoolExecutor(workers) as pool:
                    calls = [pool.submit(request) for _ in range(workers)]
                    results = [call.result(timeout=5) for call in calls]
                self.assertTrue(all(x is results[0] for x in results))
                self.assertEqual(fetch.call_count, 2)
                archive.assert_called_once()
