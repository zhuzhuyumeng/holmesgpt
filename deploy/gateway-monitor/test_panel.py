import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

import monitor
import panel
import policy


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(monitor, "STATE", Path(self.temp.name))
        self.patch.start()
        self.db = monitor.connect()

    def tearDown(self):
        self.db.close()
        self.patch.stop()
        self.temp.cleanup()

    def enqueue(self, message="status_code=500, upstream unavailable", now=None):
        monitor.enqueue(self.db, message, now=now, event_key=f"test:{time.time_ns()}", category="usage_error")
        self.db.commit()
        return self.db.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 1").fetchone()

    def save(self, key=None, enabled=True, repeat=None, message_interval=60, repeat_interval=600):
        payload = {"revision": int(monitor.get(self.db, "notification_revision")), "settings": {"message_interval": message_interval, "repeat_interval": repeat_interval}, "types": [] if key is None else [{"key": key, "enabled": enabled, "repeat_interval": repeat}]}
        policy.save(self.db, payload, "7")

    def test_new_and_unknown_errors_default_to_record_only(self):
        for message in ("status_code=500, unavailable", "never-seen alien condition 🪐"):
            row = self.enqueue(message)
            self.assertEqual(row["suppressed"], "not_selected")
        self.assertEqual(monitor.pending_count(self.db), 0)
        self.assertEqual(policy.candidates(self.db, monitor.active_category_filter(), time.time()), [])
        self.assertEqual(self.db.execute("SELECT sum(enabled) FROM notification_types").fetchone()[0], 0)

    def test_enable_only_sends_future_errors_and_disable_cancels_queue(self):
        old = self.enqueue()
        self.save(old["type_key"])
        recent = self.enqueue()
        self.assertIsNone(recent["suppressed"])
        self.assertEqual([r["id"] for r in policy.candidates(self.db, monitor.active_category_filter(), time.time())], [recent["id"]])
        self.save(old["type_key"], False)
        self.assertEqual(monitor.pending_count(self.db), 0)
        self.save(old["type_key"])
        self.assertEqual(monitor.pending_count(self.db), 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)

    def test_old_aggregation_window_does_not_replay_after_enable(self):
        old = self.enqueue(now=time.time() - 30)
        self.save(old["type_key"])
        late = self.enqueue(now=time.time() - 20)
        self.assertEqual(late["suppressed"], "not_selected")

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/test"})
    @mock.patch.object(monitor, "send")
    def test_real_delivery_obeys_global_and_type_intervals(self, send):
        first = self.enqueue()
        self.save(first["type_key"], repeat=120, message_interval=10)
        self.enqueue()
        self.assertTrue(monitor.deliver(self.db))
        self.enqueue()
        self.assertFalse(monitor.deliver(self.db))
        last = float(monitor.get(self.db, "last_delivery"))
        with mock.patch.object(monitor.time, "time", return_value=last + 11):
            self.assertFalse(monitor.deliver(self.db))
        with mock.patch.object(monitor.time, "time", return_value=last + 121):
            self.assertTrue(monitor.deliver(self.db))
        self.assertEqual(send.call_count, 2)

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/test"})
    @mock.patch.object(monitor, "send")
    def test_suppressed_rows_never_reach_sender(self, send):
        self.enqueue()
        monitor.deliver(self.db)
        send.assert_not_called()

    def test_disabled_backlog_cannot_starve_selected_errors(self):
        for index in range(25):
            self.enqueue(f"muted condition {index}")
        row = self.enqueue("selected condition")
        self.save(row["type_key"])
        future = self.enqueue("selected condition")
        self.assertEqual([r["id"] for r in policy.candidates(self.db, monitor.active_category_filter(), time.time())], [future["id"]])

    def test_request_ids_share_rule_but_different_statuses_do_not(self):
        first = policy.identity("错误详情：\nstatus_code=500, failure Request id: abc-123")[0]
        self.assertEqual(first, policy.identity("错误详情：\nstatus_code=500, failure Request id: xyz-987")[0])
        self.assertNotEqual(first, policy.identity("错误详情：\nstatus_code=502, failure Request id: xyz-987")[0])

    def test_revision_and_validation_are_atomic(self):
        row = self.enqueue()
        payload = {"revision": 0, "settings": {"message_interval": 5, "repeat_interval": 0}, "types": [{"key": row["type_key"], "enabled": True}]}
        policy.save(self.db, payload, "7")
        with self.assertRaises(policy.Conflict):
            policy.save(self.db, payload, "8")
        payload["revision"] = 1
        payload["settings"]["message_interval"] = 0
        with self.assertRaises(ValueError):
            policy.save(self.db, payload, "7")
        self.assertEqual(policy.settings(self.db)["message_interval"], 5)
        self.assertEqual(self.db.execute("SELECT count(*) FROM notification_audit").fetchone()[0], 1)

    def test_reopen_keeps_disabled_and_does_not_replay_history(self):
        row = self.enqueue()
        self.save(row["type_key"])
        self.enqueue()
        self.db.close()
        self.db = monitor.connect()
        self.assertEqual(monitor.pending_count(self.db), 1)
        self.assertEqual(self.db.execute("SELECT enabled FROM notification_types").fetchone()[0], 1)

    def test_settings_save_and_delivery_share_exclusion_lock(self):
        with policy.delivery_lock(monitor.STATE):
            with self.assertRaises(BlockingIOError):
                with policy.delivery_lock(monitor.STATE, blocking=False):
                    self.fail("overlapping lock")

    def test_snapshot_has_safe_history_and_status(self):
        self.enqueue("upstream error api_key=hidden-secret")
        result = panel.snapshot(self.db)
        self.assertNotIn("hidden-secret", json.dumps(result))
        self.assertEqual(result["types"][0]["total"], 1)
        self.assertFalse(result["types"][0]["enabled"])


class HTTPTests(PolicyTests):
    def setUp(self):
        super().setUp()
        self.server = panel.ThreadingHTTPServer(("127.0.0.1", 0), panel.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        super().tearDown()

    def request(self, path, data=None, headers=None):
        request = urllib.request.Request(self.url + path, data=None if data is None else json.dumps(data).encode(), headers=headers or {})
        try:
            response = urllib.request.urlopen(request)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def test_anonymous_requests_cannot_read_or_change_policy(self):
        self.assertEqual(self.request("/holmes/api/state")[0], 403)
        self.assertEqual(self.request("/holmes/api/incidents?key=x")[0], 403)
        self.assertEqual(self.request("/holmes/api/settings", {})[0], 403)

    @mock.patch.object(panel, "authorize", return_value=True)
    def test_csrf_rejected_and_authorized_changes_persist(self, auth):
        payload = {"revision": 0, "settings": {"message_interval": 120, "repeat_interval": 900}, "types": []}
        headers = {"Origin": panel.PUBLIC_ORIGIN, "X-Holmes-Request": "1", "Content-Type": "application/json", "X-Gateway-User": "7"}
        bad_headers = dict(headers, Origin="https://other.example")
        self.assertEqual(self.request("/holmes/api/settings", payload, bad_headers)[0], 403)
        self.assertEqual(self.request("/holmes/api/settings", payload, headers)[0], 200)
        self.assertEqual(self.request("/holmes/api/settings", payload, headers)[0], 409)
        self.assertEqual(policy.settings(self.db)["message_interval"], 120)

    def test_asset_allowlist_blocks_path_traversal(self):
        self.assertEqual(self.request("/holmes/")[0], 200)
        self.assertEqual(self.request("/holmes/../monitor.py")[0], 404)


class AuthTests(unittest.TestCase):
    @mock.patch.object(panel.urllib.request, "urlopen")
    def test_gateway_verdict_is_required_and_is_not_cached(self, urlopen):
        headers = {"Cookie": "session=fake", "X-Gateway-User": "7", "Authorization": "Basic fake"}
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"success":true,"data":[]}'
        self.assertTrue(panel.authorize(headers))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, panel.GATEWAY + "/api/channel/models")
        self.assertEqual(request.get_header("Cookie"), "session=fake")
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"success":false}'
        self.assertFalse(panel.authorize(headers))
        self.assertFalse(panel.authorize({"X-Gateway-User": "7"}))


if __name__ == "__main__":
    unittest.main()
