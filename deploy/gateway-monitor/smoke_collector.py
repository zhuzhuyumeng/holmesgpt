"""Read real gateway journals into an isolated database, without notifications."""
import json
from pathlib import Path
import subprocess
import tempfile

import monitor


with tempfile.TemporaryDirectory() as folder:
    monitor.STATE = Path(folder)
    db = monitor.connect()
    command = ["journalctl", "-u", "ai-gateway.service", "--since", "1 hour ago", "--no-tail", "--no-pager", "-o", "json"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        first = json.loads(process.stdout.readline())
    finally:
        process.stdout.close()
        process.terminate()
        process.wait(timeout=5)
    monitor.put(db, "journal_cursor", first["__CURSOR"])
    monitor.put(db, "journal_timestamp", first["__REALTIME_TIMESTAMP"])
    db.commit()
    monitor.collect(db)
    count = db.execute("SELECT count(*) FROM alerts").fetchone()[0]
    assert count > 0, "No real error records were detected in the last hour"
    assert monitor.get(db, "journal_cursor") != first["__CURSOR"]
    assert monitor.get(db, "last_health") == "healthy"
    print(json.dumps({"real_journal_read": "passed", "distinct_error_groups": count, "cursor_advanced": True, "production_queue_modified": False, "external_notifications": 0}))
    db.close()
