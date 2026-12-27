"""End-to-end automated verification suite for the Multi-Tenant WhatsApp Automation Engine."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings, TenantRegistry
from app.database import SlotConflictError
from app.main import create_app

TENANT_PIDS = {
    "real_estate": "100000000000001",
    "preschool": "100000000000002",
    "clinic": "100000000000003",
}


def sign_payload(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def make_text_webhook(phone_number_id: str, phone: str, text: str, msg_id: str) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_TEST",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "from": phone,
                                    "id": msg_id,
                                    "timestamp": str(int(time.time())),
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def make_interactive_webhook(
    phone_number_id: str, phone: str, reply_type: str, reply_id: str, title: str, msg_id: str
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_TEST",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "from": phone,
                                    "id": msg_id,
                                    "timestamp": str(int(time.time())),
                                    "type": "interactive",
                                    "interactive": {
                                        "type": reply_type,
                                        reply_type: {"id": reply_id, "title": title},
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


class TestMultiTenantWhatsAppEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "test_unified.db")
        self.project_root = Path(__file__).resolve().parent.parent
        self.settings = AppSettings(
            whatsapp_mode="mock",
            tenants_dir=str(self.project_root / "tenants"),
            default_tenant_id="clinic",
            database_path=self.db_path,
            admin_api_key="test-admin-secret",
            whatsapp_api_version="v21.0",
            whatsapp_access_token="mock-token",
            whatsapp_verify_token="verify-unified-2026",
            whatsapp_app_secret="super-secret-hmac",
            google_calendar_enabled=False,
            google_service_account_json="",
            google_default_calendar_id="primary",
            staff_alert_webhook_url="",
            daily_summary_webhook_url="",
            reminder_poll_seconds=60,
            enable_background_workers=False,
            log_level="WARNING",
        )
        self.registry = TenantRegistry(
            self.settings.tenants_dir, default_tenant_id=self.settings.default_tenant_id
        )
        self.app = create_app(settings=self.settings, registry=self.registry)
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()
        self._seq = 0

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self.tmpdir.cleanup()

    def _next_id(self) -> str:
        self._seq += 1
        return f"wamid.mt.{self._seq}"

    def _post(
        self,
        payload: dict,
        *,
        wait_for_reply: bool = True,
        extra_headers: dict | None = None,
    ) -> dict:
        raw = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_payload(raw, self.settings.whatsapp_app_secret),
        }
        if extra_headers:
            headers.update(extra_headers)
        before = len(self.app.state.whatsapp.mock_outbox)
        resp = self.client.post("/webhook", content=raw, headers=headers)
        self.assertEqual(resp.status_code, 200)
        if wait_for_reply:
            for _ in range(40):
                if len(self.app.state.whatsapp.mock_outbox) > before:
                    time.sleep(0.03)
                    break
                time.sleep(0.015)
        else:
            time.sleep(0.05)
        return resp.json()

    def _outbox_for(self, tenant_id: str, phone: str) -> list[dict]:
        return [
            m
            for m in self.app.state.whatsapp.mock_outbox
            if m["tenant_id"] == tenant_id and m["to"] == phone
        ]

    # ------------------------------------------------------------------
    # 1. Webhook Security, Dynamic Routing & Multi-Tenant Isolation
    # ------------------------------------------------------------------
    def test_01_webhook_security_routing_and_isolation(self) -> None:
        # GET challenge verification
        r_ok = self.client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "verify-unified-2026",
                "hub.challenge": "CHALLENGE_OK",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.text, "CHALLENGE_OK")

        # Invalid verify token -> 403
        r_bad = self.client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong",
                "hub.challenge": "X",
            },
        )
        self.assertEqual(r_bad.status_code, 403)

        # Invalid HMAC signature -> 401
        raw = json.dumps(
            make_text_webhook(TENANT_PIDS["clinic"], "919000000001", "hi", self._next_id())
        ).encode("utf-8")
        r_sig = self.client.post(
            "/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
        )
        self.assertEqual(r_sig.status_code, 401)

        # Same user phone + same wamid across TWO different tenants -> strictly isolated
        shared_phone = "919000000009"
        shared_wamid = "wamid.shared.001"
        res_re = self._post(
            make_text_webhook(TENANT_PIDS["real_estate"], shared_phone, "Are projects RERA approved?", shared_wamid)
        )
        self.assertEqual(res_re["tenants"], ["real_estate"])
        self.assertEqual(res_re["accepted"], 1)

        # Duplicate wamid inside same tenant -> ignored
        res_re_dup = self._post(
            make_text_webhook(TENANT_PIDS["real_estate"], shared_phone, "Are projects RERA approved?", shared_wamid),
            wait_for_reply=False,
        )
        self.assertEqual(res_re_dup["duplicates_ignored"], 1)

        # Same wamid & phone routed via X-Tenant-ID to preschool -> accepted independently!
        res_ps = self._post(
            make_text_webhook("000000000000000", shared_phone, "What is the fee structure?", shared_wamid),
            extra_headers={"X-Tenant-ID": "preschool"},
        )
        self.assertEqual(res_ps["tenants"], ["preschool"])
        self.assertEqual(res_ps["accepted"], 1)

        self.assertIn("MahaRERA", self._outbox_for("real_estate", shared_phone)[-1]["text"])
        self.assertIn("Annual Tuition Fees", self._outbox_for("preschool", shared_phone)[-1]["text"])

    # ------------------------------------------------------------------
    # 2. Real Estate Niche: Qualification -> Site Visit -> Brochure Asset
    # ------------------------------------------------------------------
    def test_02_real_estate_end_to_end(self) -> None:
        pid = TENANT_PIDS["real_estate"]
        phone = "919111111111"

        self._post(make_interactive_webhook(pid, phone, "button_reply", "btn_book", "Book Site Visit", self._next_id()))
        self._post(make_text_webhook(pid, phone, "Siddharth Rao", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "button_reply", "opt:buy", "Buy Property", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "list_reply", "opt:3bhk", "3 BHK", self._next_id()))
        self._post(make_text_webhook(pid, phone, "1.4 Cr", self._next_id()))
        self._post(make_text_webhook(pid, phone, "Baner", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "list_reply", "res:agent_rohan", "Rohan Deshmukh", self._next_id()))
        self._post(make_text_webhook(pid, phone, "1", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "button_reply", "btn_confirm_book", "Confirm", self._next_id()))

        msgs = self._outbox_for("real_estate", phone)
        # Verify both send_asset (PDF brochure) and confirmation text were delivered
        self.assertTrue(any(m["type"] == "document" and "skyline-realty-brochure" in m["text"] for m in msgs))
        self.assertIn("Site Visit Confirmed", msgs[-1]["text"])

        # Verify unified collected_data JSON persisted in SQLite
        upcoming = self.app.state.db.get_upcoming_bookings("real_estate", phone)
        self.assertEqual(len(upcoming), 1)
        data = upcoming[0]["collected_data"]
        self.assertEqual(data["full_name"], "Siddharth Rao")
        self.assertEqual(data["intent"], "Buy Property")
        self.assertEqual(data["bhk"], "3 BHK")
        self.assertEqual(data["budget"], "1.4 Cr")
        self.assertEqual(data["locality"], "Baner")

    # ------------------------------------------------------------------
    # 3. Preschool Niche: Admissions -> Campus Tour -> Brochure Asset
    # ------------------------------------------------------------------
    def test_03_preschool_end_to_end(self) -> None:
        pid = TENANT_PIDS["preschool"]
        phone = "919222222222"

        self._post(make_interactive_webhook(pid, phone, "button_reply", "btn_book", "Book Campus Tour", self._next_id()))
        self._post(make_text_webhook(pid, phone, "Anjali Kulkarni", self._next_id()))
        self._post(make_text_webhook(pid, phone, "Aarav", self._next_id()))
        # Test number validation guardrail (age 15 out of bounds 1..7)
        self._post(make_text_webhook(pid, phone, "15", self._next_id()))
        self.assertIn("at most 7", self._outbox_for("preschool", phone)[-1]["text"])
        self._post(make_text_webhook(pid, phone, "3.5", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "list_reply", "opt:nursery", "Nursery", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "list_reply", "res:campus_baner", "Baner Main Campus", self._next_id()))
        self._post(make_text_webhook(pid, phone, "1", self._next_id()))
        self._post(make_interactive_webhook(pid, phone, "button_reply", "btn_confirm_book", "Confirm", self._next_id()))

        msgs = self._outbox_for("preschool", phone)
        self.assertTrue(any(m["type"] == "document" and "little-sprouts-admissions" in m["text"] for m in msgs))
        self.assertIn("Campus Tour Confirmed", msgs[-1]["text"])

        upcoming = self.app.state.db.get_upcoming_bookings("preschool", phone)
        self.assertEqual(len(upcoming), 1)
        self.assertEqual(upcoming[0]["collected_data"]["child_name"], "Aarav")
        self.assertEqual(upcoming[0]["collected_data"]["program"], "Nursery")

    # ------------------------------------------------------------------
    # 4. Clinic Niche: Guardrail + Atomic Double-Booking + Scoped CSV
    # ------------------------------------------------------------------
    def test_04_clinic_guardrail_atomic_locking_and_csv(self) -> None:
        pid = TENANT_PIDS["clinic"]
        p1, p2 = "919333333331", "919333333332"

        # Medical advice guardrail
        self._post(make_text_webhook(pid, p1, "Which antibiotic dosage should I take?", self._next_id()))
        self.assertIn("cannot provide medical advice", self._outbox_for("clinic", p1)[-1]["text"].lower())

        # Patient 1 completes clinic intake
        self._post(make_interactive_webhook(pid, p1, "button_reply", "btn_book", "Book Appointment", self._next_id()))
        self._post(make_text_webhook(pid, p1, "Amit Kulkarni", self._next_id()))
        self._post(make_text_webhook(pid, p1, "38 Male", self._next_id()))
        self._post(make_interactive_webhook(pid, p1, "list_reply", "res:dr_mehta", "Dr. Rajesh Mehta", self._next_id()))

        _, _, _, meta1 = self.app.state.db.get_conversation("clinic", p1)
        target_slot = meta1["suggested_slots"][0]
        target_dt = datetime.fromisoformat(target_slot["start_iso"])
        natural_dt = target_dt.strftime("%Y-%m-%d %H:%M")

        self._post(make_text_webhook(pid, p1, natural_dt, self._next_id()))
        self._post(make_text_webhook(pid, p1, "Routine BP checkup", self._next_id()))
        self._post(make_interactive_webhook(pid, p1, "button_reply", "btn_confirm_book", "Confirm", self._next_id()))
        self.assertIn("Appointment Confirmed", self._outbox_for("clinic", p1)[-1]["text"])

        # Direct atomic DB double-booking protection
        with self.assertRaises(SlotConflictError):
            self.app.state.db.create_lead_booking_atomic(
                tenant_id="clinic",
                contact_phone=p2,
                contact_name="Race Patient",
                resource_id="dr_mehta",
                resource_name="Dr. Rajesh Mehta",
                fee=700,
                start_iso=target_slot["start_iso"],
                end_iso=target_slot["end_iso"],
                collected_data={},
                reminder_offsets_hours=[24, 2],
            )

        # Patient 2 requests exact same slot -> gets nearest open slots
        self._post(make_interactive_webhook(pid, p2, "button_reply", "btn_book", "Book Appointment", self._next_id()))
        self._post(make_text_webhook(pid, p2, "Neha Joshi", self._next_id()))
        self._post(make_text_webhook(pid, p2, "29 Female", self._next_id()))
        self._post(make_interactive_webhook(pid, p2, "list_reply", "res:dr_mehta", "Dr. Rajesh Mehta", self._next_id()))
        self._post(make_text_webhook(pid, p2, natural_dt, self._next_id()))
        self.assertIn("unavailable or already booked", self._outbox_for("clinic", p2)[-1]["text"].lower())

        # Tenant-scoped Admin schedule & CSV export (must NOT leak real_estate or preschool rows)
        date_str = target_dt.strftime("%Y-%m-%d")
        admin_headers = {"X-Admin-Key": self.settings.admin_api_key}
        sched_clinic = self.client.get(
            f"/admin/schedule?tenant_id=clinic&date={date_str}", headers=admin_headers
        )
        self.assertEqual(sched_clinic.status_code, 200)
        self.assertEqual(sched_clinic.json()["confirmed_count"], 1)
        self.assertEqual(sched_clinic.json()["estimated_revenue"], 700)

        sched_re = self.client.get(
            f"/admin/schedule?tenant_id=real_estate&date={date_str}", headers=admin_headers
        )
        self.assertEqual(sched_re.json()["confirmed_count"], 0)

        csv_resp = self.client.get(
            f"/admin/schedule/export.csv?tenant_id=clinic&date={date_str}", headers=admin_headers
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("Amit Kulkarni", csv_resp.text)
        self.assertNotIn("Siddharth Rao", csv_resp.text)

    # ------------------------------------------------------------------
    # 5. Reminders (24h Template Switching), Reschedule, Cancel & Handoff
    # ------------------------------------------------------------------
    def test_05_reminders_reschedule_cancel_and_handoff(self) -> None:
        pid = TENANT_PIDS["real_estate"]
        phone = "919444444444"
        tenant = self.registry.get("real_estate")
        future_slots = self.app.state.engine.slots.generate_available_slots(
            tenant, "agent_rohan", days=5
        )
        slot_a, slot_b = future_slots[-2], future_slots[-1]

        self.app.state.db.upsert_contact_inbound("real_estate", phone)
        booking = self.app.state.db.create_lead_booking_atomic(
            tenant_id="real_estate",
            contact_phone=phone,
            contact_name="Vikram Shah",
            resource_id="agent_rohan",
            resource_name="Rohan Deshmukh (West Pune)",
            fee=0,
            start_iso=slot_a["start_iso"],
            end_iso=slot_a["end_iso"],
            collected_data={"full_name": "Vikram Shah", "bhk": "2 BHK"},
            reminder_offsets_hours=[24, 2],
        )

        # Simulate >24h since last inbound -> template reminder must be dispatched
        old_iso = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        conn = self.app.state.db._connect()
        conn.execute(
            "UPDATE contacts SET last_inbound_at = ? WHERE tenant_id = 'real_estate' AND phone = ?",
            (old_iso, phone),
        )
        conn.close()

        admin_headers = {"X-Admin-Key": self.settings.admin_api_key}
        far_future = (
            datetime.fromisoformat(slot_a["start_iso"]).astimezone(timezone.utc)
            + timedelta(minutes=1)
        ).isoformat()
        rem_resp = self.client.post(
            "/admin/reminders/run",
            params={"tenant_id": "real_estate", "now_utc_iso": far_future},
            headers=admin_headers,
        )
        self.assertEqual(rem_resp.status_code, 200)
        self.assertGreaterEqual(rem_resp.json()["processed_count"], 1)
        self.assertEqual(self._outbox_for("real_estate", phone)[-1]["type"], "template")

        # Reschedule via reminder button
        self._post(
            make_interactive_webhook(
                pid, phone, "button_reply", f"rem_reschedule:{booking['booking_ref']}", "Reschedule", self._next_id()
            )
        )
        new_dt_str = datetime.fromisoformat(slot_b["start_iso"]).strftime("%Y-%m-%d %H:%M")
        self._post(make_text_webhook(pid, phone, new_dt_str, self._next_id()))
        self.assertIn("Site Visit Rescheduled", self._outbox_for("real_estate", phone)[-1]["text"])

        # Cancel via reminder button
        self._post(
            make_interactive_webhook(
                pid, phone, "button_reply", f"rem_cancel:{booking['booking_ref']}", "Cancel", self._next_id()
            )
        )
        self._post(
            make_interactive_webhook(
                pid, phone, "button_reply", "btn_confirm_cancel", "Yes, Cancel It", self._next_id()
            )
        )
        self.assertIn("has been cancelled", self._outbox_for("real_estate", phone)[-1]["text"])

        # Human handoff pause + silence + admin resume (scoped to real_estate)
        self._post(make_text_webhook(pid, phone, "Urgent, connect me to human agent", self._next_id()))
        self.assertIn("Connecting you to the Skyline Realty Group team", self._outbox_for("real_estate", phone)[-1]["text"])

        count_before = len(self._outbox_for("real_estate", phone))
        self._post(make_text_webhook(pid, phone, "Hello? Anyone?", self._next_id()), wait_for_reply=False)
        self.assertEqual(len(self._outbox_for("real_estate", phone)), count_before)

        # Verify handoff appears in real_estate but NOT in clinic
        ho_re = self.client.get("/admin/handoffs?tenant_id=real_estate", headers=admin_headers).json()["open_handoffs"]
        ho_cl = self.client.get("/admin/handoffs?tenant_id=clinic", headers=admin_headers).json()["open_handoffs"]
        self.assertTrue(any(h["phone"] == phone for h in ho_re))
        self.assertEqual(len(ho_cl), 0)

        res_resume = self.client.post(
            f"/admin/handoffs/{phone}/resume?tenant_id=real_estate", headers=admin_headers
        )
        self.assertEqual(res_resume.status_code, 200)
        self.assertIn("active again", self._outbox_for("real_estate", phone)[-1]["text"].lower())


if __name__ == "__main__":
    unittest.main()
