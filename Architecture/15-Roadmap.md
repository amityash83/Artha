# Product Roadmap

Phase-wise implementation plan.

---

> This consolidates the "Future Enhancements"/gap items surfaced across
> every `Domains/*.md` and top-level doc into one place. It is a
> synthesis of documented gaps, not a commitment or a prioritization
> decision — treat it as a menu, not a plan someone has signed off on.
>
> **Status as of 2026-07-18: Phases 0 through 4 are all shipped** (see
> git history from `ece7b63` through `5476ef3`, plus the Docker CI
> pipeline added after this doc's last content edit). What follows is
> kept as historical record of what was planned and delivered, not a
> forward-looking plan — see `16-Session-Log.md` for a narrative of
> what was built each session and why. Only genuinely open items are
> the Backlog entry below (live NAV/price feeds) and whatever a future
> `Domains/*.md` gap-sweep surfaces next.

## Phase 0 — Fix Before Building New Things (SHIPPED)

Bugs and inconsistencies found while writing this documentation that
arguably deserve attention before new features, since they affect
correctness of what's already shipped:

- **Credit Card dual-persistence-path bug**: `CreditCards.tsx` writes
  reward-engine config into `liabilities.metadata_json`; the generic
  `EntityGrid`/`DynamicForm` path writes basic fields into
  `credit_card_details`. The Financial Calendar only reads the latter —
  a card only ever edited via the dedicated screen may show no
  reminders. See `Domains/Credit-Cards.md`.
- **Stale CSV export field names**: `exportInsuranceCSV()` references
  pre-redesign metadata keys (`coverage`, `nominee`) that don't exist in
  the current `insurance_details` schema. See `Domains/Insurance.md`,
  `13-Reporting-Architecture.md`.
- **Broken Property↔Home Loan link write**: `EntityGrid.tsx`'s
  `dispatchSatelliteData()` writes to a non-existent
  `assets.linked_liability_id` column on one side of the relationship.
  See `Domains/Properties.md`.
- **`Snapshot.tsx` writes `current_balance` to accounts**, a column that
  no longer exists (balance is now derived from `transactions`) — this
  write silently lands nowhere. See `Domains/Banking.md`.
- **`EntityGrid.tsx` renders an `owner` column for accounts** that has
  no backing column in the current normalized `accounts` schema
  (`owner_id` exists, but there's no direct `owner` text field it maps
  to without a join). See `Domains/Banking.md`.
- **`no_villa_equity` rule has zero enforcement code** — stored,
  editable, documented, never checked. See `06-Business-Rules-Engine.md`.
- ~~**`income` table and `monthly_cash_flows` table are non-synced
  duplicates**~~ — **Resolved 2026-10** by scoping them separately:
  `income`/`expenses` are the per-person recurring plan (Income &
  Expenses screen); `monthly_cash_flows` is the monthly actuals log,
  whose auto-fill now reads the plan. See `Domains/Income.md`.

## Phase 1 — Shipped Foundation (context, not a plan)

Already built: Banking (double-entry accounts), Loans, Credit Cards
(with the caveat above), Investments (with lot tracking), Properties,
Insurance (with sub-types), Goals, Income/Expenses, Budget Planning,
Financial Calendar, Simulations, Dashboard, Reports/Settings hub,
backup/restore, MMex import, Docker web-mode deployment.

## Phase 2 — Natural Extensions of Existing Domains (SHIPPED)

- Reconcile Credit Cards' two persistence paths (pick one, migrate the
  other) — see Phase 0, but framed as a feature-completion task rather
  than a pure bug fix once reward-engine data model is decided.
  **Done in Phase 0.**
- Per-holding XIRR display in Investments UI (`calculate_xirr()` already
  exists in `calculations.py`, currently dead code — just needs a caller
  and a UI surface). **Done** — wired into `/api/init`, `HoldingLotsEditor`,
  and a new `EntityGrid` column.
- Live NAV/stock price feed integration for Investments (would change
  `current_value` from user-entered to fetched — a real design decision
  about data trust, not just a wiring task). **Still deferred** — see
  Backlog below; needs a vendor/API-key decision the user hasn't made.
- Rental income cash-flow ledger for Properties (today it's a single
  flat `rental_income` field, not a transaction history). **Done** —
  `property_rental_ledger` table + `PropertyRentalLedgerEditor`, with an
  idempotent backfill from the old flat metadata and a derived-field
  shim so `CashFlowPlanning.tsx`/`EntityGrid.tsx` kept working unmodified.
- Insurance claims tracking / premium payment history log (today only a
  single `renewal_date`, no history). **Done** — `insurance_claims` +
  `insurance_premium_payments` tables (no backfill; no reconstructable
  per-event history existed behind the old lifetime counters), matching
  editor components.
- A genuine Reports/Analytics surface distinct from the Settings/Data-
  Management hub currently named "Reports" — see
  `13-Reporting-Architecture.md`. **Done** — `Reports.tsx` now holds only
  the ~150 lines of genuine export functionality; the rest moved to a new
  `Settings.tsx`, with the sidebar labeling each correctly.

All five items above shipped in one commit, `5476ef3`
("Implement Phase 2: per-holding XIRR, rental/claims history, Reports
split"). See `16-Session-Log.md` for narrative detail.

## Phase 3 — Larger New Domains (SHIPPED)

- **Taxation**: regime comparison, deductions, capital gains estimate.
  See `Domains/Taxation.md`.
- **Knowledge Base**: seeded read-only concept explainers with
  contextual hints. See `Domains/Knowledge.md`.
- **Documents**: attach files to any financial entity. See
  `Domains/Documents.md`.
- **Financial Profile** (Person/Family/Risk Profile as a first-class
  concept beyond the existing `people` table's owner/role fields): see
  `Domains/Financial-Profile.md`.
- **Credit Card product library / Compare Cards / Annual Review**: added
  to the Credit Cards domain, backed by a new `card_variants` reference
  table (not the dead `reward_programs` cluster — see
  `05-Database-Architecture.md`).

## Phase 4 — Platform-Level (SHIPPED)

- AI Assistant (explain/compare/summarize over existing calculated data
  — see `07-AI-Architecture.md` for the guardrails any implementation
  must respect). **Done** — opt-in, off by default with no
  `ARTHA_API_SECRET`/provider configured.
- Security hardening if the web/Docker deployment path is ever exposed
  beyond a trusted private network: authentication, encryption at rest.
  See `11-Security-Architecture.md`. **Done** — opt-in CORS allowlist +
  shared-secret auth (`ARTHA_API_SECRET`/`ARTHA_ALLOWED_ORIGINS`), no-op
  for desktop/Electron.
- Accessibility pass (zero `aria-*`/`role=` attributes today) and
  responsive layout, if a non-desktop-class use case is ever prioritized.
  See `09-UI-UX-Architecture.md`. **Done** — modals, nav, labels,
  focus/motion hardening pass.
- Cross-platform desktop packaging (Linux, macOS native binary) — see
  `Artha.md`'s long-term vision; today only Windows portable exe +
  Docker/web exist, with a macOS/Linux dev convenience script
  (`artha.sh`, mirroring Windows' `artha.ps1` dispatcher shape) that bypasses
  `npm start`'s Windows-only backend spawn path for local development only,
  not packaging. **Done** — macOS (dmg/zip, unsigned) and Linux (AppImage)
  added via electron-builder, plus a 3-OS CI matrix
  (`.github/workflows/build-and-publish.yml`). Mac/Linux CI legs are
  provisional until the first Actions run confirms them green (see
  `CLAUDE.md`).

## Phase 5 — Post-Roadmap Additions (not in the original menu above)

Work completed after Phases 0–4 closed out, driven by direct user
request rather than a pre-existing documented gap:

- **Configurable branding**: 3 selectable logo mark variants + accent
  color picker (`src/components/branding/`), plus a static build-time
  app icon/favicon derived from the Vault Mark concept.
- **Backend pytest suite**: first slice covering `calculations.py`'s
  pure functions, `init_db()` migration idempotency, and two
  `TestClient` API smoke tests (`backend/tests/`) — not yet
  comprehensive. Wired into CI in 2026-10 (`.github/workflows/tests.yml`:
  pytest on Python 3.12, plus the frontend typecheck/build).
- **Docker image CI pipeline** (`.github/workflows/docker-build.yml`):
  builds and pushes `backend`/`frontend` images to GHCR on push to
  `main` and `v*` tags. Separate from the desktop-packaging pipeline
  since it's a different artifact type; the Docker Compose deployment
  path itself (`backend/Dockerfile`, `frontend.Dockerfile`,
  `docker-compose.yml`) was already built and verified working in an
  earlier session — this pipeline just automates building/publishing
  those images.

## Backlog

Genuinely open items — no vendor decision, no owning session, no
committed timeline. Distinct from the shipped phases above.

- **Live NAV/stock price feed integration for Investments** (referenced
  in Phase 2 above). Would change `current_value` from user-entered to
  fetched — a real design decision about data trust, not just a wiring
  task. Needs a vendor/API-key decision the user hasn't made.
- **Decision Engine layering** (Policy Engine → Decision Engine →
  Recommendation Engine, instead of today's one `generate_recommendations()`
  monolith). Surfaced in `docs/18-Architecture-Review-and-Refactoring.md`
  §1/§2/§6. **Fully done.** The scoped goal-matching-by-substring slice
  shipped first (goals now carry a real `category_id` against seeded
  Emergency Fund/Insurance Reserve/Villa Fund categories, with a backfill
  for pre-existing goals). The larger three-layer split then followed as a
  pure internal refactor with zero external behavior change: one
  `resolve_policy_value()` helper (Policy) replacing 7 copy-pasted rule-
  resolution ternaries, a `_decide_X(...)`/`_recommend_X(...)` function
  pair per check (Decision/Recommendation) — all still in
  `backend/decision_engine.py`, no new modules, matching `calculations.py`'s
  existing plain-function convention. Verified via 24 new tests (14
  black-box regression tests covering 3 checks — Debt-Free Liquidity, Goal
  Funding Constraint violations, Insurance Renewal — that had zero prior
  coverage, plus 10 isolated `_decide_X` unit tests in the new
  `backend/tests/test_decision_engine_units.py`) and a domain-reviewer pass
  confirming literal-string/value/ordering parity with the pre-refactor
  code. `generate_credit_card_annual_reviews` (a separate, unrelated
  generator in the same file) was explicitly out of scope and confirmed
  byte-identical.

  Three related findings surfaced during exploration for this refactor,
  deliberately NOT fixed here (would have expanded scope well beyond
  "layer the existing logic," and none were part of what this item asked
  for):
  - ~~`Dashboard.tsx` has its own independent, duplicate Emergency Fund/
    Liquidity Health check~~ **Fixed.** The "Emergency Reserve Status" card's
    health badge now derives directly from `decision_engine.py`'s
    already-computed Emergency Fund recommendation instead of an independent
    ratio-based recalculation, so the two can't disagree by construction.
    Only applies to the household ("All") view — the recommendation has no
    per-person breakdown, so the card falls back to the original ratio-based
    approximation when filtered to one person (a review pass caught that the
    first attempt at this fix ignored the person filter entirely, which
    would have reintroduced the same "badge disagrees with the number above
    it" problem via a different axis).
  - ~~`main.py`'s `simulate_cash_flow` hardcodes a third, independent copy
    of debt/savings thresholds~~ **Fixed.** Now reads
    `debt_burden_critical_threshold`/`target_savings_rate` — the same rules
    `CashFlowPlanning.tsx`'s ratio meters and `decision_engine.py` already
    use — instead of its own hardcoded 40%/20%. Its separate hardcoded
    70/30 bonus-allocation split (no prior configurable counterpart) is now
    `windfall_prepayment_allocation_pct`. Covered by 6 new tests in
    `backend/tests/test_cash_flow_simulation.py`, confirming both the old
    hardcoded cutoffs are gone and a `financial_rules` override actually
    changes the endpoint's output.
  - ~~`Dashboard.tsx` substring-matches a loan's name out of a
    recommendation's free-text `message` field to resolve which liability
    to navigate to for a prepay action~~ **Fixed.** The Loan Prepayment
    check carries the liability's real id as a new optional
    `related_entity_id` field on the Recommendation contract. `Dashboard.tsx`
    uses it directly — no more parsing the loan's name out of `message`.
    Regression-tested with two loans in a deliberate name-substring
    relationship ("Car" / "Car Loan - Second") to prove each resolves to
    its own correct liability.
  - ~~`AIExplainButton`'s `recommendation_index` positional fallback into a
    freshly recomputed `generate_recommendations()` call from a separate
    request~~ **Fixed.** Investigating this surfaced a sharper, previously
    unknown version of the same bug: `build_explain_context`'s `rule_key`
    match (`next((r for r in recs if r.get("rule_key") == rule_key), None)`)
    always returns the FIRST match — so with two loans both qualifying for
    prepayment, or two insurance policies both due for renewal (both
    genuinely possible, both sharing one `rule_key`), clicking "explain" on
    the SECOND card silently showed the explanation for the FIRST one. Every
    per-item check now carries `related_entity_id` (Insurance Renewal's
    asset id, Villa Fund's and Goal Funding violations' goal id, alongside
    the Loans fix above), and `build_explain_context`/`AIExplainButton`/
    `/api/ai/explain` all thread a new `(category, related_entity_id)` pair
    through as the primary resolution step, falling back to the original
    `rule_key`-then-`recommendation_index` order when either is absent —
    fully backward compatible. 5 new tests in `backend/tests/
    test_ai_context.py` cover the disambiguation directly, including a
    same-id-different-category case proving `category` is load-bearing, not
    decorative.
- **Formula library / eliminate the Python↔TypeScript reward-math
  duplication**: `resolve_reward_rate` in `backend/calculations.py` and
  its hand-ported twin in `CreditCards.tsx`'s `calculatorRecommendations`
  compute the same reward-points logic independently — confirmed to
  actually drift out of sync during the pooled-reward-cap work (had to
  be hand-ported a second time). `docs/18-...md` §5 proposes a docs-only
  formula library; the sharper fix is a real single-source-of-truth for
  this specific calculation (e.g. the backend becoming the only place
  it's computed, with the frontend calling it, or a generated/shared
  TS port) rather than two documents describing two implementations.
- **Config-over-code audit**: re-check `hardcoded_vs_dynamic.md` against
  the current `financial_rules` table for thresholds that could move to
  DB-configuration but haven't yet (`docs/18-...md` §8). **Done** — the
  doc had drifted (3 rows claimed Hardcoded for rules that were already
  `financial_rules`-backed); corrected those, added a new
  `prepayment_allocation_pct` rule replacing the last hardcoded business
  constant in the loan-prepayment recommendation (`decision_engine.py`'s
  `free_liquid * 0.5`), and fixed a real bug the audit surfaced along the
  way: `CashFlowPlanning.tsx`'s Debt Burden ratio colored its text label
  red at `>40%` but its bar at `>50%` — the same metric disagreeing with
  itself. See `backend/tests/test_decision_engine.py` for coverage.
- **Ratio health meter redesign**. **Done** — Investment Rate, Expense
  Ratio, Debt Burden, and Liquidity Buffer are now full 3-tier
  (healthy/caution/critical) and `financial_rules`-configurable, matching
  Savings Rate's existing precedent (8 new rules, all surfaced
  automatically in Settings > Rules since that UI iterates
  `financial_rules` generically with no per-key code). Liquidity Buffer
  also gained a colored progress bar (previously text-only). See
  `backend/tests/test_db_migrations.py`'s
  `test_init_db_seeds_ratio_health_meter_rules` and
  `hardcoded_vs_dynamic.md` §3 for the final thresholds.

### Shipped in 2026-10

- **Tax Planner** (2026-10, `backend/tax/`, `frontend/src/components/tax/`):
  versioned per-year rule sets with verification levels (Income-tax Act,
  2025 from FY 2026-27), a 14-step audited engine for both regimes, user-
  editable rule sets, saved scenarios, a Corporate NPS optimiser, payslip
  simulator, charts, month-by-month salary entry with TDS projection,
  break-even/sensitivity analysis, and CSV/PDF reports. See
  `Domains/Taxation.md`.
- **Repo restructure and tooling** (2026-10): npm workspaces
  (`frontend/`, `electron/`, `backend/`), dependency upgrade (React 19,
  Vite 8, TypeScript 7, Electron 44), a locked-down Electron renderer
  (preload bridge), and one cross-platform `artha` CLI for
  start/stop/restart/status/logs/build/package.

- **Design pass and money model** (2026-10-11): every page in one plain style;
  a top bar with Go-to search; and Artha's own desktop menu. Overlapping pages
  were merged: the Loan planner, and the monthly snapshot on the Dashboard.
  Misleading figures were fixed, including card dues repeated monthly, ₹0
  purchase lots and imaginary capital gains. The money model changes are in
  `16-Session-Log.md`:
  - Loans and cards follow the direction of the money.
  - EMIs can be posted automatically, MMEX-style (interest charged, then the
    EMI transferred).
  - Floating-rate loans take dated rate changes.
  - A property can carry several loans, and keeps a cost list (tax cost vs
    total paid).
  - Loans can move bank to bank by balance transfer.
  - Fund type drives risk and tax.
  - EPF accounts split employer EPF and pension.
- **Off-machine backups, reminders, statement import** (2026-10-11):
  - Every backup can also be copied to a second folder (cloud-synced or an
    external disk).
  - Payments due soon show under a bell in the top bar, and as desktop
    notifications, with an account-short warning before EMIs.
  - Bank statements (CSV/.xlsx) import into the ledger: duplicates are left
    out, and each import can be undone. See `Domains/Calendar.md` and
    `Domains/Banking.md`.
- **Taxation simplified** (2026-10-11): one planner per person and year with
  five tabs (Summary, Income, Deductions, Pay & TDS, Ways to save); the
  specialist views are under More. The separate Quick estimate was folded in.
  See `Domains/Taxation.md`.
- **End-to-end tests** (2026-10-11): Playwright smoke tests (`e2e/`) open
  every page and walk the key flows, in CI.

## Explicitly Not Planned

Per `00-Project-Constitution.md`'s Non-Scope: transaction-level
accounting/bookkeeping, reward-points optimization as a product
(distinct from the existing calculator UI), multi-tenant/advisor mode,
payroll processing.
