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
All five now read their thresholds from `financial_rules` (Settings > Rules),
with the same values as fallback defaults. Savings Rate remains a single-
threshold 2-tier meter (compares against your own target, not a generic
scale) by design; the other four are full 3-tier (healthy/caution/critical):

| Ratio Meter | Classification | Thresholds (`financial_rules` key, default) |
| :--- | :--- | :--- |
| **Savings Rate** | **Configurable** | `target_savings_rate` (`35%`) — at/above target = healthy, below = warning. Single-threshold by design. |
| **Investment Rate** | **Configurable (3-tier)** | `investment_rate_healthy_threshold` (`20%`) / `investment_rate_critical_threshold` (`10%`) — higher is better. |
| **Expense Ratio** | **Configurable (3-tier)** | `expense_ratio_healthy_threshold` (`40%`) / `expense_ratio_critical_threshold` (`60%`) — lower is better. |
| **Debt Burden (EMI/Income)** | **Configurable (3-tier)** | `debt_burden_healthy_threshold` (`35%`) / `debt_burden_critical_threshold` (`50%`) — lower is better; text and bar share one threshold set (previously disagreed — a real bug fixed alongside the config-over-code audit). |
| **Liquidity Buffer** | **Configurable (3-tier)** | `liquidity_buffer_healthy_months` (`6`) / `liquidity_buffer_critical_months` (`3`) — higher is better; now has a colored bar matching the other meters (previously text-only). |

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

---

## 6. Income Tax (Tax Planner)

| Data Category | Classification | Description |
| :--- | :--- | :--- |
| **Slabs, rebate, surcharge, cess, standard deduction, deduction limits, HRA metro list, employer-NPS limits, special-rate capital gains** | **Dynamic (versioned rule files)** | Per financial year in `backend/tax/rules/*.json`, each value tagged with a verification level and its sections. Never in code: `test_no_financial_thresholds_hardcoded_in_tax_code` fails on any 4+ digit literal in `backend/tax/*.py`. See `Architecture/Domains/Tax-Rules-Update-Guide.md`. |
| **EPF employee rate and dated wage ceilings** | **Dynamic (data file)** | `backend/tax/metadata/epf_rules.json`, used only by the EPF helper to suggest the Employee EPF input. Each ceiling period has a start date, source and verification level. Not user-editable in the app; edit the file to add a revision. |
| **Advance tax (threshold, instalment dates and %, safe harbours, interest) and the return due date** | **Dynamic (versioned rule files)** | Optional `advance_tax` / `return_due_date` items in each year's rule file; `backend/tax/advance_tax.py` holds no figures or dates. |
| **User rule overrides** | **Dynamic (database)** | Users copy and edit rule sets in the Tax Rules tab (`tax_rule_sets`, versioned); `tax_rule_set_selection` picks the set per year. |
| **Legacy Taxation keys in `financial_rules`** (`section_80c_limit`, `standard_deduction_salaried`, …) | **Unused** | Still seeded (Knowledge articles reference them) but not read by the tax engine; their descriptions say so. |
| **NPS scenario levels (0/5/10/12/14%), sensitivity steps** | **Hardcoded (analysis options)** | What-if levels in `nps.py` / `sensitivity.py`, not tax rules; the deductible limits they are checked against come from the rule set. |
| **Planner sample payroll** | **Hardcoded default (user data)** | Starting values in `frontend/src/components/tax/plannerInputs.ts`; every value is editable. |
