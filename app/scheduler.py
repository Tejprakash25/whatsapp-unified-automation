"""Multi-tenant automated 24h & 2h reminder scheduler and daily summary webhook push."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

import httpx

from app.config import AppSettings, TenantConfig, TenantRegistry
from app.database import Database
from app.date_parser import format_slot_human
from app.whatsapp_client import WhatsAppClient

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """Polls tenant-scoped SQLite reminders and sends session buttons or Meta templates."""

    def __init__(
        self,
        settings: AppSettings,
        registry: TenantRegistry,
        db: Database,
        whatsapp: WhatsAppClient,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.db = db
        self.whatsapp = whatsapp
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self) -> None:
        logger.info(
            "Multi-tenant ReminderScheduler started (poll=%ss).",
            self.settings.reminder_poll_seconds,
        )
        while not self._stop_event.is_set():
            try:
                await self.process_due_reminders_once()
                await self.process_expired_holds_once()
            except Exception as exc:
                logger.exception("Error in reminder loop: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.settings.reminder_poll_seconds,
                )
            except asyncio.TimeoutError:
                continue

    async def process_due_reminders_once(
        self,
        now_utc_iso: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        due_rows = self.db.get_due_reminders(
            now_utc_iso=now_utc_iso, tenant_id=tenant_id
        )
        results: List[Dict[str, Any]] = []

        for row in due_rows:
            reminder_id = int(row["reminder_id"])
            tid = row["tenant_id"]
            tenant = self.registry.get(tid)
            if not tenant:
                self.db.mark_reminder_status(
                    tid, reminder_id, "failed", f"Unknown tenant {tid}"
                )
                continue

            offset_h = int(row["offset_hours"])
            phone = row["contact_phone"]
            human_time = format_slot_human(row["start_iso"])
            ref = row["booking_ref"]

            tpl_key = "reminder_24h" if offset_h >= 12 else "reminder_2h"
            tpl_cfg = tenant.whatsapp_templates.get(
                tpl_key, {"name": f"{tid}_{tpl_key}", "language_code": "en"}
            )

            freeform_body = (
                f"⏰ *{tenant.booking_label} Reminder ({offset_h}h prior)*\n\n"
                f"Hello {row['contact_name']}, this is a reminder for your upcoming "
                f"{tenant.booking_label.lower()} at *{tenant.business['name']}*:\n"
                f"• *Ref:* `{ref}`\n"
                f"• *{tenant.resource_label}:* {row['resource_name']}\n"
                f"• *Date & Time:* {human_time}\n"
                f"• *Address:* {tenant.business.get('address', '')}"
            )
            buttons = [
                {"id": f"rem_confirm:{ref}", "title": "Confirm"},
                {"id": f"rem_reschedule:{ref}", "title": "Reschedule"},
                {"id": f"rem_cancel:{ref}", "title": "Cancel"},
            ]
            template_params = [
                row["contact_name"],
                row["resource_name"],
                human_time,
                ref,
            ]

            try:
                await self.whatsapp.send_session_or_template(
                    tenant=tenant,
                    to_phone=phone,
                    last_inbound_iso=row.get("last_inbound_at"),
                    freeform_body=freeform_body,
                    buttons=buttons,
                    template_name=tpl_cfg["name"],
                    template_language=tpl_cfg.get("language_code", "en"),
                    template_params=template_params,
                )
                self.db.mark_reminder_status(tid, reminder_id, "sent")
                results.append(
                    {
                        "tenant_id": tid,
                        "reminder_id": reminder_id,
                        "booking_ref": ref,
                        "status": "sent",
                    }
                )
            except Exception as exc:
                self.db.mark_reminder_status(tid, reminder_id, "failed", str(exc))
                results.append(
                    {
                        "tenant_id": tid,
                        "reminder_id": reminder_id,
                        "booking_ref": ref,
                        "status": "failed",
                        "error": str(exc),
                    }
                )

        return results

    async def process_expired_holds_once(
        self,
        now_utc_iso: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        expired = self.db.expire_unpaid_holds(
            now_iso=now_utc_iso,
            tenant_id=tenant_id,
        )
        results: List[Dict[str, Any]] = []
        for booking in expired:
            tenant = self.registry.get(booking["tenant_id"])
            if tenant:
                contact = self.db.get_contact(
                    booking["tenant_id"], booking["contact_phone"]
                )
                if not contact or not contact.get("bot_paused"):
                    await self.whatsapp.send_text(
                        tenant,
                        booking["contact_phone"],
                        (
                            f"Your unpaid room hold *{booking['booking_ref']}* has expired. "
                            "Please reply to check current availability and make a new booking request."
                        ),
                    )
            results.append(
                {
                    "tenant_id": booking["tenant_id"],
                    "booking_ref": booking["booking_ref"],
                    "status": "expired",
                }
            )
        return results

    async def push_daily_summary_webhook(
        self, tenant: TenantConfig, date_str: str
    ) -> Dict[str, Any]:
        bookings = self.db.get_daily_bookings(tenant.tenant_id, date_str)
        confirmed = [b for b in bookings if b["status"] == "confirmed"]
        cancelled = [b for b in bookings if b["status"] == "cancelled"]
        payload = {
            "event": "daily_schedule_summary",
            "tenant_id": tenant.tenant_id,
            "business": tenant.business["name"],
            "date": date_str,
            "total_bookings": len(bookings),
            "confirmed_count": len(confirmed),
            "cancelled_count": len(cancelled),
            "estimated_revenue": sum(int(b.get("fee", 0)) for b in confirmed),
            "currency": tenant.business.get("currency", "INR"),
            "bookings": confirmed,
        }
        webhook_url = self.settings.daily_summary_webhook_url
        if webhook_url:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(webhook_url, json=payload)
                resp.raise_for_status()
            payload["webhook_delivered"] = True
        else:
            payload["webhook_delivered"] = False
        return payload
