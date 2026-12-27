"""book_slot action: Atomic SQLite booking + Google Calendar sync + reminders."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Dict

from app.actions.base import ActionContext, ActionResult, BaseAction


class BookSlotAction(BaseAction):
    action_type = "book_slot"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        collected = ctx.collected_data
        resource_id = str(collected.get("resource_id", ""))
        resource = ctx.tenant.get_resource(resource_id) if resource_id else None
        slot = collected.get("slot") or {}
        booking_mode = ctx.tenant.booking_mode
        pricing = ctx.tenant.pricing
        total_amount = 0
        room_count = 1
        start_iso = slot.get("start_iso", "")
        end_iso = slot.get("end_iso", "")
        if booking_mode == "inquiry_or_capacity":
            check_in = date.fromisoformat(str(collected[pricing.get("check_in_key", "check_in")]))
            check_out = date.fromisoformat(str(collected[pricing.get("check_out_key", "check_out")]))
            room_count = max(1, int(collected.get(pricing.get("quantity_key", "rooms"), 1)))
            start_iso = datetime.combine(check_in, time.min, tzinfo=ctx.tenant.timezone).isoformat()
            end_iso = datetime.combine(check_out, time.min, tzinfo=ctx.tenant.timezone).isoformat()
            if resource:
                rates = resource.get("rates", {})
                weekday_rate = int(rates.get("weekday", resource.get("fee", 0)))
                weekend_rate = int(rates.get("weekend", weekday_rate))
                nights = (check_out - check_in).days
                if nights < 1:
                    raise ValueError("Check-out date must be after check-in date.")
                total_amount = sum(
                    weekend_rate if (check_in + timedelta(days=offset)).weekday() >= 5 else weekday_rate
                    for offset in range(nights)
                ) * room_count
        payment_status = (
            "pending_advance" if ctx.tenant.payment.get("advance_percent") else "not_required"
        )
        contact_name = str(
            collected.get("full_name")
            or collected.get("parent_name")
            or collected.get("patient_name")
            or collected.get("name")
            or "Guest"
        )

        # Raises SlotConflictError on race condition so state machine can offer nearest slots
        booking = ctx.db.create_lead_booking_atomic(
            tenant_id=ctx.tenant.tenant_id,
            contact_phone=ctx.phone,
            contact_name=contact_name,
            resource_id=resource["id"] if resource else "",
            resource_name=resource["name"] if resource else "",
            fee=total_amount or (int(resource["fee"]) if resource else 0),
            start_iso=start_iso,
            end_iso=end_iso,
            collected_data=collected,
            reminder_offsets_hours=list(
                ctx.tenant.scheduling.get("reminder_offsets_hours", [24, 2])
            ),
            booking_mode=booking_mode,
            room_count=room_count,
            capacity=int(resource.get("capacity", 1)) if resource else 1,
            total_amount=total_amount,
            payment_status=payment_status,
        )

        cal_id = resource["calendar_id"] if resource else "primary"
        event_id, sync_status = ctx.calendar_sync.create_event(
            ctx.tenant, booking, cal_id
        )
        ctx.db.update_calendar_sync(
            ctx.tenant.tenant_id, booking["id"], event_id, sync_status
        )
        booking["calendar_event_id"] = event_id
        booking["calendar_sync_status"] = sync_status
        ctx.booking = booking

        return ActionResult(
            action_type=self.action_type,
            status="success",
            detail=f"Booked {booking['booking_ref']} (calendar={sync_status})",
            data={
                "booking_id": booking["id"],
                "booking_ref": booking["booking_ref"],
                "calendar_sync_status": sync_status,
            },
        )
