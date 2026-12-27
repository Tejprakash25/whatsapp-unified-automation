"""notify_staff action: Alerts business staff via webhook or WhatsApp on new leads & handoffs."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict

import httpx

from app.actions.base import ActionContext, ActionResult, BaseAction

logger = logging.getLogger(__name__)


class NotifyStaffAction(BaseAction):
    action_type = "notify_staff"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        event_name = str(action_cfg.get("event", "new_lead_or_booking"))
        webhook_url = (
            str(action_cfg.get("url", "")).strip()
            or str(ctx.tenant.handoff.get("staff_alert_webhook_url", "")).strip()
            or ctx.settings.staff_alert_webhook_url
        )
        staff_wa = str(
            action_cfg.get("staff_whatsapp_number")
            or ctx.tenant.handoff.get("staff_whatsapp_number", "")
            or os.getenv(
                f"TENANT_{ctx.tenant.tenant_id.upper()}_STAFF_WHATSAPP_NUMBER", ""
            )
        ).strip()

        alert_payload = {
            "event": event_name,
            "tenant_id": ctx.tenant.tenant_id,
            "business": ctx.tenant.business["name"],
            "contact_phone": ctx.phone,
            "booking_ref": ctx.booking["booking_ref"] if ctx.booking else "",
            "resource_name": ctx.booking["resource_name"] if ctx.booking else "",
            "collected_data": ctx.collected_data,
            "extra": ctx.extra,
        }

        delivered_channels = []
        if webhook_url:
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.post(webhook_url, json=alert_payload)
                    resp.raise_for_status()
                delivered_channels.append("webhook")
            except Exception as exc:
                logger.warning("Staff webhook alert failed (%s): %s", ctx.tenant.tenant_id, exc)

        if staff_wa:
            summary = (
                f"🔔 *[{ctx.tenant.business['name']}] {event_name}*\n"
                f"Contact: {ctx.phone}\n"
                f"Ref: {alert_payload['booking_ref'] or 'N/A'}\n"
                f"Details: {ctx.collected_data or ctx.extra}"
            )
            await ctx.whatsapp.send_text(ctx.tenant, staff_wa, summary)
            delivered_channels.append("whatsapp")

        if not delivered_channels:
            logger.info(
                "[STAFF ALERT | %s] %s -> %s",
                ctx.tenant.tenant_id,
                event_name,
                alert_payload,
            )
            return ActionResult(
                action_type=self.action_type,
                status="skipped",
                detail="Logged locally (no external staff webhook or WhatsApp configured)",
            )

        return ActionResult(
            action_type=self.action_type,
            status="success",
            detail=f"Notified staff via {', '.join(delivered_channels)}",
        )
