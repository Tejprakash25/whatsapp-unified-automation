from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import AppSettings, TenantRegistry
from app.database import SlotConflictError
from app.main import create_app, verify_meta_signature

HOTEL_PID = "100000000000005"
RAZORPAY_SECRET = "razorpay-test-secret"


def signed_body(payload: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, signature


def webhook_message(
    message_type: str,
    body: str,
    message_id: str,
    *,
    interactive_type: str = "",
    interactive_id: str = "",
    title: str = "",
    mock_transcript: str = "",
) -> dict:
    message = {
        "from": "919555000001",
        "id": message_id,
        "timestamp": str(int(time.time())),
        "type": message_type,
    }
    if message_type == "text":
        message["text"] = {"body": body}
    elif message_type == "interactive":
        message["interactive"] = {
            "type": interactive_type,
            interactive_type: {"id": interactive_id, "title": title},
        }
    elif message_type == "audio":
        message["audio"] = {"id": "mock-media-1", "voice": True}
        if mock_transcript:
            message["mock_transcript"] = mock_transcript
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_HOTEL_TEST",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": HOTEL_PID},
                    "messages": [message],
                },
            }],
        }],
    }


class TestHotelDirectBooking(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        project_root = Path(__file__).resolve().parent.parent
        self.settings = AppSettings(
            whatsapp_mode="mock",
            tenants_dir=str(project_root / "tenants"),
            default_tenant_id="hotel_demo",
            database_path=str(Path(self.temp_dir.name) / "hotel.db"),
            admin_api_key="hotel-admin-test",
            whatsapp_api_version="v21.0",
            whatsapp_access_token="",
            whatsapp_verify_token="verify-test",
            whatsapp_app_secret="meta-test-secret",
            google_calendar_enabled=False,
            google_service_account_json="",
            google_default_calendar_id="primary",
            staff_alert_webhook_url="",
            daily_summary_webhook_url="",
            reminder_poll_seconds=60,
            enable_background_workers=False,
            log_level="WARNING",
            razorpay_webhook_secret=RAZORPAY_SECRET,
        )
        self.registry = TenantRegistry(self.settings.tenants_dir, "hotel_demo")
        self.app = create_app(self.settings, self.registry)
        self.client_context = TestClient(self.app)
        self.client = self.client_context.__enter__()
        self.sequence = 0

    def tearDown(self) -> None:
        self.client_context.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def _post(self, payload: dict) -> dict:
        raw, signature = signed_body(payload, self.settings.whatsapp_app_secret)
        before = len(self.app.state.whatsapp.mock_outbox)
        response = self.client.post(
            "/webhook",
            content=raw,
            headers={"X-Hub-Signature-256": f"sha256={signature}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        for _ in range(80):
            if len(self.app.state.whatsapp.mock_outbox) > before:
                break
            time.sleep(0.01)
        return response.json()

    def _next_id(self) -> str:
        self.sequence += 1
        return f"hotel-message-{self.sequence}"

    def _text(self, text: str) -> None:
        self._post(webhook_message("text", text, self._next_id()))

    def _tap(self, reply_id: str, title: str = "") -> None:
        self._post(webhook_message(
            "interactive",
            "",
            self._next_id(),
            interactive_type="list_reply" if reply_id.startswith("res:") else "button_reply",
            interactive_id=reply_id,
            title=title or reply_id,
        ))

    def _hotel_messages(self, phone: str = "919555000001") -> list[dict]:
        return [
            row for row in self.app.state.whatsapp.mock_outbox
            if row["tenant_id"] == "hotel_demo" and row["to"] == phone
        ]

    def test_room_pool_and_food_faqs_dispatch_photos(self) -> None:
        self._text("What are your room rates?")
        self._text("Does the pool have amenities?")
        self._text("Do you serve veg and non-veg food?")
        messages = self._hotel_messages()
        images = [row for row in messages if row["type"] == "image"]
        self.assertEqual(len(images), 3)
        combined_text = " ".join(row["text"] for row in messages)
        self.assertIn("₹8,500", combined_text)
        self.assertIn("outdoor pool", combined_text)
        self.assertIn("vegetarian and non-vegetarian", combined_text)

    def test_voice_note_mock_transcript_and_fallback(self) -> None:
        self._post(webhook_message(
            "audio", "", self._next_id(), mock_transcript="What is check-in time?"
        ))
        self.assertTrue(any("1:00 PM" in row["text"] for row in self._hotel_messages()))
        self._post(webhook_message("audio", "", self._next_id()))
        self.assertIn(
            "couldn't transcribe",
            self._hotel_messages()[-1]["text"].lower(),
        )
        log_rows = self.app.state.db.get_conversation_logs("hotel_demo", limit=10)
        self.assertTrue(any(row["message_type"] == "audio" for row in log_rows))

    def test_direct_booking_payment_webhook_and_capacity(self) -> None:
        self._tap("btn_book", "Book Stay Request")
        self._tap("res:deluxe_room", "Deluxe Room")
        self._text("2027-01-05")
        self._text("2027-01-07")
        self._text("2")
        self._text("2")
        self._text("Asha Guest")
        self._tap("btn_confirm_book", "Confirm")

        conn = self.app.state.db._connect()
        booking = conn.execute(
            "SELECT * FROM leads_bookings WHERE tenant_id = 'hotel_demo'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(booking)
        booking = dict(booking)
        self.assertEqual(booking["status"], "pending_payment")
        self.assertEqual(booking["payment_status"], "pending_advance")
        self.assertEqual(booking["total_amount"], 34000)
        self.assertEqual(booking["advance_amount"], 8500)
        self.assertTrue(any("https://rzp.io/i/mock-" in row["text"] for row in self._hotel_messages()))

        raw, signature = signed_body(
            {
                "event": "payment_link.paid",
                "payload": {
                    "payment_link": {
                        "entity": {
                            "reference_id": booking["booking_ref"],
                            "notes": {"tenant_id": "hotel_demo"},
                        }
                    }
                },
            },
            RAZORPAY_SECRET,
        )
        paid = self.client.post(
            "/webhooks/razorpay",
            content=raw,
            headers={"X-Razorpay-Signature": signature},
        )
        self.assertEqual(paid.status_code, 200, paid.text)
        self.assertEqual(paid.json()["status"], "paid")
        stored = self.app.state.db.get_booking_by_ref("hotel_demo", booking["booking_ref"])
        self.assertEqual(stored["status"], "confirmed")
        self.assertEqual(stored["payment_status"], "paid")
        self.assertIn("booking is confirmed", self._hotel_messages()[-1]["text"].lower())

        another = self.app.state.db.create_lead_booking_atomic(
            tenant_id="hotel_demo",
            contact_phone="919555000002",
            contact_name="Second Guest",
            resource_id="deluxe_room",
            resource_name="Deluxe Room",
            fee=8500,
            start_iso=booking["start_iso"],
            end_iso=booking["end_iso"],
            collected_data={},
            reminder_offsets_hours=[],
            booking_mode="inquiry_or_capacity",
            room_count=1,
            capacity=24,
        )
        self.assertEqual(another["room_count"], 1)
        with self.assertRaises(SlotConflictError):
            self.app.state.db.create_lead_booking_atomic(
                tenant_id="hotel_demo",
                contact_phone="919555000003",
                contact_name="Too Many Rooms",
                resource_id="deluxe_room",
                resource_name="Deluxe Room",
                fee=8500,
                start_iso=booking["start_iso"],
                end_iso=booking["end_iso"],
                collected_data={},
                reminder_offsets_hours=[],
                booking_mode="inquiry_or_capacity",
                room_count=22,
                capacity=24,
            )

    def test_five_room_request_hands_off_to_hotel_manager(self) -> None:
        self._tap("btn_book", "Book Stay Request")
        self._tap("res:deluxe_room", "Deluxe Room")
        self._text("2027-02-01")
        self._text("2027-02-03")
        self._text("12")
        with patch.dict(os.environ, {"TENANT_HOTEL_DEMO_STAFF_WHATSAPP_NUMBER": "919000000000"}):
            self._text("5")
        self.assertTrue(self.app.state.db.get_contact("hotel_demo", "919555000001")["bot_paused"])
        self.assertEqual(len(self.app.state.db.list_open_handoffs("hotel_demo")), 1)
        self.assertTrue(any(row["to"] == "919000000000" for row in self.app.state.whatsapp.mock_outbox))
        resumed = self.client.post(
            "/owner/handoffs/919555000001/resume?tenant_id=hotel_demo",
            auth=("hotel_demo", self.settings.admin_api_key),
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        self.assertEqual(resumed.status_code, 303)
        self.assertFalse(self.app.state.db.get_contact("hotel_demo", "919555000001")["bot_paused"])

    def test_admin_metrics_are_after_hours_and_tenant_scoped(self) -> None:
        hotel = self.registry.get("hotel_demo")
        start = "2027-02-01T00:00:00+05:30"
        end = "2027-02-03T00:00:00+05:30"
        self.app.state.db.create_lead_booking_atomic(
            tenant_id="hotel_demo",
            contact_phone="919555000001",
            contact_name="Hotel Guest",
            resource_id="deluxe_room",
            resource_name="Deluxe Room",
            fee=50000,
            start_iso=start,
            end_iso=end,
            collected_data={},
            reminder_offsets_hours=[],
            booking_mode="inquiry_or_capacity",
            room_count=1,
            capacity=24,
            total_amount=50000,
            advance_amount=12500,
            payment_status="paid",
        )
        self.app.state.db.log_message("hotel_demo", "919555000001", "inbound", "text", "late query")
        connection = self.app.state.db._connect()
        connection.execute(
            "UPDATE conversation_logs SET created_at = ? WHERE tenant_id = 'hotel_demo'",
            (datetime(2026, 12, 27, 16, 30, tzinfo=timezone.utc).isoformat(),),
        )
        connection.close()
        self.app.state.db.create_lead_booking_atomic(
            tenant_id="real_estate",
            contact_phone="919555000001",
            contact_name="Other Tenant",
            resource_id="agent_rohan",
            resource_name="Rohan Deshmukh",
            fee=90000,
            start_iso="2027-02-01T10:00:00+05:30",
            end_iso="2027-02-01T10:45:00+05:30",
            collected_data={},
            reminder_offsets_hours=[],
            total_amount=90000,
            advance_amount=22500,
            payment_status="paid",
        )

        response = self.client.get(
            "/admin/metrics?tenant_id=hotel_demo",
            headers={"X-Admin-Key": self.settings.admin_api_key},
        )
        self.assertEqual(response.status_code, 200, response.text)
        metrics = response.json()
        self.assertEqual(metrics["total_inquiries"], 1)
        self.assertEqual(metrics["after_hours_inquiries_saved"], 1)
        self.assertEqual(metrics["direct_revenue_earned"], 50000)
        self.assertEqual(metrics["advance_collected"], 12500)
        self.assertEqual(metrics["estimated_ota_commission_saved"], 10000)
        self.assertEqual(metrics["paid_bookings_count"], 1)
        self.assertEqual(metrics["direct_bookings_count"], 1)
        self.assertTrue(all(row["tenant_id"] == "hotel_demo" for row in metrics["recent_bookings"]))
        self.assertEqual(
            self.client.get("/admin/metrics?tenant_id=hotel_demo").status_code,
            401,
        )
        self.assertEqual(self.client.get("/owner/dashboard?tenant_id=hotel_demo").status_code, 401)
        dashboard = self.client.get(
            "/owner/dashboard?tenant_id=hotel_demo",
            auth=("hotel_demo", self.settings.admin_api_key),
        )
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("After-hours inquiries saved", dashboard.text)
        self.assertIn("OTA commission saved", dashboard.text)

    def test_live_meta_signature_fails_closed_without_secret(self) -> None:
        self.assertFalse(verify_meta_signature(b"body", "sha256=anything", "", live_mode=True))


if __name__ == "__main__":
    unittest.main()
