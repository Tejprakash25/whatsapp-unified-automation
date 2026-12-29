from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings, TenantRegistry
from app.main import create_app

OPENBSP_SECRET = "openbsp-test-secret"


class TestOpenBSPAndRoomHolds(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        project_root = Path(__file__).resolve().parent.parent
        self.settings = AppSettings(
            whatsapp_mode="mock",
            whatsapp_provider="openbsp",
            openbsp_base_url="https://openbsp.test",
            openbsp_anon_key="anon-test",
            openbsp_api_key="api-test",
            openbsp_webhook_secret=OPENBSP_SECRET,
            tenants_dir=str(project_root / "tenants"),
            default_tenant_id="hotel_demo",
            database_path=str(Path(self.temp_dir.name) / "openbsp.db"),
            admin_api_key="admin-test",
            whatsapp_api_version="v21.0",
            whatsapp_access_token="",
            whatsapp_verify_token="verify-test",
            whatsapp_app_secret="meta-test",
            google_calendar_enabled=False,
            google_service_account_json="",
            google_default_calendar_id="primary",
            staff_alert_webhook_url="",
            daily_summary_webhook_url="",
            reminder_poll_seconds=60,
            enable_background_workers=False,
            log_level="WARNING",
        )
        self.registry = TenantRegistry(self.settings.tenants_dir, "hotel_demo")
        self.hotel = self.registry.get("hotel_demo")
        self.hotel.openbsp_account_id = "hotel-org-123"
        self.app = create_app(self.settings, self.registry)
        self.client_context = TestClient(self.app)
        self.client = self.client_context.__enter__()

    def tearDown(self) -> None:
        self.client_context.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def _openbsp_payload(
        self,
        *,
        external_id: str,
        sender: str | None = "919500000001",
        text: str = "What is the pool like?",
        direction: str = "incoming",
    ) -> dict:
        return {
            "id": f"delivery-{external_id}",
            "entity": "messages",
            "action": "insert",
            "data": {
                "id": external_id,
                "external_id": external_id,
                "organization_id": "hotel-org-123",
                "organization_address": "100000000000005",
                "conversation_address": sender,
                "sender_address": sender,
                "direction": direction,
                "service": "whatsapp",
                "content": {"version": "1", "type": "text", "kind": "text", "text": text},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }

    def _post_openbsp(self, payload: dict, secret: str = OPENBSP_SECRET) -> object:
        raw = json.dumps(payload).encode("utf-8")
        return self.client.post(
            "/webhooks/openbsp",
            content=raw,
            headers={"X-OpenBSP-Webhook-Secret": secret},
        )

    def test_openbsp_auth_parse_echo_ignore_dedup_and_mock_outbound(self) -> None:
        payload = self._openbsp_payload(external_id="openbsp-message-1")
        unauthorized = self._post_openbsp(payload, "wrong-secret")
        self.assertEqual(unauthorized.status_code, 401)

        accepted = self._post_openbsp(payload)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["accepted"], 1)

        duplicate = self._post_openbsp(payload)
        self.assertEqual(duplicate.json()["duplicates_ignored"], 1)

        echo = self._post_openbsp(
            self._openbsp_payload(
                external_id="openbsp-outbound-echo",
                sender=None,
                direction="outgoing",
            )
        )
        self.assertEqual(echo.json()["accepted"], 0)

        outbox = [
            row for row in self.app.state.whatsapp.mock_outbox
            if row["tenant_id"] == "hotel_demo" and row["provider"] == "openbsp"
        ]
        self.assertTrue(outbox)
        self.assertTrue(any(row["type"] == "interactive_buttons" for row in outbox))

    def test_expired_unpaid_hold_releases_capacity(self) -> None:
        check_in = (datetime.now(timezone.utc) + timedelta(days=30)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        check_out = check_in + timedelta(days=2)
        booking = self.app.state.db.create_lead_booking_atomic(
            tenant_id="hotel_demo",
            contact_phone="919500000011",
            contact_name="First Guest",
            resource_id="deluxe_room",
            resource_name="Deluxe Room",
            fee=17000,
            start_iso=check_in.isoformat(),
            end_iso=check_out.isoformat(),
            collected_data={"rooms": 4},
            reminder_offsets_hours=[],
            booking_mode="inquiry_or_capacity",
            room_count=4,
            capacity=24,
            total_amount=17000,
            advance_amount=4250,
            payment_status="pending_advance",
        )
        expired_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.app.state.db.set_booking_payment_link(
            tenant_id="hotel_demo",
            booking_id=booking["id"],
            payment_ref=booking["booking_ref"],
            payment_status="pending_advance",
            advance_amount=4250,
            total_amount=17000,
            payment_expires_at=expired_at,
        )

        processed = self.client.post(
            "/admin/holds/expire",
            headers={"X-Admin-Key": self.settings.admin_api_key},
        )
        self.assertEqual(processed.status_code, 200, processed.text)
        self.assertEqual(processed.json()["processed_count"], 1)
        stored = self.app.state.db.get_booking_by_ref("hotel_demo", booking["booking_ref"])
        self.assertEqual(stored["status"], "expired")
        self.assertEqual(stored["payment_status"], "expired")

        next_booking = self.app.state.db.create_lead_booking_atomic(
            tenant_id="hotel_demo",
            contact_phone="919500000012",
            contact_name="Next Guest",
            resource_id="deluxe_room",
            resource_name="Deluxe Room",
            fee=17000,
            start_iso=check_in.isoformat(),
            end_iso=check_out.isoformat(),
            collected_data={"rooms": 24},
            reminder_offsets_hours=[],
            booking_mode="inquiry_or_capacity",
            room_count=24,
            capacity=24,
        )
        self.assertEqual(next_booking["room_count"], 24)


if __name__ == "__main__":
    unittest.main()
