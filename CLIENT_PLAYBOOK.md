# Client Onboarding & Monetization Playbook
**Platform:** One Core Engine, Many Niches — Multi-Tenant WhatsApp Automation

---

## 1. 10-Minute New-Client Onboarding Checklist (Any Local Business Niche)

Because the entire conversation flow, resources, FAQs, guardrails, and post-intake actions live in `tenants/<tenant_id>.json`, you can onboard a **Salon, Dental Clinic, Real Estate Brokerage, Preschool, Coaching Center, or Gym** in under 10 minutes with zero code edits:

| Min | Step | Exact Action |
| :--- | :--- | :--- |
| **0–2** | **Clone a Starter Tenant JSON** | Copy the closest template (`tenants/real_estate.json`, `preschool.json`, or `clinic.json`) to `tenants/<new_client>.json` and set unique `tenant_id`, `niche`, and `phone_number_id`. |
| **2–4** | **Set Business Identity & Guardrails** | Update `business` (`name`, `tagline`, `address`, `google_maps_url`, `reception_phone`, `booking_label`, `resource_label`) and add any compliance `guardrails` (e.g., medical/legal disclaimers). |
| **4–6** | **Configure Resources & Schedules** | Add each bookable resource under `resources` (Doctor, Sales Agent, Campus, Stylist, Counselor) with `slot_minutes`, `fee`, `calendar_id`, and weekly `schedule` windows. |
| **6–8** | **Define Intake Steps & FAQs** | Edit `intake_steps` using `field_type` (`text`, `choice`, `number`, `phone`, `date`, `time`, `resource`, `slot`) and paste the client's 3–5 approved `faqs`. |
| **8–9** | **Wire Post-Intake Actions** | Configure `post_intake_actions`: `book_slot`, `send_asset` (brochure/fee PDF link), `webhook_push` (Make/n8n/Google Sheets/CRM URL), and `notify_staff` (Slack/WhatsApp alert). |
| **9–10** | **Hot-Reload & Smoke Test** | Call `POST /admin/tenants/reload` (no server restart needed!), then run `python3 scripts/simulate_webhook.py --interactive --tenant <new_client>` to verify end-to-end. |

---

## 2. How to Demo Multiple Niches in One 10-Minute Sales Call

Run `python3 scripts/simulate_webhook.py --demo` (or open your live demo numbers) to show a prospect their exact business working in real time:
1. **Instant After-Hours Lead Capture:** Show the bot answering niche FAQs (RERA & loans for real estate, tuition fees for preschools, fasting rules for clinics) in under 2 seconds.
2. **Structured Qualification Without Forms:** Show interactive WhatsApp buttons/lists collecting every detail the owner's team normally chases over 10 back-and-forth texts — automatically saved in `collected_data` JSON and exportable to CSV/CRM.
3. **Zero Double-Bookings + Brochure Delivery:** Show atomic slot locking + instant PDF brochure/prep-guide delivery the second a visit is confirmed.
4. **Human Safety Net:** Trigger *"Talk to Team / Urgent"* to prove automated replies pause instantly so staff can jump in cleanly.

---

## 3. Packaging & Monthly Care Pricing (High-Margin Agency Model)

Host 10–30 local business clients on a **single VPS container** (`docker compose up -d`), keeping your infrastructure cost under $20/month while billing each client monthly:

| Tier | Ideal Client | One-Time Setup | Monthly Care & Hosting | Included Scope |
| :--- | :--- | :--- | :--- | :--- |
| **Starter Lead & Booking** | Single-location salon, clinic, tutor, or agent | ₹20,000 – ₹30,000 ($400 – $600) | ₹4,500 – ₹6,500/mo ($79 – $129/mo) | Tenant onboarding, 24/7 FAQs, custom `intake_steps`, atomic slot booking, 24h/2h reminders, daily CSV export |
| **Growth Pro** *(Best Seller)* | Multi-specialty clinic, preschool, real estate team | ₹40,000 – ₹65,000 ($900 – $1,500) | ₹8,000 – ₹12,000/mo ($149 – $249/mo) | Everything in Starter + Google Calendar sync, automated brochure/PDF `send_asset`, CRM/Google Sheets `webhook_push`, instant staff handoff alerts, up to 4 config updates/mo |
| **Multi-Branch / Custom** | 2+ locations or custom ERP/HMS | ₹90,000+ ($2,500+) | ₹18,000+/mo ($399+/mo) | Multi-branch routing, Postgres DB, custom post-intake action plugins, priority SLA |

*Meta WhatsApp Cloud API utility template charges are billed directly to each client's Meta Business Manager card.*
