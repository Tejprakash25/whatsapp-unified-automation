"""webhook_push action: Pushes qualified lead/booking JSON to external CRM, Sheets, or n8n."""

from __future__ import annotations

import logging
from typing import Any, Dict

import httpx

from app.actions.base import ActionContext, ActionResult, BaseAction

logger = logging.getLogger(__name__)


class WebhookPushAction(BaseAction):
    action_type = "webhook_push"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        target_url = str(action_cfg.get("url", "")).strip()
        payload = {
            "event": "intake_completed",
            "tenant_id": ctx.tenant.tenant_id,
            "niche": ctx.tenant.niche,
            "business_name": ctx.tenant.business["name"],
            "contact_phone": ctx.phone,
            "booking_ref": ctx.booking["booking_ref"] if ctx.booking else "",
            "resource_name": ctx.booking["resource_name"] if ctx.booking else "",
            "start_iso": ctx.booking["start_iso"] if ctx.booking else "",
            "collected_data": ctx.collected_data,
        }

        if not target_url:
            return ActionResult(
                action_type=self.action_type,
                status="skipped",
                detail="No webhook URL configured for tenant",
                data={"payload_preview": payload["event"]},
            )

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(target_url, json=payload)
                resp.raise_for_status()
            return ActionResult(
                action_type=self.action_type,
                status="success",
                detail=f"Delivered to {target_url} (HTTP {resp.status_code})",
            )
        except Exception as exc:
            logger.warning("webhook_push failed for %s: %s", ctx.tenant.tenant_id, exc)
            return ActionResult(
                action_type=self.action_type,
                status="failed",
                detail=str(exc),
            )
