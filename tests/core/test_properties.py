"""Generated recovery and data-directory checks for persisted JSON."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core import config, storage
from app.market import history, quotes
from app.signals import nasdaq


class PersistenceProperties(unittest.TestCase):
    def test_single_data_directory_and_seed_exception(self):
        for path in (history.HISTORY_FILE, quotes.SYMBOLS_CACHE_FILE, nasdaq.VALUATION_CACHE_FILE,
                     nasdaq.FEAR_GREED_CACHE_FILE, nasdaq.DCA_STATE_FILE):
            self.assertEqual(Path(path).parent, Path(config.DATA_DIR))
        for filename in (".gitignore", ".dockerignore"):
            rules = [line for line in Path(filename).read_text().splitlines() if "data/" in line]
            self.assertEqual(rules, ["data/*", "!data/history_daily.json.example"])
        self.assertIn("- ./data:/app/data", Path("docker-compose.yml").read_text())

    def test_failed_writes_and_repeated_initialization_preserve_existing_bytes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seed = root / "seed"
        seed.write_text("{}")
        for old in (None, [], {}, -1, {"数据": [1, 2.125, None, False]}):
            for error in ("dump", "fsync", "replace"):
                path = root / "subdir" / "archive.json"
                storage.write_json(path, old, ensure_ascii=False, indent=2)
                original = path.read_bytes()
                target = json if error == "dump" else storage.os
                with patch.object(target, error, side_effect=OSError(error)), self.assertRaises(OSError):
                    storage.write_json(path, {"new": True}, fsync=True)
                self.assertFalse(storage.initialize_json(path, seed))
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(path.parent.iterdir()), [path])
