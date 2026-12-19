"""Monthly cash flow log and simulation routes."""
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.db import get_db_connection
from backend.decision_engine import get_rules, resolve_policy_value
from backend.formatting import inr

router = APIRouter()


class CashFlowSchema(BaseModel):
    id: Optional[int] = None
    month: str
    net_salary: float
    other_income: float
    household_expenses: float
    emi: float
    insurance_premium: float
    investments: float
    one_time_expenses: float
    notes: Optional[str] = ""


class CashFlowSimulationRequest(BaseModel):
    net_salary: float
    other_income: float
    household_expenses: float
    emi: float
    insurance_premium: float
    investments: float
    one_time_expenses: float

    # Adjustments
    salary_change_pct: Optional[float] = 0.0
    salary_change_abs: Optional[float] = 0.0
    one_time_bonus: Optional[float] = 0.0
    new_emi: Optional[float] = 0.0
    emi_reduction: Optional[float] = 0.0
    additional_investment: Optional[float] = 0.0
    expense_reduction_pct: Optional[float] = 0.0
    expense_reduction_abs: Optional[float] = 0.0


# --- Monthly Cash Flows Router ---
@router.get("/api/cash-flows")
def get_cash_flows():
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM monthly_cash_flows ORDER BY month DESC")
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.post("/api/cash-flows")
def save_cash_flow(cf: CashFlowSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM monthly_cash_flows WHERE month = ?", (cf.month,))
        existing = cursor.fetchone()
        
        if existing:
            cursor.execute("""
                UPDATE monthly_cash_flows
                SET net_salary = ?, other_income = ?, household_expenses = ?, emi = ?, 
                    insurance_premium = ?, investments = ?, one_time_expenses = ?, notes = ?
                WHERE id = ?
            """, (cf.net_salary, cf.other_income, cf.household_expenses, cf.emi, 
                  cf.insurance_premium, cf.investments, cf.one_time_expenses, cf.notes, existing["id"]))
        else:
            cursor.execute("""
                INSERT INTO monthly_cash_flows (month, net_salary, other_income, household_expenses, emi, 
                                                insurance_premium, investments, one_time_expenses, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (cf.month, cf.net_salary, cf.other_income, cf.household_expenses, cf.emi, 
                  cf.insurance_premium, cf.investments, cf.one_time_expenses, cf.notes))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.delete("/api/cash-flows/{cf_id}")
def delete_cash_flow(cf_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM monthly_cash_flows WHERE id = ?", (cf_id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.post("/api/calculations/cash-flow/simulate")
def simulate_cash_flow(req: CashFlowSimulationRequest):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        # Read the SAME configurable thresholds CashFlowPlanning.tsx's ratio
        # meters and decision_engine.py's Loan Prepayment check already use,
        # rather than this endpoint's own previously-hardcoded (and
        # inconsistent) 40%/20%/70% copies — see the comment on
        # windfall_prepayment_allocation_pct in db.py's default_rules.
        rules = get_rules(cursor)
        debt_burden_critical = resolve_policy_value(rules, "debt_burden_critical_threshold", 50.0)
        target_savings_rate = resolve_policy_value(rules, "target_savings_rate", 35.0)
        windfall_prepayment_pct = resolve_policy_value(rules, "windfall_prepayment_allocation_pct", 70.0)

        # 1. Current State Calculations
        curr_income = req.net_salary + req.other_income
        curr_expenses = req.household_expenses + req.one_time_expenses
        curr_surplus = curr_income - curr_expenses - req.emi - req.insurance_premium - req.investments
        # Savings rate: the share of income not spent. Money invested is saved, so it
        # counts (as the target_savings_rate rule's Knowledge article defines it);
        # EMIs and premiums are commitments, so they don't.
        curr_savings_rate = ((curr_surplus + req.investments) / curr_income * 100.0) if curr_income > 0 else 0.0
        curr_debt_ratio = (req.emi / curr_income * 100.0) if curr_income > 0 else 0.0
        curr_investment_rate = (req.investments / curr_income * 100.0) if curr_income > 0 else 0.0
        curr_expense_ratio = (req.household_expenses / curr_income * 100.0) if curr_income > 0 else 0.0
        
        # 2. Simulated State Calculations
        sim_salary = req.net_salary * (1 + req.salary_change_pct / 100.0) + req.salary_change_abs
        sim_income = sim_salary + req.other_income
        
        sim_expenses = (req.household_expenses * (1 - req.expense_reduction_pct / 100.0) - req.expense_reduction_abs) + req.one_time_expenses
        sim_emi = max(req.emi + req.new_emi - req.emi_reduction, 0.0)
        sim_investments = req.investments + req.additional_investment
        
        sim_surplus = sim_income - sim_expenses - sim_emi - req.insurance_premium - sim_investments
        
        sim_savings_rate = ((sim_surplus + sim_investments) / sim_income * 100.0) if sim_income > 0 else 0.0
        sim_debt_ratio = (sim_emi / sim_income * 100.0) if sim_income > 0 else 0.0
        sim_investment_rate = (sim_investments / sim_income * 100.0) if sim_income > 0 else 0.0
        sim_expense_ratio = (sim_expenses / sim_income * 100.0) if sim_income > 0 else 0.0
        
        # 3. Financial Impact Statement
        impact_parts = []
        surplus_diff = sim_surplus - curr_surplus
        if surplus_diff != 0:
            direction = "increases" if surplus_diff > 0 else "decreases"
            impact_parts.append(f"Money left over each month {direction} by {inr(abs(surplus_diff))} (from {inr(curr_surplus)} to {inr(sim_surplus)}).")
            
        sr_diff = sim_savings_rate - curr_savings_rate
        if sr_diff != 0:
            direction = "grows" if sr_diff > 0 else "drops"
            impact_parts.append(f"Savings rate {direction} by {abs(sr_diff):.1f}% (from {curr_savings_rate:.1f}% to {sim_savings_rate:.1f}%).")
            
        dr_diff = sim_debt_ratio - curr_debt_ratio
        if dr_diff != 0:
            direction = "increases" if dr_diff > 0 else "decreases"
            impact_parts.append(f"Debt burden ratio {direction} by {abs(dr_diff):.1f}% (from {curr_debt_ratio:.1f}% to {sim_debt_ratio:.1f}%).")
            
        if req.one_time_bonus > 0:
            impact_parts.append(f"A one-time bonus of {inr(req.one_time_bonus)} adds to what you can invest.")
            
        impact_summary = " ".join(impact_parts) if impact_parts else "No cash flow impact observed."
        
        # 4. Recommended Actions
        recommendations = []
        if sim_surplus > curr_surplus:
            extra = sim_surplus - curr_surplus
            recommendations.append(f"Put the extra {inr(extra)} a month towards your SIPs or prepaying a high-interest loan.")
        if sim_debt_ratio > debt_burden_critical:
            recommendations.append(f"Warning: Debt burden ratio exceeds {debt_burden_critical:.0f}%. Consider deferring new loans and focusing on debt prepayment.")
        elif sim_savings_rate < target_savings_rate:
            recommendations.append(f"Notice: Savings rate is below your {target_savings_rate:.0f}% target. Look for areas to reduce discretionary household spending.")
        else:
            recommendations.append("Your cash flow parameters are healthy. Consider mapping extra savings to long-term goals.")

        if req.one_time_bonus > 0:
            recommendations.append(f"We recommend allocating {windfall_prepayment_pct:.0f}% of the {inr(req.one_time_bonus)} bonus toward loan prepayments or long-term investments, keeping {100 - windfall_prepayment_pct:.0f}% for emergency liquidity or lifestyle expenses.")
            
        return {
            "current": {
                "income": curr_income,
                "expenses": curr_expenses,
                "emi": req.emi,
                "insurance": req.insurance_premium,
                "investments": req.investments,
                "surplus": curr_surplus,
                "savings_rate": round(curr_savings_rate, 2),
                "debt_ratio": round(curr_debt_ratio, 2),
                "investment_rate": round(curr_investment_rate, 2),
                "expense_ratio": round(curr_expense_ratio, 2)
            },
            "simulated": {
                "income": sim_income,
                "expenses": sim_expenses,
                "emi": sim_emi,
                "insurance": req.insurance_premium,
                "investments": sim_investments,
                "surplus": sim_surplus,
                "savings_rate": round(sim_savings_rate, 2),
                "debt_ratio": round(sim_debt_ratio, 2),
                "investment_rate": round(sim_investment_rate, 2),
                "expense_ratio": round(sim_expense_ratio, 2)
            },
            "impact_summary": impact_summary,
            "recommendations": recommendations
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

