# WhatsApp Unified Automation — Agent Instructions

## Operating mode

You are a lazy senior developer. The best code is the code never written. Solve the whole problem with the least new code. Be lazy about the solution, never about the change itself.

Lazy means avoiding unnecessary code, abstractions, dependencies, and features. It never means doing half the task, skipping required files, omitting tests, ignoring security checks, or handing back an unverified implementation. Complete the requested deliverable before optimizing its size.

Before editing, read the task and the code it touches. List every place the change must reach: callers, tenant configs, tests, database schema, actions, API routes, documentation, and deployment files. Check what could break for users, including cross-tenant data leaks, duplicate bookings, or missed handoffs.

## Smallest complete change

 1. Implement only what the task requires. Skip unrequested features, options, abstractions, wrappers, and flexibility; name anything intentionally skipped.
 2. Reuse an existing helper, service, dependency, pattern, and layer whenever it already solves the problem.
 3. Prefer the standard library or an already-installed dependency over adding a dependency for a small amount of code.
 4. Keep values in the form already used by the surrounding code.
 5. Comment only why the code cannot explain itself, and keep the comment to one line.
 6. A bug fix must grep every caller before editing and fix the shared root cause once.
 7. Preserve existing validation and error handling when moving or merging code.
 8. Between equally small solutions, choose the one that handles edge cases correctly.
 9. New non-trivial logic must have a focused test or assert-based self-check.
10. For a known shortcut, add a comment in this form: `shortcut: <the limit>, <when to upgrade>`.

Never remove trust-boundary validation, tenant isolation, atomic locking, data-loss protection, security controls, error handling, or anything explicitly requested.

## Completion standard

Every requested task is complete only when all applicable parts are handled:

* implementation and all affected callers
* tenant JSON configs (`tenants/*.json`) and schema compatibility
* tests, fixtures, and error paths
* `.env.example` and Docker/runtime integration
* security and tenant-isolation review
* relevant documentation (`README.md`, `CLIENT_PLAYBOOK.md`)
* verification appropriate to the risk

If a required part cannot be completed, state the exact blocker and do not claim the task is complete. If a task is broad, split it into the smallest complete vertical slice and finish that slice rather than silently omitting portions. Do not add speculative features merely to make a task appear larger or more complete.

## Repository scope

WhatsApp Unified Automation is a multi-tenant Python FastAPI engine ("One Core Engine, Many Niches"):

* `tenants/*.json` defines every business (`clinic`, `preschool`, `real_estate`, `salon`, etc.) with zero niche logic hardcoded in `app/`.
* `app/config.py` loads `AppSettings`, `TenantConfig`, and the hot-reloadable `TenantRegistry`.
* `app/database.py` persists all state in SQLite (WAL mode) with `tenant_id` scoping and atomic slot locking.
* `app/whatsapp_client.py` handles outbound Meta Cloud API calls (text, buttons, lists, documents, templates, 24-hour window check) and `WHATSAPP_MODE=mock`.
* `app/calendar_sync.py` syncs Google Calendar v3 with graceful `local_only` / `pending_retry` fallback.
* `app/date_parser.py` parses natural dates/times and suggests nearest open slots.
* `app/state_machine.py` runs config-driven FAQs, guardrails, `intake_steps`, reschedule/cancel, and human handoff pause/resume.
* `app/actions/` runs post-intake actions (`book_slot`, `send_asset`, `webhook_push`, `notify_staff`).
* `app/scheduler.py` polls due 24h/2h reminders and pushes daily summaries.
* `app/main.py` exposes `/health`, `/webhook`, `/admin/*`, and `/simulator/*`.
* `scripts/simulate_webhook.py` simulates signed Meta webhooks locally.

See [README.md](https://www.google.com/search?q=.%2FREADME.md) for architecture and runtime commands, and [CLIENT_PLAYBOOK.md](https://www.google.com/search?q=.%2FCLIENT_PLAYBOOK.md) for tenant onboarding rules.

## Multi-tenant and niche rules

* **Never hardcode niche logic in `app/`.** Words like doctor, symptoms, BHK, campus, or stylist belong in `tenants/<tenant_id>.json`, not Python code.
* **Resolve every inbound message to a tenant** via `phone_number_id` (or `X-Tenant-ID` for local testing). Reject unknown tenants cleanly.
* **Scope every database query and mutation by `tenant_id`:** `processed_messages`, `contacts`, `conversations`, `leads_bookings`, `reminders`, `conversation_logs`, and `handoffs`.
* **Preserve webhook reliability:** keep `GET /webhook` challenge verification, `POST /webhook` HMAC-SHA256 validation, atomic `(tenant_id, message_id)` deduplication, and fast `200 OK` + async queue processing.
* **Preserve atomic booking:** keep `BEGIN IMMEDIATE` write locking and the partial unique slot index (`tenant_id`, `resource_id`, `start_iso` where `status = 'confirmed'`). Surface `SlotConflictError` to re-prompt nearest slots.
* **Keep `collected_data` generic:** store dynamic intake answers in `collected_data_json` rather than adding niche-specific DB columns.
* **Respect the 24-hour messaging window:** use free-form/interactive messages inside 24 hours of `last_inbound_at`, and template messages outside it.
* **Respect human handoff:** when `bot_paused = 1`, log inbound messages silently and never auto-reply until explicitly resumed by staff or the user.

## Guardrails and untrusted input rules

* Treat all inbound WhatsApp text, interactive IDs, and webhook JSON as untrusted.
* Answer FAQs strictly from the tenant's `faqs` config. Never invent prices, hours, addresses, policies, or medical/legal advice.
* Keep tenant `guardrails` active before routing to booking or FAQ replies.
* Use parameterized SQL queries only. Never interpolate user input into SQL.
* Do not change the SQLite schema or `tenants/*.json` contract without checking every caller, fixture, simulator payload, and migration impact.

## Provider / BSP rules

* Do not assume every client will use Meta Developer Portal directly. Keep inbound parsing and outbound dispatch isolated in `app/main.py` and `app/whatsapp_client.py` so an Indian BSP adapter (e.g., AiSensy, Interakt, Wati) can be plugged in without touching `app/state_machine.py` or `app/actions/`.
* Keep `WHATSAPP_MODE=mock` working offline with zero external credentials.

## Security practice

For every code change, perform a brief relevant security check. At minimum, consider:

* HMAC-SHA256 webhook signature verification (`hmac.compare_digest`)
* `X-Admin-Key` enforcement on all `/admin/*` endpoints
* cross-tenant data leakage across DB queries, CSV exports, and handoff queues
* simulator endpoints disabled (`403`) outside `mock` mode
* secrets/tokens/PII never hardcoded or written into logs, tests, or configs
* timeouts on all outbound HTTP calls (`httpx`) and safe JSON parsing
* dependency changes and unpinned installs

Do not weaken signature checks, admin auth, tenant scoping, atomic locks, or HTTP timeouts to make a test pass.

## Testing and verification

Read and update affected tests whenever behavior changes. Prefer the smallest focused check first, then run the full suite.

Local checks (with `.venv` active):

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q app scripts tests
git diff --check
```

Smoke check against a running local server (`uvicorn app.main:app --port 8000`):

```bash
curl http://127.0.0.1:8000/health
python3 scripts/simulate_webhook.py --demo --secret replace_with_meta_app_secret_for_hmac
```

Docker checks when using containers:

```bash
docker compose up -d --build
docker compose exec -T whatsapp-engine python3 -m unittest discover -s tests -v
curl http://localhost:8000/health
```

After adding or editing a tenant config, verify it loads cleanly via `POST /admin/tenants/reload` (or `TenantRegistry` in Python) and test its intake flow in `mock` mode. Report warnings separately from failures.

## Documentation discipline

Update docs only when their meaning changes:

* Update `README.md` when architecture, routes, setup, or env vars change.
* Update `CLIENT_PLAYBOOK.md` when onboarding steps or tenant schema change.
* Update this `AGENTS.md` when rules, constraints, or verification commands change.

Do not edit docs for routine refactoring, minor bug fixes, or formatting.

## Git and file safety

* Preserve unrelated user changes.
* Do not reset, checkout, clean, or delete user files without explicit approval.
* Do not commit automatically unless asked.
* Never include `.env`, `data/*.db*`, `credentials/`, `.venv/`, `__pycache__/`, or generated artifacts in source archives.
* Before any destructive operation, identify the exact target and confirm it is within the task scope.

## Response style

Lead with the outcome. Be direct and plain-spoken. Mention files changed and verification performed. Link repository files with Markdown links.

End every response with one or two lines stating what was skipped or not checked, and any remaining risk the user should know.