"""Multi-tenant configuration loader and TenantRegistry (tenants/<tenant_id>.json)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo


def _load_dotenv_file(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from .env without requiring python-dotenv."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class AppSettings:
    """Runtime settings loaded from environment variables."""

    whatsapp_mode: str
    tenants_dir: str
    default_tenant_id: str
    database_path: str
    admin_api_key: str
    whatsapp_api_version: str
    whatsapp_access_token: str
    whatsapp_verify_token: str
    whatsapp_app_secret: str
    google_calendar_enabled: bool
    google_service_account_json: str
    google_default_calendar_id: str
    staff_alert_webhook_url: str
    daily_summary_webhook_url: str
    reminder_poll_seconds: int
    enable_background_workers: bool
    log_level: str
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""
    openai_api_key: str = ""
    whatsapp_provider: str = "meta"
    openbsp_base_url: str = ""
    openbsp_anon_key: str = ""
    openbsp_api_key: str = ""
    openbsp_webhook_secret: str = ""

    @classmethod
    def from_env(cls, env_file: Optional[str] = ".env") -> "AppSettings":
        if env_file:
            _load_dotenv_file(Path(env_file))
        return cls(
            whatsapp_mode=os.getenv("WHATSAPP_MODE", "mock").strip().lower(),
            whatsapp_provider=os.getenv("WHATSAPP_PROVIDER", "meta").strip().lower(),
            openbsp_base_url=os.getenv("OPENBSP_BASE_URL", "").rstrip("/"),
            openbsp_anon_key=os.getenv("OPENBSP_ANON_KEY", "").strip(),
            openbsp_api_key=os.getenv("OPENBSP_API_KEY", "").strip(),
            openbsp_webhook_secret=os.getenv("OPENBSP_WEBHOOK_SECRET", "").strip(),
            tenants_dir=os.getenv("TENANTS_DIR", "tenants"),
            default_tenant_id=os.getenv("DEFAULT_TENANT_ID", "clinic").strip(),
            database_path=os.getenv("DATABASE_PATH", "data/unified_bot.db"),
            admin_api_key=os.getenv("ADMIN_API_KEY", "dev-admin-key"),
            whatsapp_api_version=os.getenv("WHATSAPP_API_VERSION", "v21.0"),
            whatsapp_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            whatsapp_verify_token=os.getenv(
                "WHATSAPP_VERIFY_TOKEN", "unified_bot_webhook_verify_2026"
            ),
            whatsapp_app_secret=os.getenv("WHATSAPP_APP_SECRET", "mock_app_secret"),
            google_calendar_enabled=os.getenv("GOOGLE_CALENDAR_ENABLED", "false")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            google_service_account_json=os.getenv(
                "GOOGLE_SERVICE_ACCOUNT_JSON", "credentials/google-service-account.json"
            ),
            google_default_calendar_id=os.getenv(
                "GOOGLE_DEFAULT_CALENDAR_ID", "primary"
            ),
            staff_alert_webhook_url=os.getenv("STAFF_ALERT_WEBHOOK_URL", "").strip(),
            daily_summary_webhook_url=os.getenv(
                "DAILY_SUMMARY_WEBHOOK_URL", ""
            ).strip(),
            reminder_poll_seconds=int(os.getenv("REMINDER_POLL_SECONDS", "60")),
            enable_background_workers=os.getenv("ENABLE_BACKGROUND_WORKERS", "true")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            razorpay_key_id=os.getenv("RAZORPAY_KEY_ID", "").strip(),
            razorpay_key_secret=os.getenv("RAZORPAY_KEY_SECRET", "").strip(),
            razorpay_webhook_secret=os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        )

    def get_whatsapp_token_for_tenant(self, tenant_id: str) -> str:
        """Allow per-tenant access token override via TENANT_<ID>_ACCESS_TOKEN."""
        env_key = f"TENANT_{tenant_id.upper()}_ACCESS_TOKEN"
        return os.getenv(env_key, "").strip() or self.whatsapp_access_token


class TenantConfig:
    """Generic, niche-agnostic tenant configuration backed by tenants/<id>.json."""

    def __init__(self, raw: Dict[str, Any]) -> None:
        for req in ("tenant_id", "business", "intake_steps", "resources", "faqs"):
            if req not in raw:
                raise ValueError(f"Tenant config missing required key '{req}'")

        self.raw = raw
        self.tenant_id: str = str(raw["tenant_id"]).strip()
        self.niche: str = str(raw.get("niche", "general"))
        self.phone_number_id: str = str(raw.get("phone_number_id", "")).strip()
        self.openbsp_account_id: str = str(raw.get("openbsp_account_id", "")).strip()
        self.business: Dict[str, Any] = raw["business"]
        self.scheduling: Dict[str, Any] = raw.get("scheduling", {})
        self.booking_mode: str = str(raw.get("booking_mode", "slot"))
        self.pricing: Dict[str, Any] = raw.get("pricing", {})
        self.payment: Dict[str, Any] = raw.get("payment", {})
        self.guardrails: List[Dict[str, Any]] = raw.get("guardrails", [])
        self.resources: List[Dict[str, Any]] = raw.get("resources", [])
        self.intake_steps: List[Dict[str, Any]] = raw.get("intake_steps", [])
        self.post_intake_actions: List[Dict[str, Any]] = raw.get(
            "post_intake_actions", [{"type": "book_slot"}]
        )
        self.faqs: List[Dict[str, Any]] = raw.get("faqs", [])
        self.handoff: Dict[str, Any] = raw.get("handoff", {})
        self.whatsapp_templates: Dict[str, Any] = raw.get("whatsapp_templates", {})

        self._resource_by_id = {r["id"]: r for r in self.resources}

    @classmethod
    def from_file(cls, path: Path) -> "TenantConfig":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data)

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.business.get("timezone", "Asia/Kolkata"))

    @property
    def currency_symbol(self) -> str:
        return self.business.get("currency_symbol", "₹")

    @property
    def booking_label(self) -> str:
        return self.business.get("booking_label", "Appointment")

    @property
    def resource_label(self) -> str:
        return self.business.get("resource_label", "Specialist")

    def get_resource(self, resource_id: str) -> Optional[Dict[str, Any]]:
        res = self._resource_by_id.get(resource_id)
        if not res:
            return None
        return {
            "id": res["id"],
            "name": res["name"],
            "category": res.get("category", self.resource_label),
            "subtitle": res.get("subtitle", ""),
            "fee": int(res.get("fee", 0)),
            "slot_minutes": int(
                res.get("slot_minutes", self.scheduling.get("default_slot_minutes", 30))
            ),
            "calendar_id": res.get("calendar_id", "primary"),
            "extra_info": res.get("extra_info", ""),
            "schedule": res.get("schedule", {}),
            "capacity": int(res.get("capacity", 1)),
            "rates": res.get("rates", {}),
        }

    def list_resources(self) -> List[Dict[str, Any]]:
        return [self.get_resource(r["id"]) for r in self.resources if self.get_resource(r["id"])]


class TenantRegistry:
    """Loads all tenants/*.json and resolves tenants by phone_number_id or tenant_id."""

    def __init__(self, tenants_dir: str | Path, default_tenant_id: str = "") -> None:
        self.tenants_dir = Path(tenants_dir)
        self.default_tenant_id = default_tenant_id
        self._by_id: Dict[str, TenantConfig] = {}
        self._by_phone_id: Dict[str, TenantConfig] = {}
        self.reload()

    def reload(self) -> None:
        if not self.tenants_dir.exists():
            raise FileNotFoundError(f"Tenants directory not found: {self.tenants_dir}")
        loaded_by_id: Dict[str, TenantConfig] = {}
        loaded_by_phone: Dict[str, TenantConfig] = {}
        for cfg_file in sorted(self.tenants_dir.glob("*.json")):
            tenant = TenantConfig.from_file(cfg_file)
            loaded_by_id[tenant.tenant_id] = tenant
            if tenant.phone_number_id:
                loaded_by_phone[tenant.phone_number_id] = tenant
        if not loaded_by_id:
            raise ValueError(f"No tenant JSON configs found in {self.tenants_dir}")
        self._by_id = loaded_by_id
        self._by_phone_id = loaded_by_phone

    def get(self, tenant_id: str) -> Optional[TenantConfig]:
        return self._by_id.get(tenant_id)

    def resolve(
        self,
        *,
        phone_number_id: Optional[str] = None,
        header_tenant_id: Optional[str] = None,
    ) -> Optional[TenantConfig]:
        """Resolve tenant dynamically: explicit header -> WhatsApp phone_number_id -> default."""
        if header_tenant_id and header_tenant_id in self._by_id:
            return self._by_id[header_tenant_id]
        if phone_number_id and phone_number_id in self._by_phone_id:
            return self._by_phone_id[phone_number_id]
        if self.default_tenant_id and self.default_tenant_id in self._by_id:
            return self._by_id[self.default_tenant_id]
        return None

    def list_tenants(self) -> List[TenantConfig]:
        return list(self._by_id.values())
