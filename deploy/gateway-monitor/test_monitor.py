import base64
import hashlib
import hmac
import json
from decimal import Decimal
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import monitor
import policy


class MonitorTests(unittest.TestCase):
    def setUp(self):
        # Legacy tests exercise collection/delivery independently of opt-in policy.
        self.enabled_patch = mock.patch.object(policy, "DEFAULT_ENABLED", True)
        self.settings_patch = mock.patch.object(policy, "DEFAULT_SETTINGS", {"message_interval": 0, "repeat_interval": 0})
        self.enabled_patch.start()
        self.settings_patch.start()
        self.addCleanup(self.enabled_patch.stop)
        self.addCleanup(self.settings_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = monitor.STATE
        monitor.STATE = Path(self.temp.name)
        self.db = monitor.connect()

    def tearDown(self):
        self.db.close()
        monitor.STATE = self.old_state
        self.temp.cleanup()

    def test_info_error_and_http_5xx_are_included(self):
        self.assertTrue(monitor.ERROR.search("[INFO] record error log: status_code=500"))
        self.assertTrue(monitor.ERROR.search("[GIN] date | relay | request | 502 | 2s | POST /v1/messages"))
        self.assertFalse(monitor.ERROR.search("[INFO] 用户额度充足"))
        self.assertFalse(monitor.ERROR.search("[GIN] date | relay | request | 200 | 2s | POST /v1/messages"))

    def test_secrets_are_removed(self):
        result = monitor.redact('Bearer supersecret api_key=private tokenName=customer sk-1234567890abc https://a.com/v1?key=private')
        for secret in ("supersecret", "private", "customer", "sk-1234567890abc"):
            self.assertNotIn(secret, result)

    def test_repeated_request_errors_are_deduplicated(self):
        first = "[ERR] 2026/11/05 - 12:00:00 | 202611050344166692205938268d9d6hKpJlMWw | upstream connection reset 172.25.39.45:40000"
        second = "[ERR] 2026/11/05 - 12:01:00 | 202611050344166692205938268d9d6OtherReq | upstream connection reset 172.25.39.45:41000"
        monitor.enqueue(self.db, first, now=1000)
        monitor.enqueue(self.db, second, now=1005)
        self.assertEqual(self.db.execute("SELECT count(*),sum(count) FROM alerts").fetchone()[:], (1, 2))
        self.db.execute("UPDATE alerts SET delivered=1010")
        monitor.enqueue(self.db, second, now=2000)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)

    @mock.patch.object(monitor, "health")
    @mock.patch.object(monitor, "journal_records")
    @mock.patch.dict(os.environ, {"MONITOR_SOURCE": "journal"})
    def test_collect_keeps_every_error_and_commits_cursor(self, journal, health):
        request = "202611050344166692205938268d9d6hKpJlMWw"
        messages = [f"[ERR] 2026/11/05 - 12:00:00 | {request} | relay error: upstream failed", f"[INFO] 2026/11/05 - 12:00:00 | {request} | record error log: modelName=test, status_code=500"]
        journal.return_value = [{"MESSAGE": message, "__CURSOR": str(i), "__REALTIME_TIMESTAMP": str(i)} for i, message in enumerate(messages)]
        monitor.collect(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)
        self.assertIn("record error log:", self.db.execute("SELECT message FROM alerts ORDER BY id DESC LIMIT 1").fetchone()[0])
        self.assertEqual(monitor.get(self.db, "journal_cursor"), "1")
        monitor.collect(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)

    def test_signature_matches_feishu_algorithm(self):
        payload = monitor.feishu_payload("test", "secret", now=123)
        expected = base64.b64encode(hmac.new(b"123\nsecret", b"", hashlib.sha256).digest()).decode()
        self.assertEqual(payload["sign"], expected)
        self.assertEqual(payload["timestamp"], "123")

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/test"})
    @mock.patch.object(monitor, "analyze", return_value="diagnosis")
    @mock.patch.object(monitor, "send", side_effect=OSError("network"))
    def test_failed_delivery_stays_pending_and_retries(self, send, analyze):
        monitor.enqueue(self.db, "[ERR] test", category="usage_error")
        with self.assertRaises(SystemExit):
            monitor.deliver(self.db)
        row = self.db.execute("SELECT * FROM alerts").fetchone()
        self.assertIsNone(row["delivered"])
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(row["next_attempt"], row["created"])
        self.db.execute("UPDATE alerts SET next_attempt=0")
        send.side_effect = None
        monitor.deliver(self.db)
        self.assertIsNotNone(self.db.execute("SELECT delivered FROM alerts").fetchone()[0])

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/test"})
    @mock.patch.object(monitor.urllib.request, "urlopen")
    def test_feishu_application_error_is_not_success(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"code":19024,"msg":"invalid signature"}'
        with self.assertRaises(RuntimeError):
            monitor.send("test")

    def test_analysis_cannot_run_when_disabled(self):
        with mock.patch.dict(os.environ, {"ANALYSIS_ENABLED": "false", "MODEL": "fake", "OPENAI_API_KEY": "fake"}), mock.patch.object(monitor.subprocess, "run") as run:
            self.assertEqual(monitor.analyze(self.db, []), "")
            run.assert_not_called()

    def test_disabled_intbook_does_not_query_or_alert(self):
        with mock.patch.dict(os.environ, {"INTBOOK_BALANCE_ENABLED": "false"}), mock.patch.object(monitor, "balance_snapshot") as snapshot:
            monitor.balance(self.db)
            snapshot.assert_not_called()
            self.assertEqual(monitor.get(self.db, "balance_status"), "disabled")
            self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 0)

    @mock.patch.dict(os.environ, {"INTBOOK_BALANCE_ENABLED": "true", "INTBOOK_BALANCE_URL": "https://intbook.ai/api/user/self", "INTBOOK_ACCESS_TOKEN": "fake", "INTBOOK_USER_ID": "7", "INTBOOK_EXPECTED_USERNAME": "cxy"})
    @mock.patch.object(monitor, "balance_snapshot")
    def test_balance_strict_threshold_and_recovery(self, snapshot):
        snapshot.return_value = Decimal("50")
        monitor.balance(self.db, now=1000)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 0)
        snapshot.return_value = Decimal("49.999998")
        monitor.balance(self.db, now=1060)
        snapshot.return_value = Decimal("40")
        monitor.balance(self.db, now=1120)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 1)
        self.assertEqual(monitor.get(self.db, "balance_status"), "low")
        snapshot.return_value = Decimal("50")
        monitor.balance(self.db, now=1180)
        self.assertEqual(self.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 2)
        self.assertEqual(monitor.get(self.db, "balance_status"), "healthy")

    @mock.patch.dict(os.environ, {"INTBOOK_BALANCE_ENABLED": "true", "INTBOOK_BALANCE_URL": "https://intbook.ai/api/user/self", "INTBOOK_ACCESS_TOKEN": "fake", "INTBOOK_USER_ID": "7"})
    @mock.patch.object(monitor, "balance_snapshot", side_effect=ValueError("invalid credentials"))
    def test_balance_query_failure_is_not_low_balance(self, snapshot):
        for now in (1000, 1060, 1120):
            monitor.balance(self.db, now=now)
        row = self.db.execute("SELECT message FROM alerts").fetchone()[0]
        self.assertIn("不是低余额判定", row)
        self.assertIsNone(monitor.get(self.db, "balance_last_value"))

    @mock.patch.dict(os.environ, {"INTBOOK_BALANCE_URL": "https://intbook.ai/api/user/self", "INTBOOK_ACCESS_TOKEN": "fake", "INTBOOK_USER_ID": "7", "INTBOOK_EXPECTED_USERNAME": "cxy"})
    @mock.patch.object(monitor.urllib.request, "build_opener")
    def test_balance_reads_account_quota_and_verifies_identity(self, build_opener):
        account = mock.MagicMock()
        account.__enter__.return_value.read.return_value = b'{"success":true,"data":{"username":"cxy","id":7,"quota":24999999}}'
        status = mock.MagicMock()
        status.__enter__.return_value.read.return_value = b'{"success":true,"data":{"quota_display_type":"USD","quota_per_unit":500000}}'
        build_opener.return_value.open.side_effect = [account, status]
        self.assertEqual(monitor.balance_snapshot(), Decimal("49.999998"))
        account.__enter__.return_value.read.return_value = b'{"success":true,"data":{"username":"someone_else","id":7,"quota":1}}'
        build_opener.return_value.open.side_effect = [account]
        with self.assertRaises(ValueError):
            monitor.balance_snapshot()

    def test_long_unicode_and_escaped_errors_are_never_truncated(self):
        text = '错误"\\\n' * 8000 + "END_OF_ERROR"
        chunks = monitor.split_text(text)
        self.assertEqual("".join(chunks), text)
        for chunk in chunks:
            self.assertLessEqual(len(json.dumps(chunk, ensure_ascii=False).encode()), 12000)
        for i, chunk in enumerate(chunks):
            monitor.enqueue(self.db, chunk, event_key=f"long:{i}", category="usage_error")
        sent = []
        with mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "configured", "ANALYSIS_ENABLED": "false"}), mock.patch.object(monitor, "send", side_effect=sent.append):
            while monitor.deliver(self.db):
                pass
        self.assertIn("END_OF_ERROR", sent[-1])
        for text in sent:
            self.assertLessEqual(len(json.dumps(monitor.feishu_payload(text), ensure_ascii=False).encode()), 20000)

    @mock.patch.object(monitor, "usage_latest_id", return_value=100)
    @mock.patch.object(monitor, "journal_records")
    @mock.patch.object(monitor, "health")
    def test_usage_source_initialization_skips_history_and_runtime(self, health, journal, latest):
        with mock.patch.dict(os.environ, {"MONITOR_SOURCE": "usage_errors"}):
            monitor.collect(self.db)
        self.assertEqual(monitor.get(self.db, "usage_last_id"), "100")
        self.assertEqual(monitor.pending_count(self.db), 0)
        journal.assert_not_called()
        health.assert_not_called()

    @mock.patch.object(monitor, "usage_records")
    def test_usage_records_preserve_distinct_ids_and_dedupe_overlap(self, records):
        monitor.put(self.db, "usage_last_id", 100)
        monitor.put(self.db, "usage_started_at", 1)
        records.return_value = [{"id": log_id, "created_at": 1793853471, "username": "test-user", "user_id": 7, "model_name": "test-model", "channel_id": 9, "channel_name": "test-resource", "request_id": "req-1", "content": "status_code=500, upstream failed", "use_time": 10} for log_id in (101, 102)]
        monitor.collect_usage(self.db)
        monitor.collect_usage(self.db)
        self.assertEqual(monitor.pending_count(self.db), 1)
        self.assertEqual(self.db.execute("SELECT count FROM alerts").fetchone()[0], 2)
        self.assertEqual(monitor.get(self.db, "usage_last_id"), "102")
        self.assertEqual({row[0] for row in self.db.execute("SELECT category FROM alerts")}, {"usage_error"})
        message = self.db.execute("SELECT message FROM alerts ORDER BY id LIMIT 1").fetchone()[0]
        self.assertIn("日志ID：101", message)
        self.assertIn("test-model", message)
        self.assertIn("status_code=500", message)
        # An older ID becoming visible later must still be enqueued.
        records.return_value = [dict(records.return_value[0], id=99)]
        monitor.collect_usage(self.db)
        self.assertEqual(monitor.pending_count(self.db), 2)
        self.assertEqual(self.db.execute("SELECT sum(count) FROM alerts").fetchone()[0], 3)
        self.assertEqual(monitor.get(self.db, "usage_last_id"), "102")

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "configured", "ANALYSIS_ENABLED": "false"})
    @mock.patch.object(monitor, "send")
    def test_archived_runtime_alerts_are_not_forwarded(self, send):
        monitor.enqueue(self.db, "old runtime warning", event_key="runtime:1", category="archived_runtime")
        self.assertFalse(monitor.deliver(self.db))
        self.assertEqual(monitor.pending_count(self.db), 0)
        send.assert_not_called()

    @mock.patch.dict(os.environ, {"MONITOR_SOURCE": "usage_errors", "FEISHU_WEBHOOK": "configured", "ANALYSIS_ENABLED": "false"})
    @mock.patch.object(monitor, "send")
    def test_only_usage_errors_are_sent_after_source_switch(self, send):
        monitor.enqueue(self.db, "old runtime noise", event_key="runtime:old", category="gateway")
        monitor.enqueue(self.db, "resource usage error", event_key="usage:101:0", category="usage_error")
        self.assertEqual(monitor.pending_count(self.db), 1)
        monitor.deliver(self.db)
        text = send.call_args.args[0]
        self.assertIn("resource usage error", text)
        self.assertNotIn("old runtime noise", text)
        self.assertEqual(monitor.pending_count(self.db), 0)

    @mock.patch.dict(os.environ, {"USAGE_LOG_DB_PASSWORD": "example-not-a-real-password"})
    @mock.patch.object(monitor.subprocess, "run")
    def test_usage_query_keeps_password_out_of_command(self, run):
        run.return_value = mock.Mock(returncode=0, stdout='{"id":123}\n')
        self.assertEqual(monitor.usage_latest_id(), 123)
        args, kwargs = run.call_args
        self.assertNotIn("example-not-a-real-password", str(args))
        self.assertIn("holmes_monitor.usage_errors", kwargs["input"])
        self.assertEqual(kwargs["env"]["PGUSER"], "holmes_usage_monitor")
        self.assertIn("default_transaction_read_only=on", kwargs["env"]["PGOPTIONS"])

    def usage_record(self, log_id=101, occurred=1000, **changes):
        record = {"id": log_id, "created_at": occurred, "user_id": 7, "username": "test-user", "model_name": "test-model", "channel_id": 9, "channel_name": "test-resource", "request_group": "default", "request_id": f"req-{log_id}", "upstream_request_id": f"up-{log_id}", "content": "status_code=500, upstream failed", "use_time": 10, "is_stream": True}
        record.update(changes)
        return record

    def test_aggregation_ignores_only_ids_and_occurrence_time(self):
        first = self.usage_record(content="upstream failed request_id=req-101 upstream=up-101")
        second = self.usage_record(102, 1010, content="upstream failed request_id=req-102 upstream=up-102")
        self.assertEqual(monitor.usage_match_key(first), monitor.usage_match_key(second))
        base = self.usage_record()
        changes = {"user_id": 8, "username": "other-user", "model_name": "other-model", "channel_id": 10, "channel_name": "other-resource", "request_group": "other-group", "use_time": 11, "is_stream": False, "content": "status_code=501, upstream failed"}
        for field, value in changes.items():
            with self.subTest(field=field):
                self.assertNotEqual(monitor.usage_match_key(base), monitor.usage_match_key(dict(base, **{field: value})))
        # Redaction must not accidentally make different raw failures equal.
        a = self.usage_record(content="bad api_key=first-private-value")
        b = self.usage_record(content="bad api_key=second-private-value")
        self.assertEqual(monitor.redact(a["content"]), monitor.redact(b["content"]))
        self.assertNotEqual(monitor.usage_match_key(a), monitor.usage_match_key(b))

    def test_aggregation_window_does_not_extend_and_boundary_starts_new_group(self):
        for log_id, occurred in ((101, 1000), (102, 1029), (103, 1030), (104, 1059)):
            monitor.buffer_usage_error(self.db, self.usage_record(log_id, occurred))
        groups = self.db.execute("SELECT count,first_occurred,last_occurred,window_end FROM usage_error_groups ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in groups], [(2, 1000, 1029, 1030), (2, 1030, 1059, 1060)])
        self.assertEqual(monitor.seal_usage_groups(self.db, 1029), 0)
        self.assertEqual(monitor.seal_usage_groups(self.db, 1030), 1)
        self.assertEqual(monitor.pending_count(self.db), 1)
        self.assertEqual(monitor.seal_usage_groups(self.db, 1060), 1)
        self.assertEqual(monitor.pending_count(self.db), 2)

    @mock.patch.dict(os.environ, {"FEISHU_WEBHOOK": "configured", "ANALYSIS_ENABLED": "false"})
    @mock.patch.object(monitor, "send")
    def test_aggregation_waits_until_window_is_complete(self, send):
        monitor.buffer_usage_error(self.db, self.usage_record(101, 1000))
        monitor.buffer_usage_error(self.db, self.usage_record(102, 1010))
        monitor.seal_usage_groups(self.db, 1029)
        self.assertFalse(monitor.deliver(self.db))
        send.assert_not_called()
        monitor.seal_usage_groups(self.db, 1030)
        self.assertTrue(monitor.deliver(self.db))
        text = send.call_args.args[0]
        self.assertIn("发生次数：2 次（30秒窗口）", text)
        self.assertIn("首次发生：", text)
        self.assertIn("末次发生：", text)
        self.assertIn("示例请求ID：req-101", text)
        self.assertEqual(send.call_count, 1)

    def test_aggregation_survives_restart_and_replayed_source_rows(self):
        first, second = self.usage_record(101, 1000), self.usage_record(102, 1015)
        monitor.buffer_usage_error(self.db, first)
        self.db.commit()
        self.db.close()
        self.db = monitor.connect()
        self.assertFalse(monitor.buffer_usage_error(self.db, first))
        self.assertTrue(monitor.buffer_usage_error(self.db, second))
        monitor.seal_usage_groups(self.db, 1030)
        self.assertEqual(monitor.pending_count(self.db), 1)
        self.assertEqual(self.db.execute("SELECT count FROM alerts").fetchone()[0], 2)

    def test_late_record_is_sent_separately_after_group_is_sealed(self):
        monitor.buffer_usage_error(self.db, self.usage_record(101, 1000))
        monitor.seal_usage_groups(self.db, 1030)
        monitor.buffer_usage_error(self.db, self.usage_record(102, 1010))
        monitor.seal_usage_groups(self.db, 1040)
        self.assertEqual([row[0] for row in self.db.execute("SELECT count FROM alerts ORDER BY id")], [1, 1])
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage_seen").fetchone()[0], 2)

    def test_previously_queued_source_ids_are_preserved_during_upgrade(self):
        monitor.enqueue(self.db, "old source error", event_key="usage:101:0", category="usage_error")
        self.db.execute("DELETE FROM meta WHERE key='usage_group_migration'")
        self.db.commit()
        self.db.close()
        self.db = monitor.connect()
        self.assertFalse(monitor.buffer_usage_error(self.db, self.usage_record(101, 1000)))
        self.assertEqual(monitor.pending_count(self.db), 1)

    @mock.patch.object(monitor, "usage_records")
    @mock.patch.object(monitor.time, "time", return_value=1030)
    def test_backlog_is_drained_before_any_window_is_sealed(self, now, records):
        monitor.put(self.db, "usage_last_id", 0)
        monitor.put(self.db, "usage_started_at", 1)
        records.return_value = [self.usage_record(log_id, 1000) for log_id in range(1, 1001)]
        monitor.collect_usage(self.db)
        self.assertEqual(monitor.pending_count(self.db), 0)
        records.return_value = []
        monitor.collect_usage(self.db)
        self.assertEqual(monitor.pending_count(self.db), 1)
        self.assertEqual(self.db.execute("SELECT count FROM alerts").fetchone()[0], 1000)


if __name__ == "__main__":
    unittest.main()
