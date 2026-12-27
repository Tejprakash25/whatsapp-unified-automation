"""Base types for modular post-intake actions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from app.calendar_sync import CalendarSyncService
from app.config import AppSettings, TenantConfig
from app.database import Database
from app.whatsapp_client import WhatsAppClient


@dataclass
class ActionContext:
    """Shared context passed through the post-intake action pipeline."""

    settings: AppSettings
    tenant: TenantConfig
    db: Database
    whatsapp: WhatsAppClient
    calendar_sync: CalendarSyncService
    phone: str
    collected_data: Dict[str, Any]
    booking: Optional[Dict[str, Any]] = None
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ActionResult:
    action_type: str
    status: str  # "success" | "skipped" | "failed"
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_type": self.action_type,
            "status": self.status,
            "detail": self.detail,
            "data": self.data,
        }


class BaseAction(ABC):
    """Interface implemented by every modular post-intake action."""

    action_type: str = "base"

    @abstractmethod
    async def execute(
        self, ctx: ActionContext, action_cfg: Dict[str, Any]
    ) -> ActionResult:
        """Execute this action and return a structured ActionResult."""
