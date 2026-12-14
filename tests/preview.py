"""Loopback UI fixture for browser checks. Never start collectors or request market data."""
from app.market import history, quotes
from tests.acceptance.test_review_criteria import _build_tc_quote, _run_market_payload
import server


if __name__ == "__main__":
    groups = quotes.DEFAULT_BROAD_ETFS, quotes.DEFAULT_SECTOR_ETFS, quotes.DEFAULT_SP500_ETFS
    lines = [_build_tc_quote(x["symbol"], "2", "1.5", str(i), suspended="S" if not i else "")
             for group in groups for i, x in enumerate(group)]
    payload = _run_market_payload(groups[0], lines, sector_items=groups[1], sp500_items=groups[2])
    history.HISTORY_FILE = "data/history_daily.json.example"
    server.get_market_data = lambda: payload
    server.refresh_symbols = lambda: quotes.symbols_registry
    server.get_fear_greed_data = lambda: (200, {"code": 200, "data": {
        "valid": True, "score": 50, "rating": "neutral", "rating_label": "中性",
        "as_of": "2026-11-09", "last_success_at": "2026-11-10",
        "history": [{"date": "2026-11-09", "value": 50}]}})
    server.get_valuation_data = lambda: (200, {"code": 200, "data": {"valid": True, "pe_percentile": 20}})
    server.get_nasdaq_dca_data = lambda: {"code": 200, "data": {"action": "normal", "valid": True}}
    with server.ThreadedHTTPServer(("127.0.0.1", 0), server.DashboardHandler) as httpd:
        print(f"http://127.0.0.1:{httpd.server_port}", flush=True)
        httpd.serve_forever()
