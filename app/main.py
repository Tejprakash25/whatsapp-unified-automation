"""FastAPI entry point: Multi-Tenant WhatsApp Cloud API webhooks, async queue, and Admin APIs."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from app.actions import ActionDispatcher
from app.calendar_sync import CalendarSyncService
from app.config import AppSettings, TenantConfig, TenantRegistry
from app.database import Database
from app.scheduler import ReminderScheduler
from app.state_machine import ConversationEngine
from app.voice import MetaVoiceTranscriber
from app.whatsapp_client import WhatsAppClient


def verify_meta_signature(
    raw_body: bytes,
    signature_header: Optional[str],
    app_secret: str,
    live_mode: bool = False,
) -> bool:
    """Validate Meta X-Hub-Signature-256 HMAC-SHA256 signature."""
    if not app_secret:
        return not live_mode
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    provided_sig = signature_header.split("=", 1)[1].strip()
    expected_sig = hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(provided_sig.encode("utf-8"), expected_sig.encode("ascii"))


def extract_openbsp_messages(payload: Dict[str, Any]) -> List[Dict[str, Optional[str]]]:
    """Normalize an OpenBSP webhook row or array into the shared inbound shape."""
    rows: List[Any]
    if isinstance(payload.get("data"), list):
        rows = payload["data"]
    elif isinstance(payload.get("data"), dict):
        rows = [payload["data"]]
    elif isinstance(payload.get("entity"), str) and isinstance(payload.get("action"), str):
        rows = [payload]
    else:
        rows = [payload]

    extracted: List[Dict[str, Optional[str]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        data = row.get("data") if isinstance(row.get("data"), dict) else row
        if not isinstance(data, dict):
            continue
        direction = str(data.get("direction", "incoming")).lower()
        sender = data.get("sender_address")
        if direction != "incoming" or not sender:
            continue
        content = data.get("content", {})
        if not isinstance(content, dict):
            content = {}
        content_type = str(content.get("type") or content.get("kind") or "text").lower()
        text = str(content.get("text") or content.get("caption") or "")
        mock_transcript = str(content.get("transcript") or "")
        media_url = str(content.get("url") or content.get("media_url") or "")
        if content_type in {"audio", "voice"}:
            text = mock_transcript
        elif content_type in {"image", "document", "media", "file"}:
            text = text or (f"[Media: {media_url}]" if media_url else f"[{content_type} message]")
        message_id = str(
            data.get("external_id") or data.get("id") or data.get("message_id") or ""
        )
        organization_id = str(
            data.get("organization_id") or data.get("openbsp_account_id") or ""
        )
        if message_id and sender:
            extracted.append(
                {
                    "phone_number_id": str(data.get("organization_address") or ""),
                    "message_id": message_id,
                    "phone": str(sender),
                    "text": text,
                    "interactive_id": None,
                    "message_type": content_type,
                    "audio_id": str(content.get("id") or data.get("media_id") or ""),
                    "mock_transcript": mock_transcript,
                    "organization_id": organization_id,
                    "media_url": media_url,
                }
            )
    return extracted


def extract_inbound_messages(payload: Dict[str, Any]) -> List[Dict[str, Optional[str]]]:
    """Extract normalized inbound WhatsApp messages + metadata.phone_number_id."""
    extracted: List[Dict[str, Optional[str]]] = []
    entries = payload.get("entry", [])
    if not isinstance(entries, list):
        return extracted
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("changes", []), list):
            continue
        for change in entry.get("changes", []):
            if not isinstance(change, dict):
                continue
            value = change.get("value", {})
            if not isinstance(value, dict) or not isinstance(value.get("messages", []), list):
                continue
            metadata = value.get("metadata", {})
            if not isinstance(metadata, dict):
                metadata = {}
            phone_number_id = str(
                metadata.get("phone_number_id", "")
            ).strip()
            for msg in value.get("messages", []):
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                sender = msg.get("from")
                msg_type = msg.get("type")
                text_body = ""
                interactive_id: Optional[str] = None
                audio_id: Optional[str] = None
                mock_transcript: Optional[str] = None

                if msg_type == "text":
                    text_data = msg.get("text", {})
                    text_body = text_data.get("body", "") if isinstance(text_data, dict) else ""
                elif msg_type == "interactive":
                    inter = msg.get("interactive", {})
                    if not isinstance(inter, dict):
                        inter = {}
                    itype = inter.get("type")
                    if itype == "button_reply":
                        reply = inter.get("button_reply", {})
                        if isinstance(reply, dict):
                            interactive_id = reply.get("id")
                            text_body = reply.get("title", "")
                    elif itype == "list_reply":
                        reply = inter.get("list_reply", {})
                        if isinstance(reply, dict):
                            interactive_id = reply.get("id")
                            text_body = reply.get("title", "")
                elif msg_type == "button":
                    button = msg.get("button", {})
                    if isinstance(button, dict):
                        text_body = button.get("text", "")
                        interactive_id = button.get("payload")
                elif msg_type == "audio":
                    audio = msg.get("audio", {})
                    audio_id = str(audio.get("id", "")) if isinstance(audio, dict) else ""
                    audio_id = audio_id or None
                    mock_transcript = str(msg.get("mock_transcript", "")) or None
                else:
                    text_body = f"[{msg_type or 'unsupported'} message]"

                if msg_id and sender:
                    extracted.append(
                        {
                            "phone_number_id": phone_number_id,
                            "message_id": str(msg_id),
                            "phone": str(sender),
                            "text": str(text_body or ""),
                            "interactive_id": str(interactive_id) if interactive_id is not None else None,
                            "message_type": str(msg_type or "unsupported"),
                            "audio_id": audio_id,
                            "mock_transcript": mock_transcript,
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
    voice_transcriber = MetaVoiceTranscriber(app_settings)

    app = FastAPI(title="Multi-Tenant WhatsApp Automation Engine", version="2.0.0")

    app.state.settings = app_settings
    app.state.registry = tenant_registry
    app.state.db = db
    app.state.whatsapp = whatsapp
    app.state.engine = engine
    app.state.scheduler = scheduler
    app.state.voice_transcriber = voice_transcriber
    app.state.webhook_queue = None
    app.state.worker_task = None
    owner_basic = HTTPBasic(auto_error=False)

    async def _queue_worker() -> None:
        assert app.state.webhook_queue is not None
        while True:
            item = await app.state.webhook_queue.get()
            try:
                await _process_inbound_item(item)
            except Exception as exc:
                logger.exception("Failed processing queued message %s: %s", item, exc)
            finally:
                app.state.webhook_queue.task_done()

    async def _process_inbound_item(item: Dict[str, Any]) -> None:
        text = item.get("text") or ""
        if item.get("message_type") == "audio":
            text = await app.state.voice_transcriber.transcribe(
                item["tenant"],
                item.get("audio_id") or "",
                item.get("mock_transcript") or "",
            ) or ""
        await engine.handle_inbound(
            tenant=item["tenant"],
            phone=item["phone"],
            text=text,
            interactive_id=item.get("interactive_id"),
            message_type=item.get("message_type", "text"),
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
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
        try:
            yield
        finally:
            await scheduler.stop()
            if app.state.worker_task:
                app.state.worker_task.cancel()
                try:
                    await app.state.worker_task
                except asyncio.CancelledError:
                    pass

    app.router.lifespan_context = lifespan

    def require_admin(x_admin_key: Optional[str] = Header(default=None)) -> None:
        provided = (x_admin_key or "").encode("utf-8")
        expected = app_settings.admin_api_key.encode("utf-8")
        if not x_admin_key or not app_settings.admin_api_key or not hmac.compare_digest(provided, expected):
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

    def resolve_owner_tenant(
        credentials: Optional[HTTPBasicCredentials] = Depends(owner_basic),
        tenant_id: Optional[str] = Query(default=None),
    ) -> TenantConfig:
        chosen_id = tenant_id or (credentials.username if credentials else "")
        tenant = tenant_registry.get(chosen_id)
        expected_password = app_settings.admin_api_key.encode("utf-8")
        provided_password = (credentials.password if credentials else "").encode("utf-8")
        provided_user = (credentials.username if credentials else "").encode("utf-8")
        expected_user = chosen_id.encode("utf-8")
        if (
            not credentials
            or not app_settings.admin_api_key
            or not hmac.compare_digest(provided_user, expected_user)
            or not hmac.compare_digest(provided_password, expected_password)
        ):
            raise HTTPException(
                status_code=401,
                detail="Owner login required",
                headers={"WWW-Authenticate": "Basic"},
            )
        if not tenant:
            raise HTTPException(status_code=404, detail=f"Unknown tenant_id: {chosen_id}")
        return tenant

    def tenant_metrics(tenant: TenantConfig, days: int) -> Dict[str, Any]:
        commission_pct = float(tenant.raw.get("ota_commission_pct", 20))
        hours = tenant.business.get("business_hours", {"start": "08:00", "end": "21:00"})
        return db.get_owner_metrics(
            tenant.tenant_id,
            days,
            tenant.business.get("timezone", "Asia/Kolkata"),
            hours,
            commission_pct,
        )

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
            and hub_verify_token is not None
            and hmac.compare_digest(
                hub_verify_token.encode("utf-8"),
                app_settings.whatsapp_verify_token.encode("utf-8"),
            )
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
            raw_body,
            x_hub_signature_256,
            app_settings.whatsapp_app_secret,
            live_mode=app_settings.whatsapp_mode == "live",
        ):
            raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid webhook payload")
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
                "message_type": item.get("message_type", "text"),
                "audio_id": item.get("audio_id"),
                "mock_transcript": item.get("mock_transcript"),
            }
            if app.state.webhook_queue is not None:
                await app.state.webhook_queue.put(queued_item)
            else:
                await _process_inbound_item(queued_item)

        return {
            "status": "ok",
            "accepted": accepted,
            "duplicates_ignored": duplicates,
            "tenants": sorted(set(resolved_tenants)),
        }

    @app.post("/webhooks/openbsp")
    async def receive_openbsp_webhook(
        request: Request,
        x_openbsp_webhook_secret: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        if app_settings.whatsapp_mode == "live" and not app_settings.openbsp_webhook_secret:
            raise HTTPException(status_code=503, detail="OpenBSP webhook secret is not configured")
        raw_body = await request.body()
        provided_secret = x_openbsp_webhook_secret or ""
        if app_settings.openbsp_webhook_secret and not hmac.compare_digest(
            provided_secret.encode("utf-8"),
            app_settings.openbsp_webhook_secret.encode("utf-8"),
        ):
            raise HTTPException(status_code=401, detail="Invalid OpenBSP webhook secret")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid webhook payload")

        accepted = 0
        duplicates = 0
        resolved_tenants: List[str] = []
        for item in extract_openbsp_messages(payload):
            tenant = tenant_registry.resolve(
                phone_number_id=item.get("phone_number_id"),
                header_tenant_id=x_tenant_id,
            )
            if not tenant:
                tenant = next(
                    (
                        candidate
                        for candidate in tenant_registry.list_tenants()
                        if candidate.openbsp_account_id
                        and candidate.openbsp_account_id == item.get("organization_id")
                    ),
                    None,
                )
            if not tenant:
                raise HTTPException(
                    status_code=404,
                    detail=f"No tenant configured for OpenBSP organization={item.get('organization_id')}",
                )
            msg_id = item["message_id"] or ""
            phone = item["phone"] or ""
            if not db.claim_message_id(tenant.tenant_id, msg_id, phone):
                duplicates += 1
                continue
            resolved_tenants.append(tenant.tenant_id)
            accepted += 1
            queued_item = {
                "tenant": tenant,
                "phone": phone,
                "text": item["text"] or "",
                "interactive_id": item.get("interactive_id"),
                "message_type": item.get("message_type", "text"),
                "audio_id": item.get("audio_id"),
                "mock_transcript": item.get("mock_transcript"),
            }
            if app.state.webhook_queue is not None:
                await app.state.webhook_queue.put(queued_item)
            else:
                await _process_inbound_item(queued_item)

        return {
            "status": "ok",
            "accepted": accepted,
            "duplicates_ignored": duplicates,
            "tenants": sorted(set(resolved_tenants)),
        }

    @app.post("/webhooks/razorpay")
    async def receive_razorpay_webhook(
        request: Request,
        x_razorpay_signature: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        if not app_settings.razorpay_webhook_secret:
            raise HTTPException(status_code=503, detail="Razorpay webhook is not configured")
        raw_body = await request.body()
        expected = hmac.new(
            app_settings.razorpay_webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not x_razorpay_signature or not hmac.compare_digest(
            x_razorpay_signature.encode("utf-8"), expected.encode("ascii")
        ):
            raise HTTPException(status_code=401, detail="Invalid Razorpay signature")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid webhook payload")
        if payload.get("event") != "payment_link.paid":
            return {"status": "ignored"}

        event_payload = payload.get("payload")
        payment_link = event_payload.get("payment_link") if isinstance(event_payload, dict) else None
        entity = payment_link.get("entity") if isinstance(payment_link, dict) else None
        if not isinstance(entity, dict):
            return {"status": "ignored"}
        notes = entity.get("notes")
        if not isinstance(notes, dict):
            return {"status": "ignored"}
        tenant_id = str(notes.get("tenant_id", ""))
        booking_ref = str(entity.get("reference_id", ""))
        tenant = tenant_registry.get(tenant_id)
        if not tenant or not booking_ref:
            return {"status": "ignored"}
        booking = db.update_booking_payment(tenant_id, booking_ref, booking_ref)
        if not booking:
            return {"status": "ignored"}
        await whatsapp.send_text(
            tenant,
            booking["contact_phone"],
            (
                f"✅ Your booking is confirmed. Reference: *{booking['booking_ref']}*. "
                f"Advance received: {tenant.currency_symbol}{booking['advance_amount']:,}. "
                "We look forward to welcoming you."
            ),
        )
        return {"status": "paid", "tenant_id": tenant_id, "booking_ref": booking_ref}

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

    @app.get("/admin/metrics", dependencies=[Depends(require_admin)])
    async def get_admin_metrics(
        days: int = Query(default=30, ge=1, le=365),
        tenant: TenantConfig = Depends(resolve_admin_tenant),
    ) -> Dict[str, Any]:
        return {
            "tenant_id": tenant.tenant_id,
            "business": tenant.business["name"],
            "days": days,
            **tenant_metrics(tenant, days),
        }

    @app.get("/owner/dashboard", response_class=HTMLResponse)
    async def owner_dashboard(
        days: int = Query(default=30, ge=1, le=365),
        tenant: TenantConfig = Depends(resolve_owner_tenant),
    ) -> HTMLResponse:
        metrics = tenant_metrics(tenant, days)
        currency = html.escape(tenant.business.get("currency_symbol", "₹"))
        name = html.escape(tenant.business["name"])

        def money(value: int) -> str:
            return f"{currency}{value:,}"

        kpis = [
            ("Inquiries", metrics["total_inquiries"]),
            ("After-hours inquiries saved", metrics["after_hours_inquiries_saved"]),
            ("Direct bookings", metrics["direct_bookings_count"]),
            ("Paid bookings", metrics["paid_bookings_count"]),
            ("Direct revenue", money(metrics["direct_revenue_earned"])),
            ("Advance collected", money(metrics["advance_collected"])),
            ("OTA commission saved", money(metrics["estimated_ota_commission_saved"])),
            ("Open handoffs", metrics["open_handoffs_count"]),
        ]
        cards = "".join(
            f'<article><span>{html.escape(str(label))}</span><strong>{html.escape(str(value))}</strong></article>'
            for label, value in kpis
        )
        bookings = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('contact_name') or 'Guest'))}</td>"
            f"<td>{html.escape(str(row.get('resource_name') or ''))}</td>"
            f"<td>{html.escape(str(row.get('start_iso') or '')[:10])}</td>"
            f"<td>{html.escape(str(row.get('status') or ''))}</td>"
            f"<td>{money(int(row.get('total_amount') or 0))}</td>"
            "</tr>"
            for row in metrics["recent_bookings"]
        ) or '<tr><td colspan="5">No bookings yet</td></tr>'
        handoffs = "".join(
            "<li>"
            f"<span>{html.escape(str(item.get('full_name') or item['phone']))} · "
            f"{html.escape(str(item['reason']))}</span>"
            f'<form method="post" action="/owner/handoffs/{quote(str(item["phone"]), safe="")}/resume?tenant_id={html.escape(tenant.tenant_id)}">'
            '<button type="submit">Resume Bot</button></form></li>'
            for item in db.list_open_handoffs(tenant.tenant_id)
        ) or "<li>No open handoffs</li>"
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name} · Owner Desk</title><style>
:root{{--paper:#f5f4ef;--ink:#202421;--muted:#65716a;--line:#d8ddd7;--accent:#147a58;--surface:#fff;}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
header{{background:var(--ink);color:#fff;padding:25px max(22px,calc((100% - 1120px)/2));border-bottom:4px solid var(--accent)}}
header span{{color:#c7d4cc;font-size:13px}}h1{{font-size:26px;margin:3px 0 0;font-weight:650}}main{{max-width:1120px;margin:24px auto;padding:0 22px}}
.kpis{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line)}}
article{{background:var(--surface);padding:17px;min-height:94px}}article span{{display:block;color:var(--muted);font-size:13px}}article strong{{display:block;font-size:25px;margin-top:8px}}
section{{margin-top:28px}}h2{{font-size:18px;margin:0 0 12px}}.table-wrap{{overflow:auto;background:var(--surface);border:1px solid var(--line)}}table{{border-collapse:collapse;width:100%;min-width:620px}}th,td{{text-align:left;padding:11px 13px;border-bottom:1px solid var(--line)}}th{{font-size:12px;color:var(--muted);font-weight:600}}
ul{{list-style:none;padding:0;margin:0;background:var(--surface);border-top:1px solid var(--line)}}li{{display:flex;justify-content:space-between;gap:16px;align-items:center;padding:12px;border-bottom:1px solid var(--line)}}button{{background:var(--accent);color:#fff;border:0;padding:9px 12px;font-weight:600;cursor:pointer}}button:hover{{background:#0e6044}}
@media(max-width:760px){{.kpis{{grid-template-columns:repeat(2,minmax(0,1fr))}}header{{padding:20px}}main{{margin:17px auto;padding:0 14px}}article{{padding:13px;min-height:86px}}article strong{{font-size:21px}}li{{align-items:flex-start}}}}
</style></head><body><header><span>OWNER DESK · LAST {days} DAYS</span><h1>{name}</h1></header><main>
<div class="kpis">{cards}</div><section><h2>Recent direct bookings</h2><div class="table-wrap"><table><thead><tr><th>Guest</th><th>Room</th><th>Check-in</th><th>Status</th><th>Total</th></tr></thead><tbody>{bookings}</tbody></table></div></section>
<section><h2>Open group and staff handoffs</h2><ul>{handoffs}</ul></section></main></body></html>"""
        return HTMLResponse(page)

    @app.post("/owner/handoffs/{phone}/resume")
    async def owner_resume_bot(
        phone: str,
        request: Request,
        tenant: TenantConfig = Depends(resolve_owner_tenant),
    ) -> RedirectResponse:
        request_host = request.headers.get("host", "")
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin or urlparse(origin).netloc != request_host:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        db.set_bot_paused(tenant.tenant_id, phone, paused=False)
        db.clear_conversation(tenant.tenant_id, phone)
        await whatsapp.send_text(
            tenant,
            phone,
            f"Our {tenant.business['name']} team has completed your request. Automated WhatsApp assistance is active again — reply *Menu* anytime.",
        )
        return RedirectResponse(
            url=f"/owner/dashboard?tenant_id={tenant.tenant_id}", status_code=303
        )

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

    @app.post("/admin/holds/expire", dependencies=[Depends(require_admin)])
    async def expire_unpaid_holds(
        now_utc_iso: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        processed = await scheduler.process_expired_holds_once(
            now_utc_iso=now_utc_iso,
            tenant_id=tenant_id,
        )
        return {"processed_count": len(processed), "results": processed}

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
