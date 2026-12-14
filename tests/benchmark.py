"""Offline timings. Run python3 -m tests.benchmark [--http] from the project root."""
import io
import json
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import server
from app.market import history, quotes


class Handler(server.DashboardHandler):
    def __init__(self, path):
        self.path, self.wfile = path, io.BytesIO()

    def send_response(self, *args):
        pass

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass


def local(path):
    handler = Handler(path)
    handler.do_GET()
    return handler.wfile.getvalue()


def measure(label, request, repetitions=21):
    expected = request()
    samples = []
    for _ in range(repetitions):
        start = time.perf_counter_ns()
        actual = request()
        samples.append((time.perf_counter_ns() - start) / 1000)
        if actual != expected:
            raise ValueError(f"Unstable response for {label}")
    unit = "bytes" if isinstance(expected, bytes) else "ETFs"
    print(f"{label:26} {statistics.median(samples):10.1f} us  {len(expected):9} {unit}")


def archives(request):
    seed = json.loads(Path("data/history_daily.json.example").read_text(encoding="utf8"))
    row = next(iter(seed.values()))
    for days in (5, 250):
        dates = [(date(2025, 1, 6) + timedelta(days=i + 2 * (i // 5))).isoformat() for i in range(days)]
        data = {d: dict(row, date=d) for d in dates}
        Path(history.HISTORY_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
        full = request("/api/history?t=0")
        assert list(json.loads(full)["data"]) == dates[::-1]
        measure(f"{days} days /history", lambda: request("/api/history?t=1"))
        measure(f"{days} days badge", lambda: request("/api/history?view=count&t=1"))
        if request is local:
            close = {"nasdaq100_etfs": [{"trade_time": dates[-1].replace("-", "") + "150000",
                                           "price": x["close"]} for x in row["etfs"]]}
            def duplicate():
                history.record_daily_history(close)
                return b""
            measure(f"{days} days duplicate close", duplicate)
            assert json.loads(Path(history.HISTORY_FILE).read_bytes()) == data


def market():
    items = quotes.DEFAULT_BROAD_ETFS + quotes.DEFAULT_SP500_ETFS + quotes.DEFAULT_SECTOR_ETFS
    registry = dict(quotes.symbols_registry, broad_etfs=items)
    tc = ""
    for item in items:
        fields = [""] * 82
        fields[2], fields[3], fields[78] = item["code"], "1.15", "1.10"
        tc += f'v_{item["symbol"]}="' + "~".join(fields) + '";'

    def fetch(url, **kwargs):
        time.sleep(.020)
        return tc if "gtimg" in url else ""

    with patch.object(quotes, "discover_etfs_online", lambda: registry), \
            patch.object(quotes, "fetch_url", fetch), patch.object(quotes, "record_daily_history"), \
            patch.object(quotes, "cache_data", {"timestamp": 0, "payload": None}):
        measure("forced quotes, 2 x 20ms", lambda: quotes.get_market_data(force=True)["nasdaq100_etfs"], 11)
        measure("cached /quotes", lambda: local("/api/quotes"), 101)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, patch.object(history, "HISTORY_FILE", str(Path(tmp) / "history.json")):
        print("Handler including in-memory body write, no socket")
        archives(local)
        market()
        if "--http" in sys.argv:
            print("Loopback HTTP including body read")
            with server.ThreadedHTTPServer(("127.0.0.1", 0), server.DashboardHandler) as httpd, \
                    patch.object(server.DashboardHandler, "log_message", lambda *args: None):
                def http(path):
                    with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}{path}", timeout=5) as response:
                        return response.read()

                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                try:
                    archives(http)
                finally:
                    httpd.shutdown()
