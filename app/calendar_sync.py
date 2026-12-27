"""Tenant-aware Google Calendar sync with graceful fallback when offline or unconfigured."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Tuple

from app.config import AppSettings, TenantConfig

logger = logging.getLogger(__name__)


class CalendarSyncService:
    """Syncs confirmed bookings to Google Calendar without blocking local booking."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._service: Any = None

    def _get_service(self) -> Any:
        if not self.settings.google_calendar_enabled:
            return None
        if self._service is not None:
            return self._service

        cred_path = Path(self.settings.google_service_account_json)
        if not cred_path.exists():
            logger.warning(
                "Google Calendar enabled, but credentials missing at %s. Falling back to local SQLite.",
                cred_path,
            )
            return None

        try:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build

            creds = service_account.Credentials.from_service_account_file(
                str(cred_path),
                scopes=["https://www.googleapis.com/auth/calendar"],
            )
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
            return self._service
        except Exception as exc:
            logger.warning("Google Calendar init failed (%s). Using local fallback.", exc)
            return None

    def create_event(
        self, tenant: TenantConfig, booking: Dict[str, Any], calendar_id: str
    ) -> Tuple[str, str]:
        service = self._get_service()
        if service is None or not booking.get("start_iso"):
            return "", "local_only"

        tz_name = tenant.business.get("timezone", "Asia/Kolkata")
        collected = booking.get("collected_data", {})
        details = "\n".join(
            f"{k}: {v}" for k, v in collected.items() if k not in {"slot", "resource_id"}
        )
        event_body = {
            "summary": f"[{booking['booking_ref']}] {booking['contact_name']} — {booking['resource_name']}",
            "location": tenant.business.get("address", ""),
            "description": (
                f"Tenant: {tenant.business['name']} ({tenant.tenant_id})\n"
                f"Booking Ref: {booking['booking_ref']}\n"
                f"Phone: {booking['contact_phone']}\n"
                f"Resource: {booking['resource_name']}\n"
                f"{details}"
            ),
            "start": {"dateTime": booking["start_iso"], "timeZone": tz_name},
            "end": {"dateTime": booking["end_iso"], "timeZone": tz_name},
        }
        target_cal = calendar_id or self.settings.google_default_calendar_id
        try:
            created = (
                service.events().insert(calendarId=target_cal, body=event_body).execute()
            )
            return str(created.get("id", "")), "synced"
        except Exception as exc:
            logger.error(
                "Google Calendar insert failed for %s: %s. Marked pending_retry.",
                booking["booking_ref"],
                exc,
            )
            return "", "pending_retry"

    def update_event(
        self, tenant: TenantConfig, booking: Dict[str, Any], calendar_id: str
    ) -> Tuple[str, str]:
        service = self._get_service()
        if service is None:
            return booking.get("calendar_event_id", ""), "local_only"

        event_id = booking.get("calendar_event_id", "")
        if not event_id:
            return self.create_event(tenant, booking, calendar_id)

        tz_name = tenant.business.get("timezone", "Asia/Kolkata")
        target_cal = calendar_id or self.settings.google_default_calendar_id
        try:
            service.events().patch(
                calendarId=target_cal,
                eventId=event_id,
                body={
                    "start": {"dateTime": booking["start_iso"], "timeZone": tz_name},
                    "end": {"dateTime": booking["end_iso"], "timeZone": tz_name},
                },
            ).execute()
            return event_id, "synced"
        except Exception as exc:
            logger.error("Google Calendar update failed (%s). Marked pending_retry.", exc)
            return event_id, "pending_retry"

    def delete_event(
        self, tenant: TenantConfig, booking: Dict[str, Any], calendar_id: str
    ) -> None:
        service = self._get_service()
        event_id = booking.get("calendar_event_id", "")
        if service is None or not event_id:
            return
        target_cal = calendar_id or self.settings.google_default_calendar_id
        try:
            service.events().delete(calendarId=target_cal, eventId=event_id).execute()
        except Exception as exc:
            logger.warning("Google Calendar delete failed for %s: %s", event_id, exc)
