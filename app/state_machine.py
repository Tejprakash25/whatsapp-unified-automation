"""Generic, config-driven multi-tenant conversation state machine & intake engine."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.actions import ActionContext, ActionDispatcher
from app.calendar_sync import CalendarSyncService
from app.config import AppSettings, TenantConfig
from app.database import Database, SlotConflictError
from app.date_parser import SlotEngine, format_slot_human, parse_natural_datetime
from app.whatsapp_client import WhatsAppClient

logger = logging.getLogger(__name__)


class ConversationEngine:
    """Niche-agnostic WhatsApp conversation engine driven entirely by tenants/<id>.json."""

    def __init__(
        self,
        settings: AppSettings,
        db: Database,
        whatsapp: WhatsAppClient,
        calendar_sync: CalendarSyncService,
        dispatcher: ActionDispatcher,
    ) -> None:
        self.settings = settings
        self.db = db
        self.whatsapp = whatsapp
        self.calendar_sync = calendar_sync
        self.dispatcher = dispatcher
        self.slots = SlotEngine(db)

    async def handle_inbound(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        interactive_id: Optional[str] = None,
        now: Optional[datetime] = None,
        message_type: str = "text",
    ) -> None:
        clean_text = (text or "").strip()
        action_id = (interactive_id or "").strip()
        lower_text = clean_text.lower()

        contact = self.db.upsert_contact_inbound(tenant.tenant_id, phone)
        self.db.log_message(
            tenant_id=tenant.tenant_id,
            phone=phone,
            direction="inbound",
            message_type="interactive" if action_id else message_type,
            content=f"{clean_text} [id={action_id}]" if action_id else clean_text,
        )

        # 1. If bot is paused for human handoff, stay silent unless user explicitly resumes
        if contact.get("bot_paused"):
            if lower_text in {"resume bot", "restart bot", "bot", "menu"}:
                self.db.set_bot_paused(tenant.tenant_id, phone, paused=False)
                self.db.clear_conversation(tenant.tenant_id, phone)
                await self.whatsapp.send_text(
                    tenant, phone, "Automated assistant resumed. How can I help you today?"
                )
                await self._send_main_menu(tenant, phone)
            else:
                logger.info(
                    "Bot paused for %s/%s (handoff active). Message logged for staff.",
                    tenant.tenant_id,
                    phone,
                )
            return

        if message_type == "audio" and not clean_text:
            await self.whatsapp.send_text(
                tenant,
                phone,
                "I couldn't transcribe that voice note. Please send your request as text, or reply *Call me* and our team will get back to you.",
            )
            return

        # 2. Instant Human Staff / Urgent Handoff trigger (works from ANY state)
        if action_id == "btn_handoff" or self._is_handoff_trigger(tenant, lower_text):
            await self._trigger_handoff(tenant, phone, clean_text or "Requested human staff")
            return

        # 3. Reminder action callbacks (work from ANY state)
        if action_id.startswith("rem_confirm:"):
            ref = action_id.split(":", 1)[1]
            await self.whatsapp.send_text(
                tenant,
                phone,
                f"Thank you! Your {tenant.booking_label.lower()} *{ref}* is confirmed. We look forward to seeing you at {tenant.business['name']}.",
            )
            return
        if action_id.startswith("rem_reschedule:"):
            ref = action_id.split(":", 1)[1]
            await self._start_reschedule(tenant, phone, booking_ref=ref, now=now)
            return
        if action_id.startswith("rem_cancel:"):
            ref = action_id.split(":", 1)[1]
            await self._start_cancel(tenant, phone, booking_ref=ref)
            return

        # 4. Global navigation resets
        if action_id == "btn_menu" or lower_text in {"menu", "hi", "hello", "hey", "start", "home"}:
            self.db.clear_conversation(tenant.tenant_id, phone)
            await self._send_main_menu(tenant, phone)
            return

        if lower_text in {"cancel flow", "exit", "stop"}:
            self.db.clear_conversation(tenant.tenant_id, phone)
            await self.whatsapp.send_text(
                tenant,
                phone,
                "No problem — I've cancelled the current step. Reply *Menu* anytime to start again.",
            )
            return

        # 5. Tenant-defined guardrails (e.g., medical advice refusal for clinics, legal guardrail for real estate)
        guardrail_msg = self._match_guardrail(tenant, lower_text)
        if guardrail_msg:
            await self.whatsapp.send_buttons(
                tenant,
                phone,
                guardrail_msg,
                buttons=[
                    {"id": "btn_book", "title": f"Book {tenant.booking_label}"[:20]},
                    {"id": "btn_handoff", "title": "Talk to Team"},
                    {"id": "btn_menu", "title": "Main Menu"},
                ],
            )
            return

        # 6. Route based on current persisted conversation state
        state, step_index, collected, meta = self.db.get_conversation(
            tenant.tenant_id, phone
        )

        if state == "IDLE":
            await self._handle_idle(tenant, phone, clean_text, action_id, now=now)
        elif state == "INTAKE":
            await self._handle_intake_step(
                tenant, phone, clean_text, action_id, step_index, collected, meta, now=now
            )
        elif state == "INTAKE_CONFIRM":
            await self._handle_intake_confirm(
                tenant, phone, clean_text, action_id, collected, meta, now=now
            )
        elif state == "RESCHEDULE_SELECT_SLOT":
            await self._handle_reschedule_slot(
                tenant, phone, clean_text, action_id, meta, now=now
            )
        elif state == "CANCEL_CONFIRM":
            await self._handle_cancel_confirm(
                tenant, phone, clean_text, action_id, meta
            )
        else:
            self.db.clear_conversation(tenant.tenant_id, phone)
            await self._send_main_menu(tenant, phone)

    # ------------------------------------------------------------------
    # Guards, FAQs & Main Menu
    # ------------------------------------------------------------------
    def _is_handoff_trigger(self, tenant: TenantConfig, lower_text: str) -> bool:
        triggers = [k.lower() for k in tenant.handoff.get("trigger_keywords", [])]
        emergencies = [k.lower() for k in tenant.handoff.get("emergency_keywords", [])]
        return any(kw and kw in lower_text for kw in triggers + emergencies)

    def _match_guardrail(self, tenant: TenantConfig, lower_text: str) -> Optional[str]:
        for guard in tenant.guardrails:
            for pat in guard.get("patterns", []):
                if re.search(pat, lower_text):
                    return str(guard.get("response", ""))
        return None

    def _match_faq(
        self, tenant: TenantConfig, lower_text: str
    ) -> Optional[Dict[str, Any]]:
        best_faq = None
        best_score = 0
        for faq in tenant.faqs:
            score = sum(1 for kw in faq.get("keywords", []) if kw.lower() in lower_text)
            if score > best_score:
                best_score = score
                best_faq = faq
        return best_faq if best_score > 0 else None

    async def _send_main_menu(self, tenant: TenantConfig, phone: str) -> None:
        biz = tenant.business
        book_btn = f"Book {tenant.booking_label}"[:20]
        await self.whatsapp.send_buttons(
            tenant,
            phone,
            (
                f"Welcome to *{biz['name']}*!\n"
                f"{biz.get('tagline', '')}\n\n"
                f"How can we help you today? Tap an option below or ask a question directly."
            ),
            buttons=[
                {"id": "btn_book", "title": book_btn},
                {"id": "btn_faqs", "title": "FAQs & My Bookings"},
                {"id": "btn_handoff", "title": "Talk to Team"},
            ],
            footer="Reply 'Menu' anytime to restart",
        )

    async def _send_faq_menu(self, tenant: TenantConfig, phone: str) -> None:
        rows = [
            {
                "id": f"faq:{faq['id']}",
                "title": faq["question"][:24],
                "description": "Tap to view details",
            }
            for faq in tenant.faqs
        ]
        rows.append(
            {
                "id": "act_my_bookings",
                "title": f"My {tenant.booking_label}s"[:24],
                "description": "View, reschedule, or cancel",
            }
        )
        await self.whatsapp.send_list(
            tenant,
            phone,
            f"Select an FAQ or manage your upcoming {tenant.booking_label.lower()}s:",
            button_text="View Options",
            sections=[{"title": "Info & Bookings", "rows": rows}],
        )

    async def _handle_idle(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        action_id: str,
        now: Optional[datetime] = None,
    ) -> None:
        lower = text.lower()
        book_btn = f"Book {tenant.booking_label}"[:20]

        if action_id == "btn_book" or any(
            w in lower for w in ("book", "appointment", "visit", "tour", "schedule", "slot", "enquir")
        ):
            await self._start_intake(tenant, phone, now=now)
            return

        if action_id == "btn_faqs" or lower in {"faq", "faqs", "info", "help"}:
            await self._send_faq_menu(tenant, phone)
            return

        if action_id.startswith("faq:"):
            faq_id = action_id.split(":", 1)[1]
            faq = next((f for f in tenant.faqs if f["id"] == faq_id), None)
            if faq:
                await self._send_faq_answer(tenant, phone, faq, book_btn)
                return

        if action_id == "act_my_bookings" or "my booking" in lower or "my appointment" in lower:
            await self._show_upcoming_bookings(tenant, phone)
            return

        if "reschedule" in lower:
            await self._start_reschedule(tenant, phone, booking_ref=None, now=now)
            return

        if "cancel" in lower:
            await self._start_cancel(tenant, phone, booking_ref=None)
            return

        matched_faq = self._match_faq(tenant, lower)
        if matched_faq:
            await self._send_faq_answer(tenant, phone, matched_faq, book_btn)
            return

        await self._send_main_menu(tenant, phone)

    async def _send_faq_answer(
        self,
        tenant: TenantConfig,
        phone: str,
        faq: Dict[str, Any],
        book_btn: str,
    ) -> None:
        await self.whatsapp.send_buttons(
            tenant,
            phone,
            faq["answer"],
            buttons=[
                {"id": "btn_book", "title": book_btn},
                {"id": "btn_faqs", "title": "More FAQs"},
                {"id": "btn_handoff", "title": "Talk to Team"},
            ],
        )
        for media_url in faq.get("media_urls", []):
            await self.whatsapp.send_image(tenant, phone, str(media_url))

    # ------------------------------------------------------------------
    # Dynamic Config-Driven Intake Engine
    # ------------------------------------------------------------------
    async def _start_intake(
        self, tenant: TenantConfig, phone: str, now: Optional[datetime] = None
    ) -> None:
        if not tenant.intake_steps:
            await self._send_main_menu(tenant, phone)
            return
        self.db.set_conversation(tenant.tenant_id, phone, "INTAKE", 0, {}, {})
        await self._prompt_current_step(tenant, phone, 0, {}, {}, now=now)

    async def _prompt_current_step(
        self,
        tenant: TenantConfig,
        phone: str,
        step_index: int,
        collected: Dict[str, Any],
        meta: Dict[str, Any],
        now: Optional[datetime] = None,
    ) -> None:
        step = tenant.intake_steps[step_index]
        total = len(tenant.intake_steps)
        prefix = f"*Step {step_index + 1} of {total}:* {step['prompt']}"
        ftype = step.get("field_type", "text")

        if ftype == "choice":
            options = step.get("options", [])
            if 1 <= len(options) <= 3:
                await self.whatsapp.send_buttons(
                    tenant,
                    phone,
                    prefix,
                    buttons=[
                        {"id": f"opt:{o['id']}", "title": o["title"][:20]}
                        for o in options
                    ],
                )
            else:
                rows = [
                    {
                        "id": f"opt:{o['id']}",
                        "title": o["title"][:24],
                        "description": o.get("description", "")[:72],
                    }
                    for o in options
                ]
                await self.whatsapp.send_list(
                    tenant,
                    phone,
                    prefix,
                    button_text="Select Option",
                    sections=[{"title": step["label"][:24], "rows": rows}],
                )
            return

        if ftype == "resource":
            await self._send_resource_picker(tenant, phone, prefix)
            return

        if ftype == "slot":
            resource_id = str(collected.get("resource_id", ""))
            if not resource_id and tenant.resources:
                resource_id = tenant.resources[0]["id"]
                collected["resource_id"] = resource_id
            suggestions = self.slots.generate_available_slots(
                tenant, resource_id, days=7, now=now
            )[: int(tenant.scheduling.get("max_suggestions", 4))]
            meta["suggested_slots"] = suggestions
            self.db.set_conversation(
                tenant.tenant_id, phone, "INTAKE", step_index, collected, meta
            )
            resource = tenant.get_resource(resource_id)
            extra = (
                f"\nℹ️ *Note:* {resource['extra_info']}"
                if resource and resource.get("extra_info")
                else ""
            )
            await self._send_slot_prompt(
                tenant, phone, f"{prefix}{extra}", suggestions
            )
            return

        await self.whatsapp.send_text(tenant, phone, prefix)

    async def _send_resource_picker(
        self, tenant: TenantConfig, phone: str, prompt_text: str
    ) -> None:
        grouped: Dict[str, List[Dict[str, str]]] = {}
        for res in tenant.list_resources():
            cat = res.get("category") or tenant.resource_label
            grouped.setdefault(cat, []).append(
                {
                    "id": f"res:{res['id']}",
                    "title": res["name"][:24],
                    "description": res.get("subtitle", "")[:72],
                }
            )
        sections = [{"title": cat[:24], "rows": rows} for cat, rows in grouped.items()]
        await self.whatsapp.send_list(
            tenant,
            phone,
            prompt_text,
            button_text=f"Select {tenant.resource_label}"[:20],
            sections=sections,
        )

    async def _send_slot_prompt(
        self,
        tenant: TenantConfig,
        phone: str,
        header_text: str,
        suggestions: List[Dict[str, str]],
    ) -> None:
        if not suggestions:
            await self.whatsapp.send_buttons(
                tenant,
                phone,
                f"{header_text}\n\nNo automated slots are open right now. Please connect with our team.",
                buttons=[
                    {"id": "btn_handoff", "title": "Talk to Team"},
                    {"id": "btn_menu", "title": "Main Menu"},
                ],
            )
            return
        rows = [
            {
                "id": f"slot:{i}",
                "title": f"{i + 1}. {slot['label']}"[:24],
                "description": f"Available ({slot['label']})",
            }
            for i, slot in enumerate(suggestions)
        ]
        numbered = "\n".join(
            f"  *{i + 1}.* {slot['label']}" for i, slot in enumerate(suggestions)
        )
        await self.whatsapp.send_list(
            tenant,
            phone,
            f"{header_text}\n\n{numbered}",
            button_text="Pick a Time Slot",
            sections=[{"title": "Available Slots", "rows": rows}],
        )

    def _validate_and_parse_step(
        self,
        tenant: TenantConfig,
        step: Dict[str, Any],
        text: str,
        action_id: str,
        collected: Dict[str, Any],
        meta: Dict[str, Any],
        now: Optional[datetime] = None,
    ) -> Tuple[bool, Any, Optional[str], Optional[List[Dict[str, str]]]]:
        """
        Validate a user response against a generic intake_step definition.
        Returns (is_valid, parsed_value, error_message, refreshed_slot_suggestions).
        """
        ftype = step.get("field_type", "text")
        validation = step.get("validation", {})
        required = bool(step.get("required", True))
        stripped = text.strip()

        if not required and stripped.lower() in {"skip", "na", "n/a", "none"}:
            return True, "", None, None

        if ftype == "text":
            min_len = int(validation.get("min_length", 1))
            if len(stripped) < min_len:
                return False, None, f"Please enter a valid {step['label'].lower()}.", None
            regex_pat = validation.get("regex")
            if regex_pat and not re.search(regex_pat, stripped):
                return (
                    False,
                    None,
                    f"That doesn't match the expected format for {step['label']}. {step['prompt']}",
                    None,
                )
            return True, stripped, None, None

        if ftype == "number":
            m = re.search(r"(\d+(?:\.\d+)?)", stripped)
            if not m:
                return False, None, f"Please enter a valid number for {step['label']}.", None
            val = float(m.group(1))
            if "min" in validation and val < float(validation["min"]):
                return False, None, f"Value must be at least {validation['min']}.", None
            if "max" in validation and val > float(validation["max"]):
                return False, None, f"Value must be at most {validation['max']}.", None
            return True, (int(val) if val.is_integer() else val), None, None

        if ftype == "phone":
            digits = re.sub(r"\D", "", stripped)
            if not (10 <= len(digits) <= 15):
                return False, None, "Please enter a valid 10–15 digit phone number.", None
            return True, digits, None, None

        if ftype == "date":
            p_date, _ = parse_natural_datetime(stripped, tenant.timezone, now=now)
            if not p_date:
                return False, None, "Please enter a valid date (e.g., `tomorrow` or `25 Nov`).", None
            return True, p_date.isoformat(), None, None

        if ftype == "time":
            _, p_time = parse_natural_datetime(stripped, tenant.timezone, now=now)
            if not p_time:
                return False, None, "Please enter a valid time (e.g., `10:30 AM` or `5 PM`).", None
            return True, p_time.strftime("%H:%M"), None, None

        if ftype == "choice":
            options = step.get("options", [])
            if action_id.startswith("opt:"):
                opt_id = action_id.split(":", 1)[1]
                for opt in options:
                    if opt["id"] == opt_id:
                        return True, opt["title"], None, None
            if stripped.isdigit():
                idx = int(stripped) - 1
                if 0 <= idx < len(options):
                    return True, options[idx]["title"], None, None
            lower = stripped.lower()
            for opt in options:
                if lower == opt["id"].lower() or lower in opt["title"].lower():
                    return True, opt["title"], None, None
            return False, None, f"Please pick one of the listed options for {step['label']}.", None

        if ftype == "resource":
            resources = tenant.list_resources()
            if action_id.startswith("res:"):
                res_id = action_id.split(":", 1)[1]
                if tenant.get_resource(res_id):
                    return True, res_id, None, None
            if stripped.isdigit():
                idx = int(stripped) - 1
                if 0 <= idx < len(resources):
                    return True, resources[idx]["id"], None, None
            lower = stripped.lower()
            for res in resources:
                if (
                    lower == res["id"].lower()
                    or lower in res["name"].lower()
                    or lower in res.get("subtitle", "").lower()
                ):
                    return True, res["id"], None, None
            return (
                False,
                None,
                f"I couldn't match that {tenant.resource_label.lower()}. Please select from the list.",
                None,
            )

        if ftype == "slot":
            suggestions = meta.get("suggested_slots", [])
            chosen = self._pick_suggested_slot(stripped, action_id, suggestions)
            if chosen:
                return True, chosen, None, None
            resource_id = str(collected.get("resource_id", ""))
            match_res = self.slots.match_or_suggest_slots(
                tenant, resource_id, stripped, now=now
            )
            if match_res["status"] == "exact":
                return True, match_res["matched_slot"], None, None
            return False, None, match_res["reason"], match_res["suggestions"]

        return True, stripped, None, None

    def _pick_suggested_slot(
        self, text: str, action_id: str, suggestions: List[Dict[str, str]]
    ) -> Optional[Dict[str, str]]:
        if action_id.startswith("slot:"):
            try:
                idx = int(action_id.split(":", 1)[1])
                if 0 <= idx < len(suggestions):
                    return suggestions[idx]
            except ValueError:
                return None
        if text.isdigit():
            idx = int(text) - 1
            if 0 <= idx < len(suggestions):
                return suggestions[idx]
        return None

    async def _handle_intake_step(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        action_id: str,
        step_index: int,
        collected: Dict[str, Any],
        meta: Dict[str, Any],
        now: Optional[datetime] = None,
    ) -> None:
        if step_index >= len(tenant.intake_steps):
            await self._send_intake_confirmation(tenant, phone, collected, meta)
            return

        step = tenant.intake_steps[step_index]
        valid, parsed_value, err_msg, new_suggestions = self._validate_and_parse_step(
            tenant, step, text, action_id, collected, meta, now=now
        )

        if not valid:
            if step.get("field_type") == "slot" and new_suggestions is not None:
                meta["suggested_slots"] = new_suggestions
                self.db.set_conversation(
                    tenant.tenant_id, phone, "INTAKE", step_index, collected, meta
                )
                await self._send_slot_prompt(
                    tenant,
                    phone,
                    f"{err_msg}\n\nReply with a slot number (1–{len(new_suggestions)}), tap *Pick a Time Slot*, or enter another date & time:",
                    new_suggestions,
                )
            else:
                await self.whatsapp.send_text(tenant, phone, err_msg or "Invalid input. Please try again.")
                if step.get("field_type") in {"choice", "resource"}:
                    await self._prompt_current_step(
                        tenant, phone, step_index, collected, meta, now=now
                    )
            return

        key = step["key"]
        collected[key] = parsed_value
        checkout_key = tenant.pricing.get("check_out_key", "check_out")
        checkin_key = tenant.pricing.get("check_in_key", "check_in")
        if (
            tenant.booking_mode == "inquiry_or_capacity"
            and key == checkout_key
            and checkin_key in collected
            and parsed_value <= collected[checkin_key]
        ):
            collected.pop(key, None)
            await self.whatsapp.send_text(
                tenant, phone, "Check-out must be after check-in. Please enter another date."
            )
            return
        handoff_threshold = step.get("validation", {}).get("handoff_if_gte")
        if handoff_threshold is not None and float(parsed_value) >= float(handoff_threshold):
            await self._trigger_handoff(
                tenant,
                phone,
                f"{step['label']} reached configured staff-review threshold",
                collected_data=collected,
            )
            return
        if key in {"full_name", "parent_name", "patient_name", "name"} and isinstance(parsed_value, str):
            self.db.update_contact_name(tenant.tenant_id, phone, parsed_value)

        next_index = step_index + 1
        if next_index < len(tenant.intake_steps):
            self.db.set_conversation(
                tenant.tenant_id, phone, "INTAKE", next_index, collected, meta
            )
            await self._prompt_current_step(
                tenant, phone, next_index, collected, meta, now=now
            )
        else:
            await self._send_intake_confirmation(tenant, phone, collected, meta)

    async def _send_intake_confirmation(
        self,
        tenant: TenantConfig,
        phone: str,
        collected: Dict[str, Any],
        meta: Dict[str, Any],
    ) -> None:
        self.db.set_conversation(
            tenant.tenant_id, phone, "INTAKE_CONFIRM", len(tenant.intake_steps), collected, meta
        )
        lines = [f"📋 *Please Confirm Your {tenant.booking_label}*\n"]
        for step in tenant.intake_steps:
            val = collected.get(step["key"])
            if step["field_type"] == "resource" and val:
                res = tenant.get_resource(str(val))
                display = res["name"] if res else str(val)
                if res and res.get("fee", 0) > 0:
                    display += f" ({tenant.currency_symbol}{res['fee']})"
            elif step["field_type"] == "slot" and isinstance(val, dict):
                display = val.get("label", val.get("start_iso", ""))
            else:
                display = str(val) if val not in (None, "") else "None"
            lines.append(f"• *{step['label']}:* {display}")

        await self.whatsapp.send_buttons(
            tenant,
            phone,
            "\n".join(lines),
            buttons=[
                {"id": "btn_confirm_book", "title": "Confirm"},
                {"id": "btn_change_slot", "title": "Change Slot"},
                {"id": "btn_cancel_flow", "title": "Cancel"},
            ],
        )

    async def _handle_intake_confirm(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        action_id: str,
        collected: Dict[str, Any],
        meta: Dict[str, Any],
        now: Optional[datetime] = None,
    ) -> None:
        lower = text.lower()
        if action_id == "btn_cancel_flow" or lower in {"cancel", "no"}:
            self.db.clear_conversation(tenant.tenant_id, phone)
            await self.whatsapp.send_text(
                tenant,
                phone,
                f"{tenant.booking_label} cancelled. Reply *Menu* anytime to start again.",
            )
            return

        if action_id == "btn_change_slot" or "change" in lower:
            slot_idx = next(
                (i for i, s in enumerate(tenant.intake_steps) if s.get("field_type") == "slot"),
                0,
            )
            self.db.set_conversation(
                tenant.tenant_id, phone, "INTAKE", slot_idx, collected, meta
            )
            await self._prompt_current_step(
                tenant, phone, slot_idx, collected, meta, now=now
            )
            return

        if action_id == "btn_confirm_book" or lower in {"confirm", "yes", "ok"}:
            ctx = ActionContext(
                settings=self.settings,
                tenant=tenant,
                db=self.db,
                whatsapp=self.whatsapp,
                calendar_sync=self.calendar_sync,
                phone=phone,
                collected_data=collected,
            )
            try:
                await self.dispatcher.dispatch_all(ctx, tenant.post_intake_actions)
            except SlotConflictError:
                if tenant.booking_mode == "inquiry_or_capacity":
                    await self._trigger_handoff(
                        tenant,
                        phone,
                        "Requested room capacity needs staff confirmation",
                        collected_data=collected,
                    )
                    return
                slot_idx = next(
                    (i for i, s in enumerate(tenant.intake_steps) if s.get("field_type") == "slot"),
                    0,
                )
                resource_id = str(collected.get("resource_id", ""))
                suggestions = self.slots.generate_available_slots(
                    tenant, resource_id, days=7, now=now
                )[: int(tenant.scheduling.get("max_suggestions", 4))]
                meta["suggested_slots"] = suggestions
                self.db.set_conversation(
                    tenant.tenant_id, phone, "INTAKE", slot_idx, collected, meta
                )
                await self._send_slot_prompt(
                    tenant,
                    phone,
                    "Sorry — that slot was just booked by someone else. Please pick one of the nearest open slots:",
                    suggestions,
                )
                return

            self.db.clear_conversation(tenant.tenant_id, phone)
            booking = ctx.booking
            biz = tenant.business
            ref_line = f"• *Reference:* `{booking['booking_ref']}`\n" if booking else ""
            res_line = (
                f"• *{tenant.resource_label}:* {booking['resource_name']}\n"
                if booking and booking.get("resource_name")
                else ""
            )
            time_line = (
                f"• *Date & Time:* {format_slot_human(booking['start_iso'])}\n"
                if booking and booking.get("start_iso")
                else ""
            )
            if booking and tenant.booking_mode == "inquiry_or_capacity":
                checkin_key = tenant.pricing.get("check_in_key", "check_in")
                checkout_key = tenant.pricing.get("check_out_key", "check_out")
                time_line = (
                    f"• *Stay:* {collected.get(checkin_key, '')} to "
                    f"{collected.get(checkout_key, '')}\n"
                )
            awaiting_payment = bool(
                booking and booking.get("payment_status") == "pending_advance"
            )
            title = (
                "Reservation request received; payment is still needed"
                if awaiting_payment
                else f"{tenant.booking_label} Confirmed!"
            )
            payment_note = (
                "Complete the advance payment link sent above to confirm your stay."
                if awaiting_payment and booking.get("payment_ref")
                else "Our team will help complete payment confirmation."
                if awaiting_payment
                else "Automated reminders are scheduled 24h and 2h prior. Reply *Reschedule* or *Cancel* anytime if your plans change."
            )
            await self.whatsapp.send_text(
                tenant,
                phone,
                (
                    f"✅ *{title}*\n\n"
                    f"{ref_line}{res_line}{time_line}"
                    f"• *Location:* {biz.get('address', '')}\n"
                    f"• *Maps:* {biz.get('google_maps_url', '')}\n\n"
                    f"{payment_note}"
                ),
            )
            return

        await self.whatsapp.send_text(
            tenant, phone, "Please tap *Confirm*, *Change Slot*, or *Cancel*."
        )

    # ------------------------------------------------------------------
    # Upcoming Bookings, Reschedule & Cancel Flows
    # ------------------------------------------------------------------
    async def _show_upcoming_bookings(self, tenant: TenantConfig, phone: str) -> None:
        upcoming = self.db.get_upcoming_bookings(tenant.tenant_id, phone)
        if not upcoming:
            await self.whatsapp.send_buttons(
                tenant,
                phone,
                f"You have no upcoming confirmed {tenant.booking_label.lower()}s.",
                buttons=[
                    {"id": "btn_book", "title": f"Book {tenant.booking_label}"[:20]},
                    {"id": "btn_menu", "title": "Main Menu"},
                ],
            )
            return

        first = upcoming[0]
        lines = [
            f"• `{b['booking_ref']}` — *{b['resource_name']}* on {format_slot_human(b['start_iso'])}"
            for b in upcoming[:5]
        ]
        await self.whatsapp.send_buttons(
            tenant,
            phone,
            f"📅 *Your Upcoming {tenant.booking_label}s:*\n" + "\n".join(lines),
            buttons=[
                {"id": f"rem_reschedule:{first['booking_ref']}", "title": "Reschedule"},
                {"id": f"rem_cancel:{first['booking_ref']}", "title": "Cancel Booking"},
                {"id": "btn_menu", "title": "Main Menu"},
            ],
        )

    async def _start_reschedule(
        self,
        tenant: TenantConfig,
        phone: str,
        booking_ref: Optional[str],
        now: Optional[datetime] = None,
    ) -> None:
        booking = (
            self.db.get_booking_by_ref(tenant.tenant_id, booking_ref)
            if booking_ref
            else (self.db.get_upcoming_bookings(tenant.tenant_id, phone) or [None])[0]
        )
        if not booking or booking["status"] != "confirmed":
            await self.whatsapp.send_text(
                tenant,
                phone,
                f"I couldn't find an active upcoming {tenant.booking_label.lower()} to reschedule.",
            )
            return

        suggestions = self.slots.generate_available_slots(
            tenant, booking["resource_id"], days=7, now=now
        )[: int(tenant.scheduling.get("max_suggestions", 4))]
        self.db.set_conversation(
            tenant.tenant_id,
            phone,
            "RESCHEDULE_SELECT_SLOT",
            0,
            {},
            {
                "booking_id": booking["id"],
                "booking_ref": booking["booking_ref"],
                "resource_id": booking["resource_id"],
                "resource_name": booking["resource_name"],
                "suggested_slots": suggestions,
            },
        )
        await self._send_slot_prompt(
            tenant,
            phone,
            f"Rescheduling *{booking['booking_ref']}* ({booking['resource_name']}).\nType a new preferred date & time or choose from these open slots:",
            suggestions,
        )

    async def _handle_reschedule_slot(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        action_id: str,
        meta: Dict[str, Any],
        now: Optional[datetime] = None,
    ) -> None:
        suggestions = meta.get("suggested_slots", [])
        chosen = self._pick_suggested_slot(text.strip(), action_id, suggestions)
        if not chosen:
            match_res = self.slots.match_or_suggest_slots(
                tenant, meta["resource_id"], text, now=now
            )
            if match_res["status"] == "exact":
                chosen = match_res["matched_slot"]
            else:
                meta["suggested_slots"] = match_res["suggestions"]
                self.db.set_conversation(
                    tenant.tenant_id, phone, "RESCHEDULE_SELECT_SLOT", 0, {}, meta
                )
                await self._send_slot_prompt(
                    tenant,
                    phone,
                    f"{match_res['reason']}\nPlease choose an open slot:",
                    match_res["suggestions"],
                )
                return

        try:
            updated = self.db.reschedule_booking_atomic(
                tenant_id=tenant.tenant_id,
                booking_id=int(meta["booking_id"]),
                new_start_iso=chosen["start_iso"],
                new_end_iso=chosen["end_iso"],
                reminder_offsets_hours=list(
                    tenant.scheduling.get("reminder_offsets_hours", [24, 2])
                ),
            )
        except SlotConflictError:
            suggestions = self.slots.generate_available_slots(
                tenant, meta["resource_id"], days=7, now=now
            )[: int(tenant.scheduling.get("max_suggestions", 4))]
            meta["suggested_slots"] = suggestions
            self.db.set_conversation(
                tenant.tenant_id, phone, "RESCHEDULE_SELECT_SLOT", 0, {}, meta
            )
            await self._send_slot_prompt(
                tenant,
                phone,
                "That slot was just taken. Please pick another open slot:",
                suggestions,
            )
            return

        res = tenant.get_resource(updated["resource_id"]) or {}
        event_id, sync_status = self.calendar_sync.update_event(
            tenant, updated, res.get("calendar_id", "primary")
        )
        self.db.update_calendar_sync(
            tenant.tenant_id, updated["id"], event_id, sync_status
        )
        self.db.clear_conversation(tenant.tenant_id, phone)

        await self.whatsapp.send_text(
            tenant,
            phone,
            (
                f"✅ *{tenant.booking_label} Rescheduled!*\n\n"
                f"• *Reference:* `{updated['booking_ref']}`\n"
                f"• *{tenant.resource_label}:* {updated['resource_name']}\n"
                f"• *New Date & Time:* {format_slot_human(updated['start_iso'])}\n\n"
                f"Your automated reminders have been updated."
            ),
        )

    async def _start_cancel(
        self, tenant: TenantConfig, phone: str, booking_ref: Optional[str]
    ) -> None:
        booking = (
            self.db.get_booking_by_ref(tenant.tenant_id, booking_ref)
            if booking_ref
            else (self.db.get_upcoming_bookings(tenant.tenant_id, phone) or [None])[0]
        )
        if not booking or booking["status"] != "confirmed":
            await self.whatsapp.send_text(
                tenant,
                phone,
                f"You don't have an active upcoming {tenant.booking_label.lower()} to cancel.",
            )
            return

        self.db.set_conversation(
            tenant.tenant_id,
            phone,
            "CANCEL_CONFIRM",
            0,
            {},
            {"booking_id": booking["id"], "booking_ref": booking["booking_ref"]},
        )
        await self.whatsapp.send_buttons(
            tenant,
            phone,
            (
                f"Are you sure you want to cancel *{booking['booking_ref']}*?\n"
                f"• {booking['resource_name']} on {format_slot_human(booking['start_iso'])}"
            ),
            buttons=[
                {"id": "btn_confirm_cancel", "title": "Yes, Cancel It"},
                {"id": "btn_keep_booking", "title": "Keep Booking"},
            ],
        )

    async def _handle_cancel_confirm(
        self,
        tenant: TenantConfig,
        phone: str,
        text: str,
        action_id: str,
        meta: Dict[str, Any],
    ) -> None:
        lower = text.lower()
        if action_id == "btn_confirm_cancel" or lower in {"yes", "confirm", "yes, cancel it"}:
            cancelled = self.db.cancel_booking(tenant.tenant_id, int(meta["booking_id"]))
            self.db.clear_conversation(tenant.tenant_id, phone)
            if cancelled:
                res = tenant.get_resource(cancelled["resource_id"]) or {}
                self.calendar_sync.delete_event(
                    tenant, cancelled, res.get("calendar_id", "primary")
                )
                await self.whatsapp.send_text(
                    tenant,
                    phone,
                    f"Your {tenant.booking_label.lower()} *{cancelled['booking_ref']}* has been cancelled and the slot has been released.",
                )
            return

        self.db.clear_conversation(tenant.tenant_id, phone)
        await self.whatsapp.send_text(
            tenant,
            phone,
            f"Got it — your {tenant.booking_label.lower()} *{meta['booking_ref']}* remains confirmed.",
        )

    # ------------------------------------------------------------------
    # Instant Human Handoff + Staff Alerting via Modular Action
    # ------------------------------------------------------------------
    async def _trigger_handoff(
        self,
        tenant: TenantConfig,
        phone: str,
        reason: str,
        collected_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        handoff_id = self.db.set_bot_paused(
            tenant.tenant_id, phone, paused=True, reason=reason
        )
        self.db.clear_conversation(tenant.tenant_id, phone)

        emergency_kws = [k.lower() for k in tenant.handoff.get("emergency_keywords", [])]
        is_emergency = any(kw and kw in reason.lower() for kw in emergency_kws)
        emergency_notice = tenant.handoff.get("emergency_notice", "")
        emergency_prefix = (
            f"🚨 {emergency_notice}\n\n" if (is_emergency and emergency_notice) else ""
        )

        await self.whatsapp.send_text(
            tenant,
            phone,
            (
                f"{emergency_prefix}"
                f"👩‍💼 *Connecting you to the {tenant.business['name']} team.*\n"
                f"Automated replies are now paused for your number so a team member can assist you directly.\n\n"
                f"• *Desk Phone:* {tenant.business.get('reception_phone', 'N/A')}\n"
                f"• *Ticket:* Handoff #{handoff_id}\n\n"
                f"_(Reply *Resume Bot* anytime to return to automated booking.)_"
            ),
        )

        ctx = ActionContext(
            settings=self.settings,
            tenant=tenant,
            db=self.db,
            whatsapp=self.whatsapp,
            calendar_sync=self.calendar_sync,
            phone=phone,
            collected_data=collected_data or {},
            extra={
                "handoff_id": handoff_id,
                "reason": reason,
                "is_emergency": is_emergency,
            },
        )
        await self.dispatcher.dispatch_all(
            ctx, [{"type": "notify_staff", "event": "human_handoff_requested"}]
        )
