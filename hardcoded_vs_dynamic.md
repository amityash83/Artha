# Artha - Configuration & Architecture Analysis

This document classifies system settings, business logic, ports, rules, and calculations into **Hardcoded**, **Dynamic (Data-Driven)**, and **Configurable** categories.

> **Last cross-checked against the shipped code: see `Architecture/15-Roadmap.md`'s
> Backlog "Config-over-code audit" entry.** This file predates several schema
> changes (per `CLAUDE.md`) and had drifted — Section 2's High-Interest Loan/
> Prepayment Buffer/Insurance Renewal rows were already `financial_rules`-backed
> but still marked Hardcoded until this pass; the Financial Ratio Health Meters
> in Section 3 describe thresholds that don't match `CashFlowPlanning.tsx`'s
> actual implementation (see that section's note). Re-verify against
> `backend/db.py`'s `default_rules`/`default_tax_rules` lists before trusting
> a row here, rather than assuming this table is current.

---

## 1. Core Infrastructure & Environment

| Component | Classification | Description / Location |
| :--- | :--- | :--- |
| **Database File Path** | **Configurable** | Path is resolved dynamically via `~/.financeos/settings.json`. Fallback resolved via `FINANCE_DB_DIR` environment variable. Users can switch or create files via UI dialogs. |
| **Default DB Fallback Path** | **Hardcoded** | In development, defaults to `d:\AI\Antigravity\data\finance.db`. In production, defaults next to executable or user roaming profile. |
| **Backend Service Port** | **Hardcoded** | Hardcoded to `127.0.0.1:8000` in both `electron/main.js` and `package.json` build/start scripts. |
| **Vite Dev Server Port** | **Hardcoded** | Hardcoded to `localhost:5173` in `electron/main.js`. |
| **API Request URL Paths** | **Hardcoded** | Fetch calls in frontend code are hardcoded as `http://127.0.0.1:8000/api/...` across react components. |

---

## 2. Financial Decision Rules & Recommendation Engine

| Recommendation Rule | Classification | Description / Location |
| :--- | :--- | :--- |
| **Emergency Fund Target** | **Configurable / Fallback** | Primary value stored in SQLite `financial_rules` (`min_emergency_fund`). If absent or disabled, falls back to hardcoded `₹15,00,000` (15 Lakhs). |
| **Insurance Reserve Target** | **Configurable / Fallback** | Primary value stored in `financial_rules` (`insurance_reserve_target`). Falls back to hardcoded `₹3,00,000` (3 Lakhs). |
| **Debt-Free Liquidity Target** | **Configurable / Fallback** | Primary value stored in `financial_rules` (`debt_free_liquidity_target`). Falls back to hardcoded `₹30,00,000` (30 Lakhs). |
| **High-Interest Loan Definition** | **Configurable / Fallback** | Stored in `financial_rules` (`high_interest_roi_threshold`). Falls back to hardcoded `7.5%` in [decision_engine.py](file:///d:/AI/Antigravity/Artha/backend/decision_engine.py). |
| **Prepayment Liquid Buffer** | **Configurable / Fallback** | Stored in `financial_rules` (`prepayment_min_liquid_buffer`). Falls back to hardcoded `₹50,000`. |
| **Prepayment Amount Suggestion** | **Configurable / Fallback** | The suggested percentage of free liquidity is stored in `financial_rules` (`prepayment_allocation_pct`, default `50%`): `min(free_liquid * pct/100, loan_outstanding)`. |
| **Insurance Premium Renewal Warning** | **Configurable / Fallback** | Stored in `financial_rules` (`insurance_renewal_alert_days`). Falls back to hardcoded `30 days`. |

---

## 3. Financial Ratio Health Meters

The threshold rules evaluating your financial health dashboard ratios live in
the React frontend component
[CashFlowPlanning.tsx](file:///d:/AI/Antigravity/Artha/src/components/CashFlowPlanning.tsx).
**This table previously described a 3-tier design that didn't match the
shipped code** (e.g. it claimed Debt Burden's red tier starts at `>50%`, but
the code's own text label switched to red at a different, undocumented `>40%`
— a real inconsistency, fixed alongside this audit so text and bar color now
agree). The table below reflects what's actually implemented today, not the
originally-envisioned design:

| Ratio Meter | Classification | Actual thresholds (2-tier unless noted) |
| :--- | :--- | :--- |
| **Savings Rate** | **Configurable / Fallback** | `financial_rules.target_savings_rate` (default `35%`); above target = healthy, below = warning. No red/critical tier. |
| **Investment Rate** | **Hardcoded, no threshold** | Displayed as a plain progress bar with no color-coded health tier at all. |
| **Debt Burden (EMI/Income)** | **Hardcoded (3-tier)** | `<= 35%` healthy, `35–50%` caution, `> 50%` critical — text and bar now share this one threshold set. |
| **Expense Ratio** | **Hardcoded (2-tier)** | `<= 40%` healthy, `> 40%` caution. No red/critical tier. |
| **Liquidity Buffer** | **Hardcoded (2-tier)** | `>= 6 months` healthy (text only, no colored bar), `< 6 months` caution. No distinct `< 3 months` critical tier. |

Promoting the remaining hardcoded thresholds to `financial_rules` (matching
`target_savings_rate`'s existing precedent) and filling in the missing
red/critical tiers is tracked as a distinct, smaller follow-up in
`Architecture/15-Roadmap.md`'s Backlog — deliberately not bundled into this
audit pass, since it's a UI redesign (new tiers, new Settings rows) rather
than a like-for-like "move this constant into the rules table" change.

---

## 4. Calculators & Projection Sandboxes

| Parameters | Classification | Description / Location |
| :--- | :--- | :--- |
| **Compounding Interest** | **Hardcoded** | Assumes **monthly compounding** for future projections ($12$ compounding intervals a year) in calculations. |
| **Future Wealth Sliders Bounds** | **Hardcoded** | Pre-set limits: ROI bounds (`5% - 25%`), Monthly SIP bounds (`₹0 - ₹2,00,000`), Horizon bounds (`5 - 35 years`). |
| **Initial Projection Seed** | **Dynamic** | Current Investment Principal sums all active current investments; Monthly SIP contribution is pre-filled from active goals contributions. |
| **Prepayment Simulation Limits** | **Hardcoded** | Multi-loan payoff timeline calculation capped at `360 months` (30 years) in [calculations.py](file:///d:/AI/Antigravity/Artha/backend/calculations.py#L331) to prevent infinite loops. |
| **Prepayment Slider Limits** | **Dynamic / Fallback** | The slider max limit scales to the sum of outstanding loan balances. Fallback minimum slider limit is `₹10,00,000` (10 Lakhs). |
| **windfall windup/cascade order** | **Dynamic** | Cascades prepayment remainder across the strategy queue (Snowball vs Avalanche) dynamically. |

---

## 5. UI Elements & Core Data

| Data Category | Classification | Description |
| :--- | :--- | :--- |
| **Account/Loan Balances** | **Dynamic** | Loaded directly from SQLite database. |
| **Transactions & Logs** | **Dynamic** | Loaded and calculated from CRUD database tables. |
| **Cash Flow Auto-Fill Inputs** | **Dynamic** | Aggregates live values from active loans (EMIs), rental properties (income), insurance (premiums), and goals (contributions) dynamically. |
| **Theme / Styles** | **Hardcoded / Constant** | Theme styling, borders, colors, and layout configurations are fixed via CSS custom variables in [index.css](file:///d:/AI/Antigravity/Artha/src/index.css). |
