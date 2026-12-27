"""FastAPI entry point: Multi-Tenant WhatsApp Cloud API webhooks, async queue, and Admin APIs."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse

from app.actions import ActionDispatcher
from app.calendar_sync import CalendarSyncService
from app.config import AppSettings, TenantConfig, TenantRegistry
from app.database import Database
from app.scheduler import ReminderScheduler
from app.state_machine import ConversationEngine
from app.whatsapp_client import WhatsAppClient


def verify_meta_signature(
    raw_body: bytes, signature_header: Optional[str], app_secret: str
) -> bool:
    """Validate Meta X-Hub-Signature-256 HMAC-SHA256 signature."""
    if not app_secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    provided_sig = signature_header.split("=", 1)[1].strip()
    expected_sig = hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def extract_inbound_messages(payload: Dict[str, Any]) -> List[Dict[str, Optional[str]]]:
    """Extract normalized inbound WhatsApp messages + metadata.phone_number_id."""
    extracted: List[Dict[str, Optional[str]]] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            phone_number_id = str(
                value.get("metadata", {}).get("phone_number_id", "")
            ).strip()
            for msg in value.get("messages", []):
                msg_id = msg.get("id")
                sender = msg.get("from")
                msg_type = msg.get("type")
                text_body = ""
                interactive_id: Optional[str] = None

                if msg_type == "text":
                    text_body = msg.get("text", {}).get("body", "")
                elif msg_type == "interactive":
                    inter = msg.get("interactive", {})
                    itype = inter.get("type")
                    if itype == "button_reply":
                        interactive_id = inter.get("button_reply", {}).get("id")
                        text_body = inter.get("button_reply", {}).get("title", "")
                    elif itype == "list_reply":
                        interactive_id = inter.get("list_reply", {}).get("id")
                        text_body = inter.get("list_reply", {}).get("title", "")
                elif msg_type == "button":
                    text_body = msg.get("button", {}).get("text", "")
                    interactive_id = msg.get("button", {}).get("payload")
                else:
                    text_body = f"[{msg_type or 'unsupported'} message]"

                if msg_id and sender:
                    extracted.append(
                        {
                            "phone_number_id": phone_number_id,
                            "message_id": str(msg_id),
                            "phone": str(sender),
                            "text": text_body,
                            "interactive_id": interactive_id,
                        }
                    )
    return extracted


def create_app(
    settings: Optional[AppSettings] = None,
    registry: Optional[TenantRegistry] = None,
) -> FastAPI:
    app_settings = settings or AppSettings.from_env()
    logging.basicConfig(
        level=getattr(logging, app_settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logger = logging.getLogger("unified_bot")

    tenant_registry = registry or TenantRegistry(
        app_settings.tenants_dir, default_tenant_id=app_settings.default_tenant_id
    )
    db = Database(app_settings.database_path)
    whatsapp = WhatsAppClient(app_settings, db)
    calendar_sync = CalendarSyncService(app_settings)
    dispatcher = ActionDispatcher()
    engine = ConversationEngine(app_settings, db, whatsapp, calendar_sync, dispatcher)
    scheduler = ReminderScheduler(app_settings, tenant_registry, db, whatsapp)

    app = FastAPI(
        title="Multi-Tenant WhatsApp Automation Engine",
        version="2.0.0",
    )

    app.state.settings = app_settings
    app.state.registry = tenant_registry
    app.state.db = db
    app.state.whatsapp = whatsapp
    app.state.engine = engine
    app.state.scheduler = scheduler
    app.state.webhook_queue: Optional[asyncio.Queue[Dict[str, Any]]] = None
    app.state.worker_task: Optional[asyncio.Task[None]] = None

    async def _queue_worker() -> None:
        assert app.state.webhook_queue is not None
        while True:
            item = await app.state.webhook_queue.get()
            try:
                await engine.handle_inbound(
                    tenant=item["tenant"],
                    phone=item["phone"],
                    text=item["text"],
                    interactive_id=item.get("interactive_id"),
                )
            except Exception as exc:
                logger.exception("Failed processing queued message %s: %s", item, exc)
            finally:
                app.state.webhook_queue.task_done()

    @app.on_event("startup")
    async def on_startup() -> None:
        app.state.webhook_queue = asyncio.Queue()
        app.state.worker_task = asyncio.create_task(_queue_worker())
        if app_settings.enable_background_workers:
            scheduler.start()
        logger.info(
            "Started Multi-Tenant WhatsApp Engine in %s mode with %d tenants: %s",
            app_settings.whatsapp_mode.upper(),
            len(tenant_registry.list_tenants()),
            [t.tenant_id for t in tenant_registry.list_tenants()],
        )

    @app.on_event("shutdown")
    async def on_shutdown() -> None:
        await scheduler.stop()
        if app.state.worker_task:
            app.state.worker_task.cancel()
            try:
                await app.state.worker_task
            except asyncio.CancelledError:
                pass

    def require_admin(x_admin_key: Optional[str] = Header(default=None)) -> None:
        if x_admin_key != app_settings.admin_api_key:
            raise HTTPException(status_code=401, detail="Invalid or missing X-Admin-Key")

    def resolve_admin_tenant(
        tenant_id: Optional[str] = Query(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> TenantConfig:
        chosen_id = tenant_id or x_tenant_id or app_settings.default_tenant_id
        tenant = tenant_registry.get(chosen_id)
        if not tenant:
            raise HTTPException(status_code=404, detail=f"Unknown tenant_id: {chosen_id}")
        return tenant

    # ------------------------------------------------------------------
    # Health & Official Meta WhatsApp Cloud API Webhook Endpoints
    # ------------------------------------------------------------------
    @app.get("/health")
    async def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "mode": app_settings.whatsapp_mode,
            "tenants": [
                {
                    "tenant_id": t.tenant_id,
                    "niche": t.niche,
                    "business": t.business["name"],
                    "phone_number_id": t.phone_number_id,
                }
                for t in tenant_registry.list_tenants()
            ],
        }

    @app.get("/webhook", response_class=PlainTextResponse)
    async def verify_webhook(
        hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
        hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
        hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        if (
            hub_mode == "subscribe"
            and hub_verify_token == app_settings.whatsapp_verify_token
            and hub_challenge is not None
        ):
            return PlainTextResponse(content=hub_challenge, status_code=200)
        raise HTTPException(status_code=403, detail="Webhook verification failed")

    @app.post("/webhook")
    async def receive_webhook(
        request: Request,
        x_hub_signature_256: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        raw_body = await request.body()
        if not verify_meta_signature(
            raw_body, x_hub_signature_256, app_settings.whatsapp_app_secret
        ):
            raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

        messages = extract_inbound_messages(payload)
        accepted = 0
        duplicates = 0
        resolved_tenants: List[str] = []

        for item in messages:
            tenant = tenant_registry.resolve(
                phone_number_id=item.get("phone_number_id"),
                header_tenant_id=x_tenant_id,
            )
            if not tenant:
                raise HTTPException(
                    status_code=404,
                    detail=f"No tenant configured for phone_number_id={item.get('phone_number_id')}",
                )
            resolved_tenants.append(tenant.tenant_id)

            msg_id = item["message_id"] or ""
            phone = item["phone"] or ""
            if not db.claim_message_id(tenant.tenant_id, msg_id, phone):
                duplicates += 1
                continue

            accepted += 1
            queued_item = {
                "tenant": tenant,
                "phone": phone,
                "text": item["text"] or "",
                "interactive_id": item.get("interactive_id"),
            }
            if app.state.webhook_queue is not None:
                await app.state.webhook_queue.put(queued_item)
            else:
                await engine.handle_inbound(
                    tenant=tenant,
                    phone=phone,
                    text=item["text"] or "",
                    interactive_id=item.get("interactive_id"),
                )

        return {
            "status": "ok",
            "accepted": accepted,
            "duplicates_ignored": duplicates,
            "tenants": sorted(set(resolved_tenants)),
        }

    # ------------------------------------------------------------------
    # Multi-Tenant Admin & Operations APIs
    # ------------------------------------------------------------------
    @app.get("/admin/tenants", dependencies=[Depends(require_admin)])
    async def list_tenants() -> Dict[str, Any]:
        return {
            "tenants": [
                {
                    "tenant_id": t.tenant_id,
                    "niche": t.niche,
                    "business_name": t.business["name"],
                    "phone_number_id": t.phone_number_id,
                    "resources_count": len(t.resources),
                    "intake_steps_count": len(t.intake_steps),
                }
                for t in tenant_registry.list_tenants()
            ]
        }

    @app.post("/admin/tenants/reload", dependencies=[Depends(require_admin)])
    async def reload_tenants() -> Dict[str, Any]:
        tenant_registry.reload()
        return {
            "status": "reloaded",
            "tenants": [t.tenant_id for t in tenant_registry.list_tenants()],
        }

    @app.get("/admin/schedule", dependencies=[Depends(require_admin)])
    async def get_daily_schedule(
        date: Optional[str] = Query(default=None),
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        target_date = date or datetime.now(tenant.timezone).strftime("%Y-%m-%d")
        rows = db.get_daily_bookings(tenant.tenant_id, target_date)
        confirmed = [r for r in rows if r["status"] == "confirmed"]
        cancelled = [r for r in rows if r["status"] == "cancelled"]
        return {
            "tenant_id": tenant.tenant_id,
            "business": tenant.business["name"],
            "date": target_date,
            "confirmed_count": len(confirmed),
            "cancelled_count": len(cancelled),
            "estimated_revenue": sum(int(r.get("fee", 0)) for r in confirmed),
            "currency": tenant.business.get("currency", "INR"),
            "bookings": rows,
        }

    @app.get("/admin/schedule/export.csv", dependencies=[Depends(require_admin)])
    async def export_daily_schedule_csv(
        date: Optional[str] = Query(default=None),
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Response:
        target_date = date or datetime.now(tenant.timezone).strftime("%Y-%m-%d")
        csv_text = db.export_daily_schedule_csv(tenant.tenant_id, target_date)
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{tenant.tenant_id}_schedule_{target_date}.csv"'
            },
        )

    @app.post("/admin/schedule/push-summary", dependencies=[Depends(require_admin)])
    async def push_daily_summary(
        date: Optional[str] = Query(default=None),
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        target_date = date or datetime.now(tenant.timezone).strftime("%Y-%m-%d")
        return await scheduler.push_daily_summary_webhook(tenant, target_date)

    @app.get("/admin/handoffs", dependencies=[Depends(require_admin)])
    async def list_handoffs(
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        return {
            "tenant_id": tenant.tenant_id,
            "open_handoffs": db.list_open_handoffs(tenant.tenant_id),
        }

    @app.post("/admin/handoffs/{phone}/resume", dependencies=[Depends(require_admin)])
    async def resume_bot_for_contact(
        phone: str,
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        db.set_bot_paused(tenant.tenant_id, phone, paused=False)
        db.clear_conversation(tenant.tenant_id, phone)
        await whatsapp.send_text(
            tenant,
            phone,
            f"Our {tenant.business['name']} team has completed your request. Automated WhatsApp assistance is active again — reply *Menu* anytime.",
        )
        return {"status": "resumed", "tenant_id": tenant.tenant_id, "phone": phone}

    @app.post("/admin/reminders/run", dependencies=[Depends(require_admin)])
    async def run_due_reminders(
        now_utc_iso: Optional[str] = Query(default=None),
        tenant_id: Optional[str] = Query(default=None),
    ) -> Dict[str, Any]:
        processed = await scheduler.process_due_reminders_once(
            now_utc_iso=now_utc_iso, tenant_id=tenant_id
        )
        return {"processed_count": len(processed), "results": processed}

    @app.get("/admin/logs", dependencies=[Depends(require_admin)])
    async def get_logs(
        phone: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        return {
            "tenant_id": tenant.tenant_id,
            "logs": db.get_conversation_logs(tenant.tenant_id, phone=phone, limit=limit),
        }

    # ------------------------------------------------------------------
    # Local Mock / Simulator Inspection Endpoints
    # ------------------------------------------------------------------
    @app.get("/simulator/outbox")
    async def get_simulator_outbox(
        tenant_id: Optional[str] = Query(default=None),
        phone: Optional[str] = Query(default=None),
    ) -> Dict[str, Any]:
        if not whatsapp.is_mock:
            raise HTTPException(
                status_code=403, detail="Simulator outbox is only available in mock mode."
            )
        items = whatsapp.mock_outbox
        if tenant_id:
            items = [m for m in items if m["tenant_id"] == tenant_id]
        if phone:
            items = [m for m in items if m["to"] == phone]
        return {"count": len(items), "messages": items}

    @app.delete("/simulator/outbox")
    async def clear_simulator_outbox() -> Dict[str, str]:
        if not whatsapp.is_mock:
            raise HTTPException(
                status_code=403, detail="Simulator outbox is only available in mock mode."
            )
        whatsapp.mock_outbox.clear()
        return {"status": "cleared"}

    return app


app = create_app()
