#!/usr/bin/env python3
"""
Multi-Tenant WhatsApp Cloud API Webhook Simulator.

Generates Meta-identical HMAC-SHA256 signed payloads and routes dynamically by
each tenant's WhatsApp `phone_number_id` (or `X-Tenant-ID` header).

Usage:
  1. Start server: uvicorn app.main:app --reload
  2. Run 3-niche demo (Real Estate + Preschool + Clinic in one run):
       python3 scripts/simulate_webhook.py --demo
  3. Chat interactively with any tenant:
       python3 scripts/simulate_webhook.py --interactive --tenant real_estate
       python3 scripts/simulate_webhook.py --interactive --tenant preschool
       python3 scripts/simulate_webhook.py --interactive --tenant clinic
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any, Dict, Optional

import httpx

TENANT_PHONE_IDS = {
    "real_estate": "100000000000001",
    "preschool": "100000000000002",
    "clinic": "100000000000003",
}


def build_signed_headers(
    raw_body: bytes, app_secret: str, tenant_header: Optional[str] = None
) -> Dict[str, str]:
    sig = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": f"sha256={sig}",
    }
    if tenant_header:
        headers["X-Tenant-ID"] = tenant_header
    return headers


def build_text_payload(
    phone_number_id: str, phone: str, body: str, msg_id: Optional[str] = None
) -> Dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_SIMULATED",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "from": phone,
                                    "id": msg_id or f"wamid.sim.{uuid.uuid4().hex[:12]}",
                                    "timestamp": str(int(time.time())),
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def build_interactive_payload(
    phone_number_id: str,
    phone: str,
    reply_type: str,
    reply_id: str,
    reply_title: str,
    msg_id: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_SIMULATED",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "from": phone,
                                    "id": msg_id or f"wamid.sim.{uuid.uuid4().hex[:12]}",
                                    "timestamp": str(int(time.time())),
                                    "type": "interactive",
                                    "interactive": {
                                        "type": reply_type,
                                        reply_type: {"id": reply_id, "title": reply_title},
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def send_and_print(
    client: httpx.Client,
    base_url: str,
    app_secret: str,
    tenant_id: str,
    phone: str,
    payload: Dict[str, Any],
    label: str,
    use_header: bool = False,
) -> None:
    before = client.get(
        f"{base_url}/simulator/outbox",
        params={"tenant_id": tenant_id, "phone": phone},
    ).json()["count"]
    raw_body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        f"{base_url}/webhook",
        content=raw_body,
        headers=build_signed_headers(
            raw_body, app_secret, tenant_header=tenant_id if use_header else None
        ),
    )
    resp.raise_for_status()
    print(f"\n[{tenant_id.upper()}] 👤 USER ({phone}): {label}")
    print(f"   ↳ Webhook HTTP {resp.status_code}: {resp.json()}")

    for _ in range(25):
        time.sleep(0.08)
        outbox = client.get(
            f"{base_url}/simulator/outbox",
            params={"tenant_id": tenant_id, "phone": phone},
        ).json()
        if outbox["count"] > before:
            # Give post-intake actions (e.g. send_asset + confirmation) a brief moment to settle
            time.sleep(0.1)
            outbox = client.get(
                f"{base_url}/simulator/outbox",
                params={"tenant_id": tenant_id, "phone": phone},
            ).json()
            for msg in outbox["messages"][before:]:
                print(f"[{tenant_id.upper()}] 🤖 BOT [{msg['type']}]:\n{msg['text']}")
            return
    print(f"[{tenant_id.upper()}] 🤖 BOT: (No reply — paused for handoff or duplicate ignored)")


def run_multi_tenant_demo(base_url: str, app_secret: str) -> None:
    """Demonstrate switching dynamically across Real Estate, Preschool, and Clinic in one run."""
    phone = "919876543210"
    with httpx.Client(timeout=10.0) as client:
        client.delete(f"{base_url}/simulator/outbox")

        # --------------------------------------------------------------
        # TENANT 1: REAL ESTATE (Skyline Realty Group)
        # --------------------------------------------------------------
        print("\n" + "=" * 70)
        print("TENANT 1: REAL ESTATE (Skyline Realty Group — phone_number_id routing)")
        print("=" * 70)
        re_pid = TENANT_PHONE_IDS["real_estate"]
        for payload, lbl in [
            (build_text_payload(re_pid, phone, "Are your projects RERA approved?"), "Are your projects RERA approved?"),
            (build_interactive_payload(re_pid, phone, "button_reply", "btn_book", "Book Site Visit"), "[Tap: Book Site Visit]"),
            (build_text_payload(re_pid, phone, "Siddharth Rao"), "Siddharth Rao"),
            (build_interactive_payload(re_pid, phone, "button_reply", "opt:buy", "Buy Property"), "[Tap: Buy Property]"),
            (build_interactive_payload(re_pid, phone, "list_reply", "opt:3bhk", "3 BHK"), "[Select: 3 BHK]"),
            (build_text_payload(re_pid, phone, "1.35 Cr"), "1.35 Cr"),
            (build_text_payload(re_pid, phone, "Baner"), "Baner"),
            (build_interactive_payload(re_pid, phone, "list_reply", "res:agent_rohan", "Rohan Deshmukh"), "[Select: Rohan Deshmukh]"),
            (build_text_payload(re_pid, phone, "1"), "1 (Pick first available site visit slot)"),
            (build_interactive_payload(re_pid, phone, "button_reply", "btn_confirm_book", "Confirm"), "[Tap: Confirm]"),
        ]:
            send_and_print(client, base_url, app_secret, "real_estate", phone, payload, lbl)

        # --------------------------------------------------------------
        # TENANT 2: PRESCHOOL (Little Sprouts Montessori)
        # --------------------------------------------------------------
        print("\n" + "=" * 70)
        print("TENANT 2: PRESCHOOL (Little Sprouts Montessori — same user phone, isolated tenant)")
        print("=" * 70)
        ps_pid = TENANT_PHONE_IDS["preschool"]
        for payload, lbl in [
            (build_text_payload(ps_pid, phone, "What is the nursery fee structure?"), "What is the nursery fee structure?"),
            (build_interactive_payload(ps_pid, phone, "button_reply", "btn_book", "Book Campus Tour"), "[Tap: Book Campus Tour]"),
            (build_text_payload(ps_pid, phone, "Anjali Kulkarni"), "Anjali Kulkarni"),
            (build_text_payload(ps_pid, phone, "Aarav"), "Aarav"),
            (build_text_payload(ps_pid, phone, "3"), "3 (Child Age)"),
            (build_interactive_payload(ps_pid, phone, "list_reply", "opt:nursery", "Nursery"), "[Select: Nursery]"),
            (build_interactive_payload(ps_pid, phone, "list_reply", "res:campus_baner", "Baner Main Campus"), "[Select: Baner Main Campus]"),
            (build_text_payload(ps_pid, phone, "1"), "1 (Pick first available campus tour slot)"),
            (build_interactive_payload(ps_pid, phone, "button_reply", "btn_confirm_book", "Confirm"), "[Tap: Confirm]"),
        ]:
            send_and_print(client, base_url, app_secret, "preschool", phone, payload, lbl)

        # --------------------------------------------------------------
        # TENANT 3: CLINIC (Apex Care Clinic & Diagnostics)
        # --------------------------------------------------------------
        print("\n" + "=" * 70)
        print("TENANT 3: CLINIC (Apex Care Clinic — Guardrail + Intake + Handoff)")
        print("=" * 70)
        cl_pid = TENANT_PHONE_IDS["clinic"]
        for payload, lbl in [
            (build_text_payload(cl_pid, phone, "Which antibiotic dosage should I take for fever?"), "Medical advice guardrail check"),
            (build_interactive_payload(cl_pid, phone, "button_reply", "btn_book", "Book Appointment"), "[Tap: Book Appointment]"),
            (build_text_payload(cl_pid, phone, "Priya Deshpande"), "Priya Deshpande"),
            (build_text_payload(cl_pid, phone, "34 Female"), "34 Female"),
            (build_interactive_payload(cl_pid, phone, "list_reply", "res:dr_mehta", "Dr. Rajesh Mehta"), "[Select: Dr. Rajesh Mehta]"),
            (build_text_payload(cl_pid, phone, "1"), "1 (Pick first available OPD slot)"),
            (build_text_payload(cl_pid, phone, "Annual diabetes follow-up"), "Annual diabetes follow-up"),
            (build_interactive_payload(cl_pid, phone, "button_reply", "btn_confirm_book", "Confirm"), "[Tap: Confirm]"),
            (build_text_payload(cl_pid, phone, "Urgent! Connect me to reception"), "Urgent! Connect me to reception (Handoff)"),
        ]:
            send_and_print(client, base_url, app_secret, "clinic", phone, payload, lbl)


def run_interactive(base_url: str, app_secret: str, tenant_id: str, phone: str) -> None:
    pid = TENANT_PHONE_IDS.get(tenant_id, "000000000000000")
    print(f"Interactive Multi-Tenant Simulator -> {base_url} (Tenant: {tenant_id}, Phone: {phone})")
    print("Prefix 'btn:<id>' or 'list:<id>' for interactive taps, or 'switch:<tenant_id>' to switch tenants. Type 'quit' to exit.")
    current_tenant = tenant_id
    with httpx.Client(timeout=10.0) as client:
        while True:
            user_input = input(f"\n[{current_tenant}] You > ").strip()
            if not user_input or user_input.lower() in {"quit", "exit"}:
                break
            if user_input.startswith("switch:"):
                current_tenant = user_input.split(":", 1)[1].strip()
                pid = TENANT_PHONE_IDS.get(current_tenant, "000000000000000")
                print(f"Switched active tenant to '{current_tenant}'.")
                continue
            if user_input.startswith("btn:"):
                rid = user_input.split(":", 1)[1]
                payload = build_interactive_payload(pid, phone, "button_reply", rid, rid)
            elif user_input.startswith("list:"):
                rid = user_input.split(":", 1)[1]
                payload = build_interactive_payload(pid, phone, "list_reply", rid, rid)
            else:
                payload = build_text_payload(pid, phone, user_input)
            send_and_print(
                client, base_url, app_secret, current_tenant, phone, payload, user_input, use_header=True
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate multi-tenant WhatsApp Cloud API webhooks locally.")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="FastAPI base URL")
    parser.add_argument(
        "--secret",
        default=os.getenv("WHATSAPP_APP_SECRET", "mock_app_secret"),
        help="WHATSAPP_APP_SECRET for HMAC-SHA256 signing",
    )
    parser.add_argument("--tenant", default="real_estate", help="Tenant ID for interactive mode")
    parser.add_argument("--phone", default="919876543210", help="Simulated user phone number")
    parser.add_argument("--demo", action="store_true", help="Run 3-tenant E2E demo")
    parser.add_argument("--interactive", action="store_true", help="Start interactive REPL")
    args = parser.parse_args()

    if args.interactive:
        run_interactive(args.url, args.secret, args.tenant, args.phone)
    else:
        run_multi_tenant_demo(args.url, args.secret)


if __name__ == "__main__":
    main()
