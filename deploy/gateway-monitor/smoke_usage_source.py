"""Validate the real type=5 database source using an isolated local outbox."""
import json
from pathlib import Path
import tempfile
import time

import monitor


latest = monitor.usage_latest_id()
assert latest > 0, "No resource usage error exists for validation"
with tempfile.TemporaryDirectory() as directory:
    monitor.STATE = Path(directory)
    with monitor.connect() as db:
        monitor.put(db, "usage_last_id", latest - 1)
        monitor.put(db, "usage_started_at", time.time())
        db.commit()
        monitor.collect_usage(db)
        # Close the isolated test's window without waiting or sending messages.
        monitor.seal_usage_groups(db, through=time.time() + 31)
        db.commit()
        count = monitor.pending_count(db)
        assert count >= 1
        monitor.collect_usage(db)
        assert monitor.pending_count(db) == count
        categories = {row[0] for row in db.execute("SELECT category FROM alerts")}
        assert categories == {"usage_error"}, categories
        assert db.execute("SELECT count(*) FROM usage_seen WHERE log_id=?", (latest,)).fetchone()[0] == 1
permissions = monitor.usage_query("""SELECT json_build_object(
  'view_read',has_table_privilege(current_user,'holmes_monitor.usage_errors','SELECT'),
  'all_logs_read',has_table_privilege(current_user,'public.logs','SELECT'),
  'channel_secrets_read',has_table_privilege(current_user,'public.channels','SELECT'),
  'read_only',current_setting('default_transaction_read_only'));
""")[0]
assert permissions == {"view_read": True, "all_logs_read": False, "channel_secrets_read": False, "read_only": "on"}, permissions
print(json.dumps({"real_usage_source": "passed", "latest_error_id": latest, "repeated_poll_no_duplicates": True, "only_error_view_readable": True, "production_outbox_changed": False, "notifications_sent": 0}))
