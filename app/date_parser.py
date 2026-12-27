"""Natural date/time parser and multi-tenant resource slot availability engine."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.config import TenantConfig
from app.database import Database

WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}

WEEKDAY_NAMES = [
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
]

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def parse_natural_datetime(
    text: str, tz: ZoneInfo, now: Optional[datetime] = None
) -> Tuple[Optional[date], Optional[time]]:
    """Parse natural date/time phrases like 'tomorrow 11 AM', 'Monday 5 PM', or '2026-11-22 10:00'."""
    raw = text.strip().lower()
    ref_now = now.astimezone(tz) if now else datetime.now(tz)
    today = ref_now.date()

    parsed_date: Optional[date] = None
    parsed_time: Optional[time] = None

    iso_match = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", raw)
    if iso_match:
        try:
            parsed_date = date(
                int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
            )
        except ValueError:
            pass

    if parsed_date is None:
        dmy_match = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b", raw)
        if dmy_match:
            day_i, mon_i = int(dmy_match.group(1)), int(dmy_match.group(2))
            yr_str = dmy_match.group(3)
            yr_i = (
                int(yr_str) + 2000
                if yr_str and len(yr_str) == 2
                else int(yr_str)
                if yr_str
                else today.year
            )
            try:
                candidate = date(yr_i, mon_i, day_i)
                if not yr_str and candidate < today:
                    candidate = date(yr_i + 1, mon_i, day_i)
                parsed_date = candidate
            except ValueError:
                pass

    if parsed_date is None:
        dm_match = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\b", raw)
        md_match = re.search(r"\b([a-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?\b", raw)
        if dm_match and dm_match.group(2) in MONTHS:
            try:
                candidate = date(today.year, MONTHS[dm_match.group(2)], int(dm_match.group(1)))
                if candidate < today:
                    candidate = date(today.year + 1, candidate.month, candidate.day)
                parsed_date = candidate
            except ValueError:
                pass
        elif md_match and md_match.group(1) in MONTHS:
            try:
                candidate = date(today.year, MONTHS[md_match.group(1)], int(md_match.group(2)))
                if candidate < today:
                    candidate = date(today.year + 1, candidate.month, candidate.day)
                parsed_date = candidate
            except ValueError:
                pass

    if parsed_date is None:
        if "day after tomorrow" in raw:
            parsed_date = today + timedelta(days=2)
        elif "tomorrow" in raw or "tmrw" in raw or "tom" in raw.split():
            parsed_date = today + timedelta(days=1)
        elif "today" in raw:
            parsed_date = today
        else:
            for wd_word, wd_idx in WEEKDAYS.items():
                if re.search(rf"\b{wd_word}\b", raw):
                    days_ahead = (wd_idx - today.weekday()) % 7
                    if days_ahead == 0 or "next " + wd_word in raw:
                        days_ahead = days_ahead or 7
                    parsed_date = today + timedelta(days=days_ahead)
                    break

    time_match = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", raw)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or 0)
        ampm = time_match.group(3)
        if 1 <= hour <= 12 and 0 <= minute <= 59:
            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            parsed_time = time(hour, minute)
    else:
        t24_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", raw)
        if t24_match:
            parsed_time = time(int(t24_match.group(1)), int(t24_match.group(2)))

    return parsed_date, parsed_time


def format_slot_human(start_iso: str) -> str:
    dt = datetime.fromisoformat(start_iso)
    return dt.strftime("%a, %d %b · %I:%M %p").replace(" 0", " ")


class SlotEngine:
    """Computes open slots and nearest alternatives for any tenant's generic resources."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def generate_available_slots(
        self,
        tenant: TenantConfig,
        resource_id: str,
        start_date: Optional[date] = None,
        days: int = 7,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, str]]:
        resource = tenant.get_resource(resource_id)
        if not resource:
            return []

        tz = tenant.timezone
        ref_now = now.astimezone(tz) if now else datetime.now(tz)
        lead_cutoff = ref_now + timedelta(
            minutes=int(tenant.scheduling.get("min_lead_minutes", 30))
        )
        horizon_days = int(tenant.scheduling.get("booking_horizon_days", 30))
        first_day = start_date or ref_now.date()
        last_day = min(
            first_day + timedelta(days=days - 1),
            ref_now.date() + timedelta(days=horizon_days),
        )

        range_start_iso = datetime.combine(first_day, time(0, 0), tzinfo=tz).isoformat()
        range_end_iso = datetime.combine(last_day, time(23, 59, 59), tzinfo=tz).isoformat()
        booked_starts = self.db.get_booked_starts(
            tenant.tenant_id, resource_id, range_start_iso, range_end_iso
        )

        slot_delta = timedelta(minutes=int(resource["slot_minutes"]))
        schedule = resource.get("schedule", {})
        slots: List[Dict[str, str]] = []

        cursor_day = first_day
        while cursor_day <= last_day:
            wd_name = WEEKDAY_NAMES[cursor_day.weekday()]
            for win_start, win_end in schedule.get(wd_name, []):
                sh, sm = (int(x) for x in win_start.split(":"))
                eh, em = (int(x) for x in win_end.split(":"))
                cur_dt = datetime.combine(cursor_day, time(sh, sm), tzinfo=tz)
                end_dt = datetime.combine(cursor_day, time(eh, em), tzinfo=tz)
                while cur_dt + slot_delta <= end_dt:
                    start_iso = cur_dt.isoformat()
                    if cur_dt >= lead_cutoff and start_iso not in booked_starts:
                        slots.append(
                            {
                                "start_iso": start_iso,
                                "end_iso": (cur_dt + slot_delta).isoformat(),
                                "label": format_slot_human(start_iso),
                            }
                        )
                    cur_dt += slot_delta
            cursor_day += timedelta(days=1)

        return slots

    def match_or_suggest_slots(
        self,
        tenant: TenantConfig,
        resource_id: str,
        user_text: str,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        tz = tenant.timezone
        ref_now = now.astimezone(tz) if now else datetime.now(tz)
        max_suggestions = int(tenant.scheduling.get("max_suggestions", 4))
        parsed_date, parsed_time = parse_natural_datetime(user_text, tz, now=ref_now)

        all_slots = self.generate_available_slots(
            tenant, resource_id, start_date=ref_now.date(), days=14, now=ref_now
        )
        if not all_slots:
            return {
                "status": "no_slots",
                "matched_slot": None,
                "suggestions": [],
                "reason": "No open slots are available in the next 14 days.",
            }

        if parsed_date and parsed_time:
            target_dt = datetime.combine(parsed_date, parsed_time, tzinfo=tz)
            target_iso = target_dt.isoformat()
            for slot in all_slots:
                if slot["start_iso"] == target_iso:
                    return {
                        "status": "exact",
                        "matched_slot": slot,
                        "suggestions": [],
                        "reason": "",
                    }
            ranked = sorted(
                all_slots,
                key=lambda s: abs(
                    (datetime.fromisoformat(s["start_iso"]) - target_dt).total_seconds()
                ),
            )
            return {
                "status": "unavailable_or_ambiguous",
                "matched_slot": None,
                "suggestions": ranked[:max_suggestions],
                "reason": f"The requested time ({format_slot_human(target_iso)}) is unavailable or already booked.",
            }

        if parsed_date and not parsed_time:
            same_day = [
                s
                for s in all_slots
                if datetime.fromisoformat(s["start_iso"]).date() == parsed_date
            ]
            suggestions = same_day[:max_suggestions] if same_day else all_slots[:max_suggestions]
            msg = (
                f"Here are the open slots for {parsed_date.strftime('%a, %d %b')}:"
                if same_day
                else f"No slots are open on {parsed_date.strftime('%a, %d %b')}. Here are the nearest available slots:"
            )
            return {
                "status": "unavailable_or_ambiguous",
                "matched_slot": None,
                "suggestions": suggestions,
                "reason": msg,
            }

        return {
            "status": "unavailable_or_ambiguous",
            "matched_slot": None,
            "suggestions": all_slots[:max_suggestions],
            "reason": "I couldn't match an exact date and time. Please choose from the next available slots:",
        }
