"""Check classification, history normalization and the finite DCA control state."""
import json
import unittest
from datetime import date, datetime, timedelta
from itertools import product
from unittest.mock import patch

from app.signals import nasdaq as n


class SignalProperties(unittest.TestCase):
    def test_sentiment_round_trip_and_window(self):
        dates = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(40)]
        for length, threshold, offset in product((1, 29, 30, 31, 40), (0, 25, 45, 55, 75, 100),
                                                 (-.1, -.01, 0, .01, .1)):
            score = threshold + offset
            if not 0 <= score <= 100:
                continue
            raw = {"dates": dates[:length][::-1], "values": [score] + [0] * (length - 1)}
            payload = n.normalize_fear_greed_payload(raw)
            self.assertTrue(n._valid_cached_fear_greed(json.loads(json.dumps(payload))), score)
            self.assertEqual([p["date"] for p in payload["history"]], dates[:length][-30:])
            self.assertEqual(payload["score"], payload["history"][-1]["value"])

    def test_decision_partition_and_confirmation(self):
        # Exact boundaries plus one representative of each open interval.
        def points(bounds):
            return sorted(set(bounds) | {(a+b)/2 for a, b in zip(bounds, bounds[1:])})

        inputs = list(product(points([0, 15, 30, 40, 80, 85, 100]), points([0, 25, 45, 65, 75, 100])))
        now = datetime(2026, 11, 3, 16, tzinfo=n.DCA_TIMEZONE)
        valuation = {"valid": True, "data_date": "2026-11-03"}
        emotion = {"valid": True, "as_of": now.isoformat()}
        def source(data):
            return lambda epoch: (200, {"data": data})

        with patch.object(n, "get_valuation_data", source(valuation)), \
                patch.object(n, "get_fear_greed_data", source(emotion)), \
                patch.object(n, "_save_dca_state", lambda state: None), patch.object(n, "dca_state", None):
            for action, confirmed in [("normal", False), *((a, True) for a in n.DCA_ACTIONS)]:
                targets = {}
                for pe, score in inputs:
                    target = n._dca_target_action(action, pe, score)
                    self.assertIn(target, n.DCA_ACTIONS)
                    self.assertNotEqual({action, target}, {"stop", "increase"})
                    targets[target] = pe, score
                candidates = [("", 0)] + [(t, k) for t in targets if not confirmed or t != action for k in (1, 2)]
                for (candidate, count), (target, (pe, score)), gap, valid in product(
                        candidates, targets.items(), (False, True), (False, True)):
                    n.dca_state = dict(n._empty_dca_state(), action=action, confirmed=confirmed,
                                       candidate_action=candidate, candidate_count=count,
                                       last_evaluation_date="2026-10-30" if gap else "2026-11-02")
                    valuation.update(pe_percentile=pe, valid=valid)
                    emotion.update(score=score)
                    state = n.get_nasdaq_dca_data(now.timestamp())["data"]
                    run = 0 if not valid or (confirmed and target == action) else (
                        count + 1 if not gap and target == candidate else 1)
                    self.assertEqual(state["action"], target if run == 3 else action)
                    self.assertEqual(state["confirmed"], confirmed or run == 3)
                    self.assertEqual(state["candidate_count"], run % 3)
                    self.assertEqual(state["candidate_action"], target if run % 3 else "")
                    self.assertEqual(n.get_nasdaq_dca_data(now.timestamp())["data"], state)

    def test_sentiment_cache_timestamps_and_retry_boundaries(self):
        raw = {"dates": ["2026-11-02"], "values": [0], "asOf": "2026-11-02T00:00:00Z"}
        start = 1_793_600_000
        for age, retry in product((1, 3599, 3600, 3601), (1, 599, 600, 601)):
            with patch.dict(n.fear_greed_cache), patch.object(n, "load_fear_greed_cache", return_value=None), \
                    patch.object(n, "save_fear_greed_cache"), patch("builtins.print"), \
                    patch.object(n, "fetch_fear_greed_upstream", return_value=raw) as upstream:
                n.reset_fear_greed_runtime_cache()
                first = n.get_fear_greed_data(start)[1]["data"]
                upstream.side_effect = OSError()
                result = n.get_fear_greed_data(start + age)[1]["data"]
                self.assertEqual(result["stale"], age >= 3600)
                self.assertEqual(upstream.call_count, 1 + (age >= 3600))
                latest = n.get_fear_greed_data(start + age + retry)[1]["data"]
                self.assertEqual(latest["as_of"], raw["asOf"])
                self.assertEqual(latest["last_success_at"], first["last_success_at"])
                self.assertEqual(latest["score"], 0)
                self.assertEqual(upstream.call_count, 1 + (age + retry >= 3600) + (age >= 3600 and retry >= 600))
