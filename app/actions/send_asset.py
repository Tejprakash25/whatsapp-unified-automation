"""send_asset action: Sends brochures, fee sheets, or prep PDFs/links via WhatsApp."""

from __future__ import annotations

from typing import Any, Dict

from app.actions.base import ActionContext, ActionResult, BaseAction


class SendAssetAction(BaseAction):
    action_type = "send_asset"

    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        url = str(action_cfg.get("url", "")).strip()
        title = str(action_cfg.get("title", "Information Brochure")).strip()
        caption = str(action_cfg.get("caption", "")).strip()

        if not url:
            return ActionResult(
                action_type=self.action_type,
                status="skipped",
                detail="No asset URL configured",
            )

        if url.lower().endswith(".pdf"):
            filename = title if title.lower().endswith(".pdf") else f"{title}.pdf"
            await ctx.whatsapp.send_document(
                tenant=ctx.tenant,
                to_phone=ctx.phone,
                document_url=url,
                filename=filename,
                caption=caption,
            )
        else:
            body = f"📎 *{title}*\n{caption}\n🔗 {url}".strip()
            await ctx.whatsapp.send_text(ctx.tenant, ctx.phone, body)

        return ActionResult(
            action_type=self.action_type,
            status="success",
            detail=f"Sent asset '{title}'",
            data={"url": url},
        )
