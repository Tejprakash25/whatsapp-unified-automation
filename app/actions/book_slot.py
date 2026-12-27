"""book_slot action: Atomic SQLite booking + Google Calendar sync + reminders."""

from __future__ import annotations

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
            fee=int(resource["fee"]) if resource else 0,
            start_iso=slot.get("start_iso", ""),
            end_iso=slot.get("end_iso", ""),
            collected_data=collected,
            reminder_offsets_hours=list(
                ctx.tenant.scheduling.get("reminder_offsets_hours", [24, 2])
            ),
        )

        cal_id = resource["calendar_id"] if resource else "primary"
        event_id, sync_status = ctx.calendar_sync.create_event(
            ctx.tenant, booking, cal_id
        )
        ctx.db.update_calendar_sync(booking["id"], event_id, sync_status)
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
