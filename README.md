# Multi-Tenant WhatsApp Automation Engine ("One Core Engine, Many Niches")

Production-ready, multi-tenant **WhatsApp Cloud API** lead qualification, structured intake, and appointment scheduling engine built with **Python FastAPI + SQLite (WAL Mode / Postgres-ready)**. Onboard businesses including independent hotels by adding a `tenants/<tenant_id>.json` file.

---

## 1. Multi-Tenant Architecture & Data Flow

```text
  Patient / Buyer / Parent on WhatsApp
                 |
                 v  HTTPS POST /webhook (metadata.phone_number_id + X-Hub-Signature-256)
+---------------------------------------------------------------------------------------------------+
|                             FastAPI Multi-Tenant Engine (app/main.py)                             |
|                                                                                                   |
|  1. GET /webhook   --> hub.verify_token check --> plain-text hub.challenge                        |
|  2. POST /webhook  --> HMAC-SHA256 validation --> TenantRegistry.resolve(phone_number_id / hdr)   |
|                    --> Atomic (tenant_id, message_id) dedup --> Enqueue asyncio.Queue --> 200 OK  |
|                                                                                                   |
|  +---------------------------+     +----------------------------------+     +------------------+  |
|  |  Async Webhook Worker     | --> | Generic State Machine            | --> | SlotEngine & NLP |  |
|  |  (app/main.py)            |     | (app/state_machine.py)           |     | (app/date_parser)|  |
|  +---------------------------+     | • Config Guardrails & FAQs       |     +--------+---------+  |
|                                    | • Dynamic intake_steps walker    |              |            |
|                                    | • Instant Human Handoff pause    |              v            |
|                                    +----------------+-----------------+     +------------------+  |
|                                                     |                       | SQLite (WAL)     |  |
|                                                     v                       | Scoped by        |  |
|  +--------------------------------------------------------------------+     | tenant_id +      |  |
|  | Modular Post-Intake Action Dispatcher (app/actions/)               | --> | BEGIN IMMEDIATE  |  |
|  | • book_slot     (Atomic DB lock + Google Calendar sync + 24h/2h)   |     | Unique Slot Lock |  |
|  | • send_asset    (Brochure / Fee Sheet / Prep PDF via WhatsApp)     |     +------------------+  |
|  | • webhook_push  (CRM / Google Sheets / n8n / Make JSON webhook)    |                           |
|  | • notify_staff  (Staff webhook / WhatsApp alert + handoff tickets) |                           |
|  +--------------------------------------------------------------------+                           |
+---------------------------------------------------------------------------------------------------+
```

---

## 2. Project File Tree

```text
whatsapp-unified-automation/
├── tenants/
│   ├── hotel_demo.json         # Goodlad Twinstars 45-room direct booking demo
│   ├── real_estate.json         # Skyline Realty Group (Buy/Rent, BHK, Budget, Locality -> Site Visit + Brochure)
│   ├── preschool.json           # Little Sprouts Montessori (Parent/Child/Age/Program -> Campus Tour + Fee Sheet)
│   └── clinic.json              # Apex Care Clinic & Diagnostics (Refactored onto generic schema + Medical Guardrail)
├── app/
│   ├── __init__.py
│   ├── config.py                # AppSettings, TenantConfig, TenantRegistry (hot-reloadable)
│   ├── database.py              # Tenant-scoped SQLite WAL storage + atomic slot locks + collected_data_json
│   ├── whatsapp_client.py       # Multi-tenant Meta Cloud API client (text/buttons/lists/documents/templates) + Mock
│   ├── calendar_sync.py         # Tenant-aware Google Calendar v3 sync with offline/local fallback
│   ├── date_parser.py           # Natural date/time parser + generic resource SlotEngine
│   ├── state_machine.py         # Generic config-driven intake engine, FAQs, guardrails, reschedule/cancel, handoff
│   ├── scheduler.py             # Multi-tenant 24h & 2h reminder worker (session vs template) + daily summary push
│   ├── main.py                  # FastAPI webhooks, HMAC-SHA256, dynamic tenant routing, tenant-scoped Admin APIs
│   └── actions/
│       ├── __init__.py
│       ├── base.py              # ActionContext, ActionResult, BaseAction
│       ├── book_slot.py         # Atomic DB booking + Google Calendar sync + reminders
│       ├── webhook_push.py      # External CRM / Sheets / n8n JSON push
│       ├── send_asset.py        # Brochure / PDF / link delivery via WhatsApp
│       ├── notify_staff.py      # Staff webhook / WhatsApp alerts for new leads & handoffs
│       └── dispatcher.py        # Orchestrates tenant.post_intake_actions pipeline
├── scripts/
│   └── simulate_webhook.py      # Multi-tenant signed webhook simulator (--demo runs all 3 niches; --interactive)
├── tests/
│   └── test_end_to_end.py       # Automated multi-tenant isolation + all 3 niches test suite
├── .env.example
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── README.md
└── CLIENT_PLAYBOOK.md           # 10-minute new-client onboarding checklist & monetization guide
```

---

## 3. Quick Start & Local Verification (Zero Meta Credentials Needed)

```bash
cd whatsapp-unified-automation
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env

# 1. Run the full multi-tenant end-to-end test suite
python3 -m unittest discover -s tests -v

# 2. Start the FastAPI server in mock mode
uvicorn app.main:app --reload --port 8000

# 3. Run the 3-niche simulator (switches across Real Estate -> Preschool -> Clinic in one run)
python3 scripts/simulate_webhook.py --demo --secret replace_with_meta_app_secret_for_hmac

# 4. Or chat interactively with any tenant (type 'switch:preschool' or 'switch:clinic' mid-session)
python3 scripts/simulate_webhook.py --interactive --tenant real_estate --secret replace_with_meta_app_secret_for_hmac
```

---

## 4. Tenant-Scoped Admin & Operations Endpoints

All admin routes require `-H "X-Admin-Key: <ADMIN_API_KEY>"` and accept `?tenant_id=<id>` (or `X-Tenant-ID` header):

- `GET /admin/tenants` — List all loaded tenants, niches, and WhatsApp `phone_number_id`s
- `GET /admin/metrics?tenant_id=hotel_demo&days=30` — Tenant-scoped inquiry, direct revenue, advance, handoff, and OTA-savings KPIs
- `GET /owner/dashboard?tenant_id=hotel_demo` — Browser dashboard; HTTP Basic username is the tenant ID and password is `ADMIN_API_KEY`
- `POST /admin/tenants/reload` — Hot-reload new `tenants/*.json` files without restarting the server
- `GET /admin/schedule?tenant_id=real_estate&date=2026-11-20` — Tenant-scoped daily schedule summary JSON
- `GET /admin/schedule/export.csv?tenant_id=clinic` — Download tenant-scoped CSV including `collected_data_json`
- `GET /admin/handoffs?tenant_id=preschool` — List open human handoffs for that business
- `POST /admin/handoffs/{phone}/resume?tenant_id=preschool` — Resume bot replies after staff finishes chatting
- `POST /admin/reminders/run?tenant_id=real_estate` — Trigger due reminder dispatch on demand
- `POST /webhooks/razorpay` — Verify Razorpay payment-link events using `RAZORPAY_WEBHOOK_SECRET`
- `POST /webhooks/openbsp` — Receive hosted OpenBSP message rows; authenticate with `X-OpenBSP-Webhook-Secret`
- `POST /admin/holds/expire` — Expire unpaid room holds immediately for the selected tenant

---

## 5. Production Deployment

```bash
docker compose up -d --build
```
1. Place Nginx or Caddy in front of port `8000` with HTTPS enabled.
2. In `.env`, set `WHATSAPP_MODE=live`, configure `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, and either a shared System User token (`WHATSAPP_ACCESS_TOKEN`) or per-tenant tokens (`TENANT_REAL_ESTATE_ACCESS_TOKEN`, `TENANT_PRESCHOOL_ACCESS_TOKEN`, `TENANT_CLINIC_ACCESS_TOKEN`). For the hosted OpenBSP pilot set `WHATSAPP_PROVIDER=openbsp`, `OPENBSP_BASE_URL`, `OPENBSP_ANON_KEY`, `OPENBSP_API_KEY`, and `OPENBSP_WEBHOOK_SECRET`, then map each tenant's `openbsp_account_id` in its JSON config and register `POST /webhooks/openbsp`. For live hotel advances also configure `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and the matching Razorpay webhook secret; voice transcription additionally uses `OPENAI_API_KEY`. Hotel manager WhatsApp alerts use `TENANT_HOTEL_DEMO_STAFF_WHATSAPP_NUMBER` or the configured staff alert webhook.
3. Point each client's Meta WhatsApp Business App webhook to `https://bot.yourdomain.com/webhook` — the engine automatically routes every inbound message by `metadata.phone_number_id`.
