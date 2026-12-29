"""Multi-tenant Meta WhatsApp Cloud API client + local Mock/Simulator mode."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.config import AppSettings, TenantConfig
from app.database import Database

logger = logging.getLogger(__name__)


def is_within_24h_window(last_inbound_iso: Optional[str]) -> bool:
    """Return True if the user messaged within the last 24 hours (free-form session)."""
    if not last_inbound_iso:
        return False
    try:
        last_dt = datetime.fromisoformat(last_inbound_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last_dt) < timedelta(hours=24)
    except ValueError:
        return False


class WhatsAppClient:
    """Tenant-aware WhatsApp Cloud API sender with built-in Mock/Simulator mode."""

    def __init__(self, settings: AppSettings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.mock_outbox: List[Dict[str, Any]] = []

    @property
    def is_mock(self) -> bool:
        return self.settings.whatsapp_mode != "live"

    async def _dispatch_openbsp(
        self,
        tenant: TenantConfig,
        to_phone: str,
        message_type: str,
        summary_text: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        meta_payload = payload
        content: Dict[str, Any] = {
            "version": "1",
            "type": "text",
            "kind": "text",
            "text": summary_text,
        }
        if message_type == "image":
            image = meta_payload.get("image", {})
            content = {
                "version": "1",
                "type": "image",
                "kind": "image",
                "url": image.get("link", ""),
                "caption": image.get("caption", ""),
            }
        elif message_type == "document":
            document = meta_payload.get("document", {})
            content = {
                "version": "1",
                "type": "document",
                "kind": "document",
                "url": document.get("link", ""),
                "filename": document.get("filename", ""),
                "caption": document.get("caption", ""),
            }
        elif message_type in {"interactive_buttons", "interactive_list"}:
            content["text"] = summary_text[:4096]

        row = {
            "organization_id": tenant.openbsp_account_id,
            "organization_address": tenant.phone_number_id,
            "conversation_address": to_phone,
            "service": "whatsapp",
            "content": content,
        }
        if not tenant.openbsp_account_id:
            raise ValueError(f"openbsp_account_id is missing for tenant {tenant.tenant_id}")
        if not self.settings.openbsp_base_url:
            raise ValueError("OPENBSP_BASE_URL is not configured")

        headers = {
            "apikey": self.settings.openbsp_anon_key,
            "api-key": self.settings.openbsp_api_key,
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{self.settings.openbsp_base_url}/rest/v1/messages",
                headers=headers,
                json=row,
            )
            response.raise_for_status()
            return response.json()

    async def _dispatch(
        self,
        tenant: TenantConfig,
        to_phone: str,
        message_type: str,
        summary_text: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        self.db.log_message(
            tenant_id=tenant.tenant_id,
            phone=to_phone,
            direction="outbound",
            message_type=message_type,
            content=summary_text,
            raw_payload=payload,
        )

        if self.is_mock:
            record = {
                "mode": "mock",
                "provider": self.settings.whatsapp_provider,
                "tenant_id": tenant.tenant_id,
                "phone_number_id": tenant.phone_number_id,
                "to": to_phone,
                "type": message_type,
                "text": summary_text,
                "payload": payload,
            }
            self.mock_outbox.append(record)
            logger.info(
                "[MOCK WHATSAPP | %s -> %s] (%s) %s",
                tenant.tenant_id,
                to_phone,
                message_type,
                summary_text,
            )
            return {
                "messaging_product": "whatsapp",
                "mock": True,
                "provider": self.settings.whatsapp_provider,
                "messages": [{"id": f"wamid.mock.{tenant.tenant_id}"}],
            }

        if self.settings.whatsapp_provider == "openbsp":
            return await self._dispatch_openbsp(
                tenant, to_phone, message_type, summary_text, payload
            )

        token = self.settings.get_whatsapp_token_for_tenant(tenant.tenant_id)
        url = (
            f"https://graph.facebook.com/{self.settings.whatsapp_api_version}/"
            f"{tenant.phone_number_id}/messages"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error(
                    "WhatsApp Cloud API error (%s) %s: %s",
                    tenant.tenant_id,
                    resp.status_code,
                    resp.text,
                )
            resp.raise_for_status()
            return resp.json()

    async def send_text(
        self, tenant: TenantConfig, to_phone: str, body: str
    ) -> Dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": True, "body": body[:4096]},
        }
        return await self._dispatch(tenant, to_phone, "text", body, payload)

    async def send_document(
        self,
        tenant: TenantConfig,
        to_phone: str,
        document_url: str,
        filename: str,
        caption: str = "",
    ) -> Dict[str, Any]:
        """Send a PDF/brochure asset via WhatsApp Cloud API document message."""
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "document",
            "document": {
                "link": document_url,
                "filename": filename[:128],
                "caption": caption[:1024],
            },
        }
        summary = f"📄 *{filename}*\n{caption}\n🔗 {document_url}".strip()
        return await self._dispatch(tenant, to_phone, "document", summary, payload)

    async def send_image(
        self,
        tenant: TenantConfig,
        to_phone: str,
        image_url: str,
        caption: str = "",
    ) -> Dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "image",
            "image": {"link": image_url, "caption": caption[:1024]},
        }
        summary = f"🖼️ {caption}\n🔗 {image_url}".strip()
        return await self._dispatch(tenant, to_phone, "image", summary, payload)

    async def send_buttons(
        self,
        tenant: TenantConfig,
        to_phone: str,
        body: str,
        buttons: List[Dict[str, str]],
        header: Optional[str] = None,
        footer: Optional[str] = None,
    ) -> Dict[str, Any]:
        interactive: Dict[str, Any] = {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": b["id"][:256], "title": b["title"][:20]},
                    }
                    for b in buttons[:3]
                ]
            },
        }
        if header:
            interactive["header"] = {"type": "text", "text": header[:60]}
        if footer:
            interactive["footer"] = {"text": footer[:60]}

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": interactive,
        }
        btn_labels = " | ".join(f"[{b['title']}]" for b in buttons[:3])
        return await self._dispatch(
            tenant, to_phone, "interactive_buttons", f"{body}\n{btn_labels}", payload
        )

    async def send_list(
        self,
        tenant: TenantConfig,
        to_phone: str,
        body: str,
        button_text: str,
        sections: List[Dict[str, Any]],
        header: Optional[str] = None,
        footer: Optional[str] = None,
    ) -> Dict[str, Any]:
        formatted_sections = []
        row_summaries = []
        for sec in sections:
            rows = []
            for row in sec.get("rows", [])[:10]:
                rows.append(
                    {
                        "id": row["id"][:200],
                        "title": row["title"][:24],
                        "description": row.get("description", "")[:72],
                    }
                )
                row_summaries.append(f"- {row['title']} ({row['id']})")
            formatted_sections.append({"title": sec["title"][:24], "rows": rows})

        interactive: Dict[str, Any] = {
            "type": "list",
            "body": {"text": body[:1024]},
            "action": {
                "button": button_text[:20],
                "sections": formatted_sections,
            },
        }
        if header:
            interactive["header"] = {"type": "text", "text": header[:60]}
        if footer:
            interactive["footer"] = {"text": footer[:60]}

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": interactive,
        }
        summary = f"{body}\n" + "\n".join(row_summaries)
        return await self._dispatch(
            tenant, to_phone, "interactive_list", summary, payload
        )

    async def send_template(
        self,
        tenant: TenantConfig,
        to_phone: str,
        template_name: str,
        language_code: str,
        body_parameters: List[str],
    ) -> Dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "to": to_phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": str(p)} for p in body_parameters
                        ],
                    }
                ],
            },
        }
        summary = f"[TEMPLATE:{template_name}] " + " | ".join(body_parameters)
        return await self._dispatch(tenant, to_phone, "template", summary, payload)

    async def send_session_or_template(
        self,
        tenant: TenantConfig,
        to_phone: str,
        last_inbound_iso: Optional[str],
        freeform_body: str,
        buttons: Optional[List[Dict[str, str]]],
        template_name: str,
        template_language: str,
        template_params: List[str],
    ) -> Dict[str, Any]:
        if is_within_24h_window(last_inbound_iso):
            if buttons:
                return await self.send_buttons(tenant, to_phone, freeform_body, buttons)
            return await self.send_text(tenant, to_phone, freeform_body)
        return await self.send_template(
            tenant, to_phone, template_name, template_language, template_params
        )
