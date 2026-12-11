"""Verify 30-second grouping on real historical errors without sending alerts."""
import json
from pathlib import Path
import tempfile

import monitor


records = monitor.usage_query("SELECT row_to_json(item) FROM (SELECT * FROM holmes_monitor.usage_errors ORDER BY id DESC LIMIT 1000) item;")
assert records
records.sort(key=lambda row: (row["created_at"], row["id"]))
with tempfile.TemporaryDirectory() as directory:
    monitor.STATE = Path(directory)
    db = monitor.connect()
    for record in records:
        monitor.buffer_usage_error(db, record)
    monitor.seal_usage_groups(db, max(row["created_at"] for row in records) + 31)
    groups = db.execute("SELECT * FROM usage_error_groups").fetchall()
    assert sum(group["count"] for group in groups) == len(records)
    assert all(group["last_occurred"] - group["first_occurred"] < 30 for group in groups)
    by_id = {row["id"]: row for row in groups}
    membership = dict(db.execute("SELECT log_id,group_id FROM usage_seen"))
    for record in records:
        assert monitor.usage_match_key(record) == by_id[membership[record["id"]]]["match_key"]
    db.commit()
    db.close()
    db = monitor.connect()
    for record in records:
        assert not monitor.buffer_usage_error(db, record)
    assert db.execute("SELECT sum(count) FROM usage_error_groups").fetchone()[0] == len(records)
    print(json.dumps({"real_error_records": len(records), "summary_groups": len(groups), "largest_group_count": max(group["count"] for group in groups), "all_records_counted_once": True, "strict_field_matching": True, "restart_replay": "passed", "notifications_sent": 0, "production_queue_modified": False}))
    db.close()
