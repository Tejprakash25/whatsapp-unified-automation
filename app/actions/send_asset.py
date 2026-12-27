"""send_asset action: Sends brochures, fee sheets, or prep PDFs/links via WhatsApp."""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urlsplit

from app.actions.base import ActionContext, ActionResult, BaseAction


class SendAssetAction(BaseAction):
    action_type = "send_asset"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        configured_urls = action_cfg.get("urls", action_cfg.get("media_urls", []))
        if isinstance(configured_urls, str):
            configured_urls = [configured_urls]
        urls = [str(value).strip() for value in configured_urls if str(value).strip()]
        single_url = str(action_cfg.get("url", "")).strip()
        if single_url:
            urls.insert(0, single_url)
        title = str(action_cfg.get("title", "Information Brochure")).strip()
        caption = str(action_cfg.get("caption", "")).strip()

        if not urls:
            return ActionResult(
                action_type=self.action_type,
                status="skipped",
                detail="No asset URL configured",
            )

        for url in urls:
            suffix = urlsplit(url).path.lower().rsplit(".", 1)[-1] if "." in urlsplit(url).path else ""
            if suffix == "pdf":
                filename = title if title.lower().endswith(".pdf") else f"{title}.pdf"
                await ctx.whatsapp.send_document(
                    tenant=ctx.tenant,
                    to_phone=ctx.phone,
                    document_url=url,
                    filename=filename,
                    caption=caption,
                )
            elif suffix in {"jpg", "jpeg", "png", "webp"}:
                await ctx.whatsapp.send_image(ctx.tenant, ctx.phone, url, caption)
            else:
                await ctx.whatsapp.send_text(
                    ctx.tenant, ctx.phone, f"📎 *{title}*\n{caption}\n🔗 {url}".strip()
                )

        return ActionResult(
            action_type=self.action_type,
            status="success",
            detail=f"Sent asset '{title}'",
            data={"urls": urls},
        )
