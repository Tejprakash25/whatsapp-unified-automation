"""Multi-tenant SQLite persistence layer with atomic slot locking and unified collected_data."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class SlotConflictError(Exception):
    """Raised when a resource time slot is already booked for a tenant."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Tenant-scoped SQLite storage designed for clean migration to PostgreSQL."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    tenant_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS contacts (
                    tenant_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    full_name TEXT DEFAULT '',
                    last_inbound_at TEXT,
                    bot_paused INTEGER NOT NULL DEFAULT 0,
                    handoff_reason TEXT DEFAULT '',
                    handoff_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, phone)
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    tenant_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'IDLE',
                    step_index INTEGER NOT NULL DEFAULT 0,
                    collected_data_json TEXT NOT NULL DEFAULT '{}',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, phone)
                );

                CREATE TABLE IF NOT EXISTS leads_bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    booking_ref TEXT NOT NULL,
                    contact_phone TEXT NOT NULL,
                    contact_name TEXT DEFAULT '',
                    resource_id TEXT DEFAULT '',
                    resource_name TEXT DEFAULT '',
                    fee INTEGER NOT NULL DEFAULT 0,
                    start_iso TEXT DEFAULT '',
                    end_iso TEXT DEFAULT '',
                    collected_data_json TEXT NOT NULL DEFAULT '{}',
                    actions_log_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'confirmed',
                    calendar_event_id TEXT DEFAULT '',
                    calendar_sync_status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (tenant_id, booking_ref)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_slot
                ON leads_bookings (tenant_id, resource_id, start_iso)
                WHERE status = 'confirmed' AND start_iso != '';

                CREATE INDEX IF NOT EXISTS idx_leads_bookings_tenant_phone
                ON leads_bookings (tenant_id, contact_phone, start_iso);

                CREATE INDEX IF NOT EXISTS idx_leads_bookings_tenant_start
                ON leads_bookings (tenant_id, start_iso, status);

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    booking_id INTEGER NOT NULL,
                    offset_hours INTEGER NOT NULL,
                    send_at_iso TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sent_at_iso TEXT,
                    error_message TEXT DEFAULT '',
                    FOREIGN KEY (booking_id) REFERENCES leads_bookings(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders (status, send_at_iso);

                CREATE TABLE IF NOT EXISTS conversation_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    raw_payload_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_logs_tenant_phone
                ON conversation_logs (tenant_id, phone, id);

                CREATE TABLE IF NOT EXISTS handoffs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_handoffs_tenant_status
                ON handoffs (tenant_id, status, created_at);
                """
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Idempotency (Tenant-Scoped Message-ID Deduplication)
    # ------------------------------------------------------------------
    def claim_message_id(self, tenant_id: str, message_id: str, phone: str) -> bool:
        """Atomically record (tenant_id, message_id). Returns False if duplicate."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages (tenant_id, message_id, phone, received_at)
                VALUES (?, ?, ?, ?)
                """,
                (tenant_id, message_id, phone, utc_now_iso()),
            )
            conn.execute("COMMIT;")
            return cur.rowcount == 1
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Contacts & Human Handoff State
    # ------------------------------------------------------------------
    def upsert_contact_inbound(self, tenant_id: str, phone: str) -> Dict[str, Any]:
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO contacts (tenant_id, phone, last_inbound_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, phone) DO UPDATE SET
                    last_inbound_at = excluded.last_inbound_at,
                    updated_at = excluded.updated_at
                """,
                (tenant_id, phone, now, now, now),
            )
            row = conn.execute(
                "SELECT * FROM contacts WHERE tenant_id = ? AND phone = ?",
                (tenant_id, phone),
            ).fetchone()
            conn.execute("COMMIT;")
            return dict(row)
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_contact(self, tenant_id: str, phone: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM contacts WHERE tenant_id = ? AND phone = ?",
                (tenant_id, phone),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def update_contact_name(self, tenant_id: str, phone: str, full_name: str) -> None:
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO contacts (tenant_id, phone, full_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, phone) DO UPDATE SET
                    full_name = excluded.full_name,
                    updated_at = excluded.updated_at
                """,
                (tenant_id, phone, full_name, now, now),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def set_bot_paused(
        self, tenant_id: str, phone: str, paused: bool, reason: str = ""
    ) -> Optional[int]:
        now = utc_now_iso()
        conn = self._connect()
        handoff_id: Optional[int] = None
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO contacts (
                    tenant_id, phone, bot_paused, handoff_reason, handoff_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, phone) DO UPDATE SET
                    bot_paused = excluded.bot_paused,
                    handoff_reason = excluded.handoff_reason,
                    handoff_at = CASE WHEN excluded.bot_paused = 1 THEN excluded.handoff_at ELSE NULL END,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    phone,
                    1 if paused else 0,
                    reason if paused else "",
                    now if paused else None,
                    now,
                    now,
                ),
            )
            if paused:
                cur = conn.execute(
                    """
                    INSERT INTO handoffs (tenant_id, phone, reason, status, created_at)
                    VALUES (?, ?, ?, 'open', ?)
                    """,
                    (tenant_id, phone, reason or "Requested human staff", now),
                )
                handoff_id = int(cur.lastrowid)
            else:
                conn.execute(
                    """
                    UPDATE handoffs
                    SET status = 'resolved', resolved_at = ?
                    WHERE tenant_id = ? AND phone = ? AND status = 'open'
                    """,
                    (now, tenant_id, phone),
                )
            conn.execute("COMMIT;")
            return handoff_id
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def list_open_handoffs(self, tenant_id: str) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT h.*, c.full_name
                FROM handoffs h
                LEFT JOIN contacts c ON c.tenant_id = h.tenant_id AND c.phone = h.phone
                WHERE h.tenant_id = ? AND h.status = 'open'
                ORDER BY h.created_at DESC
                """,
                (tenant_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Generic Conversations State Storage
    # ------------------------------------------------------------------
    def get_conversation(
        self, tenant_id: str, phone: str
    ) -> Tuple[str, int, Dict[str, Any], Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT state, step_index, collected_data_json, meta_json
                FROM conversations
                WHERE tenant_id = ? AND phone = ?
                """,
                (tenant_id, phone),
            ).fetchone()
            if not row:
                return "IDLE", 0, {}, {}
            return (
                row["state"],
                int(row["step_index"]),
                json.loads(row["collected_data_json"] or "{}"),
                json.loads(row["meta_json"] or "{}"),
            )
        finally:
            conn.close()

    def set_conversation(
        self,
        tenant_id: str,
        phone: str,
        state: str,
        step_index: int = 0,
        collected_data: Optional[Dict[str, Any]] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO conversations (
                    tenant_id, phone, state, step_index, collected_data_json, meta_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, phone) DO UPDATE SET
                    state = excluded.state,
                    step_index = excluded.step_index,
                    collected_data_json = excluded.collected_data_json,
                    meta_json = excluded.meta_json,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    phone,
                    state,
                    step_index,
                    json.dumps(collected_data or {}, ensure_ascii=False),
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def clear_conversation(self, tenant_id: str, phone: str) -> None:
        self.set_conversation(tenant_id, phone, "IDLE", 0, {}, {})

    # ------------------------------------------------------------------
    # Atomic Lead & Slot Bookings
    # ------------------------------------------------------------------
    def get_booked_starts(
        self, tenant_id: str, resource_id: str, start_from_iso: str, start_to_iso: str
    ) -> set[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT start_iso FROM leads_bookings
                WHERE tenant_id = ?
                  AND resource_id = ?
                  AND status = 'confirmed'
                  AND start_iso >= ?
                  AND start_iso <= ?
                """,
                (tenant_id, resource_id, start_from_iso, start_to_iso),
            ).fetchall()
            return {r["start_iso"] for r in rows}
        finally:
            conn.close()

    def create_lead_booking_atomic(
        self,
        *,
        tenant_id: str,
        contact_phone: str,
        contact_name: str,
        resource_id: str,
        resource_name: str,
        fee: int,
        start_iso: str,
        end_iso: str,
        collected_data: Dict[str, Any],
        reminder_offsets_hours: List[int],
    ) -> Dict[str, Any]:
        """Atomically persist lead + slot booking with unique slot lock & reminders."""
        now = utc_now_iso()
        prefix = tenant_id[:3].upper()
        booking_ref = f"{prefix}-{uuid.uuid4().hex[:6].upper()}"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if resource_id and start_iso:
                existing = conn.execute(
                    """
                    SELECT id FROM leads_bookings
                    WHERE tenant_id = ? AND resource_id = ? AND start_iso = ? AND status = 'confirmed'
                    """,
                    (tenant_id, resource_id, start_iso),
                ).fetchone()
                if existing:
                    conn.execute("ROLLBACK;")
                    raise SlotConflictError(
                        f"Slot {start_iso} for {resource_id} ({tenant_id}) is already booked."
                    )

            cur = conn.execute(
                """
                INSERT INTO leads_bookings (
                    tenant_id, booking_ref, contact_phone, contact_name,
                    resource_id, resource_name, fee, start_iso, end_iso,
                    collected_data_json, actions_log_json, status,
                    calendar_event_id, calendar_sync_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 'confirmed', '', 'pending', ?, ?)
                """,
                (
                    tenant_id,
                    booking_ref,
                    contact_phone,
                    contact_name,
                    resource_id,
                    resource_name,
                    fee,
                    start_iso,
                    end_iso,
                    json.dumps(collected_data, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            booking_id = int(cur.lastrowid)

            if start_iso:
                start_dt = datetime.fromisoformat(start_iso)
                for offset_h in reminder_offsets_hours:
                    send_dt = start_dt - timedelta(hours=offset_h)
                    if send_dt > datetime.now(start_dt.tzinfo):
                        conn.execute(
                            """
                            INSERT INTO reminders (tenant_id, booking_id, offset_hours, send_at_iso, status)
                            VALUES (?, ?, ?, ?, 'pending')
                            """,
                            (
                                tenant_id,
                                booking_id,
                                offset_h,
                                send_dt.astimezone(timezone.utc).isoformat(),
                            ),
                        )

            row = conn.execute(
                "SELECT * FROM leads_bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            conn.execute("COMMIT;")
            return self._hydrate_booking(dict(row))
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK;")
            raise SlotConflictError(
                f"Slot {start_iso} for {resource_id} ({tenant_id}) is already booked."
            ) from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _hydrate_booking(self, row: Dict[str, Any]) -> Dict[str, Any]:
        row["collected_data"] = json.loads(row.get("collected_data_json") or "{}")
        row["actions_log"] = json.loads(row.get("actions_log_json") or "[]")
        return row

    def update_booking_actions_log(
        self, booking_id: int, actions_log: List[Dict[str, Any]]
    ) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE leads_bookings SET actions_log_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(actions_log, ensure_ascii=False), utc_now_iso(), booking_id),
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    def update_calendar_sync(
        self, booking_id: int, event_id: str, sync_status: str
    ) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE leads_bookings
                SET calendar_event_id = ?, calendar_sync_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (event_id, sync_status, utc_now_iso(), booking_id),
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    def reschedule_booking_atomic(
        self,
        tenant_id: str,
        booking_id: int,
        new_start_iso: str,
        new_end_iso: str,
        reminder_offsets_hours: List[int],
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        new_start_dt = datetime.fromisoformat(new_start_iso)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            appt = conn.execute(
                "SELECT * FROM leads_bookings WHERE id = ? AND tenant_id = ? AND status = 'confirmed'",
                (booking_id, tenant_id),
            ).fetchone()
            if not appt:
                conn.execute("ROLLBACK;")
                raise ValueError("Active booking not found.")

            conflict = conn.execute(
                """
                SELECT id FROM leads_bookings
                WHERE tenant_id = ? AND resource_id = ? AND start_iso = ? AND status = 'confirmed' AND id != ?
                """,
                (tenant_id, appt["resource_id"], new_start_iso, booking_id),
            ).fetchone()
            if conflict:
                conn.execute("ROLLBACK;")
                raise SlotConflictError("Requested reschedule slot is already taken.")

            conn.execute(
                """
                UPDATE leads_bookings
                SET start_iso = ?, end_iso = ?, calendar_sync_status = 'pending', updated_at = ?
                WHERE id = ?
                """,
                (new_start_iso, new_end_iso, now, booking_id),
            )
            conn.execute(
                "UPDATE reminders SET status = 'cancelled' WHERE booking_id = ? AND status = 'pending'",
                (booking_id,),
            )
            for offset_h in reminder_offsets_hours:
                send_dt = new_start_dt - timedelta(hours=offset_h)
                if send_dt > datetime.now(new_start_dt.tzinfo):
                    conn.execute(
                        """
                        INSERT INTO reminders (tenant_id, booking_id, offset_hours, send_at_iso, status)
                        VALUES (?, ?, ?, ?, 'pending')
                        """,
                        (
                            tenant_id,
                            booking_id,
                            offset_h,
                            send_dt.astimezone(timezone.utc).isoformat(),
                        ),
                    )
            updated = conn.execute(
                "SELECT * FROM leads_bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            conn.execute("COMMIT;")
            return self._hydrate_booking(dict(updated))
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK;")
            raise SlotConflictError("Requested reschedule slot is already taken.") from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def cancel_booking(self, tenant_id: str, booking_id: int) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            appt = conn.execute(
                "SELECT * FROM leads_bookings WHERE id = ? AND tenant_id = ?",
                (booking_id, tenant_id),
            ).fetchone()
            if not appt:
                conn.execute("ROLLBACK;")
                return None
            conn.execute(
                "UPDATE leads_bookings SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (now, booking_id),
            )
            conn.execute(
                "UPDATE reminders SET status = 'cancelled' WHERE booking_id = ? AND status = 'pending'",
                (booking_id,),
            )
            updated = conn.execute(
                "SELECT * FROM leads_bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            conn.execute("COMMIT;")
            return self._hydrate_booking(dict(updated))
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_upcoming_bookings(
        self, tenant_id: str, phone: str, now_iso: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        cutoff = now_iso or utc_now_iso()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM leads_bookings
                WHERE tenant_id = ? AND contact_phone = ? AND status = 'confirmed' AND start_iso >= ?
                ORDER BY start_iso ASC
                """,
                (tenant_id, phone, cutoff),
            ).fetchall()
            return [self._hydrate_booking(dict(r)) for r in rows]
        finally:
            conn.close()

    def get_booking_by_ref(
        self, tenant_id: str, booking_ref: str
    ) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM leads_bookings WHERE tenant_id = ? AND booking_ref = ?",
                (tenant_id, booking_ref),
            ).fetchone()
            return self._hydrate_booking(dict(row)) if row else None
        finally:
            conn.close()

    def get_daily_bookings(self, tenant_id: str, date_prefix: str) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM leads_bookings
                WHERE tenant_id = ? AND start_iso LIKE ?
                ORDER BY start_iso ASC
                """,
                (tenant_id, f"{date_prefix}%"),
            ).fetchall()
            return [self._hydrate_booking(dict(r)) for r in rows]
        finally:
            conn.close()

    def export_daily_schedule_csv(self, tenant_id: str, date_prefix: str) -> str:
        rows = self.get_daily_bookings(tenant_id, date_prefix)
        output = io.StringIO()
        fieldnames = [
            "tenant_id",
            "booking_ref",
            "status",
            "start_iso",
            "end_iso",
            "resource_name",
            "contact_name",
            "contact_phone",
            "fee",
            "collected_data_json",
            "calendar_sync_status",
        ]
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
        return output.getvalue()

    # ------------------------------------------------------------------
    # Reminders
    # ------------------------------------------------------------------
    def get_due_reminders(
        self, now_utc_iso: Optional[str] = None, tenant_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        cutoff = now_utc_iso or utc_now_iso()
        conn = self._connect()
        try:
            if tenant_id:
                rows = conn.execute(
                    """
                    SELECT r.id AS reminder_id, r.offset_hours, r.send_at_iso,
                           b.*, c.last_inbound_at
                    FROM reminders r
                    JOIN leads_bookings b ON b.id = r.booking_id
                    LEFT JOIN contacts c ON c.tenant_id = b.tenant_id AND c.phone = b.contact_phone
                    WHERE r.status = 'pending'
                      AND b.status = 'confirmed'
                      AND r.tenant_id = ?
                      AND r.send_at_iso <= ?
                    ORDER BY r.send_at_iso ASC
                    """,
                    (tenant_id, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.id AS reminder_id, r.offset_hours, r.send_at_iso,
                           b.*, c.last_inbound_at
                    FROM reminders r
                    JOIN leads_bookings b ON b.id = r.booking_id
                    LEFT JOIN contacts c ON c.tenant_id = b.tenant_id AND c.phone = b.contact_phone
                    WHERE r.status = 'pending'
                      AND b.status = 'confirmed'
                      AND r.send_at_iso <= ?
                    ORDER BY r.send_at_iso ASC
                    """,
                    (cutoff,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def mark_reminder_status(
        self, reminder_id: int, status: str, error_message: str = ""
    ) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE reminders
                SET status = ?, sent_at_iso = ?, error_message = ?
                WHERE id = ?
                """,
                (
                    status,
                    utc_now_iso() if status == "sent" else None,
                    error_message,
                    reminder_id,
                ),
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Conversation Logs
    # ------------------------------------------------------------------
    def log_message(
        self,
        tenant_id: str,
        phone: str,
        direction: str,
        message_type: str,
        content: str,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> int:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT INTO conversation_logs (
                    tenant_id, phone, direction, message_type, content, raw_payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    phone,
                    direction,
                    message_type,
                    content,
                    json.dumps(raw_payload or {}, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            conn.execute("COMMIT;")
            return int(cur.lastrowid)
        finally:
            conn.close()

    def get_conversation_logs(
        self, tenant_id: str, phone: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if phone:
                rows = conn.execute(
                    """
                    SELECT * FROM conversation_logs
                    WHERE tenant_id = ? AND phone = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tenant_id, phone, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM conversation_logs
                    WHERE tenant_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tenant_id, limit),
                ).fetchall()
            return [dict(r) for r in reversed(rows)]
        finally:
            conn.close()
