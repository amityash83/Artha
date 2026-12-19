"""Taxation, Tax Planner, rule sets, scenarios, and tax profile routes."""
import json
import logging
import re
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

import backend.calculations as calc
import backend.tax.advance_tax as tax_advance_mod
import backend.tax.engine as tax_engine
import backend.tax.epf as tax_epf
import backend.tax.harvesting as tax_harvesting_mod
import backend.tax.nps as tax_nps
import backend.tax.payroll as tax_payroll
import backend.tax.payslip_pdf as tax_payslip_pdf_mod
import backend.tax.prefill as tax_prefill_mod
import backend.tax.rule_store as tax_store
import backend.tax.rules_loader as tax_rules
import backend.tax.scenario_store as tax_scenarios
import backend.tax.sensitivity as tax_sensitivity_mod
import backend.tax.waterfall as tax_waterfall
from backend.db import get_db_connection
from backend.risk import EQUITY_ORIENTED_FUND_TYPES, fund_type, metadata as risk_metadata

logger = logging.getLogger(__name__)
router = APIRouter()

# --- Taxation Router ---
# Decision-support estimate only, NOT tax advice. All tax math lives in backend/tax/
# (engine.py). Rule sets are either shipped read-only files (backend/tax/rules/*.json)
# or user-edited copies stored in tax_rule_sets (backend/tax/rule_store.py); no slab,
# limit or rate is read from financial_rules or hardcoded here.

def _tax_store_call(fn, *args, **kwargs):
    """Runs a rule/scenario store call on a fresh connection, mapping its errors to HTTP."""
    conn = get_db_connection()
    try:
        return fn(conn, *args, **kwargs)
    except tax_store.RuleStoreError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except tax_engine.TaxInputError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()

def _default_financial_year() -> str:
    return tax_rules.latest_financial_year(calc.get_current_financial_year())

class TaxComputeRequest(BaseModel):
    financial_year: Optional[str] = None
    rule_set_id: Optional[str] = None
    rule_set_version: Optional[int] = None
    # Shape is defined once, by backend/tax/engine.py's DEFAULT_INPUTS, and validated
    # by engine.normalize_inputs — not duplicated as a Pydantic schema here.
    inputs: dict = {}

def _compute_tax(conn, req: TaxComputeRequest) -> dict:
    fy = req.financial_year or (None if req.rule_set_id else _default_financial_year())
    rules, meta = tax_store.resolve(conn, fy, req.rule_set_id, req.rule_set_version)
    result = tax_engine.compute(req.inputs, rules, computed_at=datetime.now().isoformat(timespec="seconds"))
    result["rule_set"].update({"name": meta["name"], "source": meta["source"], "content_hash": meta["content_hash"]})
    return result

@router.post("/api/tax/compute")
def compute_tax(req: TaxComputeRequest):
    return _tax_store_call(_compute_tax, req)

def _resolve_for(conn, financial_year: Optional[str], rule_set_id: Optional[str], rule_set_version: Optional[int]):
    fy = financial_year or (None if rule_set_id else _default_financial_year())
    rules, meta = tax_store.resolve(conn, fy, rule_set_id, rule_set_version)
    return rules, meta

def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")

class TaxNpsScenariosRequest(TaxComputeRequest):
    levels_pct: Optional[List[float]] = None
    custom_pct: Optional[float] = None
    custom_monthly_amount: Optional[float] = None
    funding: str = "restructure"
    restructure_from: str = "special_allowance"
    salary_base_override: Optional[float] = None
    offered_pcts: Optional[List[float]] = None  # null = employer policy not confirmed
    regime: str = "best"

@router.post("/api/tax/nps-scenarios")
def tax_nps_scenarios(req: TaxNpsScenariosRequest):
    def run(conn):
        rules, meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        out = tax_nps.nps_scenarios(req.inputs, rules, req.levels_pct, req.custom_pct, req.custom_monthly_amount,
                                    req.funding, req.restructure_from, req.salary_base_override, req.offered_pcts,
                                    req.regime, _now_iso())
        out["rule_set"].update({"name": meta["name"], "source": meta["source"]})
        return out
    return _tax_store_call(run)

class TaxPayslipRequest(TaxComputeRequest):
    optimization: Optional[dict] = None  # {employer_nps_pct | employer_nps_monthly, funding, restructure_from, salary_base_override}
    regime_before: str = "best"
    regime_after: str = "best"
    actual_monthly_tds_before: Optional[float] = None
    actual_monthly_tds_after: Optional[float] = None
    month_index: Optional[int] = None  # month-by-month entry: show this month (0 = April) instead of the average month

@router.post("/api/tax/payslip")
def tax_payslip(req: TaxPayslipRequest):
    def run(conn):
        rules, meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        out = tax_payroll.payslip(req.inputs, rules, req.optimization, req.regime_before, req.regime_after,
                                  req.actual_monthly_tds_before, req.actual_monthly_tds_after, _now_iso(), req.month_index)
        out["rule_set"].update({"name": meta["name"], "source": meta["source"]})
        return out
    return _tax_store_call(run)

class TaxEpfSuggestionRequest(BaseModel):
    financial_year: str
    wages: List[float]  # EPF wages (basic + DA) for each month, April to March
    basis: str = "ceiling"  # "ceiling": statutory, wages capped at the dated ceiling; "full": on full wages

@router.post("/api/tax/epf-suggestion")
def tax_epf_suggestion(req: TaxEpfSuggestionRequest):
    try:
        return tax_epf.suggest_epf(req.financial_year, req.wages, req.basis)
    except tax_engine.TaxInputError as e:
        raise HTTPException(status_code=422, detail=str(e))

@router.get("/api/tax/prefill")
def tax_prefill(financial_year: Optional[str] = None, person_id: Optional[int] = None):
    """Proposed planner figures from Artha's own records; the UI applies only what the user ticks."""
    fy = financial_year or _default_financial_year()
    # The year's rules carry the cap on interest for home loans spent on repairs.
    return _tax_store_call(lambda conn: tax_prefill_mod.prefill(conn, fy, person_id, rules=_resolve_for(conn, fy, None, None)[0]))

class TaxAdvanceRequest(TaxComputeRequest):
    expected_tds: Optional[float] = None  # default: the tax on salary alone (what an employer deducts)
    regime: Optional[str] = None  # default: the profile's TDS regime, else the cheaper one

@router.post("/api/tax/advance-tax")
def tax_advance(req: TaxAdvanceRequest):
    def run(conn):
        rules, _meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        return tax_advance_mod.advance_tax_schedule(req.inputs, rules, expected_tds=req.expected_tds, regime=req.regime)
    return _tax_store_call(run)

@router.get("/api/tax/harvesting")
def tax_harvesting(person_id: int, financial_year: Optional[str] = None):
    """Gain- and loss-harvesting suggestions from this person's equity purchase lots (read-only)."""
    def run(conn):
        rules, _meta = _resolve_for(conn, financial_year, None, None)
        return tax_harvesting_mod.harvest_plan(conn, person_id, rules["financial_year"], rules)
    return _tax_store_call(run)

@router.post("/api/tax/break-even")
def tax_break_even(req: TaxComputeRequest):
    """How much more the old regime's deductions would need to be for it to cost no more
    than the new regime (bisection over full engine runs); the Planner's Ways to save."""
    def run(conn):
        rules, _meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        return tax_sensitivity_mod.old_regime_break_even(tax_engine.normalize_inputs(req.inputs), rules)
    return _tax_store_call(run)

def _fy_or_default(financial_year: Optional[str]) -> str:
    if financial_year and not re.fullmatch(r"\d{4}-\d{2}", financial_year):
        raise HTTPException(status_code=422, detail="financial_year must look like 2026-27")
    return financial_year or _default_financial_year()

@router.get("/api/tax/realised-gains")
def tax_realised_gains(person_id: int, financial_year: Optional[str] = None):
    """This person's sales in the year (the capital_gains_realizations log written when a
    Sell is recorded), newest first."""
    fy = _fy_or_default(financial_year)
    conn = get_db_connection()
    try:
        rows = conn.execute("""
            SELECT cgr.*, a.name AS asset_name FROM capital_gains_realizations cgr
            LEFT JOIN assets a ON cgr.asset_id = a.id
            WHERE cgr.owner_id = ? AND cgr.financial_year = ? ORDER BY cgr.sale_date DESC""", (person_id, fy)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

@router.get("/api/tax/unrealised-gains")
def tax_unrealised_gains(person_id: int):
    """Gains on this person's stocks, funds and property if all were sold today, by how
    they'd be taxed (111A / 112A / 112 / slab)."""
    conn = get_db_connection()
    try:
        notes: list = []
        gains = _estimate_capital_gains(conn.cursor(), person_id, notes)
        return {"gains": {k: round(v, 2) for k, v in gains.items()}, "total": round(sum(gains.values()), 2), "notes": notes}
    finally:
        conn.close()

PLANNER_SLOT_PATTERN = re.compile(r"^p(\d+)-(\d{4}-\d{2})$")

def _tax_calendar_events(today, horizon) -> list:
    """Advance-tax instalments and the return due date from each person's saved Tax Planner
    plans (tax_planner_drafts slots p<person>-<FY>), between today and the horizon."""
    events = []
    conn = get_db_connection()
    try:
        people = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM people")}
        for row in conn.execute("SELECT slot, content_json FROM tax_planner_drafts").fetchall():
            m = PLANNER_SLOT_PATTERN.match(row["slot"])
            if not m:
                continue
            person, fy = people.get(int(m.group(1)), "Household"), m.group(2)
            try:
                content = json.loads(row["content_json"])
                rules, _meta = tax_store.resolve(conn, fy, None, None)
                sched = tax_advance_mod.advance_tax_schedule(content.get("inputs") or {}, rules, today=today)
            except Exception as e:  # a plan that no longer computes shouldn't break the calendar
                logger.warning(f"[Calendar] Skipped tax plan {row['slot']}: {e}")
                continue
            for inst in sched.get("instalments", []):
                due = date.fromisoformat(inst["due_date"])
                if inst["status"] == "upcoming" and inst["still_to_pay"] > 0 and today <= due <= horizon:
                    events.append({
                        "title": f"Advance tax ({person}): {inst['cumulative_pct']}% of the year's tax by this date",
                        "amount": inst["still_to_pay"],
                        "type": "Tax",
                        "date": due.isoformat(),
                        "details": f"{person} · FY {fy}, {sched['regime']} regime · from the Tax Planner",
                    })
            filing = sched.get("return_due_date")
            if filing and today <= date.fromisoformat(filing) <= horizon:
                # When advance tax applies, the instalments above already carry the unpaid tax;
                # only below the threshold (or for exempt seniors) is it paid at filing.
                unpaid = max(sched.get("advance_tax_liability", 0.0) - sched.get("paid_total", 0.0), 0.0) if sched.get("available") else 0.0
                at_filing = 0.0 if sched.get("required") else unpaid
                events.append({
                    "title": f"Income tax return due ({person}, FY {fy})",
                    "amount": at_filing,
                    "type": "Tax",
                    "date": filing,
                    "details": (f"{person} · self-assessment tax to pay before filing" if at_filing
                                else f"{person} · tax not covered by TDS is in the advance-tax instalments" if sched.get("required")
                                else f"{person} · from the Tax Planner"),
                })
    finally:
        conn.close()
    return events

PAYSLIP_PDF_MAX_FILES = 24
PAYSLIP_PDF_MAX_BYTES = 10 * 1024 * 1024

@router.post("/api/tax/payslip-pdf")
async def tax_payslip_pdf(files: List[UploadFile] = File(...), password: Optional[str] = Form(None)):
    """Reads payslip PDFs in memory (never stored) into a pay month and label/amount lines;
    the planner maps them onto the month-by-month grid. One result per file, in order."""
    if len(files) > PAYSLIP_PDF_MAX_FILES:
        raise HTTPException(status_code=422, detail=f"Up to {PAYSLIP_PDF_MAX_FILES} PDFs at a time.")
    results = []
    for f in files:
        data = await f.read(PAYSLIP_PDF_MAX_BYTES + 1)
        entry = {"file": f.filename}
        if len(data) > PAYSLIP_PDF_MAX_BYTES:
            results.append({**entry, "error": "too_large", "message": "Larger than 10 MB; this doesn't look like a payslip."})
            continue
        try:
            results.append({**entry, **tax_payslip_pdf_mod.read_payslip(data, password or None)})
        except tax_payslip_pdf_mod.PayslipPdfError as e:
            results.append({**entry, "error": e.code, "message": str(e)})
    return {"results": results}

PLANNER_DRAFT_SLOT = re.compile(r"^[a-z0-9_-]{1,40}$")

@router.get("/api/tax/planner-draft/{slot}")
def get_tax_planner_draft(slot: str):
    if not PLANNER_DRAFT_SLOT.match(slot):
        raise HTTPException(status_code=422, detail="Invalid draft slot")
    def fetch(conn):
        row = conn.execute("SELECT content_json, updated_at FROM tax_planner_drafts WHERE slot = ?", (slot,)).fetchone()
        return {"slot": slot, "content": json.loads(row["content_json"]) if row else None,
                "updated_at": row["updated_at"] if row else None}
    return _tax_store_call(fetch)

@router.put("/api/tax/planner-draft/{slot}")
def put_tax_planner_draft(slot: str, content: dict):
    if not PLANNER_DRAFT_SLOT.match(slot):
        raise HTTPException(status_code=422, detail="Invalid draft slot")
    def save(conn):
        conn.execute("""INSERT INTO tax_planner_drafts (slot, content_json, updated_at) VALUES (?, ?, datetime('now'))
                        ON CONFLICT(slot) DO UPDATE SET content_json = excluded.content_json, updated_at = excluded.updated_at""",
                     (slot, json.dumps(content)))
        conn.commit()
        return {"slot": slot, "saved": True}
    return _tax_store_call(save)

@router.delete("/api/tax/planner-draft/{slot}")
def delete_tax_planner_draft(slot: str):
    if not PLANNER_DRAFT_SLOT.match(slot):
        raise HTTPException(status_code=422, detail="Invalid draft slot")
    def remove(conn):
        conn.execute("DELETE FROM tax_planner_drafts WHERE slot = ?", (slot,))
        conn.commit()
        return {"slot": slot, "deleted": True}
    return _tax_store_call(remove)

class TaxSensitivityRequest(TaxComputeRequest):
    bonus_month: int = 11  # month-by-month mode: where an extra bonus lands (0 = April ... 11 = March)

@router.post("/api/tax/sensitivity")
def tax_sensitivity(req: TaxSensitivityRequest):
    def run(conn):
        if not 0 <= req.bonus_month <= 11:
            raise tax_engine.TaxInputError("bonus_month must be 0 (April) to 11 (March)")
        rules, _meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        return tax_sensitivity_mod.sensitivity(req.inputs, rules, req.bonus_month)
    return _tax_store_call(run)

class TaxNpsTargetRequest(TaxComputeRequest):
    target_saving: float
    funding: str = "restructure"
    restructure_from: str = "special_allowance"
    regime: str = "best"
    salary_base_override: Optional[float] = None

@router.post("/api/tax/nps-target")
def tax_nps_target(req: TaxNpsTargetRequest):
    def run(conn):
        rules, _meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        return tax_sensitivity_mod.nps_for_target_saving(req.inputs, rules, req.target_saving, req.funding,
                                                         req.restructure_from, req.regime, req.salary_base_override)
    return _tax_store_call(run)

class TaxWaterfallRequest(TaxComputeRequest):
    regime: str = "new"

@router.post("/api/tax/waterfall")
def tax_waterfall_route(req: TaxWaterfallRequest):
    def run(conn):
        rules, _meta = _resolve_for(conn, req.financial_year, req.rule_set_id, req.rule_set_version)
        return tax_waterfall.tax_waterfall(req.inputs, rules, req.regime)
    return _tax_store_call(run)

@router.get("/api/tax/input-metadata")
def get_tax_input_metadata():
    return {**tax_rules.load_input_metadata(), "default_financial_year": _default_financial_year()}

@router.get("/api/tax/rule-sets")
def get_tax_rule_sets():
    return _tax_store_call(tax_store.list_rule_sets)

@router.get("/api/tax/rule-sets/{rule_set_id}")
def get_tax_rule_set(rule_set_id: str, version: Optional[int] = None):
    def fetch(conn):
        content, meta = tax_store.get_rule_set(conn, rule_set_id, version)
        return {"meta": meta, "content": content}
    return _tax_store_call(fetch)

@router.get("/api/tax/rule-sets/{rule_set_id}/versions")
def get_tax_rule_set_versions(rule_set_id: str):
    return _tax_store_call(tax_store.list_versions, rule_set_id)

@router.get("/api/tax/rule-sets/{rule_set_id}/diff")
def diff_tax_rule_set(rule_set_id: str, version: Optional[int] = None, against_id: Optional[str] = None,
                      against_version: Optional[int] = None):
    """Changes from `against` (default: this set's base for v1 or previous version) to this set."""
    def run(conn):
        content, meta = tax_store.get_rule_set(conn, rule_set_id, version)
        if against_id:
            base, base_meta = tax_store.get_rule_set(conn, against_id, against_version)
        elif meta["source"] == "user" and meta["version"] > 1:
            base, base_meta = tax_store.get_rule_set(conn, rule_set_id, meta["version"] - 1)
        elif meta["based_on_rule_set_id"]:
            base, base_meta = tax_store.get_rule_set(conn, meta["based_on_rule_set_id"], meta["based_on_version"])
        else:
            return {"against": None, "changes": []}
        return {"against": base_meta, "changes": tax_store.diff_rule_sets(base, content)}
    return _tax_store_call(run)

class TaxRuleSetCreateRequest(BaseModel):
    name: str
    based_on_rule_set_id: Optional[str] = None
    based_on_version: Optional[int] = None
    financial_year: Optional[str] = None
    content: Optional[dict] = None
    note: Optional[str] = None

@router.post("/api/tax/rule-sets")
def create_tax_rule_set(req: TaxRuleSetCreateRequest):
    return _tax_store_call(tax_store.create_rule_set, req.name, req.based_on_rule_set_id, req.based_on_version,
                           req.content, req.financial_year, req.note)

class TaxRuleSetUpdateRequest(BaseModel):
    content: dict
    name: Optional[str] = None
    note: Optional[str] = None

@router.put("/api/tax/rule-sets/{rule_set_id}")
def update_tax_rule_set(rule_set_id: str, req: TaxRuleSetUpdateRequest):
    return _tax_store_call(tax_store.update_rule_set, rule_set_id, req.content, req.note, req.name)

@router.post("/api/tax/rule-sets/{rule_set_id}/archive")
def archive_tax_rule_set(rule_set_id: str):
    return _tax_store_call(tax_store.set_status, rule_set_id, "archived")

@router.post("/api/tax/rule-sets/{rule_set_id}/restore")
def restore_tax_rule_set(rule_set_id: str):
    return _tax_store_call(tax_store.set_status, rule_set_id, "active")

@router.delete("/api/tax/rule-sets/{rule_set_id}")
def delete_tax_rule_set(rule_set_id: str):
    _tax_store_call(tax_store.delete_rule_set, rule_set_id)
    return {"status": "success"}

class TaxRuleSetSelectionRequest(BaseModel):
    rule_set_id: Optional[str] = None  # null = use the shipped rule set for the year

@router.put("/api/tax/rule-set-selection/{financial_year}")
def select_tax_rule_set(financial_year: str, req: TaxRuleSetSelectionRequest):
    _tax_store_call(tax_store.set_selection, financial_year, req.rule_set_id)
    return {"status": "success"}

class TaxScenarioRequest(BaseModel):
    name: str
    inputs: dict = {}
    financial_year: Optional[str] = None
    rule_set_id: Optional[str] = None
    rule_set_version: Optional[int] = None
    profile_id: Optional[int] = None
    notes: Optional[str] = None

@router.get("/api/tax/scenarios")
def get_tax_scenarios():
    return _tax_store_call(tax_scenarios.list_scenarios)

@router.get("/api/tax/scenarios/{scenario_id}")
def get_tax_scenario(scenario_id: int):
    return _tax_store_call(tax_scenarios.get, scenario_id)

@router.post("/api/tax/scenarios")
def save_tax_scenario(req: TaxScenarioRequest):
    fy = req.financial_year or (None if req.rule_set_id else _default_financial_year())
    return _tax_store_call(tax_scenarios.save, req.name, req.inputs, fy, req.rule_set_id,
                           req.rule_set_version, req.profile_id, req.notes)

@router.post("/api/tax/scenarios/{scenario_id}/recalculate")
def recalculate_tax_scenario(scenario_id: int):
    return _tax_store_call(tax_scenarios.recalculate, scenario_id)

@router.delete("/api/tax/scenarios/{scenario_id}")
def delete_tax_scenario(scenario_id: int):
    _tax_store_call(tax_scenarios.delete, scenario_id)
    return {"status": "success"}

class TaxProfileSchema(BaseModel):
    person_id: int
    financial_year: str
    regime: str = "New"
    age_band: str = "Below60"
    hra_rent_paid: float = 0.0
    hra_basic_salary: float = 0.0
    hra_received: float = 0.0
    is_metro_city: bool = False
    home_loan_interest_self_occupied: float = 0.0
    other_income_reported: float = 0.0
    tds_deducted: float = 0.0
    advance_tax_paid: float = 0.0
    notes: Optional[str] = None

@router.get("/api/tax-profiles")
def get_tax_profiles(person_id: Optional[int] = None, financial_year: Optional[str] = None):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        query = """
            SELECT tp.*, p.name as person_name
            FROM tax_profiles tp
            LEFT JOIN people p ON tp.person_id = p.id
            WHERE 1=1
        """
        params = []
        if person_id is not None:
            query += " AND tp.person_id = ?"
            params.append(person_id)
        if financial_year is not None:
            query += " AND tp.financial_year = ?"
            params.append(financial_year)
        query += " ORDER BY tp.financial_year DESC, p.name ASC"
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@router.post("/api/tax-profiles")
def create_tax_profile(profile: TaxProfileSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO tax_profiles
            (person_id, financial_year, regime, age_band, hra_rent_paid, hra_basic_salary, hra_received,
             is_metro_city, home_loan_interest_self_occupied, other_income_reported, tds_deducted,
             advance_tax_paid, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            profile.person_id, profile.financial_year, profile.regime, profile.age_band,
            profile.hra_rent_paid, profile.hra_basic_salary, profile.hra_received,
            int(profile.is_metro_city), profile.home_loan_interest_self_occupied,
            profile.other_income_reported, profile.tds_deducted, profile.advance_tax_paid, profile.notes
        ))
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@router.put("/api/tax-profiles/{id}")
def update_tax_profile(id: int, profile: TaxProfileSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE tax_profiles SET
                person_id = ?, financial_year = ?, regime = ?, age_band = ?, hra_rent_paid = ?,
                hra_basic_salary = ?, hra_received = ?, is_metro_city = ?,
                home_loan_interest_self_occupied = ?, other_income_reported = ?, tds_deducted = ?,
                advance_tax_paid = ?, notes = ?
            WHERE id = ?
        """, (
            profile.person_id, profile.financial_year, profile.regime, profile.age_band,
            profile.hra_rent_paid, profile.hra_basic_salary, profile.hra_received,
            int(profile.is_metro_city), profile.home_loan_interest_self_occupied,
            profile.other_income_reported, profile.tds_deducted, profile.advance_tax_paid, profile.notes, id
        ))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@router.delete("/api/tax-profiles/{id}")
def delete_tax_profile(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM tax_profiles WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

class TaxDeductionSchema(BaseModel):
    section: str
    label: str
    amount: float = 0.0
    notes: Optional[str] = None

@router.get("/api/tax-profiles/{id}/deductions")
def get_tax_deductions(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM tax_deductions WHERE tax_profile_id = ? ORDER BY section, id", (id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@router.post("/api/tax-profiles/{id}/deductions")
def create_tax_deduction(id: int, deduction: TaxDeductionSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO tax_deductions (tax_profile_id, section, label, amount, notes) VALUES (?, ?, ?, ?, ?)",
            (id, deduction.section, deduction.label, deduction.amount, deduction.notes)
        )
        conn.commit()
        return {"status": "success", "id": cursor.lastrowid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@router.put("/api/tax-deductions/{deduction_id}")
def update_tax_deduction(deduction_id: int, deduction: TaxDeductionSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "UPDATE tax_deductions SET section = ?, label = ?, amount = ?, notes = ? WHERE id = ?",
            (deduction.section, deduction.label, deduction.amount, deduction.notes, deduction_id)
        )
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@router.delete("/api/tax-deductions/{deduction_id}")
def delete_tax_deduction(deduction_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM tax_deductions WHERE id = ?", (deduction_id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

@router.get("/api/tax-profiles/{id}/capital-gains-realizations")
def get_capital_gains_realizations(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT person_id, financial_year FROM tax_profiles WHERE id = ?", (id,))
        profile = cursor.fetchone()
        if not profile:
            raise HTTPException(status_code=404, detail="Tax profile not found")
        cursor.execute("""
            SELECT cgr.*, a.name as asset_name
            FROM capital_gains_realizations cgr
            LEFT JOIN assets a ON cgr.asset_id = a.id
            WHERE cgr.owner_id = ? AND cgr.financial_year = ?
            ORDER BY cgr.sale_date DESC
        """, (profile["person_id"], profile["financial_year"]))
        return [dict(row) for row in cursor.fetchall()]
    except HTTPException:
        raise
    finally:
        conn.close()

# income.frequency is free text in the generic entity form; these are the values the
# rest of the app uses (see Dashboard.tsx's FREQ_MULTIPLIER).
INCOME_FREQUENCY_PER_YEAR = {"monthly": 12, "quarterly": 4, "half-yearly": 2, "yearly": 1, "annually": 1, "annual": 1}

def _estimate_capital_gains(cursor, person_id: int, notes: Optional[list] = None) -> dict:
    """
    Unrealized gains on this person's Stock/Mutual Fund/Property assets, treating
    current_value as a hypothetical sale price today (distinct from the realized
    capital_gains_realizations log). Equity -> 111A/112A, property LTCG -> 112,
    property STCG -> slab rates.
    """
    gains = {"stcg_111a": 0.0, "ltcg_112a": 0.0, "ltcg_112": 0.0, "stcg_slab": 0.0}
    today_str = date.today().strftime("%Y-%m-%d")
    cursor.execute("""
        SELECT a.id, a.name, a.current_value, a.cost_price, a.purchase_date, a.metadata_json, c.name as category_name
        FROM assets a JOIN categories c ON a.category_id = c.id
        WHERE a.owner_id = ? AND c.name IN ('Stock', 'Mutual Fund', 'Property')
    """, (person_id,))
    notes = notes if notes is not None else []
    for a in cursor.fetchall():
        if a["category_name"] == "Property":
            if not a["purchase_date"]:
                continue
            gain = max(float(a["current_value"] or 0.0) - float(a["cost_price"] or 0.0), 0.0)
            key = "ltcg_112" if calc.determine_gain_type(a["purchase_date"], today_str, "Property") == "LTCG" else "stcg_slab"
            gains[key] += gain
            continue
        cursor.execute("SELECT * FROM holding_lots WHERE asset_id = ? ORDER BY purchase_date", (a["id"],))
        lots = [dict(l) for l in cursor.fetchall()]
        total_qty = sum(l["quantity"] for l in lots)
        if not lots or total_qty <= 0:
            continue
        # No recorded cost (e.g. the auto-migrated 1-unit, ₹0 opening lot): the whole value
        # would read as profit, so leave it out and say so.
        if sum(l["quantity"] * l["price_per_unit"] for l in lots) <= 0:
            notes.append(f"{a['name']} is left out of unrealised gains: its purchase lots have no cost recorded. Add them under Assets.")
            continue
        cg = calc.calculate_capital_gains_for_lots(
            lots, total_qty, float(a["current_value"] or 0.0) / total_qty, today_str, a["category_name"])
        kind = fund_type(risk_metadata(a["metadata_json"])) if a["category_name"] == "Mutual Fund" else None
        if kind and kind not in EQUITY_ORIENTED_FUND_TYPES:
            # Debt, liquid and other funds bought after 1 April 2023 are taxed at slab
            # rates, short or long term (older units may still qualify for 112; not modelled).
            gains["stcg_slab"] += max(cg["stcg_amount"], 0.0) + max(cg["ltcg_amount"], 0.0)
            continue
        gains["stcg_111a"] += max(cg["stcg_amount"], 0.0)
        gains["ltcg_112a"] += max(cg["ltcg_amount"], 0.0)
    return gains

def _tax_profile_to_engine_inputs(cursor, profile: dict, rules: dict) -> tuple:
    """Maps a stored tax profile (+ household income rows + itemised deductions) onto engine inputs."""
    notes = []

    salary_total = 0.0
    other = {"rental_gross": 0.0, "dividends": 0.0, "interest": 0.0, "other": 0.0}
    cursor.execute("""
        SELECT i.amount, i.frequency, c.name as category_name
        FROM income i LEFT JOIN categories c ON i.category_id = c.id
        WHERE i.taxable = 1 AND (i.owner_id = ? OR i.owner_id IS NULL)
    """, (profile["person_id"],))
    for row in cursor.fetchall():
        freq = (row["frequency"] or "Monthly").strip().lower()
        per_year = INCOME_FREQUENCY_PER_YEAR.get(freq)
        if per_year is None:
            per_year = 1
            notes.append(f"Income frequency '{row['frequency']}' not recognised; treated as an annual amount.")
        annual = float(row["amount"] or 0.0) * per_year
        category = row["category_name"]
        if category in ("Salary", "Bonus"):
            salary_total += annual
        elif category == "Rental":
            other["rental_gross"] += annual
        elif category == "Dividend":
            other["dividends"] += annual
        elif category == "Interest":
            other["interest"] += annual
        else:
            other["other"] += annual
    other["other"] += float(profile.get("other_income_reported") or 0.0)
    notes.append("Income is this person's taxable income entries (Income & Expenses).")

    basic = min(float(profile.get("hra_basic_salary") or 0.0), salary_total)
    hra = min(float(profile.get("hra_received") or 0.0), salary_total - basic)
    if float(profile.get("hra_basic_salary") or 0.0) + float(profile.get("hra_received") or 0.0) > salary_total + 0.5:
        notes.append("Basic + HRA entered on the profile exceed salary income from income rows; capped to salary income.")

    cursor.execute("SELECT section, COALESCE(SUM(amount), 0.0) as total FROM tax_deductions WHERE tax_profile_id = ? GROUP BY section", (profile["id"],))
    sections = {row["section"]: float(row["total"]) for row in cursor.fetchall()}

    # 80D entries aren't split between self/family and parents on the profile: fill
    # self/family up to its cap first, the remainder counts as non-senior parents.
    old_80d = rules["regimes"]["old"]["deductions"]["value"]["80D"]
    bands = rules["age_bands"]["value"]
    representative_age = {"Below60": bands["senior_from_age"] - 1, "60to80": bands["senior_from_age"],
                          "Above80": bands["super_senior_from_age"]}[profile.get("age_band") or "Below60"]
    self_cap = old_80d["self_family_senior"] if representative_age >= bands["senior_from_age"] else old_80d["self_family"]
    total_80d = sections.get("80D", 0.0)
    if total_80d > self_cap:
        notes.append("80D entries are not split by insured person; the amount above the self/family cap is treated as non-senior parents' premium.")

    savings_interest = min(sections.get("80TTA", 0.0), other["interest"])
    annual_rent = float(profile.get("hra_rent_paid") or 0.0)

    inputs = {
        "profile": {"age": representative_age, "metro": bool(profile.get("is_metro_city")),
                    "selected_regime": (profile.get("regime") or "").lower() or None},
        "salary": {"basic": basic, "hra": hra, "other_taxable_allowances": salary_total - basic - hra},
        "hra": {"rent_paid_monthly": annual_rent / 12.0, "months_rented": 12},
        "other_income": {"rental_gross": other["rental_gross"], "dividends": other["dividends"],
                         "interest_savings": savings_interest, "interest_deposits": other["interest"] - savings_interest,
                         "other": other["other"]},
        "capital_gains": _estimate_capital_gains(cursor, profile["person_id"], notes),
        "deductions": {
            "80C": {"other": sections.get("80C", 0.0)},
            "employee_nps": sections.get("80CCD1B", 0.0),
            "80D_self_family": min(total_80d, self_cap),
            "80D_parents": max(total_80d - self_cap, 0.0),
            "home_loan_interest_self_occupied": float(profile.get("home_loan_interest_self_occupied") or 0.0) + sections.get("24B", 0.0),
            "80E": sections.get("80E", 0.0),
            "80G_eligible": sections.get("80G", 0.0),
            "other_old": sections.get("Other", 0.0),
        },
        "prepaid": {"tds": float(profile.get("tds_deducted") or 0.0), "advance_tax": float(profile.get("advance_tax_paid") or 0.0)},
    }
    return inputs, notes

@router.get("/api/tax-profiles/{id}/estimate")
def get_tax_estimate(id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM tax_profiles WHERE id = ?", (id,))
        profile = cursor.fetchone()
        if not profile:
            raise HTTPException(status_code=404, detail="Tax profile not found")
        profile = dict(profile)
        rules, rule_meta = tax_store.resolve(conn, profile["financial_year"])
        inputs, notes = _tax_profile_to_engine_inputs(cursor, profile, rules)
        computed_at = datetime.now().isoformat(timespec="seconds")

        # Unrealized capital gains are a "what if I sold today" figure, so the regime
        # comparison excludes them; their incremental tax (including any surcharge
        # interplay) is reported separately and added to the estimated total.
        with_gains = tax_engine.compute(inputs, rules, computed_at)
        without_gains = tax_engine.compute({**inputs, "capital_gains": {}}, rules, computed_at)
        for computed in (with_gains, without_gains):
            computed["rule_set"].update({"name": rule_meta["name"], "source": rule_meta["source"],
                                         "content_hash": rule_meta["content_hash"]})
        old, new = without_gains["regimes"]["old"], without_gains["regimes"]["new"]
        recommended = without_gains["comparison"]["best_regime"]
        cg_tax = with_gains["regimes"][recommended]["total_tax"] - without_gains["regimes"][recommended]["total_tax"]
        cg = inputs["capital_gains"]
        recommended_total = without_gains["regimes"][recommended]["total_tax"] + cg_tax
        prepaid = old["prepaid_taxes"]

        def regime_summary(r: dict) -> dict:
            return {"gross_tax": r["tax_before_rebate"], "rebate_87a": r["rebate"], "surcharge": r["surcharge"],
                    "cess": r["cess"], "total_tax": r["total_tax"]}

        warnings = without_gains["warnings"] + [
            {"code": "profile_mapping", "severity": "info", "regime": None, "message": n} for n in notes]
        return {
            "financial_year": profile["financial_year"],
            "rule_set": without_gains["rule_set"],
            "gross_income": old["gross_total_income"],
            "standard_deduction": old["standard_deduction"],
            "standard_deduction_new": new["standard_deduction"],
            "total_80c_deductions": old["deductions"].get("80C", 0.0),
            "total_80d_deductions": old["deductions"].get("80D", 0.0),
            "other_deductions": round(old["deductions_total"] - old["deductions"].get("80C", 0.0) - old["deductions"].get("80D", 0.0), 2),
            "hra_exemption": old["hra"]["exemption"] if old["hra"] else 0.0,
            "taxable_income_old": old["total_income"],
            "taxable_income_new": new["total_income"],
            "capital_gains": {"stcg": round(cg["stcg_111a"] + cg["stcg_slab"], 2),
                              "ltcg": round(cg["ltcg_112a"] + cg["ltcg_112"], 2), "tax": round(cg_tax, 2)},
            "old_regime": regime_summary(old),
            "new_regime": regime_summary(new),
            "recommended_regime": recommended.capitalize(),
            "savings_with_recommended": abs(without_gains["comparison"]["savings_old_minus_new"]),
            "estimated_total_tax": round(recommended_total, 2),
            "prepaid_taxes": prepaid,
            "estimated_refund_or_due": round(prepaid - recommended_total, 2),
            "warnings": warnings,
            "computation": without_gains,
            "disclaimer": f"Estimate only, computed under rule set {rules['rule_set_id']} v{rules['version']}. Not tax advice — verify against the current Act and Finance Act before filing.",
        }
    except tax_store.RuleStoreError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except tax_engine.TaxInputError as e:
        raise HTTPException(status_code=422, detail=f"Could not map tax profile to engine inputs: {e}")
    except HTTPException:
        raise
    finally:
        conn.close()

