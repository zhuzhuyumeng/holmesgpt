import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("lab.sh")
URL = f"http://127.0.0.1:{os.getenv('LAB_PORT', '15071')}/status"


def verify(expected: dict[str, int]) -> None:
    # Poll the asynchronous collector across snapshots without host dependencies.
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        with urllib.request.urlopen(URL, timeout=4) as response:
            data = json.load(response)
        nodes = data["nodes"]
        if set(nodes) == {"gateway", "orders", "inventory"} and all(
            row["last_status"] == ("error" if name in expected else "healthy")
            and f"HTTP {expected.get(name, 200)}" in row["last_detail"]
            for name, row in nodes.items()
        ):
            print(data["utc"], {k: v["last_detail"] for k, v in nodes.items()}, flush=True)
            return
        time.sleep(1)
    raise AssertionError(nodes)


if __name__ == "__main__":
    verify({})
    for fault, affected in (("db", ["orders"]), ("cache", ["inventory"]),
                            ("both", ["orders", "inventory"])):
        try:
            subprocess.run([SCRIPT, "fail", fault], check=True)
            verify({"gateway": 502, **dict.fromkeys(affected, 503)})
        finally:
            subprocess.run([SCRIPT, "recover"], check=True)
        verify({})
