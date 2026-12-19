import os
import secrets
import shutil
import json
import re
import math
import uuid
import logging
import calendar
import sqlite3
from datetime import datetime, date
from typing import Dict, List, Optional
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Header, Depends
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.db import get_db_connection, init_db, get_db_path, get_documents_dir, get_backups_dir
import backend.calculations as calc
from backend.formatting import inr
from backend.risk import EQUITY_ORIENTED_FUND_TYPES, effective_risk, fund_type, metadata as risk_metadata
import backend.backups as backups
from backend.decision_engine import generate_recommendations, generate_credit_card_annual_reviews, get_rules, resolve_policy_value
from backend.logging_config import setup_logging

logger = logging.getLogger(__name__)

# Shared-secret auth for the Docker/web deployment path only. Empty/unset (the
# default, and the only mode desktop/Electron ever uses) disables this check
# entirely — zero-config desktop startup is unaffected. This is deliberately
# NOT a multi-user login system: one operator-set secret, checked on every
# request, no sessions/passwords/accounts. See
# Architecture/11-Security-Architecture.md for the full
# threat model and what this does/doesn't protect against (no rate limiting,
# no TLS — a reverse proxy should terminate TLS if this ever crosses a network).
API_SECRET = os.environ.get("ARTHA_API_SECRET", "").strip()

def require_api_secret(x_artha_api_secret: str = Header(default="")):
    if not API_SECRET:
        return
    if not secrets.compare_digest(x_artha_api_secret, API_SECRET):
        raise HTTPException(status_code=401, detail="Invalid or missing API secret")

@asynccontextmanager
async def lifespan(_app):
    # Deliberately NOT called at module level: get_logs_dir() (like
    # get_db_path()) resolves through settings.json, and backend.tests'
    # test_db_path fixture monkeypatches that resolution — so calling it here
    # guarantees it only ever fires once any test monkeypatch is already active.
    setup_logging()
    # Back up first (every platform: desktop, web, Docker), so a migration can never be the
    # only copy of the data; skipped when nothing changed since the last backup.
    try:
        backups.auto_backup("open")
    except Exception as e:  # a failed backup must not stop the app from starting
        logger.warning(f"[Backup] Startup backup failed: {e}")
    # Schema/migrations run once at startup, before the first request.
    init_db()
    yield

app = FastAPI(title="Artha API", dependencies=[Depends(require_api_secret)], lifespan=lifespan)

from backend.routers.ai import router as ai_router
from backend.routers.backups import router as backups_router
from backend.routers.cash_flow import router as cash_flow_router
from backend.routers.documents import router as documents_router, DOCUMENT_REF_TYPE_MAP
from backend.routers.knowledge import router as knowledge_router, _shape_knowledge_row
from backend.routers.nav import router as nav_router
from backend.routers.simulations import router as simulations_router
from backend.routers.snapshots import router as snapshots_router
from backend.routers.statements import router as statements_router
from backend.routers.tax import router as tax_router, _tax_calendar_events
app.include_router(ai_router)
app.include_router(backups_router)
app.include_router(cash_flow_router)
app.include_router(documents_router)
app.include_router(knowledge_router)
app.include_router(nav_router)
app.include_router(simulations_router)
app.include_router(snapshots_router)
app.include_router(statements_router)
app.include_router(tax_router)

def _parse_allowed_origins() -> list:
    raw = os.environ.get("ARTHA_ALLOWED_ORIGINS", "").strip()
    if raw:
        return [o.strip() for o in raw.split(",") if o.strip()]
    # Safe default matching today's real desktop/dev usage (Vite dev server
    # only) — never silently falls back to "*". Derived from ARTHA_FRONTEND_PORT
    # (same env var electron/main.js and vite.config.mts already read, default
    # 5173) so this stays correct for any dev setup that overrides the frontend
    # port — e.g. ./artha's 5183 default — without also having to set
    # ARTHA_ALLOWED_ORIGINS by hand. Docker/web deployments that need a
    # different browser-facing origin (a real hostname, HTTPS, etc.) must still
    # set ARTHA_ALLOWED_ORIGINS explicitly. Packaged Electron loads the
    # frontend via file:// and either sends no Origin header or "null", neither
    # of which needs (or should be) listed here — CORS is a browser-enforced,
    # not server-enforced, concept and doesn't apply to that request shape.
    frontend_port = os.environ.get("ARTHA_FRONTEND_PORT", "5173").strip() or "5173"
    return [
        f"http://localhost:{frontend_port}",
        f"http://127.0.0.1:{frontend_port}",
    ]

# Enable CORS for frontend development
app.add_middleware(
    CORSMiddleware,
    allow_origins=_parse_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _with_metadata(row: dict) -> dict:
    """Custom fields (category fields_definition) flattened onto the row, as for assets and
    liabilities; a custom key never overrides a real column."""
    try:
        meta = json.loads(row.get("metadata_json") or "{}")
    except ValueError:
        meta = {}
    if isinstance(meta, dict):
        for k, v in meta.items():
            row.setdefault(k, v)
    return row

def default_owner_id(cursor) -> int:
    """Owner for a record created without one (e.g. from the Credit Cards screen): the
    Primary Owner, else the first person, else 1 for an empty people table."""
    row = cursor.execute("""SELECT id FROM people ORDER BY CASE role WHEN 'Primary Owner' THEN 0 ELSE 1 END, id LIMIT 1""").fetchone()
    return row["id"] if row else 1

def get_table_columns(cursor, table_name: str) -> list:
    cursor.execute(f"PRAGMA table_info({table_name})")
    return [row["name"] for row in cursor.fetchall()]

def serialize_entity_payload(cursor, table_name: str, payload: dict) -> dict:
    cols = get_table_columns(cursor, table_name)
    standard_params = {}
    extra_params = {}
    
    for k, v in payload.items():
        if k in cols:
            standard_params[k] = v
        else:
            extra_params[k] = v
            
    if "metadata_json" in cols:
        standard_params["metadata_json"] = json.dumps(extra_params)
    elif "funding_sources_json" in cols:
        standard_params["funding_sources_json"] = json.dumps(extra_params)
    elif "snapshot_data" in cols:
        standard_params["snapshot_data"] = json.dumps(extra_params)
        
    return standard_params

# --- Pydantic Models for Requests ---
class AccountSchema(BaseModel):
    name: str
    institution: str
    current_balance: Optional[float] = 0.0
    remarks: Optional[str] = ""

class LoanSchema(BaseModel):
    name: str
    lender: str
    outstanding: float
    roi: float
    emi: float
    tenure: int # original tenure in months
    start_date: str # YYYY-MM-DD
    prepayment_allowed: bool
    processing_fee: float
    loan_type: str

class InvestmentSchema(BaseModel):
    name: str
    type: str # Mutual Fund, Stock, PPF, EPF, Gold, NPS, etc.
    current_value: float
    invested_amount: float
    goal_mapping: Optional[str] = ""

class PropertySchema(BaseModel):
    name: str
    purchase_price: float
    current_value: float
    associated_loan_id: Optional[int] = None
    rental_income: float = 0.0
    expenses: float = 0.0
    remarks: Optional[str] = ""

class InsuranceSchema(BaseModel):
    company: str
    policy_number: str
    premium: float
    frequency: str # Monthly, Quarterly, Half-Yearly, Yearly
    coverage: float
    nominee: str
    maturity_date: Optional[str] = ""
    last_premium_date: Optional[str] = ""
    renewal_date: Optional[str] = ""
    waiting_period: Optional[str] = ""
    claim_history: Optional[str] = ""
    insurance_type: Optional[str] = "Traditional Life"
    surrender_value: Optional[float] = 0.0

class GoalSchema(BaseModel):
    name: str
    target_amount: float
    current_amount: float
    monthly_contribution: float
    goal_type: str

class RuleSchema(BaseModel):
    rule_key: str
    value: float
    is_enabled: bool

# --- Core Dynamic Aggregate / Dashboard Data ---
@app.get("/api/init")
def get_init_data():
    conn = get_db_connection()
    cursor = conn.cursor()
    # Post any automatic EMIs that have come due (cheap when there are none). Never lets a
    # posting problem stop the app from loading.
    try:
        apply_rate_changes(cursor)
        post_due_emis(cursor)
        conn.commit()  # postings, and possibly a stamped auto_emi_since or new current terms
    except Exception as e:
        conn.rollback()
        logger.warning(f"[Auto EMI] Posting skipped: {e}")
    try:
        # Accounts (derived balances computed on the fly)
        cursor.execute("""
            SELECT
                a.*,
                i.name as institution_name,
                p.name as owner_name,
                c.name as category_name,
                (
                    SELECT COALESCE(SUM(t.amount), 0.0)
                    FROM transactions t
                    WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id
                ) - (
                    SELECT COALESCE(SUM(t.amount), 0.0)
                    FROM transactions t
                    WHERE t.source_ref_type = 'Account' AND t.source_ref_id = a.id
                ) AS current_balance,
                (
                    SELECT COALESCE(SUM(t.amount), 0.0)
                    FROM transactions t
                    WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id
                      AND t.notes IN ('Initial balance registration', 'CSV Import Initial Balance')
                ) AS opening_balance
            FROM accounts a
            LEFT JOIN institutions i ON a.institution_id = i.id
            LEFT JOIN people p ON a.owner_id = p.id
            LEFT JOIN categories c ON a.category_id = c.id
        """)
        accounts = []
        for row in cursor.fetchall():
            d = dict(row)
            if d.get("metadata_json"):
                try:
                    meta = json.loads(d["metadata_json"])
                    d.update(meta)
                except:
                    pass
            accounts.append(d)
        
        # Assets (Mutual funds, stocks, gold, EPFO, property, insurance etc.)
        cursor.execute("""
            SELECT a.*, c.name as category_name, i.name as institution_name, p.name as owner_name
            FROM assets a
            LEFT JOIN categories c ON a.category_id = c.id
            LEFT JOIN institutions i ON a.institution_id = i.id
            LEFT JOIN people p ON a.owner_id = p.id
        """)
        assets = []
        for r in cursor.fetchall():
            d = dict(r)
            if d.get("metadata_json"):
                try:
                    d.update(json.loads(d["metadata_json"]))
                except:
                    pass
            d["effective_risk"] = effective_risk(d.get("category_name"), d.get("risk_level"), d.get("metadata_json"))
            if d.get("category_name") == "Insurance":
                cursor.execute("SELECT * FROM insurance_details WHERE asset_id = ?", (d["id"],))
                details_row = cursor.fetchone()
                if details_row:
                    d["insurance_details"] = dict(details_row)
                    d.update({k: v for k, v in dict(details_row).items() if k != "asset_id"})
                cursor.execute("SELECT * FROM insurance_claims WHERE asset_id = ? ORDER BY claim_date", (d["id"],))
                d["insurance_claims"] = [dict(row) for row in cursor.fetchall()]
                cursor.execute("SELECT * FROM insurance_premium_payments WHERE asset_id = ? ORDER BY payment_date", (d["id"],))
                d["premium_payments"] = [dict(row) for row in cursor.fetchall()]
                # Cost basis for the Assets grid: sum of logged premium payments, falling
                # back to invested_amount (where legacy/manual entries recorded premiums
                # paid so far) when no payments have been logged yet.
                paid = sum(p["amount"] or 0.0 for p in d["premium_payments"])
                d["premiums_paid"] = paid if paid > 0 else (d.get("invested_amount") or 0.0)
                # Unified coverage figure across policy types: Life/Term use sum_assured,
                # Health uses sum_insured, Vehicle uses idv (matches the Dashboard's
                # Insurance Coverage panel logic).
                d["cover"] = max(
                    d.get("sum_assured") or 0.0,
                    d.get("sum_insured") or 0.0,
                    d.get("idv") or 0.0,
                )
            if d.get("category_name") == "Property":
                cursor.execute("SELECT * FROM property_rental_ledger WHERE asset_id = ? ORDER BY month", (d["id"],))
                ledger = [dict(row) for row in cursor.fetchall()]
                d["rental_ledger"] = ledger
                if ledger:
                    latest = ledger[-1]
                    d["rental_income"] = latest["rent_amount"]
                    d["maintenance_expenses"] = latest["expenses_amount"]
            if d.get("category_name") in ("Stock", "Mutual Fund"):
                cursor.execute("SELECT * FROM holding_lots WHERE asset_id = ? ORDER BY purchase_date", (d["id"],))
                lots = [dict(lot) for lot in cursor.fetchall()]
                d["holding_lots"] = lots
                # No recorded cost (e.g. the auto-migrated 1-unit, ₹0 opening lot): a return
                # on nothing paid is meaningless, so leave xirr unset.
                if lots and sum(lot["quantity"] * lot["price_per_unit"] for lot in lots) > 0:
                    cash_flows = [
                        {"date": lot["purchase_date"], "amount": -(lot["quantity"] * lot["price_per_unit"])}
                        for lot in lots
                    ]
                    cash_flows.append({"date": date.today().strftime("%Y-%m-%d"), "amount": d.get("current_value", 0.0)})
                    d["xirr"] = round(calc.calculate_xirr(cash_flows), 2)
            assets.append(d)

        # Liabilities (Home loans, car loans, credit cards)
        cursor.execute("""
            SELECT l.*, c.name as category_name, i.name as lender_name, p.name as owner_name
            FROM liabilities l
            LEFT JOIN categories c ON l.category_id = c.id
            LEFT JOIN institutions i ON l.lender_institution_id = i.id
            LEFT JOIN people p ON l.owner_id = p.id
        """)
        liabilities_raw = cursor.fetchall()
        liabilities = []
        for r in liabilities_raw:
            d = dict(r)
            if d.get("metadata_json"):
                try:
                    d.update(json.loads(d["metadata_json"]))
                except:
                    pass
            if d.get("category_name") == "Credit Card":
                cursor.execute("SELECT * FROM credit_card_details WHERE liability_id = ?", (d["id"],))
                details_row = cursor.fetchone()
                if details_row:
                    d["credit_card_details"] = dict(details_row)
                    d.update({k: v for k, v in dict(details_row).items() if k != "liability_id"})
                real_spend = compute_real_cycle_spend_total(cursor, d["id"], d.get("statement_date"))
                d["real_cycle_spend_total"] = real_spend["total"]
                d["has_spend_transactions"] = real_spend["has_any_ever"]
                d["cycle_start"] = real_spend["cycle_start"]
                d["cycle_end"] = real_spend["cycle_end"]
                d["statement_spend_adjustment"] = real_spend["adjustment_amount"]
            # Add dynamic tenure and progress math if it is a reducing balance loan
            if d.get("outstanding", 0.0) > 0 and d.get("interest_rate", 0.0) > 0 and d.get("emi", 0.0) > 0:
                rem_n = calc.calculate_remaining_tenure(d["outstanding"], d["interest_rate"], d["emi"])
                d["remaining_tenure"] = round(rem_n, 1) if rem_n != float('inf') else -1
                d["remaining_interest"] = round(calc.calculate_remaining_interest(d["outstanding"], d["interest_rate"], d["emi"]), 2)
                d["progress"] = round(calc.calculate_loan_progress(d.get("tenure_months", 120), rem_n), 1)
            else:
                d["remaining_tenure"] = -1
                d["remaining_interest"] = 0.0
                d["progress"] = 100.0
            liabilities.append(d)

        # Income
        cursor.execute("""
            SELECT inc.*, c.name as category_name, p.name as owner_name
            FROM income inc
            LEFT JOIN categories c ON inc.category_id = c.id
            LEFT JOIN people p ON inc.owner_id = p.id
        """)
        income = [_with_metadata(dict(row)) for row in cursor.fetchall()]

        # Expenses
        cursor.execute("""
            SELECT e.*, c.name as category_name, p.name as owner_name
            FROM expenses e
            LEFT JOIN categories c ON e.category_id = c.id
            LEFT JOIN people p ON e.owner_id = p.id
        """)
        expenses = [_with_metadata(dict(row)) for row in cursor.fetchall()]

        # Goals: current_amount is derived from linked holdings when any exist, else the
        # manually-entered stored value (goals funded outside tracked assets stay manual).
        # The alias must NOT be named current_amount: g.* already carries that column, and
        # sqlite3.Row name lookup resolves duplicate names to the LEFTMOST column — a
        # same-named alias is silently shadowed by the stored value (the original bug).
        cursor.execute("""
            SELECT
                g.*,
                c.name as category_name,
                CASE WHEN EXISTS (SELECT 1 FROM goal_holdings gh WHERE gh.goal_id = g.id)
                    THEN COALESCE(
                        (
                            SELECT SUM(a.current_value * gh.allocation_weight)
                            FROM assets a
                            JOIN goal_holdings gh ON a.id = gh.asset_id
                            WHERE gh.goal_id = g.id
                        ), 0.0
                    )
                    ELSE g.current_amount
                END AS derived_current_amount
            FROM goals g
            LEFT JOIN categories c ON g.category_id = c.id
        """)
        goals_raw = cursor.fetchall()
        goals = []
        for r in goals_raw:
            d = dict(r)
            d["current_amount"] = d.pop("derived_current_amount")
            if d.get("funding_sources_json"):
                try:
                    d["funding_sources"] = json.loads(d["funding_sources_json"])
                except:
                    d["funding_sources"] = []
            # The goal form's "Only low-risk holdings" lives in that blob.
            d["low_risk_only"] = bool(isinstance(d.get("funding_sources"), dict) and d["funding_sources"].get("low_risk_only"))
            comp_details = calc.calculate_goal_expected_completion(d["target_amount"], d["current_amount"], d.get("monthly_contribution", 0.0))
            d.update(comp_details)
            goals.append(d)

        # Rules
        cursor.execute("SELECT * FROM financial_rules")
        rules = [dict(row) for row in cursor.fetchall()]

        # Categories & Institutions metadata
        cursor.execute("SELECT * FROM categories")
        categories = [dict(row) for row in cursor.fetchall()]
        for c in categories:
            if c.get("fields_definition"):
                try:
                    c["fields_definition"] = json.loads(c["fields_definition"])
                except:
                    pass

        cursor.execute("SELECT * FROM institutions ORDER BY name ASC")
        institutions = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT * FROM people ORDER BY name ASC")
        people = [dict(row) for row in cursor.fetchall()]

        cursor.execute("""
            SELECT tp.*, p.name as person_name
            FROM tax_profiles tp
            LEFT JOIN people p ON tp.person_id = p.id
            ORDER BY tp.financial_year DESC, p.name ASC
        """)
        tax_profiles = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT * FROM card_variants ORDER BY is_seeded DESC, name ASC")
        card_variants = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT * FROM knowledge_articles ORDER BY topic ASC, title ASC")
        knowledge_articles = [_shape_knowledge_row(row) for row in cursor.fetchall()]

        cursor.execute("SELECT provider FROM ai_settings WHERE id = 1")
        ai_row = cursor.fetchone()
        ai_provider = ai_row["provider"] if ai_row else "none"

        # Monthly Cash Flows logs
        cursor.execute("SELECT * FROM monthly_cash_flows ORDER BY month DESC")
        cash_flows = [dict(row) for row in cursor.fetchall()]

        # Dynamic Recommendations mapping
        recommendations = generate_recommendations(conn)

        # Summary aggregates
        total_liquid = sum(float(a.get("current_balance") if a.get("current_balance") is not None else 0.0) for a in accounts)
        total_assets_val = sum(float(a.get("current_value") if a.get("current_value") is not None else 0.0) for a in assets)
        total_debt = sum(float(l.get("outstanding") if l.get("outstanding") is not None else 0.0) for l in liabilities)
        
        total_assets = total_liquid + total_assets_val
        net_worth = total_assets - total_debt

        # Check historic change (compare with last month snapshot)
        cursor.execute("SELECT net_worth FROM snapshots ORDER BY month DESC LIMIT 2")
        historic_snapshots = cursor.fetchall()
        
        monthly_change = 0.0
        yearly_change = 0.0
        
        if len(historic_snapshots) >= 1:
            monthly_change = net_worth - historic_snapshots[0]["net_worth"]
        
        cursor.execute("SELECT net_worth FROM snapshots WHERE month <= ? ORDER BY month DESC LIMIT 1", 
                       (str(datetime.now().year - 1),))
        last_year_snap = cursor.fetchone()
        if last_year_snap:
            yearly_change = net_worth - last_year_snap["net_worth"]

        summary = {
            "net_worth": net_worth,
            "total_assets": total_assets,
            "total_debt": total_debt,
            "total_liquid": total_liquid,
            "total_investments": sum(a["current_value"] for a in assets if a["category_name"] not in ["Property", "Insurance"]),
            "total_properties": sum(a["current_value"] for a in assets if a["category_name"] == "Property"),
            "monthly_change": monthly_change,
            "yearly_change": yearly_change
        }

        return {
            "summary": summary,
            "accounts": accounts,
            "assets": assets,
            "liabilities": liabilities,
            "income": income,
            "expenses": expenses,
            "goals": goals,
            "rules": rules,
            "categories": categories,
            "institutions": institutions,
            "people": people,
            "tax_profiles": tax_profiles,
            "card_variants": card_variants,
            "knowledge_articles": knowledge_articles,
            "ai_provider": ai_provider,
            "recommendations": recommendations,
            "cash_flows": cash_flows
        }
    finally:
        conn.close()

def normalize_legacy_transaction_payload(payload: dict):
    """
    Map the Transactions Ledger's legacy payload shape (account_id + type +
    related_entity_type/related_entity_id) onto the double-entry columns
    (source_ref_type/source_ref_id/dest_ref_type/dest_ref_id). No-op when the
    payload already carries source_ref_type. Must run on BOTH create and update:
    update reverts the old row's balance impact then reapplies from the new
    payload, so a payload without refs would revert without reapplying.
    """
    if "source_ref_type" in payload:
        return

    acc_id = payload.get("account_id")
    ttype = payload.get("type")
    rel_id = payload.get("related_entity_id")

    source_type = 'None'
    source_id = None
    dest_type = 'None'
    dest_id = None
    new_type = 'Credit'

    if ttype == 'Credit':
        source_type = 'None'
        dest_type = 'Account'
        dest_id = acc_id
        new_type = 'Credit'
    elif ttype == 'Debit':
        source_type = 'Account'
        source_id = acc_id
        dest_type = 'None'
        new_type = 'Debit'
    elif ttype == 'Transfer':
        source_type = 'Account'
        source_id = acc_id
        dest_type = 'Account'
        dest_id = rel_id
        new_type = 'Transfer'
    elif ttype in ('Investment', 'Buy'):
        source_type = 'Account'
        source_id = acc_id
        dest_type = 'Asset'
        dest_id = rel_id
        new_type = 'Buy'
    elif ttype in ('Redemption', 'Sell'):
        source_type = 'Asset'
        source_id = rel_id
        dest_type = 'Account'
        dest_id = acc_id
        new_type = 'Sell'
    elif ttype in ('EMI', 'Prepayment'):
        source_type = 'Account'
        source_id = acc_id
        dest_type = 'Liability'
        dest_id = rel_id
        new_type = ttype
    elif ttype in ('Interest', 'Fee'):
        # A charge on a loan or card (interest for the month, a processing fee or a
        # penalty): it raises what's owed and moves no cash; the EMI pays it off.
        source_type = 'None'
        source_id = None
        dest_type = 'Liability'
        dest_id = rel_id
        new_type = ttype
    elif ttype == 'Spend':
        # A credit card charge: no cash account is touched at the moment of a
        # swipe (unlike EMI/Prepayment, which pay down the card from a real
        # Account) — it purely increases what's owed on the card.
        source_type = 'None'
        source_id = None
        dest_type = 'Liability'
        dest_id = rel_id
        new_type = 'Spend'

    payload["source_ref_type"] = source_type
    payload["source_ref_id"] = source_id
    payload["dest_ref_type"] = dest_type
    payload["dest_ref_id"] = dest_id
    payload["type"] = new_type

# Human-readable label for the one synthetic 'Spend' transaction per credit
# card representing "spend I haven't logged individually this cycle" (see
# put_credit_card_details and init_db()'s one-time migration of legacy
# current_statement_spend values). Display/lookup convenience only — the
# balance exemption itself is enforced via the real is_balance_exempt column
# (transactions.is_balance_exempt), NOT by matching this string. An earlier
# version tried exact-matching this free-text notes value instead, which was
# unsafe two ways: (1) editing the marker row's own Notes text could silently
# un-exempt it mid-edit, and (2) if any row's stored notes ever happened to
# equal this string, every future edit/delete of that row would incorrectly
# skip reverting its real balance impact, permanently. is_balance_exempt is a
# real column the generic entity CRUD route never writes unless the caller's
# payload explicitly includes it — and the Transactions Ledger UI never does
# for any transaction type — so a normal user edit structurally cannot change
# it, closing both failure modes at the source instead of requiring every
# call site to carefully reason about which of "old" vs "new" text to trust.
STATEMENT_SPEND_ADJUSTMENT_NOTE = "Manual statement spend adjustment"

def adjust_double_entry_balances(cursor, t_type: str, amount: float, source_type: str, source_id: int, dest_type: str, dest_id: int, operation: str = "add", is_balance_exempt=False):
    """
    Adjust balances of assets and liabilities based on double-entry transaction specs.
    (Account balances are derived dynamically from transaction history, so they are not stored/updated).
    operation: 'add' (apply transaction impact), 'revert' (undo transaction impact)
    """
    if not source_type and not dest_type:
        return

    factor = 1.0 if operation == "add" else -1.0

    # 1. Update Asset values
    if source_type == 'Asset' and source_id:
        cursor.execute("UPDATE assets SET current_value = current_value - ? WHERE id = ?", (amount * factor, source_id))
    if dest_type == 'Asset' and dest_id:
        cursor.execute("UPDATE assets SET current_value = current_value + ? WHERE id = ?", (amount * factor, dest_id))

    # 2. Update Liability outstanding by the direction of the money, like accounts and
    # assets (the type is only a label: EMI, Prepayment, Spend, Interest, Fee...):
    #   account/asset -> liability  pays it down        (EMI, prepayment, card bill)
    #   liability     -> liability  pays it down too    (a balance transfer: the new loan pays the old)
    #   outside       -> liability  is a charge on it   (card spend, loan interest, fees)
    #   liability     -> anywhere   is borrowing more   (a disbursal, a top-up, a balance transfer's new loan)
    # Every entry that existed before this rule had one of the first two shapes with the
    # same effect (EMI/Prepayment came from an account, Spend from outside), so existing
    # balances are unchanged (test_ledger_direction.py). A row flagged is_balance_exempt
    # (the statement-spend-adjustment marker; see its constant's docstring above) never
    # moves a balance.
    if is_balance_exempt:
        return
    if dest_type == 'Liability' and dest_id:
        paid_from_own_money = source_type in ('Account', 'Asset', 'Liability')
        cursor.execute("UPDATE liabilities SET outstanding = outstanding + ? WHERE id = ?",
                       ((-amount if paid_from_own_money else amount) * factor, dest_id))
    if source_type == 'Liability' and source_id:
        cursor.execute("UPDATE liabilities SET outstanding = outstanding + ? WHERE id = ?", (amount * factor, source_id))

AUTO_POSTED_NOTE = "posted automatically"


def _loan_due_dates(day: int, after: date, upto: date) -> list:
    """The EMI dates (day clamped to short months) strictly after `after`, up to `upto`."""
    out, y, m = [], after.year, after.month
    while date(y, m, 1) <= upto:
        due = date(y, m, min(day, calendar.monthrange(y, m)[1]))
        if after < due <= upto:
            out.append(due)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _rate_changes(cursor, loan_id: int) -> list:
    return [dict(r) for r in cursor.execute(
        "SELECT * FROM loan_rate_changes WHERE liability_id = ? ORDER BY effective_date, id", (loan_id,))]


def loan_terms_on(cursor, loan_id: int, day: date, current_rate: float, current_emi: float) -> tuple:
    """(rate, EMI) in force on `day`. With no recorded changes, the loan's own rate and EMI.
    Otherwise the terms before the first change (its previous_*), then each change on or
    before `day` in date order: a change always sets the rate, and the EMI only when the
    bank changed it (else the EMI stays and the tenure moves)."""
    changes = _rate_changes(cursor, loan_id)
    if not changes:
        return current_rate, current_emi
    first = changes[0]
    rate = first["previous_rate"] if first["previous_rate"] is not None else current_rate
    emi = first["previous_emi"] if first["previous_emi"] is not None else current_emi
    for c in changes:
        if c["effective_date"] > day.isoformat():
            break
        rate = c["rate"]
        if c["emi"]:
            emi = c["emi"]
    return rate, emi


def apply_rate_changes(cursor, today: Optional[date] = None) -> None:
    """Keep each loan's own rate and EMI equal to the terms in force today, so projections
    (tenure and interest left), the forms and the calendar follow a change once it starts."""
    today = today or date.today()
    for row in cursor.execute("SELECT DISTINCT liability_id FROM loan_rate_changes").fetchall():
        loan = cursor.execute("SELECT interest_rate, emi FROM liabilities WHERE id = ?", (row["liability_id"],)).fetchone()
        if not loan:
            continue
        rate, emi = loan_terms_on(cursor, row["liability_id"], today, loan["interest_rate"], loan["emi"])
        if (rate, emi) != (loan["interest_rate"], loan["emi"]):
            cursor.execute("UPDATE liabilities SET interest_rate = ?, emi = ? WHERE id = ?", (rate, emi, row["liability_id"]))


def post_due_emis(cursor, today: Optional[date] = None) -> list:
    """Automatic EMIs, MMEX-style: for each loan with "Post EMI automatically" on (loan
    metadata: auto_emi, emi_account_id, emi_day), post every EMI date that has come since
    it was switched on: an Interest charge on the loan (the balance at the time x the
    loan's rate / 12) and the EMI as a transfer from the chosen account, so the balance
    falls by the principal. auto_emi_since (stamped the first time a loan is seen with it
    on) means nothing before switching on is ever posted; auto_emi_last means nothing is
    posted twice. Entries are ordinary ledger rows, labelled, editable and deletable.
    Returns what was posted."""
    today = today or date.today()
    posted = []
    cursor.execute("""SELECT l.id, l.name, l.outstanding, l.interest_rate, l.emi, l.metadata_json, c.name AS category
                      FROM liabilities l LEFT JOIN categories c ON c.id = l.category_id""")
    for loan in cursor.fetchall():
        try:
            meta = json.loads(loan["metadata_json"] or "{}")
        except ValueError:
            continue
        if not meta.get("auto_emi") or loan["category"] == "Credit Card":
            continue
        if not meta.get("auto_emi_since"):
            meta["auto_emi_since"] = today.isoformat()  # switched on: start from today
            cursor.execute("UPDATE liabilities SET metadata_json = ? WHERE id = ?", (json.dumps(meta), loan["id"]))
            continue
        try:
            day = int(meta.get("emi_day") or 0)
            account_id = int(meta.get("emi_account_id") or 0)
        except (TypeError, ValueError):
            continue
        if not (1 <= day <= 31 and account_id and (loan["emi"] or 0) > 0):
            continue
        since = date.fromisoformat(meta["auto_emi_since"])
        last = date.fromisoformat(meta["auto_emi_last"]) if meta.get("auto_emi_last") else None
        after = max(date.fromordinal(since.toordinal() - 1), last) if last else date.fromordinal(since.toordinal() - 1)
        for due in _loan_due_dates(day, after, today):
            owed = cursor.execute("SELECT outstanding FROM liabilities WHERE id = ?", (loan["id"],)).fetchone()["outstanding"] or 0.0
            if owed <= 0:
                break
            rate, emi_due = loan_terms_on(cursor, loan["id"], due, float(loan["interest_rate"] or 0.0), float(loan["emi"] or 0.0))
            rate = float(rate or 0.0)
            interest = round(owed * rate / 1200.0, 2)
            month = due.strftime("%b %Y")
            if interest > 0:
                cursor.execute("""INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
                                  VALUES ('None', NULL, 'Liability', ?, 'Interest', ?, ?, ?)""",
                               (loan["id"], interest, due.isoformat(), f"Interest for {month} at {rate:g}% ({AUTO_POSTED_NOTE})"))
                adjust_double_entry_balances(cursor, "Interest", interest, "None", None, "Liability", loan["id"], "add")
            emi = round(min(float(emi_due or 0.0), owed + interest), 2)  # the last EMI clears what's left
            if emi <= 0:
                break
            cursor.execute("""INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
                              VALUES ('Account', ?, 'Liability', ?, 'EMI', ?, ?, ?)""",
                           (account_id, loan["id"], emi, due.isoformat(), f"EMI for {month} ({AUTO_POSTED_NOTE})"))
            adjust_double_entry_balances(cursor, "EMI", emi, "Account", account_id, "Liability", loan["id"], "add")
            meta["auto_emi_last"] = due.isoformat()
            cursor.execute("UPDATE liabilities SET metadata_json = ? WHERE id = ?", (json.dumps(meta), loan["id"]))
            posted.append({"loan": loan["name"], "date": due.isoformat(), "interest": interest, "emi": emi})
    return posted


def compute_real_cycle_spend_total(cursor, liability_id: int, statement_date) -> dict:
    """
    Sums 'Spend' transactions against this card within its current billing
    cycle (see calc.calculate_statement_cycle) — computed fresh on every call,
    no cached/stored total. has_any_ever gates the manual-vs-derived fallback
    in the frontend: a card with a pre-existing manually-entered
    current_statement_spend and zero logged Spend transactions must keep
    showing its old value, not silently drop to 0.
    """
    cycle = calc.calculate_statement_cycle(statement_date, date.today())
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0.0) AS total FROM transactions
        WHERE type = 'Spend' AND dest_ref_type = 'Liability' AND dest_ref_id = ?
          AND transaction_date >= ? AND transaction_date <= ?
    """, (liability_id, cycle["start"], cycle["end"]))
    total = cursor.fetchone()["total"]
    cursor.execute(
        "SELECT 1 FROM transactions WHERE type = 'Spend' AND dest_ref_type = 'Liability' AND dest_ref_id = ? LIMIT 1",
        (liability_id,)
    )
    has_any_ever = cursor.fetchone() is not None
    # The one marked adjustment transaction's own amount, separate from the full
    # cycle total (which also includes any other real logged Spend rows) — this
    # is what the "Statement Spend Adjustment" form field should prefill with,
    # not the aggregate.
    cursor.execute("""
        SELECT amount FROM transactions
        WHERE dest_ref_type = 'Liability' AND dest_ref_id = ? AND type = 'Spend'
          AND is_balance_exempt = 1
    """, (liability_id,))
    adj_row = cursor.fetchone()
    adjustment_amount = float(adj_row["amount"]) if adj_row else 0.0
    return {
        "total": round(total, 2), "has_any_ever": has_any_ever,
        "cycle_start": cycle["start"], "cycle_end": cycle["end"],
        "adjustment_amount": adjustment_amount,
    }

def record_capital_gains_realization(cursor, asset_id: int, transaction_id: int, sale_value: float, sale_date: str):
    """
    Called when a 'Sell' transaction is recorded against a Stock/Mutual Fund/Property
    asset. FIFO-consumes holding_lots (Stock/Mutual Fund only — Property has no lots,
    it's a single cost basis) up to the asset's current quantity, logs the resulting
    LTCG/STCG split into capital_gains_realizations, and reduces/clears the consumed lots.
    Best-effort estimate only, not tax advice — see calculations.py.
    """
    cursor.execute("""
        SELECT a.owner_id, a.quantity, a.cost_price, a.purchase_date, c.name as category_name
        FROM assets a JOIN categories c ON a.category_id = c.id
        WHERE a.id = ?
    """, (asset_id,))
    asset = cursor.fetchone()
    if not asset or asset["category_name"] not in ("Stock", "Mutual Fund", "Property"):
        return

    financial_year = calc.get_current_financial_year()

    if asset["category_name"] == "Property":
        cost_basis = float(asset["cost_price"] or 0.0)
        gain = sale_value - cost_basis
        gain_type = calc.determine_gain_type(asset["purchase_date"], sale_date, "Property") if asset["purchase_date"] else "STCG"
        cursor.execute("""
            INSERT INTO capital_gains_realizations
            (asset_id, transaction_id, owner_id, asset_category, sale_date, financial_year,
             quantity_sold, sale_value, cost_basis, gain_amount, gain_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (asset_id, transaction_id, asset["owner_id"], "Property", sale_date, financial_year,
              1.0, sale_value, cost_basis, gain, gain_type))
        return

    cursor.execute("SELECT * FROM holding_lots WHERE asset_id = ? ORDER BY purchase_date", (asset_id,))
    lots = [dict(row) for row in cursor.fetchall()]
    total_qty = sum(l["quantity"] for l in lots)
    if total_qty <= 0:
        return
    sale_price_per_unit = sale_value / total_qty
    result = calc.calculate_capital_gains_for_lots(lots, total_qty, sale_price_per_unit, sale_date, asset["category_name"])

    for consumed in result["lots_consumed"]:
        cursor.execute("""
            INSERT INTO capital_gains_realizations
            (asset_id, transaction_id, owner_id, asset_category, sale_date, financial_year,
             quantity_sold, sale_value, cost_basis, gain_amount, gain_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (asset_id, transaction_id, asset["owner_id"], asset["category_name"], sale_date, financial_year,
              consumed["quantity_consumed"], consumed["sale_value"], consumed["cost_basis"],
              consumed["gain"], consumed["gain_type"]))

    # Fully sold: clear all lots. This route always sells the entire current holding
    # (no partial-sale/lot-selection UI exists yet — see Taxation domain non-goals).
    cursor.execute("DELETE FROM holding_lots WHERE asset_id = ?", (asset_id,))

# --- Generic CRUD REST API ---
@app.get("/api/entities/{entity_type}")
def get_entities(entity_type: str):
    allowed_tables = ["accounts", "assets", "liabilities", "income", "expenses", "goals", "transactions"]
    if entity_type not in allowed_tables:
        raise HTTPException(status_code=400, detail=f"Invalid entity type: {entity_type}")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if entity_type == "accounts":
            cursor.execute("""
                SELECT 
                    a.*,
                    (
                        SELECT COALESCE(SUM(t.amount), 0.0) 
                        FROM transactions t 
                        WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id
                    ) - (
                        SELECT COALESCE(SUM(t.amount), 0.0) 
                        FROM transactions t 
                        WHERE t.source_ref_type = 'Account' AND t.source_ref_id = a.id
                    ) AS current_balance
                FROM accounts a
            """)
        elif entity_type == "goals":
            # Aliased derived_current_amount, not current_amount: g.* already carries the
            # stored column and sqlite3.Row resolves duplicate names to the leftmost, so a
            # same-named alias would be shadowed. Derived only when holdings exist —
            # manually-valued goals (no linked assets) keep their stored amount.
            cursor.execute("""
                SELECT
                    g.*,
                    CASE WHEN EXISTS (SELECT 1 FROM goal_holdings gh WHERE gh.goal_id = g.id)
                        THEN COALESCE(
                            (
                                SELECT SUM(a.current_value * gh.allocation_weight)
                                FROM assets a
                                JOIN goal_holdings gh ON a.id = gh.asset_id
                                WHERE gh.goal_id = g.id
                            ), 0.0
                        )
                        ELSE g.current_amount
                    END AS derived_current_amount
                FROM goals g
            """)
        else:
            cursor.execute(f"SELECT * FROM {entity_type}")
        rows = cursor.fetchall()

        result = []
        for row in rows:
            d = dict(row)
            if entity_type == "goals" and "derived_current_amount" in d:
                d["current_amount"] = d.pop("derived_current_amount")
            for k in ["metadata_json", "funding_sources_json", "snapshot_data"]:
                if k in d and d[k]:
                    try:
                        d[k] = json.loads(d[k])
                    except:
                        pass
            result.append(d)
        return result
    finally:
        conn.close()

@app.post("/api/entities/{entity_type}")
def create_entity(entity_type: str, payload: dict):
    allowed_tables = ["accounts", "assets", "liabilities", "income", "expenses", "goals", "transactions"]
    if entity_type not in allowed_tables:
        raise HTTPException(status_code=400, detail=f"Invalid entity type: {entity_type}")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        initial_balance = 0.0
        if entity_type in ("accounts", "assets", "liabilities", "income", "expenses") and not payload.get("owner_id"):
            payload["owner_id"] = default_owner_id(cursor)
        if entity_type == "accounts":
            initial_balance = float(payload.pop("current_balance", 0.0))

        if entity_type == "transactions":
            normalize_legacy_transaction_payload(payload)
            # is_balance_exempt is never a caller-settable field — it's only ever
            # written internally by put_credit_card_details's adjustment marker.
            # Strip it from any incoming payload so a spoofed/spread payload can't
            # create a transaction that silently skips its balance impact.
            payload.pop("is_balance_exempt", None)

        # Preprocess custom fields and map expected dates for Goals
        if entity_type == "goals" and "target_amount" in payload and "current_amount" in payload and "monthly_contribution" in payload:
            comp = calc.calculate_goal_expected_completion(
                float(payload.get("target_amount", 0.0)),
                float(payload.get("current_amount", 0.0)),
                float(payload.get("monthly_contribution", 0.0))
            )
            payload["expected_completion"] = comp["expected_date"]

        standard_params = serialize_entity_payload(cursor, entity_type, payload)

        columns = list(standard_params.keys())
        placeholders = [f":{c}" for c in columns]
        query = f"INSERT INTO {entity_type} ({', '.join(columns)}) VALUES ({', '.join(placeholders)})"
        
        cursor.execute(query, standard_params)
        
        entity_id = cursor.lastrowid
        
        if entity_type == "accounts" and initial_balance > 0.0:
            cursor.execute("""
            INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
            VALUES ('None', NULL, 'Account', ?, 'Credit', ?, ?, 'Initial balance registration')
            """, (entity_id, initial_balance, date.today().isoformat()))
            
        if entity_type == "transactions":
            adjust_double_entry_balances(
                cursor,
                standard_params.get("type"),
                float(standard_params.get("amount", 0.0)),
                standard_params.get("source_ref_type"),
                int(standard_params.get("source_ref_id")) if standard_params.get("source_ref_id") is not None else None,
                standard_params.get("dest_ref_type"),
                int(standard_params.get("dest_ref_id")) if standard_params.get("dest_ref_id") is not None else None,
                "add",
                bool(standard_params.get("is_balance_exempt"))
            )
            if standard_params.get("type") == "Sell" and standard_params.get("source_ref_type") == "Asset" and standard_params.get("source_ref_id"):
                record_capital_gains_realization(
                    cursor,
                    int(standard_params["source_ref_id"]),
                    entity_id,
                    float(standard_params.get("amount", 0.0)),
                    standard_params.get("transaction_date") or date.today().isoformat()
                )

        if entity_type == "assets":
            goal_mapping = payload.get("goal_mapping")
            if goal_mapping:
                cursor.execute("SELECT id FROM goals WHERE name = ?", (goal_mapping,))
                g_row = cursor.fetchone()
                if g_row:
                    cursor.execute("""
                    INSERT OR REPLACE INTO goal_holdings (goal_id, asset_id, allocation_weight)
                    VALUES (?, ?, 1.0)
                    """, (g_row["id"], entity_id))

        conn.commit()
        return {"status": "success", "id": entity_id}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

def _refuse_loan_transfer_row(cursor, tx_id: int) -> None:
    """A balance transfer's loan-to-loan row is undone with "Undo this transfer" on the new
    loan, which also restores both loans' details. Editing it as an ordinary transaction
    would re-shape it (the Ledger's form knows only account transfers), and deleting it would
    move the balances back but leave the old loan marked closed and the new one open."""
    row = cursor.execute("SELECT source_ref_type, dest_ref_type FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if row and row["source_ref_type"] == "Liability" and row["dest_ref_type"] == "Liability":
        raise HTTPException(status_code=409, detail="This is a balance transfer between loans; use \"Undo this transfer\" on the new loan instead")


@app.put("/api/entities/{entity_type}/{id}")
def update_entity(entity_type: str, id: int, payload: dict):
    allowed_tables = ["accounts", "assets", "liabilities", "income", "expenses", "goals", "transactions"]
    if entity_type not in allowed_tables:
        raise HTTPException(status_code=400, detail=f"Invalid entity type: {entity_type}")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if entity_type == "accounts":
            # Accounts have no stored balance (it's derived from the transactions ledger),
            # so an edited opening balance maps to the account's 'Initial balance
            # registration' credit transaction: update it in place, create it if the
            # account was registered without one, or delete it when set back to 0.
            # current_balance is popped too: it's the derived read-only figure echoed
            # back by the form and must never be written anywhere.
            payload.pop("current_balance", None)
            opening_raw = payload.pop("opening_balance", None)
            if opening_raw is not None:
                opening_balance = float(opening_raw or 0.0)
                # Two markers identify an account's opening credit: create_entity writes
                # 'Initial balance registration', the MMex CSV importer writes
                # 'CSV Import Initial Balance'. Matching both here (and in /api/init's
                # opening_balance subquery) prevents an edit from inserting a duplicate
                # opening transaction alongside an import-created one.
                cursor.execute("""
                    SELECT id, amount FROM transactions
                    WHERE dest_ref_type = 'Account' AND dest_ref_id = ?
                      AND notes IN ('Initial balance registration', 'CSV Import Initial Balance')
                    ORDER BY id LIMIT 1
                """, (id,))
                initial_tx = cursor.fetchone()
                if initial_tx is None and opening_balance > 0.0:
                    cursor.execute("""
                    INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
                    VALUES ('None', NULL, 'Account', ?, 'Credit', ?, ?, 'Initial balance registration')
                    """, (id, opening_balance, date.today().isoformat()))
                elif initial_tx is not None and opening_balance > 0.0 and float(initial_tx["amount"]) != opening_balance:
                    cursor.execute("UPDATE transactions SET amount = ? WHERE id = ?", (opening_balance, initial_tx["id"]))
                elif initial_tx is not None and opening_balance == 0.0:
                    cursor.execute("DELETE FROM transactions WHERE id = ?", (initial_tx["id"],))

        # Preprocess custom fields and map expected dates for Goals
        if entity_type == "goals" and "target_amount" in payload and "current_amount" in payload and "monthly_contribution" in payload:
            comp = calc.calculate_goal_expected_completion(
                float(payload.get("target_amount", 0.0)),
                float(payload.get("current_amount", 0.0)),
                float(payload.get("monthly_contribution", 0.0))
            )
            payload["expected_completion"] = comp["expected_date"]
            
        if entity_type == "transactions":
            _refuse_loan_transfer_row(cursor, id)
            # The Ledger edits with the legacy payload shape — normalize it to the
            # double-entry columns BEFORE the revert/reapply cycle, otherwise the old
            # impact is reverted but the reapply below sees no refs and does nothing.
            normalize_legacy_transaction_payload(payload)
            # is_balance_exempt is never a caller-settable field (see create_entity)
            # — strip it so a payload can't flip a row's exemption status directly,
            # which would corrupt the NEXT edit's revert/reapply (both of which
            # trust old.get("is_balance_exempt") as the row's true stored value).
            payload.pop("is_balance_exempt", None)
            # Revert old balances first
            cursor.execute("SELECT * FROM transactions WHERE id = ?", (id,))
            old_row = cursor.fetchone()
            if old_row:
                old = dict(old_row)
                adjust_double_entry_balances(
                    cursor,
                    old.get("type"),
                    float(old.get("amount", 0.0)),
                    old.get("source_ref_type"),
                    int(old.get("source_ref_id")) if old.get("source_ref_id") is not None else None,
                    old.get("dest_ref_type"),
                    int(old.get("dest_ref_id")) if old.get("dest_ref_id") is not None else None,
                    "revert",
                    bool(old.get("is_balance_exempt"))
                )

        standard_params = serialize_entity_payload(cursor, entity_type, payload)

        set_clauses = [f"{c} = :{c}" for c in standard_params.keys()]
        standard_params["id"] = id
        query = f"UPDATE {entity_type} SET {', '.join(set_clauses)} WHERE id = :id"

        cursor.execute(query, standard_params)

        if entity_type == "transactions":
            adjust_double_entry_balances(
                cursor,
                standard_params.get("type"),
                float(standard_params.get("amount", 0.0)),
                standard_params.get("source_ref_type"),
                int(standard_params.get("source_ref_id")) if standard_params.get("source_ref_id") is not None else None,
                standard_params.get("dest_ref_type"),
                int(standard_params.get("dest_ref_id")) if standard_params.get("dest_ref_id") is not None else None,
                "add",
                # is_balance_exempt from `old` (the pre-edit row), not
                # standard_params: the generic Ledger's payload never includes this
                # column at all (it's not an editable form field), so
                # standard_params wouldn't have it regardless — the UPDATE above
                # also never touches it for the same reason, meaning `old`'s value
                # is guaranteed to still be this row's true current value here.
                bool(old.get("is_balance_exempt")) if old_row else False
            )

        if entity_type == "assets":
            cursor.execute("DELETE FROM goal_holdings WHERE asset_id = ?", (id,))
            goal_mapping = payload.get("goal_mapping")
            if goal_mapping:
                cursor.execute("SELECT id FROM goals WHERE name = ?", (goal_mapping,))
                g_row = cursor.fetchone()
                if g_row:
                    cursor.execute("""
                    INSERT OR REPLACE INTO goal_holdings (goal_id, asset_id, allocation_weight)
                    VALUES (?, ?, 1.0)
                    """, (g_row["id"], id))

        conn.commit()
        return {"status": "success"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

_REF_TYPE = {"accounts": "Account", "assets": "Asset", "liabilities": "Liability"}


def _delete_entity_entries(cursor, entity_type: str, entity_id: int, with_entries: bool) -> None:
    """Ledger entries that move money to or from an account, asset or loan being deleted.
    Left behind, they'd point at nothing and still count on their other side. Without
    with_entries the delete is refused, saying how many there are; with it, each entry is
    reverted (its effect on the other side undone) and removed. A loan in a balance transfer
    is refused either way: "Undo this transfer" restores both loans."""
    ref = _REF_TYPE[entity_type]
    rows = cursor.execute("""SELECT * FROM transactions WHERE (source_ref_type = ? AND source_ref_id = ?)
                             OR (dest_ref_type = ? AND dest_ref_id = ?)""", (ref, entity_id, ref, entity_id)).fetchall()
    if any(r["source_ref_type"] == "Liability" and r["dest_ref_type"] == "Liability" for r in rows):
        raise HTTPException(status_code=409, detail="This loan is part of a balance transfer; use \"Undo this transfer\" on the new loan first")
    if rows and not with_entries:
        raise HTTPException(status_code=409, detail=f"It has {len(rows)} ledger entr{'y' if len(rows) == 1 else 'ies'}; delete with its entries, or mark it closed instead")
    for r in rows:
        adjust_double_entry_balances(cursor, r["type"], float(r["amount"]), r["source_ref_type"], r["source_ref_id"],
                                     r["dest_ref_type"], r["dest_ref_id"], "revert", bool(r["is_balance_exempt"]))
        cursor.execute("DELETE FROM transactions WHERE id = ?", (r["id"],))


@app.delete("/api/entities/{entity_type}/{id}")
def delete_entity(entity_type: str, id: int, with_entries: bool = False):
    allowed_tables = ["accounts", "assets", "liabilities", "income", "expenses", "goals", "transactions"]
    if entity_type not in allowed_tables:
        raise HTTPException(status_code=400, detail=f"Invalid entity type: {entity_type}")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if entity_type == "transactions":
            _refuse_loan_transfer_row(cursor, id)
            # Revert old balances first
            cursor.execute("SELECT * FROM transactions WHERE id = ?", (id,))
            old_row = cursor.fetchone()
            if old_row:
                old = dict(old_row)
                adjust_double_entry_balances(
                    cursor,
                    old.get("type"),
                    float(old.get("amount", 0.0)),
                    old.get("source_ref_type"),
                    int(old.get("source_ref_id")) if old.get("source_ref_id") is not None else None,
                    old.get("dest_ref_type"),
                    int(old.get("dest_ref_id")) if old.get("dest_ref_id") is not None else None,
                    "revert",
                    bool(old.get("is_balance_exempt"))
                )

        if entity_type in ("accounts", "assets", "liabilities"):
            _delete_entity_entries(cursor, entity_type, id, with_entries)
        if entity_type == "accounts":
            # Its statement imports: their entries went with it, so there's nothing left to undo.
            cursor.execute("DELETE FROM statement_import_entries WHERE import_id IN (SELECT id FROM statement_imports WHERE account_id = ?)", (id,))
            cursor.execute("DELETE FROM statement_imports WHERE account_id = ?", (id,))
        if entity_type == "assets":
            cursor.execute("DELETE FROM goal_holdings WHERE asset_id = ?", (id,))
            # Its own satellite rows (foreign keys aren't enforced, so nothing cascades).
            for table in ("holding_lots", "insurance_details", "insurance_claims", "insurance_premium_payments",
                          "property_rental_ledger", "property_costs"):
                cursor.execute(f"DELETE FROM {table} WHERE asset_id = ?", (id,))
            cursor.execute("UPDATE liabilities SET linked_asset_id = NULL WHERE linked_asset_id = ?", (id,))
            # capital_gains_realizations stay: they record past sales, which still count for that year's tax.
        if entity_type == "liabilities":
            for table in ("credit_card_details", "loan_rate_changes"):
                cursor.execute(f"DELETE FROM {table} WHERE liability_id = ?", (id,))
            cursor.execute("UPDATE expenses SET linked_liability_id = NULL WHERE linked_liability_id = ?", (id,))

        doc_files_to_remove = []
        if entity_type in DOCUMENT_REF_TYPE_MAP:
            ref_type = DOCUMENT_REF_TYPE_MAP[entity_type]
            cursor.execute("SELECT stored_name FROM documents WHERE ref_type = ? AND ref_id = ?", (ref_type, id))
            doc_files_to_remove = [row["stored_name"] for row in cursor.fetchall()]
            cursor.execute("DELETE FROM documents WHERE ref_type = ? AND ref_id = ?", (ref_type, id))

        cursor.execute(f"DELETE FROM {entity_type} WHERE id = ?", (id,))
        conn.commit()
        for stored_name in doc_files_to_remove:
            file_path = os.path.join(get_documents_dir(), stored_name)
            if os.path.exists(file_path):
                os.remove(file_path)
        return {"status": "success"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# --- Satellite Details Routers (Credit Card, Insurance, Holdings) ---
class CreditCardDetailsSchema(BaseModel):
    credit_limit: float = 0.0
    statement_balance: float = 0.0
    statement_date: Optional[int] = None
    due_date: Optional[int] = None
    annual_fee: float = 0.0
    reward_points: float = 0.0
    point_value: float = 0.25
    renewal_date: Optional[str] = None
    network: str = "Visa"
    lounge_visits_limit: float = 0.0
    lounge_visits_used: float = 0.0
    lounge_int_limit: float = 0.0
    lounge_int_used: float = 0.0
    milestone_spend_target: float = 0.0
    milestone_spend_current: float = 0.0
    milestone_reward_desc: Optional[str] = None
    remarks: Optional[str] = None
    base_points: float = 1.0
    base_spend: float = 100.0
    current_statement_spend: float = 0.0
    category_rules_json: str = "[]"
    milestone_rules_json: str = "[]"
    redemption_partners_json: str = "[]"

@app.get("/api/liabilities/{id}/credit-card-details")
def get_credit_card_details(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM credit_card_details WHERE liability_id = ?", (id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

class LoanRateChange(BaseModel):
    effective_date: str
    rate: float
    emi: Optional[float] = None  # set when the bank changed the EMI; empty when it changed the tenure
    note: Optional[str] = ""


@app.get("/api/liabilities/{id}/rate-changes")
def list_rate_changes(id: int):
    conn = get_db_connection()
    try:
        return _rate_changes(conn.cursor(), id)
    finally:
        conn.close()


@app.post("/api/liabilities/{id}/rate-changes")
def add_rate_change(id: int, change: LoanRateChange):
    """Record that from effective_date the loan's rate (and possibly EMI) changed. Past ledger
    entries are untouched; postings on or after the date use the new terms."""
    try:
        day = date.fromisoformat(change.effective_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="effective_date must be YYYY-MM-DD")
    if not 0 <= change.rate <= 50 or (change.emi is not None and change.emi < 0):
        raise HTTPException(status_code=422, detail="Rate must be 0-50% and EMI not negative")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        loan = cursor.execute("SELECT interest_rate, emi FROM liabilities WHERE id = ?", (id,)).fetchone()
        if not loan:
            raise HTTPException(status_code=404, detail="Loan not found")
        before = date.fromordinal(day.toordinal() - 1)
        prev_rate, prev_emi = loan_terms_on(cursor, id, before, loan["interest_rate"], loan["emi"])
        try:
            cursor.execute("""INSERT INTO loan_rate_changes (liability_id, effective_date, rate, emi, previous_rate, previous_emi, note)
                              VALUES (?, ?, ?, ?, ?, ?, ?)""",
                           (id, day.isoformat(), change.rate, change.emi or None, prev_rate, prev_emi, change.note or ""))
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="There's already a change on that date; delete it first")
        apply_rate_changes(cursor)
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    finally:
        conn.close()


@app.delete("/api/liabilities/{id}/rate-changes/{change_id}")
def delete_rate_change(id: int, change_id: int):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        changes = _rate_changes(cursor, id)
        gone = next((c for c in changes if c["id"] == change_id), None)
        if not gone:
            raise HTTPException(status_code=404, detail="Rate change not found")
        cursor.execute("DELETE FROM loan_rate_changes WHERE id = ?", (change_id,))
        # The earliest row carries the terms before any change: hand them on.
        if gone is changes[0] and len(changes) > 1:
            cursor.execute("UPDATE loan_rate_changes SET previous_rate = ?, previous_emi = ? WHERE id = ?",
                           (gone["previous_rate"], gone["previous_emi"], changes[1]["id"]))
        # With no changes left, the loan goes back to its terms before the first one.
        if len(changes) == 1 and gone["previous_rate"] is not None:
            cursor.execute("UPDATE liabilities SET interest_rate = ?, emi = ? WHERE id = ?",
                           (gone["previous_rate"], gone["previous_emi"] if gone["previous_emi"] is not None else 0, id))
        apply_rate_changes(cursor)
        conn.commit()
        return {"status": "success"}
    finally:
        conn.close()


# Kinds of property cost: (label, counts towards the cost for capital gains).
# Purchase, stamp duty and registration, and buying costs make the cost of acquisition;
# improvements the cost of improvement. Maintenance, loan fees and interest are what the
# property really cost you, but not part of the tax cost (interest only arguably, when it
# was never deducted: left out, with a note).
PROPERTY_COST_KINDS = {
    "purchase": ("Purchase price", True),
    "stamp_registration": ("Stamp duty and registration", True),
    "buying_costs": ("Legal, brokerage and other buying costs", True),
    "improvement": ("Renovation or improvement", True),
    "maintenance": ("Maintenance and repairs", False),
    "loan_fee": ("Loan processing and other loan fees", False),
    "past_interest": ("Loan interest paid before tracking in Artha", False),
    "other": ("Other", False),
}


def property_cost_summary(cursor, asset_id: int) -> dict:
    asset = cursor.execute("SELECT id, name, current_value, metadata_json FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not asset:
        raise HTTPException(status_code=404, detail="Property not found")
    entries = [dict(r) for r in cursor.execute("SELECT * FROM property_costs WHERE asset_id = ? ORDER BY cost_date, id", (asset_id,))]
    by_kind = {k: 0.0 for k in PROPERTY_COST_KINDS}
    for e in entries:
        by_kind[e["kind"] if e["kind"] in by_kind else "other"] += float(e["amount"])
    notes = []
    if by_kind["purchase"] <= 0:
        try:
            invested = float(json.loads(asset["metadata_json"] or "{}").get("invested_amount") or 0)
        except (TypeError, ValueError):
            invested = 0.0
        if invested > 0:
            by_kind["purchase"] = invested
            notes.append("No purchase price entered, so the property's \"Amount invested\" is used.")
    loans = [dict(r) for r in cursor.execute("SELECT id, name, outstanding FROM liabilities WHERE linked_asset_id = ?", (asset_id,))]
    interest = 0.0
    for loan in loans:
        loan["interest"] = float(cursor.execute("""SELECT COALESCE(SUM(amount), 0) AS i FROM transactions
                                                   WHERE type = 'Interest' AND dest_ref_type = 'Liability' AND dest_ref_id = ?""", (loan["id"],)).fetchone()["i"])
        interest += loan["interest"]
    rent = cursor.execute("SELECT COALESCE(SUM(rent_amount), 0) AS r, COALESCE(SUM(expenses_amount), 0) AS e FROM property_rental_ledger WHERE asset_id = ?",
                          (asset_id,)).fetchone()
    tax_cost = sum(v for k, v in by_kind.items() if PROPERTY_COST_KINDS[k][1])
    total_paid = sum(by_kind.values()) + interest
    value = float(asset["current_value"] or 0)
    net_rent = float(rent["r"]) - float(rent["e"])
    if loans and interest == 0 and by_kind["past_interest"] == 0:
        notes.append("No loan interest recorded yet: it comes from the loans' \"Loan interest\" entries (automatic EMIs add them). "
                     "Add interest paid before then as \"Loan interest paid before tracking in Artha\".")
    return {
        "asset_id": asset_id,
        "entries": entries,
        "kinds": {k: {"label": v[0], "tax_cost": v[1]} for k, v in PROPERTY_COST_KINDS.items()},
        "by_kind": {k: round(v, 2) for k, v in by_kind.items()},
        "loans": loans,
        "interest_recorded": round(interest, 2),
        "value": value,
        "tax_cost": round(tax_cost, 2),
        "total_paid": round(total_paid, 2),
        "net_rent": round(net_rent, 2),
        "gain_for_tax": round(value - tax_cost, 2),
        "gain_overall": round(value + net_rent - total_paid, 2),
        "notes": notes,
    }


class PropertyCost(BaseModel):
    cost_date: str
    kind: str
    amount: float
    notes: Optional[str] = ""


@app.get("/api/assets/{asset_id}/property-costs")
def get_property_costs(asset_id: int):
    conn = get_db_connection()
    try:
        return property_cost_summary(conn.cursor(), asset_id)
    finally:
        conn.close()


@app.post("/api/assets/{asset_id}/property-costs")
def add_property_cost(asset_id: int, cost: PropertyCost):
    if cost.kind not in PROPERTY_COST_KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of {', '.join(PROPERTY_COST_KINDS)}")
    if cost.amount <= 0:
        raise HTTPException(status_code=422, detail="Amount must be above zero")
    try:
        date.fromisoformat(cost.cost_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="cost_date must be YYYY-MM-DD")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        if not cursor.execute("SELECT 1 FROM assets WHERE id = ?", (asset_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Property not found")
        cursor.execute("INSERT INTO property_costs (asset_id, cost_date, kind, amount, notes) VALUES (?, ?, ?, ?, ?)",
                       (asset_id, cost.cost_date, cost.kind, cost.amount, cost.notes or ""))
        conn.commit()
        return property_cost_summary(cursor, asset_id)
    finally:
        conn.close()


@app.delete("/api/assets/{asset_id}/property-costs/{cost_id}")
def delete_property_cost(asset_id: int, cost_id: int):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM property_costs WHERE id = ? AND asset_id = ?", (cost_id, asset_id))
        if not cursor.rowcount:
            raise HTTPException(status_code=404, detail="Cost not found")
        conn.commit()
        return property_cost_summary(cursor, asset_id)
    finally:
        conn.close()


class LoanTransfer(BaseModel):
    lender_institution_id: Optional[int] = None
    name: str
    interest_rate: float
    emi: float
    transfer_date: str
    fees: Optional[float] = 0.0


@app.post("/api/liabilities/{id}/transfer")
def transfer_loan(id: int, req: LoanTransfer):
    """Balance transfer: a new loan (another bank, new terms) pays off this one. Recorded as
    a loan-to-loan transfer row, so the new loan's balance rises and this one's falls to nil
    through the ledger. The new loan keeps the property, owner, type, use and EMI settings;
    this one is marked Closed and "transferred", its history kept. Fees, if any, go on the
    property's cost list as a loan fee."""
    try:
        day = date.fromisoformat(req.transfer_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="transfer_date must be YYYY-MM-DD")
    if not req.name.strip() or req.interest_rate < 0 or req.emi < 0:
        raise HTTPException(status_code=422, detail="A name, a rate and an EMI are needed")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        old = cursor.execute("""SELECT l.*, c.name AS category FROM liabilities l LEFT JOIN categories c ON c.id = l.category_id
                                WHERE l.id = ?""", (id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Loan not found")
        if old["category"] == "Credit Card":
            raise HTTPException(status_code=422, detail="Card balances aren't transferred this way")
        # Bring the old loan up to date first: automatic EMIs due by the transfer date (never
        # beyond today) are posted before its balance moves and its auto-EMI is switched off.
        post_due_emis(cursor, min(day, date.today()))
        old = cursor.execute("""SELECT l.*, c.name AS category FROM liabilities l LEFT JOIN categories c ON c.id = l.category_id
                                WHERE l.id = ?""", (id,)).fetchone()
        owed = float(old["outstanding"] or 0)
        if owed <= 0:
            raise HTTPException(status_code=422, detail="Nothing is owed on this loan")
        old_meta = json.loads(old["metadata_json"] or "{}")
        carry = {k: old_meta[k] for k in ("loan_use", "house_share_pct", "emi_day", "emi_account_id", "auto_emi") if k in old_meta}
        if carry.get("auto_emi"):
            # From the day after: an EMI due on the transfer day belongs to the old loan.
            carry["auto_emi_since"] = date.fromordinal(day.toordinal() + 1).isoformat()
        carry.update({"status": "Active", "transferred_from": id})
        cursor.execute("""INSERT INTO liabilities (name, category_id, owner_id, lender_institution_id, outstanding, interest_rate, emi,
                                                   tenure_months, linked_asset_id, metadata_json)
                          VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?)""",
                       (req.name.strip(), old["category_id"], old["owner_id"], req.lender_institution_id, req.interest_rate, req.emi,
                        old["tenure_months"], old["linked_asset_id"], json.dumps(carry)))
        new_id = cursor.lastrowid
        cursor.execute("""INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
                          VALUES ('Liability', ?, 'Liability', ?, 'Transfer', ?, ?, ?)""",
                       (new_id, id, owed, day.isoformat(), f"Balance transfer to {req.name.strip()}"))
        adjust_double_entry_balances(cursor, "Transfer", owed, "Liability", new_id, "Liability", id, "add")
        # Keep what "Undo this transfer" needs to put the old loan back exactly.
        old_meta["before_transfer"] = {k: old_meta.get(k) for k in ("status", "auto_emi", "auto_emi_since", "auto_emi_last")}
        old_meta.update({"status": "Closed", "transferred_to": new_id, "auto_emi": 0})
        old_meta.pop("auto_emi_since", None)
        cursor.execute("UPDATE liabilities SET metadata_json = ? WHERE id = ?", (json.dumps(old_meta), id))
        fee_recorded = False
        if (req.fees or 0) > 0 and old["linked_asset_id"]:
            cursor.execute("INSERT INTO property_costs (asset_id, cost_date, kind, amount, notes) VALUES (?, ?, 'loan_fee', ?, ?)",
                           (old["linked_asset_id"], day.isoformat(), req.fees, f"Balance transfer to {req.name.strip()}"))
            carry["transfer_fee_cost_id"] = cursor.lastrowid
            cursor.execute("UPDATE liabilities SET metadata_json = ? WHERE id = ?", (json.dumps(carry), new_id))
            fee_recorded = True
        conn.commit()
        return {"status": "success", "new_loan_id": new_id, "amount": owed,
                "note": None if fee_recorded or not (req.fees or 0) > 0 else
                "The fees weren't recorded: the loan isn't linked to a property. Log them as a payment if you want them in the ledger."}
    finally:
        conn.close()


@app.post("/api/liabilities/{id}/undo-transfer")
def undo_loan_transfer(id: int):
    """Undo a balance transfer from the new loan's side: reverse the loan-to-loan row, put the
    old loan back exactly as it was (status, auto-EMI settings, balance), and remove the new
    loan and the fee it added to the property's costs. Only while the new loan has nothing
    else recorded against it; after that, correct it by hand."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        new = cursor.execute("SELECT * FROM liabilities WHERE id = ?", (id,)).fetchone()
        if not new:
            raise HTTPException(status_code=404, detail="Loan not found")
        meta = json.loads(new["metadata_json"] or "{}")
        old_id = meta.get("transferred_from")
        if not old_id:
            raise HTTPException(status_code=422, detail="This loan didn't come from a transfer")
        rows = cursor.execute("""SELECT * FROM transactions WHERE (source_ref_type = 'Liability' AND source_ref_id = ?)
                                 OR (dest_ref_type = 'Liability' AND dest_ref_id = ?)""", (id, id)).fetchall()
        transfer = [r for r in rows if r["source_ref_type"] == "Liability" and r["source_ref_id"] == id
                    and r["dest_ref_type"] == "Liability" and r["dest_ref_id"] == old_id]
        if len(transfer) != 1 or len(rows) != 1:
            raise HTTPException(status_code=409, detail="The new loan already has other entries (EMIs, interest); undo those first or correct the loans by hand")
        t = transfer[0]
        adjust_double_entry_balances(cursor, t["type"], t["amount"], t["source_ref_type"], t["source_ref_id"],
                                     t["dest_ref_type"], t["dest_ref_id"], "revert", bool(t["is_balance_exempt"]))
        cursor.execute("DELETE FROM transactions WHERE id = ?", (t["id"],))
        old = cursor.execute("SELECT metadata_json FROM liabilities WHERE id = ?", (old_id,)).fetchone()
        if old:
            old_meta = json.loads(old["metadata_json"] or "{}")
            before = old_meta.pop("before_transfer", {}) or {}
            old_meta.pop("transferred_to", None)
            for k in ("status", "auto_emi", "auto_emi_since", "auto_emi_last"):
                if before.get(k) is None:
                    old_meta.pop(k, None)
                else:
                    old_meta[k] = before[k]
            old_meta.setdefault("status", "Active")
            cursor.execute("UPDATE liabilities SET metadata_json = ? WHERE id = ?", (json.dumps(old_meta), old_id))
        if meta.get("transfer_fee_cost_id"):
            cursor.execute("DELETE FROM property_costs WHERE id = ?", (meta["transfer_fee_cost_id"],))
        cursor.execute("DELETE FROM liabilities WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success", "restored_loan_id": old_id}
    finally:
        conn.close()


class LoanPropertyLink(BaseModel):
    asset_id: Optional[int] = None


@app.put("/api/liabilities/{id}/property")
def set_loan_property(id: int, link: LoanPropertyLink):
    """Set or clear the property a loan is secured on (liabilities.linked_asset_id).

    A property can carry several loans (a home loan and a top-up, say), so the link
    lives on the loan. This touches only that column: the generic entity PUT rebuilds
    metadata_json from the payload, so a partial save through it would wipe the loan's
    other fields.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        loan = cursor.execute("""SELECT c.name AS category FROM liabilities l LEFT JOIN categories c ON c.id = l.category_id
                                 WHERE l.id = ?""", (id,)).fetchone()
        if not loan:
            raise HTTPException(status_code=404, detail="Loan not found")
        if loan["category"] == "Credit Card":
            raise HTTPException(status_code=422, detail="A credit card isn't secured on a property")
        if link.asset_id is not None:
            asset = cursor.execute("""SELECT c.name AS category FROM assets a LEFT JOIN categories c ON c.id = a.category_id
                                      WHERE a.id = ?""", (link.asset_id,)).fetchone()
            if not asset:
                raise HTTPException(status_code=404, detail="Property not found")
            if asset["category"] != "Property":
                raise HTTPException(status_code=422, detail="A loan can only be linked to a Property")
        cursor.execute("UPDATE liabilities SET linked_asset_id = ? WHERE id = ?", (link.asset_id, id))
        conn.commit()
        return {"status": "success"}
    finally:
        conn.close()


@app.put("/api/liabilities/{id}/credit-card-details")
def put_credit_card_details(id: int, details: CreditCardDetailsSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT liability_id FROM credit_card_details WHERE liability_id = ?", (id,))
        exists = cursor.fetchone()
        payload = details.model_dump(exclude_unset=True) if exists else details.model_dump()

        # current_statement_spend is no longer written to the column (real spend is
        # now derived from the transactions ledger — see compute_real_cycle_spend_total
        # and get_init_data). It's instead a "spend I haven't logged individually this
        # cycle" adjustment, mapped onto one dated 'Spend' transaction flagged
        # is_balance_exempt=1 (same create/update/delete-when-zeroed pattern as
        # accounts' opening_balance). Editing it refreshes the transaction's date
        # to today, so it keeps counting toward whichever cycle is currently open.
        # Popped from `payload` unconditionally so the column is never written.
        #
        # This marker transaction NEVER affects liabilities.outstanding — enforced
        # centrally in adjust_double_entry_balances via the is_balance_exempt
        # column, not by sign-flipping logic here. Earlier versions of this code
        # tried making outstanding move in one direction here and the opposite in
        # db.py's one-time legacy-value migration (unsound: the two couldn't agree
        # on how much was "already applied" once a migration-created row was later
        # edited here), and later tried identifying the marker by exact-matching
        # its free-text notes (unsound: editing the Notes field in the generic
        # Ledger could silently change a row's exemption status). is_balance_exempt
        # is a real column the generic Ledger route never writes, so a normal edit
        # structurally cannot flip it — removing the inconsistency instead of
        # trying to track it.
        adjustment_provided = "current_statement_spend" in payload
        adjustment_raw = payload.pop("current_statement_spend", None)
        if adjustment_provided:
            new_amount = float(adjustment_raw or 0.0)
            cursor.execute("""
                SELECT id, amount FROM transactions
                WHERE dest_ref_type = 'Liability' AND dest_ref_id = ? AND type = 'Spend'
                  AND is_balance_exempt = 1
            """, (id,))
            existing_adj = cursor.fetchone()
            today_str = date.today().isoformat()
            if existing_adj is None and new_amount > 0.0:
                cursor.execute("""
                    INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes, is_balance_exempt)
                    VALUES ('None', NULL, 'Liability', ?, 'Spend', ?, ?, ?, 1)
                """, (id, new_amount, today_str, STATEMENT_SPEND_ADJUSTMENT_NOTE))
            elif existing_adj is not None and new_amount > 0.0:
                # Only bump the date when the amount actually changed. The dedicated
                # Credit Cards modal resubmits this field on every save (even ones
                # only touching unrelated fields like lounge visits), and re-dating
                # on a no-op resubmit would resurrect an already-cycled-out
                # adjustment into the currently open cycle — reintroducing the
                # "baseline double-counts every cycle" bug this dated-row design
                # exists to avoid.
                if float(existing_adj["amount"]) != new_amount:
                    cursor.execute(
                        "UPDATE transactions SET amount = ?, transaction_date = ? WHERE id = ?",
                        (new_amount, today_str, existing_adj["id"])
                    )
            elif existing_adj is not None and new_amount == 0.0:
                cursor.execute("DELETE FROM transactions WHERE id = ?", (existing_adj["id"],))

            # The raw column is vestigial once this marker-transaction mechanism
            # exists — real spend is always read from the ledger (see
            # compute_real_cycle_spend_total), never from this column. But it must
            # still be explicitly zeroed on write (not just excluded from the SET
            # clause), otherwise a legacy non-zero value survives forever: the
            # frontend's has_spend_transactions ? real_cycle_spend_total :
            # current_statement_spend fallback would revert to the stale legacy
            # number the instant the marker transaction has none of its own, and
            # migration L's `WHERE current_statement_spend > 0` guard would treat
            # the row as still needing conversion on every future restart.
            payload["current_statement_spend"] = 0.0

        if exists:
            # Only overwrite fields the caller actually sent. The generic Liabilities
            # grid (EntityGrid.tsx) PUTs a partial payload (credit_limit/statement_balance/
            # statement_date/due_date/annual_fee/reward_points/point_value only) — a full
            # .model_dump() would fill in every omitted field from this schema's defaults and
            # silently wipe category_rules_json/milestone_rules_json/redemption_partners_json/
            # base_points/base_spend/etc. back to '[]'/0, destroying whatever was configured
            # via the dedicated Credit Cards screen.
            if payload:
                set_clauses = [f"{c} = :{c}" for c in payload.keys()]
                payload["id"] = id
                cursor.execute(f"UPDATE credit_card_details SET {', '.join(set_clauses)} WHERE liability_id = :id", payload)
        else:
            # New row: every column needs a real value, not just whatever the caller sent.
            payload["current_statement_spend"] = 0.0
            payload["liability_id"] = id
            columns = list(payload.keys())
            placeholders = [f":{c}" for c in columns]
            cursor.execute(
                f"INSERT INTO credit_card_details ({', '.join(columns)}) VALUES ({', '.join(placeholders)})",
                payload
            )
        cursor.execute("UPDATE liabilities SET liability_kind = 'revolving_credit', interest_rate = 0, emi = 0, tenure_months = 0 WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.get("/api/liabilities/{id}/spend-breakdown")
def get_spend_breakdown(id: int):
    """
    Per-category spend within the credit card's currently-open billing cycle,
    computed live from the transactions ledger — see compute_real_cycle_spend_total
    for the matching aggregate total surfaced in /api/init. Deliberately its own
    on-demand endpoint rather than baked into /api/init (same precedent as the
    Annual Review generator): only needed when a user actually opens a card's
    detail view, not on every app-wide refresh.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT statement_date FROM credit_card_details WHERE liability_id = ?", (id,))
        details_row = cursor.fetchone()
        statement_date = details_row["statement_date"] if details_row else None
        cycle = calc.calculate_statement_cycle(statement_date, date.today())
        cursor.execute("""
            SELECT c.name AS category_name, COALESCE(SUM(t.amount), 0.0) AS amount
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id
            WHERE t.type = 'Spend' AND t.dest_ref_type = 'Liability' AND t.dest_ref_id = ?
              AND t.transaction_date >= ? AND t.transaction_date <= ?
            GROUP BY c.name
            ORDER BY amount DESC
        """, (id, cycle["start"], cycle["end"]))
        by_category = [{"category_name": row["category_name"] or "Uncategorized", "amount": round(row["amount"], 2)} for row in cursor.fetchall()]
        return {
            "cycle_start": cycle["start"],
            "cycle_end": cycle["end"],
            "total": round(sum(r["amount"] for r in by_category), 2),
            "by_category": by_category,
        }
    finally:
        conn.close()

# --- Card Library (reference catalogue, distinct from owned cards above) ---
class CardVariantSchema(BaseModel):
    name: str
    issuer: str
    network: str = "Visa"
    card_tier: str = "Premium"
    joining_fee: float = 0.0
    annual_fee: float = 0.0
    fee_waiver_spend: float = 0.0
    base_points: float = 1.0
    base_spend: float = 100.0
    point_value: float = 0.25
    lounge_visits_domestic: int = 0
    lounge_visits_international: int = 0
    eligibility_notes: Optional[str] = None
    category_rules_json: str = "[]"
    milestone_rules_json: str = "[]"
    redemption_partners_json: str = "[]"
    pros_json: str = "[]"
    cons_json: str = "[]"
    source_notes: Optional[str] = None

@app.get("/api/card-variants")
def list_card_variants():
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM card_variants ORDER BY is_seeded DESC, name ASC")
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/card-variants")
def create_card_variant(variant: CardVariantSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        payload = variant.model_dump()
        payload["is_seeded"] = 0
        columns = list(payload.keys())
        placeholders = [f":{c}" for c in columns]
        cursor.execute(
            f"INSERT INTO card_variants ({', '.join(columns)}) VALUES ({', '.join(placeholders)})",
            payload
        )
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/card-variants/{id}")
def update_card_variant(id: int, variant: CardVariantSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM card_variants WHERE id = ?", (id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Card variant not found")
        payload = variant.model_dump()
        payload["id"] = id
        # Editing a starter-catalogue card makes it the user's own copy: is_seeded
        # drops to 0 so "Starter Catalogue" in the UI always means untouched shipped
        # reference data. (Seeding runs only on table creation, so the pristine row
        # is not resurrected either — see init_db in db.py.)
        payload["is_seeded"] = 0
        set_clauses = [f"{c} = :{c}" for c in payload.keys() if c != "id"]
        cursor.execute(
            f"UPDATE card_variants SET {', '.join(set_clauses)}, updated_at = datetime('now') WHERE id = :id",
            payload
        )
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/card-variants/{id}")
def delete_card_variant(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM card_variants WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# Knowledge Base routes live in backend/routers/knowledge.py.

class InsuranceDetailsSchema(BaseModel):
    policy_type: str = "Life"
    policy_number: Optional[str] = None
    premium: float = 0.0
    frequency: str = "Yearly"
    renewal_date: Optional[str] = None
    sum_assured: float = 0.0
    surrender_value: float = 0.0
    sum_insured: float = 0.0
    claims_made: int = 0
    claims_amount: float = 0.0
    idv: float = 0.0
    vehicle_registration: Optional[str] = None

@app.get("/api/assets/{id}/insurance-details")
def get_insurance_details(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM insurance_details WHERE asset_id = ?", (id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

@app.put("/api/assets/{id}/insurance-details")
def put_insurance_details(id: int, details: InsuranceDetailsSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM insurance_details WHERE asset_id = ?", (id,))
        exists = cursor.fetchone()
        payload = details.model_dump()
        if exists:
            set_clauses = [f"{c} = :{c}" for c in payload.keys()]
            payload["id"] = id
            cursor.execute(f"UPDATE insurance_details SET {', '.join(set_clauses)} WHERE asset_id = :id", payload)
        else:
            payload["asset_id"] = id
            columns = list(payload.keys())
            placeholders = [f":{c}" for c in columns]
            cursor.execute(
                f"INSERT INTO insurance_details ({', '.join(columns)}) VALUES ({', '.join(placeholders)})",
                payload
            )
        # An insurance policy's realizable value is its surrender value — keep the
        # asset's current_value in sync so net worth and allocation reflect it.
        cursor.execute("UPDATE assets SET current_value = ? WHERE id = ?", (details.surrender_value, id))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

def recompute_holding_aggregates(cursor, asset_id: int):
    cursor.execute("SELECT quantity, price_per_unit FROM holding_lots WHERE asset_id = ?", (asset_id,))
    lots = cursor.fetchall()
    total_qty = sum(lot["quantity"] for lot in lots)
    total_cost = sum(lot["quantity"] * lot["price_per_unit"] for lot in lots)
    avg_cost = (total_cost / total_qty) if total_qty > 0 else 0.0
    cursor.execute("UPDATE assets SET quantity = ?, cost_price = ? WHERE id = ?", (total_qty, avg_cost, asset_id))

class HoldingLotSchema(BaseModel):
    purchase_date: str
    quantity: float
    price_per_unit: float
    notes: Optional[str] = ""

@app.get("/api/assets/{id}/holdings")
def get_holdings(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM holding_lots WHERE asset_id = ? ORDER BY purchase_date", (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/assets/{id}/holdings")
def create_holding(id: int, lot: HoldingLotSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO holding_lots (asset_id, purchase_date, quantity, price_per_unit, notes) VALUES (?, ?, ?, ?, ?)",
            (id, lot.purchase_date, lot.quantity, lot.price_per_unit, lot.notes)
        )
        recompute_holding_aggregates(cursor, id)
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/holdings/{lot_id}")
def update_holding(lot_id: int, lot: HoldingLotSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM holding_lots WHERE id = ?", (lot_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Holding lot not found")
        asset_id = row["asset_id"]
        cursor.execute(
            "UPDATE holding_lots SET purchase_date = ?, quantity = ?, price_per_unit = ?, notes = ? WHERE id = ?",
            (lot.purchase_date, lot.quantity, lot.price_per_unit, lot.notes, lot_id)
        )
        recompute_holding_aggregates(cursor, asset_id)
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/holdings/{lot_id}")
def delete_holding(lot_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM holding_lots WHERE id = ?", (lot_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Holding lot not found")
        asset_id = row["asset_id"]
        cursor.execute("DELETE FROM holding_lots WHERE id = ?", (lot_id,))
        recompute_holding_aggregates(cursor, asset_id)
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

class RentalLedgerEntrySchema(BaseModel):
    month: str
    rent_amount: float = 0.0
    expenses_amount: float = 0.0
    notes: Optional[str] = ""

@app.get("/api/assets/{id}/rental-entries")
def get_rental_entries(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM property_rental_ledger WHERE asset_id = ? ORDER BY month", (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/assets/{id}/rental-entries")
def create_rental_entry(id: int, entry: RentalLedgerEntrySchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO property_rental_ledger (asset_id, month, rent_amount, expenses_amount, notes) VALUES (?, ?, ?, ?, ?)",
            (id, entry.month, entry.rent_amount, entry.expenses_amount, entry.notes)
        )
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/rental-entries/{entry_id}")
def update_rental_entry(entry_id: int, entry: RentalLedgerEntrySchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM property_rental_ledger WHERE id = ?", (entry_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Rental entry not found")
        cursor.execute(
            "UPDATE property_rental_ledger SET month = ?, rent_amount = ?, expenses_amount = ?, notes = ? WHERE id = ?",
            (entry.month, entry.rent_amount, entry.expenses_amount, entry.notes, entry_id)
        )
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/rental-entries/{entry_id}")
def delete_rental_entry(entry_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM property_rental_ledger WHERE id = ?", (entry_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Rental entry not found")
        cursor.execute("DELETE FROM property_rental_ledger WHERE id = ?", (entry_id,))
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

class InsuranceClaimSchema(BaseModel):
    claim_date: str
    claim_amount: float = 0.0
    status: Optional[str] = "Filed"
    description: Optional[str] = ""

@app.get("/api/assets/{id}/insurance-claims")
def get_insurance_claims(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM insurance_claims WHERE asset_id = ? ORDER BY claim_date", (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/assets/{id}/insurance-claims")
def create_insurance_claim(id: int, claim: InsuranceClaimSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO insurance_claims (asset_id, claim_date, claim_amount, status, description) VALUES (?, ?, ?, ?, ?)",
            (id, claim.claim_date, claim.claim_amount, claim.status, claim.description)
        )
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/insurance-claims/{claim_id}")
def update_insurance_claim(claim_id: int, claim: InsuranceClaimSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM insurance_claims WHERE id = ?", (claim_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Insurance claim not found")
        cursor.execute(
            "UPDATE insurance_claims SET claim_date = ?, claim_amount = ?, status = ?, description = ? WHERE id = ?",
            (claim.claim_date, claim.claim_amount, claim.status, claim.description, claim_id)
        )
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/insurance-claims/{claim_id}")
def delete_insurance_claim(claim_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM insurance_claims WHERE id = ?", (claim_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Insurance claim not found")
        cursor.execute("DELETE FROM insurance_claims WHERE id = ?", (claim_id,))
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

class InsurancePremiumPaymentSchema(BaseModel):
    payment_date: str
    amount: float = 0.0
    notes: Optional[str] = ""

@app.get("/api/assets/{id}/premium-payments")
def get_premium_payments(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM insurance_premium_payments WHERE asset_id = ? ORDER BY payment_date", (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/assets/{id}/premium-payments")
def create_premium_payment(id: int, payment: InsurancePremiumPaymentSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO insurance_premium_payments (asset_id, payment_date, amount, notes) VALUES (?, ?, ?, ?)",
            (id, payment.payment_date, payment.amount, payment.notes)
        )
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/premium-payments/{payment_id}")
def update_premium_payment(payment_id: int, payment: InsurancePremiumPaymentSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM insurance_premium_payments WHERE id = ?", (payment_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Premium payment not found")
        cursor.execute(
            "UPDATE insurance_premium_payments SET payment_date = ?, amount = ?, notes = ? WHERE id = ?",
            (payment.payment_date, payment.amount, payment.notes, payment_id)
        )
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/premium-payments/{payment_id}")
def delete_premium_payment(payment_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT asset_id FROM insurance_premium_payments WHERE id = ?", (payment_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Premium payment not found")
        cursor.execute("DELETE FROM insurance_premium_payments WHERE id = ?", (payment_id,))
        conn.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# Document attachment routes live in backend/routers/documents.py.

@app.get("/api/goals/{id}/funding-constraints")
def get_goal_funding_constraints(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT gfc.excluded_category_id, c.name as category_name
            FROM goal_funding_constraints gfc
            JOIN categories c ON c.id = gfc.excluded_category_id
            WHERE gfc.goal_id = ?
        """, (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

class GoalFundingConstraintSchema(BaseModel):
    excluded_category_id: int

@app.post("/api/goals/{id}/funding-constraints")
def create_goal_funding_constraint(id: int, constraint: GoalFundingConstraintSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT OR IGNORE INTO goal_funding_constraints (goal_id, excluded_category_id) VALUES (?, ?)",
            (id, constraint.excluded_category_id)
        )
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/goals/{id}/funding-constraints/{category_id}")
def delete_goal_funding_constraint(id: int, category_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "DELETE FROM goal_funding_constraints WHERE goal_id = ? AND excluded_category_id = ?",
            (id, category_id)
        )
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# Tax routes and _tax_calendar_events live in backend/routers/tax.py.

@app.delete("/api/metadata/{meta_type}/{id}")
def delete_metadata(meta_type: str, id: int):
    if meta_type not in ["categories", "institutions", "financial_rules", "people"]:
        raise HTTPException(status_code=400, detail="Invalid metadata type")
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(f"DELETE FROM {meta_type} WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# --- Metadata Configuration REST API ---
@app.get("/api/metadata/{meta_type}")
def get_metadata(meta_type: str):
    if meta_type not in ["categories", "institutions", "financial_rules", "people"]:
        raise HTTPException(status_code=400, detail="Invalid metadata type")
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if meta_type == "institutions":
            cursor.execute("SELECT * FROM institutions ORDER BY name ASC")
        elif meta_type == "people":
            cursor.execute("SELECT * FROM people ORDER BY name ASC")
        else:
            cursor.execute(f"SELECT * FROM {meta_type}")
        rows = cursor.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("fields_definition"):
                try:
                    d["fields_definition"] = json.loads(d["fields_definition"])
                except:
                    pass
            result.append(d)
        return result
    finally:
        conn.close()

@app.post("/api/metadata/{meta_type}")
def create_metadata(meta_type: str, payload: dict):
    if meta_type not in ["categories", "institutions", "financial_rules", "people"]:
        raise HTTPException(status_code=400, detail="Invalid metadata type")
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if payload.get("fields_definition") and not isinstance(payload["fields_definition"], str):
            payload["fields_definition"] = json.dumps(payload["fields_definition"])
        
        columns = list(payload.keys())
        placeholders = [f":{c}" for c in columns]
        cursor.execute(f"INSERT OR IGNORE INTO {meta_type} ({', '.join(columns)}) VALUES ({', '.join(placeholders)})", payload)
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@app.put("/api/metadata/{meta_type}/{id}")
def update_metadata(meta_type: str, id: int, payload: dict):
    if meta_type not in ["categories", "institutions", "people"]:
        raise HTTPException(status_code=400, detail="Invalid metadata type for update")
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if payload.get("fields_definition") and not isinstance(payload["fields_definition"], str):
            payload["fields_definition"] = json.dumps(payload["fields_definition"])
            
        set_clauses = [f"{c} = :{c}" for c in payload.keys()]
        payload["id"] = id
        cursor.execute(f"UPDATE {meta_type} SET {', '.join(set_clauses)} WHERE id = :id", payload)
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# --- Rules Router ---
@app.put("/api/rules")
def update_rule(rule: RuleSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "UPDATE financial_rules SET value=?, is_enabled=? WHERE rule_key=?",
            (rule.value, int(rule.is_enabled), rule.rule_key)
        )
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

# AI Assistant routes live in backend/routers/ai.py.

# Snapshot routes live in backend/routers/snapshots.py.

# Simulation routes live in backend/routers/simulations.py.

# --- MMex Data Import ---
@app.post("/api/import/mmex")
async def import_mmex_csv(file: UploadFile = File(...)):
    """
    Parses a Money Manager Ex (MMex) Accounts CSV file to import / sync account balances.
    Assumed CSV Columns: AccountName, AccountType, CurrentBalance, Notes, etc.
    """
    contents = await file.read()
    import pandas as pd
    import io
    
    try:
        df = pd.read_csv(io.BytesIO(contents))
        
        # Verify columns or attempt flexible lookup
        name_col = next((c for c in df.columns if 'name' in c.lower() or 'account' in c.lower()), None)
        bal_col = next((c for c in df.columns if 'balance' in c.lower() or 'current' in c.lower() or 'bal' in c.lower()), None)
        inst_col = next((c for c in df.columns if 'inst' in c.lower() or 'bank' in c.lower() or 'type' in c.lower()), "MMex Imported")
        
        if not name_col or not bal_col:
            raise HTTPException(status_code=400, detail="Could not identify Account Name or Balance columns in CSV. Columns: " + ", ".join(df.columns))
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        imported_count = 0
        for _, row in df.iterrows():
            name = str(row[name_col]).strip()
            val = float(row[bal_col])
            institution = str(row[inst_col]).strip() if isinstance(inst_col, str) and inst_col in df.columns else "MMex"
            
            # Resolve institution_id
            cursor.execute("SELECT id FROM institutions WHERE name = ?", (institution,))
            inst_row = cursor.fetchone()
            if inst_row:
                inst_id = inst_row["id"]
            else:
                cursor.execute("INSERT INTO institutions (name) VALUES (?)", (institution,))
                inst_id = cursor.lastrowid
                
            cursor.execute(
                """INSERT INTO accounts (name, institution_id, owner_id, status)
                   VALUES (?, ?, 1, 'Active')
                   ON CONFLICT(name, institution_id, owner_id) DO UPDATE SET status = 'Active'""",
                (name, inst_id)
            )
            account_id = cursor.lastrowid
            if not account_id:
                cursor.execute("SELECT id FROM accounts WHERE name = ? AND institution_id = ? AND owner_id = 1", (name, inst_id))
                account_id = cursor.fetchone()["id"]
                
            if val > 0.0:
                cursor.execute("""
                INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
                VALUES ('None', NULL, 'Account', ?, 'Credit', ?, ?, 'CSV Import Initial Balance')
                """, (account_id, val, date.today().isoformat()))
            imported_count += 1
            
        conn.commit()
        conn.close()
        return {"status": "success", "imported": imported_count}
    except Exception as e:
        raise HTTPException(status_code=400, detail="Parsing error: " + str(e))

# Bank statement import and backup/restore routes live in backend/routers/.

# --- Database Management Settings ---
@app.get("/api/settings/database")
def get_database_settings():
    from backend.db import load_settings, get_default_db_dir
    settings = load_settings()
    return {
        "active_path": get_db_path(),
        "default_path": os.path.join(get_default_db_dir(), "finance.db"),
        "recent_databases": settings.get("recent_databases", [get_db_path()]),
        "backup_on_open": settings.get("backup_on_open", True),
        "backup_on_close": settings.get("backup_on_close", True),
        "backup_count_limit": settings.get("backup_count_limit", 10),
        "custom_backup_dir": settings.get("custom_backup_dir", ""),
        "mirror_backup_dir": settings.get("mirror_backup_dir", ""),
    }

class BackupSettingsRequest(BaseModel):
    backup_on_open: bool
    backup_on_close: bool
    backup_count_limit: int
    custom_backup_dir: str

@app.post("/api/settings/backup")
def post_backup_settings(req: BackupSettingsRequest):
    from backend.db import load_settings, save_settings
    try:
        settings = load_settings()
        settings["backup_on_open"] = req.backup_on_open
        settings["backup_on_close"] = req.backup_on_close
        settings["backup_count_limit"] = req.backup_count_limit
        settings["custom_backup_dir"] = req.custom_backup_dir
        save_settings(settings)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class DatabaseSwitchRequest(BaseModel):
    path: str

@app.post("/api/settings/database")
def post_switch_database(req: DatabaseSwitchRequest):
    from backend.db import switch_database
    try:
        switch_database(req.path)
        return {"status": "success", "active_path": req.path}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- Advanced EMI & Prepayment Calculator ---
class AdvancedEmiRequest(BaseModel):
    loan_amount: float
    roi: float
    tenure_months: int
    start_date: str
    prepayments: list = []

@app.post("/api/calculations/advanced-emi")
def get_advanced_emi_calculation(req: AdvancedEmiRequest):
    try:
        result = calc.calculate_advanced_emi_schedule(
            req.loan_amount,
            req.roi,
            req.tenure_months,
            req.start_date,
            req.prepayments
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/calculations/advanced-emi/export/excel")
def export_emi_excel(req: AdvancedEmiRequest):
    try:
        import io
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        
        result = calc.calculate_advanced_emi_schedule(
            req.loan_amount,
            req.roi,
            req.tenure_months,
            req.start_date,
            req.prepayments
        )
        
        wb = Workbook()
        ws = wb.active
        ws.title = "EMI Amortization Schedule"
        
        header_font = Font(name='Segoe UI', size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="8B5CF6", end_color="8B5CF6", fill_type="solid")
        title_font = Font(name='Segoe UI', size=16, bold=True)
        bold_font = Font(name='Segoe UI', size=11, bold=True)
        regular_font = Font(name='Segoe UI', size=11)
        align_right = Alignment(horizontal='right')
        align_left = Alignment(horizontal='left')
        align_center = Alignment(horizontal='center')
        
        thin_border = Border(
            left=Side(style='thin', color='E2E8F0'),
            right=Side(style='thin', color='E2E8F0'),
            top=Side(style='thin', color='E2E8F0'),
            bottom=Side(style='thin', color='E2E8F0')
        )
        
        # Merge cells for title block
        ws.merge_cells("A1:H1")
        ws["A1"] = "FinanceOS - Advanced EMI Amortization Schedule"
        ws["A1"].font = title_font
        ws.row_dimensions[1].height = 25
        
        # Add basic parameters metadata
        ws["A3"] = "Loan Amount:"
        ws["B3"] = req.loan_amount
        ws["A4"] = "Interest Rate (ROI):"
        ws["B4"] = f"{req.roi}%"
        ws["A5"] = "Original Tenure (Months):"
        ws["B5"] = req.tenure_months
        ws["A6"] = "Start Date:"
        ws["B6"] = req.start_date
        
        for r in range(3, 7):
            ws[f"A{r}"].font = bold_font
            ws[f"B{r}"].font = regular_font
            
        ws["D3"] = "Monthly EMI:"
        ws["E3"] = result["monthly_emi"]
        ws["D4"] = "Total Prepayments:"
        ws["E4"] = result["total_prepayments"]
        ws["D5"] = "Total Interest:"
        ws["E5"] = result["total_interest"]
        ws["D6"] = "Actual Closure Tenure:"
        ws["E6"] = f"{result['tenure_months']} Months"
        
        for r in range(3, 7):
            ws[f"D{r}"].font = bold_font
            ws[f"E{r}"].font = regular_font
            
        # Add table headers
        headers = ["Month", "Payment Date", "Beginning Balance", "EMI", "Interest Paid", "Principal Paid", "Prepayment", "Ending Balance"]
        ws.append([]) # Row 7 empty
        ws.append(headers) # Row 8
        
        for col_idx, h in enumerate(headers, 1):
            cell = ws.cell(row=8, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = align_center if col_idx <= 2 else align_right
            
        ws.row_dimensions[8].height = 24
        
        # Append monthly rows
        for idx, row in enumerate(result["schedule"], 9):
            ws.append([
                row["month"],
                row["date"],
                row["beginning_balance"],
                row["emi"],
                row["interest"],
                row["principal"],
                row["prepayments"],
                row["ending_balance"]
            ])
            ws.cell(row=idx, column=1).alignment = align_center
            ws.cell(row=idx, column=2).alignment = align_center
            for c in range(1, 9):
                cell = ws.cell(row=idx, column=c)
                cell.font = regular_font
                cell.border = thin_border
                if c >= 3:
                    cell.number_format = '₹#,##0.00'
                    cell.alignment = align_right
                    
        for col in ws.columns:
            max_len = 0
            for cell in col:
                if cell.value:
                    max_len = max(max_len, len(str(cell.value)))
            col_letter = col[0].column_letter
            ws.column_dimensions[col_letter].width = max(max_len + 3, 12)
            
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        
        headers = {
            'Content-Disposition': 'attachment; filename="emi_amortization_schedule.xlsx"'
        }
        return StreamingResponse(
            output, 
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- EMI Saved Profiles CRUD Routers ---
@app.get("/api/settings/emi-profiles")
def get_emi_profiles():
    from backend.db import get_db_connection
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name, loan_amount, roi, tenure_value, tenure_unit, start_date, prepayments FROM emi_profiles")
    rows = cursor.fetchall()
    conn.close()
    
    profiles = []
    for r in rows:
        profiles.append({
            "id": r["id"],
            "name": r["name"],
            "loan_amount": r["loan_amount"],
            "roi": r["roi"],
            "tenure_value": r["tenure_value"],
            "tenure_unit": r["tenure_unit"],
            "start_date": r["start_date"],
            "prepayments": json.loads(r["prepayments"])
        })
    return profiles

class EmiProfileRequest(BaseModel):
    name: str
    loan_amount: float
    roi: float
    tenure_value: int
    tenure_unit: str
    start_date: str
    prepayments: list = []

@app.post("/api/settings/emi-profiles")
def save_emi_profile(req: EmiProfileRequest):
    from backend.db import get_db_connection
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM emi_profiles WHERE name = ?", (req.name,))
        row = cursor.fetchone()
        prepay_json = json.dumps(req.prepayments)
        if row:
            cursor.execute("""
                UPDATE emi_profiles 
                SET loan_amount = ?, roi = ?, tenure_value = ?, tenure_unit = ?, start_date = ?, prepayments = ?
                WHERE name = ?
            """, (req.loan_amount, req.roi, req.tenure_value, req.tenure_unit, req.start_date, prepay_json, req.name))
        else:
            cursor.execute("""
                INSERT INTO emi_profiles (name, loan_amount, roi, tenure_value, tenure_unit, start_date, prepayments)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (req.loan_amount, req.roi, req.tenure_value, req.tenure_unit, req.start_date, prepay_json, req.name) if row else (req.name, req.loan_amount, req.roi, req.tenure_value, req.tenure_unit, req.start_date, prepay_json))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/settings/emi-profiles/{profile_id}")
def delete_emi_profile(profile_id: int):
    from backend.db import get_db_connection
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM emi_profiles WHERE id = ?", (profile_id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
 # --- Financial Calendar Endpoint ---
@app.get("/api/calendar")
def get_financial_calendar():
    return calendar_events()

def calendar_events(today=None) -> list:
    """Every dated payment for the next 12 months (EMIs, goal SIPs, premiums, card bills,
    advance tax). The Financial Calendar shows them all; reminders (backend/reminders.py)
    pick the ones due soon. EMI events carry liability_id so a reminder can check the
    paying account."""
    from datetime import datetime, date
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Fetch loans (liabilities where interest_rate > 0 and emi > 0 and outstanding > 0)
    cursor.execute("""
        SELECT id, name, emi, outstanding, metadata_json
        FROM liabilities
        WHERE outstanding > 0 AND emi > 0 AND interest_rate > 0
    """)
    loans_raw = cursor.fetchall()
    loans = []
    for r in loans_raw:
        d = dict(r)
        meta = json.loads(d["metadata_json"]) if d.get("metadata_json") else {}
        # The EMI's debit day: the loan form's "EMI debit day", else the day of a legacy
        # start_date. With neither, the day is unknown (it used to fall back to today's
        # date, so every EMI moved day to day).
        day = meta.get("emi_day")
        if not day and meta.get("start_date"):
            try:
                day = datetime.strptime(meta["start_date"], "%Y-%m-%d").day
            except ValueError:
                day = None
        d["emi_day"] = int(day) if day and 1 <= int(day) <= 31 else None
        loans.append(d)
        
    # Fetch insurance policies (assets where category is 'Insurance')
    cursor.execute("""
        SELECT inst.name as company, ins.policy_number, ins.premium, ins.frequency, ins.renewal_date
        FROM assets a
        LEFT JOIN institutions inst ON a.institution_id = inst.id
        LEFT JOIN insurance_details ins ON ins.asset_id = a.id
        WHERE a.category_id = (SELECT id FROM categories WHERE name = 'Insurance')
    """)
    insurance_raw = cursor.fetchall()
    insurance = []
    for r in insurance_raw:
        d = dict(r)
        insurance.append({
            "company": d["company"] or "Insurance",
            "policy_number": d["policy_number"] or "N/A",
            "premium": float(d["premium"] or 0.0),
            "frequency": d["frequency"] or "Yearly",
            "renewal_date": d["renewal_date"]
        })
        
    # Fetch goals still needing contributions. current_amount is derived from linked
    # holdings when any exist (matching /api/init), else the stored manual value —
    # otherwise a goal already funded via linked assets keeps generating monthly
    # SIP reminder events forever off its stale stored amount.
    cursor.execute("""
        SELECT name, monthly_contribution, target_amount,
            CASE WHEN EXISTS (SELECT 1 FROM goal_holdings gh WHERE gh.goal_id = g.id)
                THEN COALESCE(
                    (
                        SELECT SUM(a.current_value * gh.allocation_weight)
                        FROM assets a
                        JOIN goal_holdings gh ON a.id = gh.asset_id
                        WHERE gh.goal_id = g.id
                    ), 0.0
                )
                ELSE g.current_amount
            END AS current_amount
        FROM goals g
        WHERE monthly_contribution > 0
    """)
    goals = [gr for gr in cursor.fetchall() if (gr["target_amount"] - gr["current_amount"]) > 0]

    # Fetch credit cards (liabilities where category is 'Credit Card')
    cursor.execute("""
        SELECT l.name, l.outstanding, ccd.statement_balance, ccd.due_date, ccd.statement_date, inst.name as issuer
        FROM liabilities l
        LEFT JOIN institutions inst ON l.lender_institution_id = inst.id
        LEFT JOIN credit_card_details ccd ON ccd.liability_id = l.id
        WHERE l.category_id = (SELECT id FROM categories WHERE name = 'Credit Card') AND l.outstanding > 0
    """)
    cc_raw = cursor.fetchall()
    credit_cards = []
    for r in cc_raw:
        d = dict(r)
        credit_cards.append({
            "name": d["name"],
            "outstanding": d["outstanding"],
            "statement_balance": float(d["statement_balance"] or 0.0),
            "due_date": int(d["due_date"] or 15),
            "statement_date": int(d["statement_date"] or 1),
            "issuer": d["issuer"] or "Issuer"
        })
        
    conn.close()
    
    events = []
    today = today or date.today()

    # Generate calendar events for the next 12 months
    for m_offset in range(12):
        target_month_val = today.month + m_offset
        target_year = today.year + (target_month_val - 1) // 12
        target_month = (target_month_val - 1) % 12 + 1
        
        # A. Loan EMIs
        for l in loans:
            if l["emi_day"]:
                due_date = date(target_year, target_month, min(l["emi_day"], calendar.monthrange(target_year, target_month)[1]))
                details = "Monthly EMI"
            else:
                # Unknown day: shown at the start of its month, saying so, rather than on a
                # made-up date. This month's stays listed (it may not have been debited yet).
                due_date = date(target_year, target_month, 1)
                details = "EMI day not set: add the EMI debit day on the loan"
                if m_offset == 0:
                    due_date = today
            if due_date >= today:
                events.append({
                    "title": f"{l['name']} EMI",
                    "amount": l["emi"],
                    "type": "EMI",
                    "date": due_date.isoformat(),
                    "details": details,
                    "liability_id": l["id"],
                    "day_known": bool(l["emi_day"]),
                })
                
        # B. Goals Savings contributions (1st of month)
        for g in goals:
            due_date = date(target_year, target_month, 1)
            if due_date >= today:
                events.append({
                    "title": f"{g['name']} Allocation",
                    "amount": g["monthly_contribution"],
                    "type": "SIP",
                    "date": due_date.isoformat(),
                    "details": "Monthly Goal Contribution"
                })
                
        # C. Insurance Premiums
        for ins in insurance:
            if not ins.get("renewal_date"):
                continue
            try:
                ren_d = datetime.strptime(ins["renewal_date"], "%Y-%m-%d").date()
                freq = ins["frequency"].lower()
                is_due = False
                
                months_diff = (target_year - ren_d.year) * 12 + (target_month - ren_d.month)
                
                if freq == "monthly":
                    is_due = True
                elif freq == "quarterly" and months_diff >= 0 and months_diff % 3 == 0:
                    is_due = True
                elif freq == "semi-annually" and months_diff >= 0 and months_diff % 6 == 0:
                    is_due = True
                elif freq in ("annually", "yearly", "annual") and months_diff >= 0 and months_diff % 12 == 0:
                    is_due = True
                    
                if is_due:
                    due_day = min(ren_d.day, calendar.monthrange(target_year, target_month)[1])
                    due_date = date(target_year, target_month, due_day)
                    if due_date >= today:
                        events.append({
                            "title": f"{ins['company']} Premium",
                            "amount": ins["premium"],
                            "type": "Insurance",
                            "date": due_date.isoformat(),
                            "details": f"Policy: {ins['policy_number']}"
                        })
            except Exception as e:
                logger.warning(f"Error computing insurance calendar date: {e}")

    # D. Credit cards: once each, not every month (the balance was being repeated for all 12
    # months). What the last statement billed is due on the next due date; what's been spent
    # since is billed on the next statement date and due on the due date after that.
    def on_day_from(day, start):
        for add in range(3):
            y = start.year + (start.month - 1 + add) // 12
            m = (start.month - 1 + add) % 12 + 1
            d = date(y, m, min(day, calendar.monthrange(y, m)[1]))
            if d >= start:
                return d
        return start

    for cc in credit_cards:
        billed = min(cc["statement_balance"], cc["outstanding"])
        unbilled = max(cc["outstanding"] - billed, 0.0)
        if billed > 0:
            events.append({
                "title": f"{cc['name']}: bill due",
                "amount": billed,
                "type": "Credit Card",
                "date": on_day_from(cc["due_date"], today).isoformat(),
                "details": f"{cc['issuer']} · last statement",
            })
        if unbilled > 0:
            statement = on_day_from(cc["statement_date"], today)
            events.append({
                "title": f"{cc['name']}: next bill (estimate)",
                "amount": unbilled,
                "type": "Credit Card",
                "date": on_day_from(cc["due_date"], date.fromordinal(statement.toordinal() + 1)).isoformat(),
                "details": f"{cc['issuer']} · spent since the last statement, billed on {statement.strftime('%d %b')}",
            })

    try:
        horizon = date(today.year + 1, today.month, 1)
        events.extend(_tax_calendar_events(today, horizon))
    except Exception as e:
        logger.warning(f"[Calendar] Tax events unavailable: {e}")
    events.sort(key=lambda x: x["date"])
    return events

# --- Due-date reminders (logic in backend/reminders.py) ---
def _reminder_items(conn, include_done=False):
    from backend import reminders
    return reminders.due_reminders(conn, calendar_events(), include_done=include_done)

@app.get("/api/reminders")
def get_reminders(include_done: bool = False):
    from backend import reminders
    conn = get_db_connection()
    try:
        return {"items": _reminder_items(conn, include_done), "preferences": reminders.preferences()}
    finally:
        conn.close()

@app.post("/api/reminders/notify")
def take_reminder_notifications():
    # Polled by the desktop app (electron/main.js): the reminders to raise as system
    # notifications now. Each is returned once when it comes into range and once on its day.
    from backend import reminders
    conn = get_db_connection()
    try:
        reminders.prune_state(conn)
        return {"items": reminders.take_notifications(conn, _reminder_items(conn))}
    finally:
        conn.close()

class ReminderDoneRequest(BaseModel):
    key: str
    done: bool = True

@app.post("/api/reminders/done")
def mark_reminder_done(req: ReminderDoneRequest):
    from backend import reminders
    if not req.key or len(req.key) > 300 or req.key.count("|") < 2:
        raise HTTPException(status_code=400, detail="Invalid reminder")
    conn = get_db_connection()
    try:
        reminders.mark_done(conn, req.key, req.done)
        return {"status": "success"}
    finally:
        conn.close()

class ReminderPreferences(BaseModel):
    enabled: bool = True
    desktop_notifications: bool = True
    lead_days: Dict[str, int] = {}

@app.get("/api/settings/reminders")
def get_reminder_preferences():
    from backend import reminders
    return {**reminders.preferences(), "kinds": reminders.REMINDER_TYPES, "max_lead_days": reminders.MAX_LEAD_DAYS}

@app.post("/api/settings/reminders")
def post_reminder_preferences(req: ReminderPreferences):
    from backend import reminders
    try:
        return reminders.save_preferences(req.enabled, req.desktop_notifications, req.lead_days)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# --- Multi-Loan Payoff Optimizer Endpoint ---
class CompareCardsRequest(BaseModel):
    owned_liability_ids: List[int] = []
    library_variant_ids: List[int] = []
    weights: Optional[dict] = None
    assumed_annual_spend: float = 600000.0

def _parse_card_json_fields(row: dict) -> dict:
    d = dict(row)
    for key in ("category_rules_json", "milestone_rules_json", "redemption_partners_json"):
        target = key.replace("_json", "")
        try:
            d[target] = json.loads(d.get(key) or "[]")
        except Exception:
            d[target] = []
    return d

@app.post("/api/credit-cards/compare")
def compare_credit_cards(req: CompareCardsRequest):
    total_selected = len(req.owned_liability_ids) + len(req.library_variant_ids)
    if total_selected < 2 or total_selected > 5:
        raise HTTPException(status_code=400, detail="Select between 2 and 5 cards to compare.")

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        normalized = []
        if req.owned_liability_ids:
            placeholders = ", ".join("?" for _ in req.owned_liability_ids)
            cursor.execute(f"""
                SELECT l.id as liability_id, l.name, inst.name as lender_name, ccd.*
                FROM liabilities l
                JOIN credit_card_details ccd ON ccd.liability_id = l.id
                LEFT JOIN institutions inst ON l.lender_institution_id = inst.id
                WHERE l.id IN ({placeholders})
            """, req.owned_liability_ids)
            for row in cursor.fetchall():
                parsed = _parse_card_json_fields(dict(row))
                normalized.append(calc.normalize_card_for_comparison(parsed, "owned"))

        if req.library_variant_ids:
            placeholders = ", ".join("?" for _ in req.library_variant_ids)
            cursor.execute(f"SELECT * FROM card_variants WHERE id IN ({placeholders})", req.library_variant_ids)
            for row in cursor.fetchall():
                parsed = _parse_card_json_fields(dict(row))
                normalized.append(calc.normalize_card_for_comparison(parsed, "library"))

        if len(normalized) < 2:
            raise HTTPException(status_code=400, detail="Could not resolve at least 2 valid cards to compare.")

        return calc.compare_cards(normalized, req.weights, req.assumed_annual_spend)
    except HTTPException:
        raise
    finally:
        conn.close()

@app.get("/api/credit-cards/annual-review")
def get_annual_review(liability_id: Optional[int] = None):
    conn = get_db_connection()
    try:
        return generate_credit_card_annual_reviews(conn, liability_id)
    finally:
        conn.close()

class LoanOptimizerRequest(BaseModel):
    loans: list
    extra_monthly_budget: float
    prepayment_frequency: Optional[str] = "monthly"
    prepayment_amount: Optional[float] = 0.0
    prepayment_month: Optional[int] = 3
    prepayment_day: Optional[int] = 31

@app.post("/api/calculations/loan-optimizer")
def optimize_loans(req: LoanOptimizerRequest):
    try:
        baseline = calc.simulate_multi_loan_payoff(
            req.loans, 
            req.extra_monthly_budget, 
            "baseline",
            prepayment_frequency=req.prepayment_frequency,
            prepayment_amount=req.prepayment_amount,
            prepayment_month=req.prepayment_month,
            prepayment_day=req.prepayment_day
        )
        avalanche = calc.simulate_multi_loan_payoff(
            req.loans, 
            req.extra_monthly_budget, 
            "avalanche",
            prepayment_frequency=req.prepayment_frequency,
            prepayment_amount=req.prepayment_amount,
            prepayment_month=req.prepayment_month,
            prepayment_day=req.prepayment_day
        )
        snowball = calc.simulate_multi_loan_payoff(
            req.loans, 
            req.extra_monthly_budget, 
            "snowball",
            prepayment_frequency=req.prepayment_frequency,
            prepayment_amount=req.prepayment_amount,
            prepayment_month=req.prepayment_month,
            prepayment_day=req.prepayment_day
        )
        
        return {
            "baseline": baseline,
            "avalanche": avalanche,
            "snowball": snowball
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# Cash flow routes live in backend/routers/cash_flow.py.

if __name__ == "__main__":
    import uvicorn
    # init_db() runs in the lifespan, after the startup backup.
    uvicorn.run(app, host="127.0.0.1", port=8000)

