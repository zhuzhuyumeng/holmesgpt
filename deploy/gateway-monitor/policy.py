"""Persistent, opt-in notification rules shared by the collector and panel."""
import contextlib
import fcntl
import hashlib
import json
import re
import time

DEFAULT_ENABLED = False
DEFAULT_SETTINGS = {"message_interval": 60, "repeat_interval": 600}


def identity(message):
    content = message.split("错误详情：\n", 1)[-1].strip()
    content = re.sub(r"(?i)((?:request[_ -]?id|请求ID|上游请求ID)[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9_.:-]+", r"\1<request_id>", content)
    content = re.sub(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", "<uuid>", content, flags=re.I)
    content = re.sub(r"\b\d{4}[-/]\d\d[-/]\d\d[ T][\d:.+Z-]+", "<time>", content)
    content = re.sub(r"\b\d{18,}[A-Za-z0-9_-]*\b", "<request_id>", content)
    content = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?", "<address>", content)
    content = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|seconds?|秒)\b", "<duration>", content, flags=re.I)
    content = re.sub(r"\s+", " ", content).strip() or "（空错误详情）"
    return hashlib.sha256(content.encode()).hexdigest(), content


def kind(content):
    patterns = [
        ("websearch", "联网搜索", r"联网搜索资源暂不可用|Access denied for web search"),
        ("timeout", "请求超时", r"timeout|timed out|超时|deadline exceeded"),
        ("rate_limit", "请求限流", r"\b429\b|rate.?limit|too many requests|限流"),
        ("auth", "鉴权 / 权限", r"\b40[13]\b|unauthoriz|forbidden|permission denied|鉴权|权限"),
        ("quota", "额度不足", r"quota|insufficient.*balance|余额不足|额度不足"),
        ("context", "上下文限制", r"context.*(?:limit|length)|maximum.*tokens|上下文|token.*超"),
        ("upstream", "上游服务", r"\b50[0-9]\b|bad gateway|service unavailable"),
        ("connection", "连接异常", r"connection|broken pipe|EOF|连接|断开"),
    ]
    for code, label, pattern in patterns:
        if re.search(pattern, content, re.I):
            return code, label
    return "unknown", "待识别故障"


def register(db, message, occurred=None):
    key, content = identity(message)
    code, label = kind(content)
    now = time.time() if occurred is None else occurred
    db.execute("""INSERT INTO notification_types
        (key, title, kind, kind_label, enabled, first_seen, last_seen)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
        first_seen=min(first_seen,excluded.first_seen),last_seen=max(last_seen,excluded.last_seen)""",
        (key, content[:500], code, label, int(DEFAULT_ENABLED), now, now))
    return key


def initialize(db, display=lambda s: s):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS notification_types(
            key TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
            kind_label TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
            first_seen REAL NOT NULL, last_seen REAL NOT NULL,
            last_sent REAL, repeat_interval INTEGER, enabled_since REAL);
        CREATE TABLE IF NOT EXISTS notification_audit(
            id INTEGER PRIMARY KEY, created REAL NOT NULL, actor TEXT NOT NULL,
            changes TEXT NOT NULL);
    """)
    columns = {r[1] for r in db.execute("PRAGMA table_info(alerts)")}
    type_columns = {r[1] for r in db.execute("PRAGMA table_info(notification_types)")}
    if "enabled_since" not in type_columns:
        db.execute("ALTER TABLE notification_types ADD COLUMN enabled_since REAL")
    if "type_key" not in columns:
        db.execute("ALTER TABLE alerts ADD COLUMN type_key TEXT")
    if "suppressed" not in columns:
        db.execute("ALTER TABLE alerts ADD COLUMN suppressed TEXT")
    # Idempotent migration; delivered history is never replayed.
    for row in db.execute("SELECT id,message,created,delivered FROM alerts WHERE type_key IS NULL").fetchall():
        key = register(db, display(row["message"]), row["created"])
        db.execute("UPDATE alerts SET type_key=?,suppressed=CASE WHEN delivered IS NULL THEN 'not_selected' ELSE NULL END WHERE id=?", (key, row["id"]))
    db.execute("CREATE INDEX IF NOT EXISTS alert_notification_type ON alerts(type_key,created)")
    db.execute("CREATE INDEX IF NOT EXISTS alert_notification_queue ON alerts(suppressed,delivered,next_attempt)")
    db.execute("INSERT OR IGNORE INTO meta VALUES ('notification_settings',?)", (json.dumps(DEFAULT_SETTINGS),))
    db.execute("INSERT OR IGNORE INTO meta VALUES ('notification_revision','0')")
    db.commit()


def settings(db):
    return json.loads(db.execute("SELECT value FROM meta WHERE key='notification_settings'").fetchone()[0])


def attach(db, alert_id, key):
    rule = db.execute("SELECT enabled,enabled_since FROM notification_types WHERE key=?", (key,)).fetchone()
    occurred = db.execute("SELECT created FROM alerts WHERE id=?", (alert_id,)).fetchone()[0]
    enabled = rule["enabled"] and (rule["enabled_since"] is None or occurred >= rule["enabled_since"])
    db.execute("UPDATE alerts SET type_key=?,suppressed=? WHERE id=?", (key, None if enabled else "not_selected", alert_id))


@contextlib.contextmanager
def delivery_lock(state, blocking=True):
    with (state / "notification-policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def candidates(db, category_filter, now):
    config = settings(db)
    last = db.execute("SELECT value FROM meta WHERE key='last_delivery'").fetchone()
    if last and now < float(last[0]) + config["message_interval"]:
        return []
    return db.execute("""SELECT a.* FROM alerts a JOIN notification_types t ON t.key=a.type_key
        WHERE a.delivered IS NULL AND a.suppressed IS NULL AND t.enabled=1
        AND """ + category_filter + """ AND a.next_attempt<=?
        AND (t.last_sent IS NULL OR t.last_sent+COALESCE(t.repeat_interval,?)<=?)
        ORDER BY a.id LIMIT 20""", (now, config["repeat_interval"], now)).fetchall()


def mark_sent(db, rows, now):
    db.executemany("UPDATE notification_types SET last_sent=? WHERE key=?", [(now, r["type_key"]) for r in rows])


class Conflict(ValueError):
    pass


def integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}必须是 {minimum}–{maximum} 之间的整数")
    return value


def save(db, payload, actor):
    if not isinstance(payload, dict):
        raise ValueError("配置格式错误")
    revision = integer(payload.get("revision"), 0, 2**53, "配置版本")
    config = payload.get("settings")
    if not isinstance(config, dict):
        raise ValueError("缺少推送间隔设置")
    config = {
        "message_interval": integer(config.get("message_interval"), 5, 86400, "消息最短间隔"),
        "repeat_interval": integer(config.get("repeat_interval"), 0, 604800, "同类重复提醒间隔"),
    }
    changes = payload.get("types", [])
    if not isinstance(changes, list) or len(changes) > 5000:
        raise ValueError("故障规则格式错误或数量过多")
    validated = []
    for item in changes:
        if not isinstance(item, dict) or type(item.get("enabled")) is not bool or not isinstance(item.get("key"), str):
            raise ValueError("故障开关格式错误")
        repeat = item.get("repeat_interval")
        if repeat is not None:
            integer(repeat, 0, 604800, "单项重复提醒间隔")
        validated.append((item["key"], item["enabled"], repeat))
    db.execute("BEGIN IMMEDIATE")
    try:
        current = int(db.execute("SELECT value FROM meta WHERE key='notification_revision'").fetchone()[0])
        if current != revision:
            raise Conflict("其他管理员已修改配置，请刷新后重新修改")
        for key, enabled, repeat in validated:
            row = db.execute("SELECT enabled FROM notification_types WHERE key=?", (key,)).fetchone()
            if row is None:
                raise ValueError("故障规则不存在，请刷新列表")
            if not enabled:
                db.execute("UPDATE alerts SET suppressed='not_selected' WHERE type_key=? AND delivered IS NULL", (key,))
            elif not row["enabled"]:
                db.execute("UPDATE notification_types SET enabled_since=? WHERE key=?", (time.time(), key))
            # Enabling does not replay any occurrence captured while disabled.
            db.execute("UPDATE notification_types SET enabled=?,repeat_interval=? WHERE key=?", (int(enabled), repeat, key))
        db.execute("UPDATE meta SET value=? WHERE key='notification_settings'", (json.dumps(config),))
        db.execute("UPDATE meta SET value=? WHERE key='notification_revision'", (str(current + 1),))
        db.execute("INSERT INTO notification_audit(created,actor,changes) VALUES (?,?,?)",
                   (time.time(), str(actor), json.dumps({"settings": config, "types": changes}, ensure_ascii=False)))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return current + 1
