from datetime import datetime, date

def get_rules(cursor):
    cursor.execute("SELECT rule_key, value, is_enabled FROM financial_rules")
    return {row["rule_key"]: {"value": row["value"], "enabled": bool(row["is_enabled"])} for row in cursor.fetchall()}

def generate_recommendations(conn) -> list:
    cursor = conn.cursor()
    
    # 1. Fetch rules
    rules = get_rules(cursor)
    min_emergency_target = rules.get("min_emergency_fund", {}).get("value", 1500000.0) if rules.get("min_emergency_fund", {}).get("enabled", True) else 1500000.0
    ins_reserve_target = rules.get("insurance_reserve_target", {}).get("value", 300000.0) if rules.get("insurance_reserve_target", {}).get("enabled", True) else 300000.0
    debt_free_liquidity_target = rules.get("debt_free_liquidity_target", {}).get("value", 3000000.0) if rules.get("debt_free_liquidity_target", {}).get("enabled", True) else 3000000.0
    
    high_roi_threshold = rules.get("high_interest_roi_threshold", {}).get("value", 7.5) if rules.get("high_interest_roi_threshold", {}).get("enabled", True) else 7.5
    prepay_min_buffer = rules.get("prepayment_min_liquid_buffer", {}).get("value", 50000.0) if rules.get("prepayment_min_liquid_buffer", {}).get("enabled", True) else 50000.0
    ins_renewal_alert_days = rules.get("insurance_renewal_alert_days", {}).get("value", 30.0) if rules.get("insurance_renewal_alert_days", {}).get("enabled", True) else 30.0
    prepay_allocation_pct = rules.get("prepayment_allocation_pct", {}).get("value", 50.0) if rules.get("prepayment_allocation_pct", {}).get("enabled", True) else 50.0
    
    # 2. Fetch Accounts (liquid funds)
    cursor.execute("""
        SELECT 
            name,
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
    accounts = cursor.fetchall()
    total_liquid = sum(row["current_balance"] for row in accounts)
    
    # 3. Fetch Liabilities (Loans)
    cursor.execute("""
        SELECT l.id, l.name, inst.name as lender, l.outstanding, l.interest_rate as roi, l.emi 
        FROM liabilities l 
        LEFT JOIN institutions inst ON l.lender_institution_id = inst.id
    """)
    loans = cursor.fetchall()
    total_loans_outstanding = sum(row["outstanding"] for row in loans)
    
    # 4. Fetch Goals — current_amount derived from linked holdings when any exist
    # (matching /api/init), else the manually-entered stored value. category_name
    # (joined from goals.category_id) is how the checks below identify a goal's
    # purpose — see the Check 1/2/5 comments for why this replaced matching on
    # the user's free-text name.
    cursor.execute("""
        SELECT
            g.name, g.target_amount,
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
            END AS current_amount,
            g.monthly_contribution, g.target_date as expected_completion, g.priority,
            cat.name as category_name
        FROM goals g
        LEFT JOIN categories cat ON g.category_id = cat.id
    """)
    goals = cursor.fetchall()
    
    recs = []
    
    # Check 1: General Liquidity / Emergency Fund Rule
    # Matches by category_name (goals.category_id -> the seeded "Emergency
    # Fund" Goal category), not by substring-searching the goal's free-text
    # name — a user renaming their goal no longer silently drops out of this
    # check. See db.py's goals.category_id migration/backfill for how
    # existing installs' already-named goals get this category assigned.
    emergency_goal = next((g for g in goals if g["category_name"] == "Emergency Fund"), None)
    if emergency_goal:
        curr_emergency = emergency_goal["current_amount"]
        targ_emergency = emergency_goal["target_amount"]
    else:
        curr_emergency = total_liquid  # fallback if goal not set
        targ_emergency = min_emergency_target
        
    if curr_emergency < min_emergency_target:
        gap = min_emergency_target - curr_emergency
        recs.append({
            "category": "Emergency Fund",
            "title": "Emergency Fund Deficit",
            "message": f"Emergency Fund is below rule limit of ₹{min_emergency_target:,.0f} by ₹{gap:,.0f}. Stop equity investing and redirect savings here.",
            "status": "danger",
            "action_type": "save",
            "suggested_amount": gap,
            "rule_key": "min_emergency_fund"
        })
    elif curr_emergency < targ_emergency:
        gap = targ_emergency - curr_emergency
        recs.append({
            "category": "Emergency Fund",
            "title": "Emergency Fund Building",
            "message": f"Emergency Fund is currently ₹{curr_emergency:,.0f}. You are ₹{gap:,.0f} away from your target of ₹{targ_emergency:,.0f}.",
            "status": "warning",
            "action_type": "save",
            "suggested_amount": gap,
            "rule_key": "min_emergency_fund"
        })
    else:
        recs.append({
            "category": "Emergency Fund",
            "title": "Emergency Fund Healthy",
            "message": f"Emergency Fund is fully funded at ₹{curr_emergency:,.0f}.",
            "status": "success",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": "min_emergency_fund"
        })

    # Check 2: Insurance Reserve Rule (matches by category_name, see Check 1)
    ins_goal = next((g for g in goals if g["category_name"] == "Insurance Reserve"), None)
    if ins_goal:
        curr_ins = ins_goal["current_amount"]
        targ_ins = ins_goal["target_amount"]
    else:
        curr_ins = 0.0
        targ_ins = ins_reserve_target
        
    if curr_ins < ins_reserve_target:
        gap = ins_reserve_target - curr_ins
        recs.append({
            "category": "Insurance",
            "title": "Insurance Reserve Low",
            "message": f"Insurance reserve is at ₹{curr_ins:,.0f}, below your rule target of ₹{ins_reserve_target:,.0f}. Top up by ₹{gap:,.0f}.",
            "status": "danger",
            "action_type": "save",
            "suggested_amount": gap,
            "rule_key": "insurance_reserve_target"
        })
    else:
        recs.append({
            "category": "Insurance",
            "title": "Insurance Reserve Safe",
            "message": "Insurance reserve matches or exceeds target rules.",
            "status": "success",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": "insurance_reserve_target"
        })

    # Check 3: Loan Prepayment Recommendations
    high_interest_loans = [l for l in loans if l["roi"] >= high_roi_threshold and l["outstanding"] > 0]
    if high_interest_loans:
        for loan in high_interest_loans:
            free_liquid = total_liquid - min_emergency_target
            if free_liquid > prepay_min_buffer:
                prepay_val = min(free_liquid * (prepay_allocation_pct / 100.0), loan["outstanding"])
                recs.append({
                    "category": "Loans",
                    "title": f"Prepayment Recommended: {loan['name']}",
                    "message": f"Your {loan['name']} loan (Lender: {loan['lender'] or 'N/A'}) has an ROI of {loan['roi']}%. Since you have surplus liquidity of ₹{free_liquid:,.0f}, prepaying ₹{prepay_val:,.0f} is highly recommended.",
                    "status": "warning",
                    "action_type": "prepay",
                    "suggested_amount": prepay_val,
                    # Kept as high_interest_roi_threshold, not the new
                    # prepayment_allocation_pct: this is the rec's existing
                    # explainability link (InfoTooltip/AIExplainButton), and
                    # the only knowledge article covering this recommendation
                    # (loan-prepayment-roi-threshold) is keyed to this rule -
                    # switching it would silently drop the "Learn more" icon
                    # on an actionable recommendation with no article to show.
                    "rule_key": "high_interest_roi_threshold"
                })
            else:
                recs.append({
                    "category": "Loans",
                    "title": f"Debt Reduction Opportunity: {loan['name']}",
                    "message": f"You have an active loan {loan['name']} at {loan['roi']}% ROI. Once your emergency fund is stable, focus your monthly cash surplus on prepaying this.",
                    "status": "info",
                    "action_type": "info",
                    "suggested_amount": 0.0,
                    "rule_key": "high_interest_roi_threshold"
                })

    # Check 4: Debt-Free Liquidity Target (if no active loans)
    if total_loans_outstanding == 0:
        if total_liquid < debt_free_liquidity_target:
            gap = debt_free_liquidity_target - total_liquid
            recs.append({
                "category": "Liquidity",
                "title": "Build Post-Debt Liquidity",
                "message": f"You are debt-free! The rule recommends maintaining ₹{debt_free_liquidity_target:,.0f} liquidity. You need ₹{gap:,.0f} more.",
                "status": "warning",
                "action_type": "save",
                "suggested_amount": gap,
                "rule_key": "debt_free_liquidity_target"
            })
        else:
            recs.append({
                "category": "Liquidity",
                "title": "Optimal Liquidity Achieved",
                "message": f"Debt-free and holding ₹{total_liquid:,.0f} in liquid funds. You are in a premium financial position.",
                "status": "success",
                "action_type": "info",
                "suggested_amount": 0.0,
                "rule_key": "debt_free_liquidity_target"
            })

    # Check 5: Goal specific warnings (e.g. Villa Fund) (matches by category_name, see Check 1)
    villa_goal = next((g for g in goals if g["category_name"] == "Villa Fund"), None)
    if villa_goal:
        gap = villa_goal["target_amount"] - villa_goal["current_amount"]
        if gap > 0:
            recs.append({
                "category": "Villa Fund",
                "title": "Villa Fund Shortfall",
                "message": f"Villa fund is short by ₹{gap:,.0f}. Expected completion: {villa_goal['expected_completion'] or 'N/A'}.",
                "status": "warning",
                "action_type": "save",
                "suggested_amount": gap,
                "rule_key": None
            })
            
    # Check 5b: Goal funding constraints — flag any goal funded (via goal_holdings)
    # from an asset category the goal explicitly excludes (goal_funding_constraints).
    # This replaces the old hardcoded, unenforced "no_villa_equity" rule with a
    # generic, per-goal, DB-configurable constraint.
    cursor.execute("""
        SELECT g.name as goal_name, cat.name as category_name, a.name as asset_name
        FROM goal_funding_constraints gfc
        JOIN goals g ON g.id = gfc.goal_id
        JOIN goal_holdings gh ON gh.goal_id = gfc.goal_id
        JOIN assets a ON a.id = gh.asset_id AND a.category_id = gfc.excluded_category_id
        JOIN categories cat ON cat.id = gfc.excluded_category_id
    """)
    violations = cursor.fetchall()
    for v in violations:
        recs.append({
            "category": "Goal Funding",
            "title": f"Funding Rule Violated: {v['goal_name']}",
            "message": f"'{v['goal_name']}' excludes funding from {v['category_name']}, but is currently linked to '{v['asset_name']}' ({v['category_name']}). Reassign this holding or remove the funding constraint.",
            "status": "warning",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": None
        })

    # Check 6: Insurance premium reminders (within 30 days) from insurance_details
    cursor.execute("""
        SELECT inst.name as company, ins.renewal_date, ins.premium
        FROM assets a
        LEFT JOIN institutions inst ON a.institution_id = inst.id
        LEFT JOIN insurance_details ins ON ins.asset_id = a.id
        WHERE a.category_id = (SELECT id FROM categories WHERE name = 'Insurance')
    """)
    policies = cursor.fetchall()
    today_dt = date.today()
    for policy in policies:
        ren_date_str = policy["renewal_date"]
        premium = float(policy["premium"] or 0.0)
        if ren_date_str:
            try:
                ren_date = datetime.strptime(ren_date_str, "%Y-%m-%d").date()
                days_left = (ren_date - today_dt).days
                if 0 <= days_left <= ins_renewal_alert_days:
                    recs.append({
                        "category": "Insurance Renewal",
                        "title": f"Premium Due: {policy['company'] or 'Insurance'}",
                        "message": f"Premium of ₹{premium:,.0f} is due in {days_left} days ({ren_date_str}).",
                        "status": "danger",
                        "action_type": "info",
                        "suggested_amount": premium,
                        "rule_key": "insurance_renewal_alert_days"
                    })
            except Exception:
                continue

    return recs


def generate_credit_card_annual_reviews(conn, liability_id: int = None) -> list:
    """
    One verdict dict per owned Credit-Card liability (or just the one matching
    liability_id if given). Reads credit_card_details only — no transactions, no
    card_variants. A real per-transaction, per-category spend ledger now exists
    (see compute_real_cycle_spend_total/get_spend_breakdown in main.py), but this
    generator doesn't incorporate it yet — that's a legitimate follow-up once
    users have logged enough real spend history to make it meaningful, not a
    requirement of the ledger itself. Verdict is Keep/Close/Downgrade/Upgrade-
    Candidate based purely on the aggregate fields already stored on the card;
    never infers category-level spending behavior beyond what's actually used here.

    Deliberately does NOT pick a specific replacement card for Upgrade-Candidate/
    Downgrade verdicts — that requires comparing against Card Library variants,
    which is Compare Cards' job, invoked separately by the user.
    """
    cursor = conn.cursor()
    query = """
        SELECT l.id as liability_id, l.name, inst.name as issuer, l.outstanding, ccd.*
        FROM liabilities l
        JOIN credit_card_details ccd ON ccd.liability_id = l.id
        LEFT JOIN institutions inst ON l.lender_institution_id = inst.id
        WHERE l.category_id = (SELECT id FROM categories WHERE name = 'Credit Card')
    """
    params = ()
    if liability_id is not None:
        query += " AND l.id = ?"
        params = (liability_id,)
    cursor.execute(query, params)
    cards = cursor.fetchall()

    reviews = []
    today_dt = date.today()
    for c in cards:
        fee = float(c["annual_fee"] or 0.0)
        reward_val = float(c["reward_points"] or 0.0) * float(c["point_value"] or 0.25)
        net_value = reward_val - fee
        worth_the_fee = net_value >= 0 if fee > 0 else True

        target = float(c["milestone_spend_target"] or 0.0)
        current = float(c["milestone_spend_current"] or 0.0)
        renewal_str = c["renewal_date"]
        renewal_dt = None
        days_to_renewal = None
        if renewal_str:
            try:
                renewal_dt = datetime.strptime(renewal_str, "%Y-%m-%d").date()
                days_to_renewal = (renewal_dt - today_dt).days
            except Exception:
                pass

        on_pace = None
        if target > 0 and days_to_renewal is not None and days_to_renewal > 0:
            progress = current / target
            time_elapsed_fraction = max(0.0, 1 - (days_to_renewal / 365.0))
            on_pace = progress >= time_elapsed_fraction

        lounge_limit = float(c["lounge_visits_limit"] or 0.0) + float(c["lounge_int_limit"] or 0.0)
        lounge_used = float(c["lounge_visits_used"] or 0.0) + float(c["lounge_int_used"] or 0.0)
        lounge_utilization = (lounge_used / lounge_limit) if lounge_limit > 0 else None

        if fee == 0:
            verdict = "Keep"
            reason = "No annual fee — no cost to retain regardless of usage."
        elif net_value >= 0:
            verdict = "Keep"
            reason = f"Reward value (₹{reward_val:,.0f}) covers the ₹{fee:,.0f} annual fee."
        elif on_pace is False and target > 0:
            verdict = "Downgrade"
            reason = f"Not on pace to hit the ₹{target:,.0f} fee-waiver milestone before renewal, and reward value doesn't cover the fee on its own."
        elif lounge_utilization is not None and lounge_utilization < 0.25 and fee > 3000:
            verdict = "Downgrade"
            reason = "High annual fee with low lounge utilization and reward value not covering the fee."
        else:
            verdict = "Close"
            reason = f"Reward value (₹{reward_val:,.0f}) is below the ₹{fee:,.0f} annual fee with no offsetting milestone pace or benefit usage."

        if verdict == "Keep" and fee > 0 and net_value > fee * 2:
            verdict = "Upgrade-Candidate"
            reason += " Strong yield suggests a higher-tier variant of this card family may unlock even more value — compare in Card Library."

        reviews.append({
            "liability_id": c["liability_id"],
            "name": c["name"],
            "issuer": c["issuer"],
            "verdict": verdict,
            "worth_the_fee": worth_the_fee,
            "annual_fee": fee,
            "reward_value": round(reward_val, 2),
            "net_value": round(net_value, 2),
            "milestone_on_pace": on_pace,
            "lounge_utilization": round(lounge_utilization, 2) if lounge_utilization is not None else None,
            "reason": reason,
            "next_review_date": renewal_dt.isoformat() if renewal_dt else None,
            "caveat": "Based on manually-entered aggregate fields (points balance, statement spend, fee); a per-transaction spend ledger now exists in Artha but this review doesn't yet incorporate it.",
        })
    return reviews
