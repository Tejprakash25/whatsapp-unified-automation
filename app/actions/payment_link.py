"""Create an advance-payment link for a persisted booking."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from urllib.parse import urlencode

import httpx

from app.actions.base import ActionContext, ActionResult, BaseAction


class CreatePaymentLinkAction(BaseAction):
    action_type = "create_payment_link"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        if not ctx.booking:
            return ActionResult(self.action_type, "skipped", "No booking was created")

        payment_cfg = ctx.tenant.payment
        percent = int(action_cfg.get("advance_percent", payment_cfg.get("advance_percent", 25)))
        total_amount = int(ctx.booking.get("total_amount", 0))
        advance_amount = max(1, round(total_amount * percent / 100))
        booking_ref = str(ctx.booking["booking_ref"])
        provider = str(action_cfg.get("provider", payment_cfg.get("provider", "razorpay"))).lower()
        payment_ref = booking_ref
        hold_minutes = int(ctx.tenant.payment.get("hold_minutes", 45))
        payment_expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=hold_minutes)
        ).isoformat()

        if ctx.whatsapp.is_mock:
            payment_url = f"https://rzp.io/i/mock-{uuid.uuid4().hex[:10]}"
        elif provider == "upi" and payment_cfg.get("upi_vpa"):
            query = urlencode(
                {
                    "pa": payment_cfg["upi_vpa"],
                    "pn": ctx.tenant.business["name"],
                    "am": f"{advance_amount:.2f}",
                    "cu": ctx.tenant.business.get("currency", "INR"),
                    "tn": f"Booking {booking_ref}",
                }
            )
            payment_url = f"upi://pay?{query}"
        else:
            if not ctx.settings.razorpay_key_id or not ctx.settings.razorpay_key_secret:
                return ActionResult(
                    self.action_type,
                    "failed",
                    "Live Razorpay credentials are not configured",
                )
            payload = {
                "amount": advance_amount * 100,
                "currency": ctx.tenant.business.get("currency", "INR"),
                "accept_partial": False,
                "reference_id": booking_ref,
                "description": f"{ctx.tenant.business['name']} booking advance",
                "customer": {"contact": ctx.phone},
                "notify": {"sms": False, "email": False},
                "notes": {"tenant_id": ctx.tenant.tenant_id, "booking_ref": booking_ref},
            }
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    "https://api.razorpay.com/v1/payment_links",
                    auth=(ctx.settings.razorpay_key_id, ctx.settings.razorpay_key_secret),
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
            payment_url = str(data["short_url"])

        saved = ctx.db.set_booking_payment_link(
            ctx.tenant.tenant_id,
            int(ctx.booking["id"]),
            payment_ref,
            "pending_advance",
            advance_amount,
            total_amount,
            payment_expires_at,
        )
        if saved:
            ctx.booking.update(saved)
        await ctx.whatsapp.send_text(
            ctx.tenant,
            ctx.phone,
            (
                f"To confirm your stay, please pay the {percent}% advance of "
                f"{ctx.tenant.currency_symbol}{advance_amount:,} here: {payment_url}\n"
                f"Booking reference: {booking_ref}"
            ),
        )
        return ActionResult(
            self.action_type,
            "success",
            "Advance payment link sent",
            {
                "payment_ref": payment_ref,
                "payment_url": payment_url,
                "advance_amount": advance_amount,
            },
        )
