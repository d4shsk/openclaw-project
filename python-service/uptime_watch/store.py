"""SQLite WAL хранилище сервисов, проверок, заметок по инцидентам и очереди алертов."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MSK_TZ = timezone(timedelta(hours=3))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def format_msk(iso_utc: str | None = None) -> str:
    dt = datetime.fromisoformat(iso_utc) if iso_utc else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK_TZ).strftime("%Y-%m-%d %H:%M:%S МСК")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS services (
    service_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    expected_status INTEGER NOT NULL DEFAULT 200,
    max_latency_ms INTEGER NOT NULL DEFAULT 500,
    maintenance INTEGER NOT NULL DEFAULT 0,
    maintenance_reason TEXT DEFAULT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT NOT NULL REFERENCES services(service_id) ON DELETE CASCADE,
    checked_at_utc TEXT NOT NULL,
    ok INTEGER NOT NULL,
    http_status INTEGER,
    latency_ms INTEGER NOT NULL,
    error_snippet TEXT DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_checks_service_time
    ON checks(service_id, checked_at_utc DESC);

CREATE TABLE IF NOT EXISTS incident_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT REFERENCES services(service_id) ON DELETE SET NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    text TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at_utc TEXT NOT NULL,
    sent_at_utc TEXT DEFAULT NULL,
    last_error TEXT DEFAULT NULL
);
"""


class MonitorStore:
    """Хранилище состояния мониторинга в SQLite (WAL) с поддержкой онлайн-бэкапа."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.migrate()

    def migrate(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def backup_to(self, destination: Path | str) -> Path:
        dst_path = Path(destination)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_conn = sqlite3.connect(str(dst_path))
        try:
            self.conn.backup(dst_conn)
        finally:
            dst_conn.close()
        return dst_path

    def upsert_service(
        self,
        *,
        service_id: str,
        name: str,
        url: str,
        expected_status: int = 200,
        max_latency_ms: int = 500,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO services (service_id, name, url, expected_status, max_latency_ms, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(service_id) DO UPDATE SET
                name = excluded.name,
                url = excluded.url,
                expected_status = excluded.expected_status,
                updated_at_utc = excluded.updated_at_utc
            """,
            (service_id, name, url, int(expected_status), int(max_latency_ms), utc_now_iso()),
        )
        self.conn.commit()

    def insert_check(
        self,
        *,
        service_id: str,
        ok: bool,
        http_status: int | None,
        latency_ms: int,
        error_snippet: str | None = None,
        checked_at_utc: str | None = None,
    ) -> int:
        ts = checked_at_utc or utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO checks (service_id, checked_at_utc, ok, http_status, latency_ms, error_snippet)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                service_id,
                ts,
                1 if ok else 0,
                int(http_status) if http_status is not None else None,
                int(latency_ms),
                error_snippet[:240] if error_snippet else None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_services(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM services ORDER BY service_id ASC").fetchall()
        return [dict(r) for r in rows]

    def resolve_service(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        if not q:
            return None
        row = self.conn.execute(
            "SELECT * FROM services WHERE lower(service_id) = ? OR lower(name) = ?",
            (q, q),
        ).fetchone()
        if row:
            return dict(row)
        rows = self.conn.execute(
            "SELECT * FROM services WHERE lower(name) LIKE ? OR lower(service_id) LIKE ? ORDER BY service_id",
            (f"%{q}%", f"%{q}%"),
        ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def get_recent_checks(self, service_id: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM checks WHERE service_id = ? ORDER BY id DESC LIMIT ?",
            (service_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_check(self, service_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM checks WHERE service_id = ? ORDER BY id DESC LIMIT 1",
            (service_id,),
        ).fetchone()
        return dict(row) if row else None

    def set_maintenance(self, service_id: str, enabled: bool, reason: str | None = None) -> dict[str, Any]:
        self.conn.execute(
            """
            UPDATE services
            SET maintenance = ?, maintenance_reason = ?, updated_at_utc = ?
            WHERE service_id = ?
            """,
            (1 if enabled else 0, reason if enabled else None, utc_now_iso(), service_id),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM services WHERE service_id = ?", (service_id,)).fetchone()
        return dict(row)

    def set_latency_threshold(self, service_id: str, max_latency_ms: int) -> dict[str, Any]:
        self.conn.execute(
            "UPDATE services SET max_latency_ms = ?, updated_at_utc = ? WHERE service_id = ?",
            (int(max_latency_ms), utc_now_iso(), service_id),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM services WHERE service_id = ?", (service_id,)).fetchone()
        return dict(row)

    def add_note(self, text: str, *, service_id: str | None = None, severity: str = "info") -> dict[str, Any]:
        now = utc_now_iso()
        cur = self.conn.execute(
            "INSERT INTO incident_notes (service_id, severity, text, created_at_utc) VALUES (?, ?, ?, ?)",
            (service_id, severity, text.strip(), now),
        )
        self.conn.commit()
        return {
            "id": int(cur.lastrowid),
            "serviceId": service_id,
            "severity": severity,
            "text": text.strip(),
            "createdAtMsk": format_msk(now),
        }

    def list_notes(self, service_id: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        if service_id:
            rows = self.conn.execute(
                "SELECT * FROM incident_notes WHERE service_id = ? ORDER BY id DESC LIMIT ?",
                (service_id, int(limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM incident_notes ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "serviceId": r["service_id"],
                "severity": r["severity"],
                "text": r["text"],
                "createdAtMsk": format_msk(r["created_at_utc"]),
            }
            for r in rows
        ]

    def enqueue_notification(self, *, idempotency_key: str, kind: str, payload: dict[str, Any]) -> bool:
        """Идемпотентная постановка алерта в очередь. Возвращает True, если запись новая."""
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO notifications_outbox
                (idempotency_key, kind, payload_json, status, created_at_utc)
            VALUES (?, ?, ?, 'pending', ?)
            """,
            (idempotency_key, kind, json.dumps(payload, ensure_ascii=False), utc_now_iso()),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_pending_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM notifications_outbox WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json"))
            out.append(d)
        return out

    def mark_notification_sent(self, notification_id: int) -> None:
        self.conn.execute(
            "UPDATE notifications_outbox SET status = 'sent', sent_at_utc = ?, last_error = NULL WHERE id = ?",
            (utc_now_iso(), int(notification_id)),
        )
        self.conn.commit()

    def mark_notification_error(self, notification_id: int, error_message: str) -> None:
        self.conn.execute(
            "UPDATE notifications_outbox SET last_error = ? WHERE id = ?",
            (error_message[:500], int(notification_id)),
        )
        self.conn.commit()

    def stats(self) -> dict[str, Any]:
        services_count = self.conn.execute("SELECT COUNT(*) FROM services").fetchone()[0]
        checks_count = self.conn.execute("SELECT COUNT(*) FROM checks").fetchone()[0]
        pending_count = self.conn.execute(
            "SELECT COUNT(*) FROM notifications_outbox WHERE status = 'pending'"
        ).fetchone()[0]
        last_check = self.conn.execute(
            "SELECT checked_at_utc FROM checks ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {
            "servicesCount": services_count,
            "checksCount": checks_count,
            "pendingNotifications": pending_count,
            "lastCheckAtMsk": format_msk(last_check[0]) if last_check else None,
        }
