"""Run the production setup() with lazy refs, without a browser or build step."""
import subprocess
import unittest
from pathlib import Path


class DashboardProperties(unittest.TestCase):
    def test_browser_logic(self):
        script = Path(__file__).with_name("properties.js")
        subprocess.run(["node", str(script)], check=True)
