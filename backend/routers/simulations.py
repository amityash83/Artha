"""What-if simulation, debt payoff, and net-worth forecast routes."""
import math
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import backend.calculations as calc
from backend.db import get_db_connection
from backend.formatting import inr

router = APIRouter()


class SimulationRequestSchema(BaseModel):
    scenario_type: str  # close_loan, delay_goal, increase_sip, salary_change, receive_bonus, roi_reduction, brother_property
    params: dict  # parameters specific to the scenario


class DebtPayoffRequest(BaseModel):
    extra_monthly: float = 0.0
    strategy: str = "avalanche"
    prepayment_frequency: str = "monthly"
    prepayment_amount: float = 0.0
    prepayment_month: int = 3


class NetWorthForecastRequest(BaseModel):
    horizon_years: int = 10
    expected_return: float = 12.0
    monthly_savings: float = 20000.0
    inflation_rate: float = 6.0


# --- Simulations Engine ---
@router.post("/api/simulations/run")
def run_simulation(req: SimulationRequestSchema):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        # Load current state
        cursor.execute("""
            SELECT COALESCE(SUM(
                (SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id) -
                (SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t WHERE t.source_ref_type = 'Account' AND t.source_ref_id = a.id)
            ), 0.0) AS total_liquid
            FROM accounts a
        """)
        total_liquid = cursor.fetchone()["total_liquid"]
        
        cursor.execute("SELECT id, name, interest_rate as roi, emi, outstanding FROM liabilities")
        loans = [dict(row) for row in cursor.fetchall()]
        
        cursor.execute("""
            SELECT current_value FROM assets 
            WHERE category_id != (SELECT id FROM categories WHERE name = 'Property')
        """)
        total_investments = sum(row["current_value"] for row in cursor.fetchall())
        
        cursor.execute("""
            SELECT current_value FROM assets 
            WHERE category_id = (SELECT id FROM categories WHERE name = 'Property')
        """)
        total_properties = sum(row["current_value"] for row in cursor.fetchall())
        
        # See /api/init's goals query for why the alias is not named current_amount.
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
        goals = []
        for row in cursor.fetchall():
            d = dict(row)
            d["current_amount"] = d.pop("derived_current_amount")
            goals.append(d)

        total_assets = total_liquid + total_investments + total_properties
        total_debt = sum(l["outstanding"] for l in loans)
        current_net_worth = total_assets - total_debt
        current_monthly_emi = sum(l["emi"] for l in loans)
        
        # Calculate current debt free date (max tenure of active loans)
        # Debt-free date: loans with an EMI. Cards and other debts without one have no
        # schedule, and would otherwise read as never paid off.
        current_tenures = [calc.calculate_remaining_tenure(l["outstanding"], l["roi"], l["emi"]) for l in loans if l["outstanding"] > 0 and (l["emi"] or 0) > 0]
        max_tenure_current = max(current_tenures) if current_tenures else 0.0
        
        # Cloned simulated variables
        sim_liquid = total_liquid
        sim_investments = total_investments
        sim_properties = total_properties
        sim_loans = [dict(l) for l in loans]
        sim_goals = [dict(g) for g in goals]
        sim_salary_surplus = 0.0
        
        recommendation = ""
        
        # Apply Scenario
        s_type = req.scenario_type
        params = req.params
        
        if s_type == "close_loan":
            loan_id = params.get("loan_id")
            # Find the loan
            loan = next((l for l in sim_loans if l["id"] == loan_id), None)
            if loan and loan["outstanding"] > 0:
                outstanding_cost, old_emi = loan["outstanding"], loan["emi"]
                # Work out what closing saves before zeroing the loan (it used to zero the
                # EMI first, so both figures always read ₹0).
                interest_saved = calc.calculate_remaining_interest(outstanding_cost, loan["roi"], old_emi) if old_emi > 0 else 0.0
                sim_liquid -= outstanding_cost
                loan["outstanding"] = 0.0
                loan["emi"] = 0.0
                recommendation = (f"Closing {loan['name']} now ({inr(outstanding_cost)}) saves about {inr(interest_saved)} of future interest "
                                  f"and frees {inr(old_emi)} a month.")
                
        elif s_type == "delay_goal":
            goal_id = params.get("goal_id")
            delay_months = params.get("delay_months", 12)
            goal = next((g for g in sim_goals if g["id"] == goal_id), None)
            if goal:
                # Simulating delay reduces required monthly contribution to reach target
                gap = max(goal["target_amount"] - goal["current_amount"], 0.0)
                old_contribution = goal["monthly_contribution"]
                current_rem_months = gap / old_contribution if old_contribution > 0 else 12.0
                new_rem_months = current_rem_months + delay_months
                new_contribution = gap / new_rem_months if new_rem_months > 0 else 0.0
                goal["monthly_contribution"] = new_contribution
                recommendation = (f"Delaying '{goal['name']}' by {delay_months} months lowers what it needs each month to "
                                  f"{inr(new_contribution)}, {inr(max(old_contribution - new_contribution, 0.0))} less than now.")
                
        elif s_type == "increase_sip":
            increment = params.get("increment_amount", 5000.0)
            sim_investments += (increment * 12.0) # simulation over 1 year
            recommendation = f"Increasing your SIP by {inr(increment)}/month yields a portfolio size increase of {inr(increment*12)} in 1 year (excluding compounding returns)."
            
        elif s_type == "salary_change":
            change = params.get("change_amount", 10000.0)
            sim_liquid += (change * 12.0)
            surplus_msg = "surplus" if change >= 0 else "deficit"
            recommendation = f"A salary change of {inr(change)}/month creates a yearly {surplus_msg} of {inr(change*12)} that can be used for prepayments."
            
        elif s_type == "receive_bonus":
            bonus = params.get("bonus_amount", 100000.0)
            allocation_target = params.get("allocation_target", "liquid") # liquid, prepay, invest
            
            if allocation_target == "liquid":
                sim_liquid += bonus
                recommendation = f"Receiving {inr(bonus)} as bonus increases your cash liquidity instantly."
            elif allocation_target == "prepay":
                # Prepay highest interest loan
                active_loans = [l for l in sim_loans if l["outstanding"] > 0]
                if active_loans:
                    active_loans.sort(key=lambda x: x["roi"], reverse=True)
                    target_loan = active_loans[0]
                    prepay_amt = min(bonus, target_loan["outstanding"])
                    interest_saved = calc.calculate_interest_saved_after_prepayment(target_loan["outstanding"], target_loan["roi"], target_loan["emi"], prepay_amt)
                    target_loan["outstanding"] -= prepay_amt
                    recommendation = f"Allocating your bonus of {inr(bonus)} to prepay {target_loan['name']} saves {inr(interest_saved)} in remaining interest."
                else:
                    sim_liquid += bonus
                    recommendation = "No active loans to prepay. Bonus added to liquidity."
            elif allocation_target == "invest":
                sim_investments += bonus
                recommendation = f"Investing your bonus of {inr(bonus)} increases compound growth capital."
                
        elif s_type == "roi_reduction":
            loan_id = params.get("loan_id")
            new_roi = params.get("new_roi", 7.0)
            loan = next((l for l in sim_loans if l["id"] == loan_id), None)
            if loan and loan["outstanding"] > 0:
                old_interest = calc.calculate_remaining_interest(loan["outstanding"], loan["roi"], loan["emi"])
                new_interest = calc.calculate_remaining_interest(loan["outstanding"], new_roi, loan["emi"])
                saved = old_interest - new_interest
                loan["roi"] = new_roi
                recommendation = f"Refinancing {loan['name']} to {new_roi}% ROI saves {inr(saved)} in interest."

        elif s_type in ["brother_property", "large_purchase"]:
            purchase_name = params.get("purchase_name", "Family Property")
            cost = float(params.get("property_cost") or params.get("cost") or 1500000.0)
            funding_source = params.get("funding_source", "liquid") # liquid, loan
            
            if funding_source == "liquid":
                sim_liquid -= cost
                recommendation = f"Funding your '{purchase_name}' of {inr(cost)} directly reduces liquidity, lowering net worth by the same amount."
            else:
                roi = float(params.get("roi") or 8.5)
                tenure_months = int(params.get("tenure_months") or 120)
                calculated_emi = calc.calculate_monthly_emi(cost, roi, tenure_months)
                
                # Add a simulated loan
                sim_loans.append({
                    "id": -99,
                    "name": f"Simulated {purchase_name} Loan",
                    "lender": "Bank",
                    "outstanding": cost,
                    "roi": roi,
                    "emi": calculated_emi,
                    "tenure": tenure_months
                })
                recommendation = f"Taking a loan of {inr(cost)} at {roi}% ROI to fund '{purchase_name}' increases debt by {inr(cost)} and adds a monthly EMI commitment of {inr(calculated_emi)} for {tenure_months} months."

        # Recalculate simulated outcomes
        sim_assets = sim_liquid + sim_investments + sim_properties
        sim_debt = sum(l["outstanding"] for l in sim_loans)
        sim_net_worth = sim_assets - sim_debt
        sim_monthly_emi = sum(l["emi"] for l in sim_loans)
        
        sim_tenures = [calc.calculate_remaining_tenure(l["outstanding"], l["roi"], l["emi"]) for l in sim_loans if l["outstanding"] > 0 and (l["emi"] or 0) > 0]
        if sim_liquid < 0 <= total_liquid:
            recommendation += f" You'd need {inr(-sim_liquid)} more cash than your accounts hold."
        max_tenure_sim = max(sim_tenures) if sim_tenures else 0.0
        
        # Handle JSON compliance for infinite tenures
        current_tenure_val = -1.0 if math.isinf(max_tenure_current) else round(max_tenure_current, 1)
        simulated_tenure_val = -1.0 if math.isinf(max_tenure_sim) else round(max_tenure_sim, 1)
        
        if math.isinf(max_tenure_sim) or math.isinf(max_tenure_current):
            diff_tenure_val = -1.0
        else:
            diff_tenure_val = round(max_tenure_sim - max_tenure_current, 1)
        
        return {
            "current": {
                "net_worth": current_net_worth,
                "total_debt": total_debt,
                "liquid_funds": total_liquid,
                "monthly_emi": current_monthly_emi,
                "remaining_tenure_months": current_tenure_val
            },
            "simulated": {
                "net_worth": sim_net_worth,
                "total_debt": sim_debt,
                "liquid_funds": sim_liquid,
                "monthly_emi": sim_monthly_emi,
                "remaining_tenure_months": simulated_tenure_val
            },
            "difference": {
                "net_worth": sim_net_worth - current_net_worth,
                "total_debt": sim_debt - total_debt,
                "liquid_funds": sim_liquid - total_liquid,
                "monthly_emi": sim_monthly_emi - current_monthly_emi,
                "tenure_months": diff_tenure_val
            },
            "recommendation": recommendation
        }
    finally:
        conn.close()

@router.post("/api/simulations/debt_payoff")
def run_debt_payoff_simulation(req: DebtPayoffRequest):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT name, outstanding, interest_rate as roi, emi FROM liabilities WHERE outstanding > 0")
        rows = cursor.fetchall()
        
        loans_list = [
            {
                "name": row["name"],
                "outstanding": float(row["outstanding"]),
                "roi": float(row["roi"]),
                "emi": float(row["emi"])
            }
            for row in rows
        ]
        
        if not loans_list:
            return {
                "baseline": {"total_interest": 0.0, "months": 0, "schedule": []},
                "optimized": {"total_interest": 0.0, "months": 0, "schedule": []}
            }
            
        baseline = calc.simulate_multi_loan_payoff(
            loans_list=json.loads(json.dumps(loans_list)),
            extra_monthly=0.0,
            strategy="baseline",
            prepayment_frequency="none",
            prepayment_amount=0.0
        )
        
        optimized = calc.simulate_multi_loan_payoff(
            loans_list=json.loads(json.dumps(loans_list)),
            extra_monthly=req.extra_monthly,
            strategy=req.strategy,
            prepayment_frequency=req.prepayment_frequency,
            prepayment_amount=req.prepayment_amount,
            prepayment_month=req.prepayment_month
        )
        
        return {
            "baseline": baseline,
            "optimized": optimized
        }
    finally:
        conn.close()

@router.post("/api/simulations/net_worth_forecast")
def run_net_worth_forecast(req: NetWorthForecastRequest):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT COALESCE(SUM(
                (SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id) -
                (SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t WHERE t.source_ref_type = 'Account' AND t.source_ref_id = a.id)
            ), 0.0) AS total_liquid
            FROM accounts a
        """)
        liquid = cursor.fetchone()["total_liquid"]
        cursor.execute("SELECT current_value FROM assets")
        assets_val = sum(row["current_value"] for row in cursor.fetchall())
        initial_assets = liquid + assets_val
        
        cursor.execute("SELECT name, outstanding, interest_rate, emi FROM liabilities WHERE outstanding > 0")
        liabs_raw = cursor.fetchall()
        liabilities = [dict(row) for row in liabs_raw]
        initial_debt = sum(l["outstanding"] for l in liabilities)
        
        sim_loans = [
            {
                "outstanding": float(l["outstanding"]),
                "roi": float(l["interest_rate"]),
                "emi": float(l["emi"])
            }
            for l in liabilities
        ]
        
        schedule = []
        current_assets = initial_assets
        annual_savings = req.monthly_savings * 12.0
        
        schedule.append({
            "year": 0,
            "assets": round(current_assets, 2),
            "debt": round(initial_debt, 2),
            "net_worth_nominal": round(current_assets - initial_debt, 2),
            "net_worth_real": round(current_assets - initial_debt, 2)
        })
        
        for y in range(1, req.horizon_years + 1):
            current_assets = current_assets * (1.0 + req.expected_return / 100.0) + annual_savings * ((1.0 + req.inflation_rate / 100.0) ** (y - 1))
            
            for _ in range(12):
                for loan in sim_loans:
                    if loan["outstanding"] > 0:
                        interest = loan["outstanding"] * (loan["roi"] / 100.0) / 12.0
                        payment = min(loan["emi"], loan["outstanding"] + interest)
                        principal = payment - interest
                        loan["outstanding"] = max(loan["outstanding"] - principal, 0.0)
                        
            current_debt = sum(l["outstanding"] for l in sim_loans)
            nominal_nw = current_assets - current_debt
            inflation_factor = (1.0 + req.inflation_rate / 100.0) ** y
            real_nw = nominal_nw / inflation_factor
            
            schedule.append({
                "year": y,
                "assets": round(current_assets, 2),
                "debt": round(current_debt, 2),
                "net_worth_nominal": round(nominal_nw, 2),
                "net_worth_real": round(real_nw, 2)
            })
            
        return {
            "schedule": schedule,
            "final_net_worth_nominal": round(schedule[-1]["net_worth_nominal"], 2),
            "final_net_worth_real": round(schedule[-1]["net_worth_real"], 2),
            "initial_net_worth": round(initial_assets - initial_debt, 2)
        }
    finally:
        conn.close()

