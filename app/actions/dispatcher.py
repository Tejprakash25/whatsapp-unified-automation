"""ActionDispatcher: Runs a tenant's configured post_intake_actions pipeline."""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from app.actions.base import ActionContext, ActionResult, BaseAction
from app.actions.book_slot import BookSlotAction
from app.actions.notify_staff import NotifyStaffAction
from app.actions.payment_link import CreatePaymentLinkAction
from app.actions.send_asset import SendAssetAction
from app.actions.webhook_push import WebhookPushAction
from app.database import SlotConflictError

logger = logging.getLogger(__name__)


class ActionDispatcher:
    """Registry and runner for modular post-intake actions."""

    def __init__(self) -> None:
        self._handlers: Dict[str, BaseAction] = {
            "book_slot": BookSlotAction(),
            "webhook_push": WebhookPushAction(),
            "send_asset": SendAssetAction(),
            "notify_staff": NotifyStaffAction(),
            "create_payment_link": CreatePaymentLinkAction(),
        }

    def register(self, action: BaseAction) -> None:
        self._handlers[action.action_type] = action

    async def dispatch_all(
        self, ctx: ActionContext, action_configs: List[Dict[str, Any]]
    ) -> List[ActionResult]:
        results: List[ActionResult] = []
        for cfg in action_configs:
            atype = str(cfg.get("type", "")).strip()
            handler = self._handlers.get(atype)
            if not handler:
                logger.warning("Unknown post-intake action type: %s", atype)
                results.append(
                    ActionResult(
                        action_type=atype,
                        status="skipped",
                        detail="Unknown action type",
                    )
                )
                continue
            try:
                res = await handler.execute(ctx, cfg)
                results.append(res)
            except SlotConflictError:
                # Propagate atomic slot conflict immediately so caller can re-prompt slots
                raise
            except Exception as exc:
                logger.exception("Action %s failed: %s", atype, exc)
                results.append(
                    ActionResult(action_type=atype, status="failed", detail=str(exc))
                )

        if ctx.booking:
            ctx.db.update_booking_actions_log(
                ctx.tenant.tenant_id,
                int(ctx.booking["id"]),
                [r.to_dict() for r in results],
            )
            ctx.booking["actions_log"] = [r.to_dict() for r in results]

        return results
