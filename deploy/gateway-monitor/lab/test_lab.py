import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

verify = runpy.run_path(str(Path(__file__).with_name("smoke.py")))["verify"]


class SnapshotTests(unittest.TestCase):
    def test_rejects_wrong_node_or_status(self) -> None:
        nodes = {
            "gateway": {"last_status": "error", "last_detail": "HTTP 502"},
            "orders": {"last_status": "error", "last_detail": "HTTP 503"},
            "inventory": {"last_status": "healthy", "last_detail": "HTTP 200"},
        }
        with patch("urllib.request.urlopen"), patch("json.load", return_value={"nodes": nodes, "utc": "test"}):
            verify({"gateway": 502, "orders": 503})
            for expected in ({"gateway": 502, "inventory": 503}, {"gateway": 502, "orders": 502}):
                with patch("time.monotonic", side_effect=[0, 1, 61]), patch("time.sleep"):
                    with self.assertRaises(AssertionError):
                        verify(expected)
