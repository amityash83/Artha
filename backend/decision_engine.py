from datetime import datetime, date, timedelta

from backend.formatting import inr
from backend.risk import effective_risk, metadata

def get_rules(cursor):
    cursor.execute("SELECT rule_key, value, is_enabled FROM financial_rules")
    return {row["rule_key"]: {"value": row["value"], "enabled": bool(row["is_enabled"])} for row in cursor.fetchall()}


def resolve_policy_value(rules: dict, key: str, default: float) -> float:
    """Returns rules[key]'s stored value if present and enabled, else default.
    The single Policy-layer primitive every check below resolves its
    thresholds/targets through, replacing what used to be a copy-pasted
    ternary at each of the 7 call sites."""
    rule = rules.get(key, {})
    return rule.get("value", default) if rule.get("enabled", True) else default


# --- Decision layer: each _decide_X reads policy + already-fetched actuals and
# returns a plain-data verdict (dict, list[dict], or dict|None for a gated
# check) — zero strings, all arithmetic already done. --------------------------

def _decide_emergency_fund(goals: list, total_liquid: float, policy: dict) -> dict:
    emergency_goal = next((g for g in goals if g["category_name"] == "Emergency Fund"), None)
    if emergency_goal:
        current = emergency_goal["current_amount"]
        target = emergency_goal["target_amount"]
    else:
        current = total_liquid  # fallback if goal not set
        target = policy["min_emergency_fund"]

    if current < policy["min_emergency_fund"]:
        return {"tier": "deficit", "current": current, "min_target": policy["min_emergency_fund"],
                "gap": policy["min_emergency_fund"] - current, "rule_key": "min_emergency_fund"}
    elif current < target:
        return {"tier": "building", "current": current, "target": target,
                "gap": target - current, "rule_key": "min_emergency_fund"}
    else:
        return {"tier": "healthy", "current": current, "target": target,
                "gap": 0.0, "rule_key": "min_emergency_fund"}


def _recommend_emergency_fund(v: dict) -> dict:
    if v["tier"] == "deficit":
        return {
            "category": "Emergency Fund",
            "title": "Emergency Fund Deficit",
            "message": f"Emergency Fund is below rule limit of {inr(v['min_target'])} by {inr(v['gap'])}. Stop equity investing and redirect savings here.",
            "status": "danger",
            "action_type": "save",
            "suggested_amount": v["gap"],
            "rule_key": v["rule_key"],
        }
    elif v["tier"] == "building":
        return {
            "category": "Emergency Fund",
            "title": "Emergency Fund Building",
            "message": f"Emergency Fund is currently {inr(v['current'])}. You are {inr(v['gap'])} away from your target of {inr(v['target'])}.",
            "status": "warning",
            "action_type": "save",
            "suggested_amount": v["gap"],
            "rule_key": v["rule_key"],
        }
    else:
        # Deliberately does not interpolate {target} here — matches the
        # pre-refactor message exactly, which only ever mentioned {current}.
        return {
            "category": "Emergency Fund",
            "title": "Emergency Fund Healthy",
            "message": f"Emergency Fund is fully funded at {inr(v['current'])}.",
            "status": "success",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": v["rule_key"],
        }


def _decide_insurance_reserve(goals: list, policy: dict) -> dict:
    ins_goal = next((g for g in goals if g["category_name"] == "Insurance Reserve"), None)
    if ins_goal:
        current = ins_goal["current_amount"]
        target = ins_goal["target_amount"]
    else:
        current = 0.0
        target = policy["insurance_reserve_target"]

    if current < policy["insurance_reserve_target"]:
        return {"tier": "low", "current": current, "target": target,
                "gap": policy["insurance_reserve_target"] - current, "rule_key": "insurance_reserve_target"}
    else:
        return {"tier": "safe", "current": current, "target": target,
                "gap": 0.0, "rule_key": "insurance_reserve_target"}


def _recommend_insurance_reserve(v: dict) -> dict:
    if v["tier"] == "low":
        return {
            "category": "Insurance",
            "title": "Insurance Reserve Low",
            "message": f"Insurance reserve is at {inr(v['current'])}, below your rule target of {inr(v['target'])}. Top up by {inr(v['gap'])}.",
            "status": "danger",
            "action_type": "save",
            "suggested_amount": v["gap"],
            "rule_key": v["rule_key"],
        }
    else:
        # Deliberately does not interpolate {current}/{target} here — matches
        # the pre-refactor message exactly, a fixed sentence with no numbers.
        return {
            "category": "Insurance",
            "title": "Insurance Reserve Safe",
            "message": "Insurance reserve matches or exceeds target rules.",
            "status": "success",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": v["rule_key"],
        }


def _decide_loan_prepayments(loans: list, total_liquid: float, policy: dict) -> list:
    high_interest_loans = [l for l in loans if l["roi"] >= policy["high_interest_roi_threshold"] and l["outstanding"] > 0]
    verdicts = []
    for loan in high_interest_loans:
        free_liquid = total_liquid - policy["min_emergency_fund"]
        if free_liquid > policy["prepayment_min_liquid_buffer"]:
            verdicts.append({
                "tier": "prepay",
                "loan_id": loan["id"],
                "loan_name": loan["name"],
                "lender": loan["lender"],
                "roi": loan["roi"],
                "free_liquid": free_liquid,
                "prepay_amount": min(free_liquid * (policy["prepayment_allocation_pct"] / 100.0), loan["outstanding"]),
                # Kept as high_interest_roi_threshold, not prepayment_allocation_pct
                # (which actually drives prepay_amount above): this is the rec's
                # existing explainability link (InfoTooltip/AIExplainButton), and
                # the only knowledge article covering this recommendation
                # (loan-prepayment-roi-threshold) is keyed to this rule — switching
                # it would silently drop the "Learn more" icon on an actionable
                # recommendation with no article to show.
                "rule_key": "high_interest_roi_threshold",
            })
        else:
            verdicts.append({
                "tier": "hold",
                "loan_id": loan["id"],
                "loan_name": loan["name"],
                "roi": loan["roi"],
                "rule_key": "high_interest_roi_threshold",
            })
    return verdicts


def _recommend_one_loan_prepayment(v: dict) -> dict:
    if v["tier"] == "prepay":
        return {
            "category": "Loans",
            "title": f"Prepayment Recommended: {v['loan_name']}",
            "message": f"Your {v['loan_name']} loan (Lender: {v['lender'] or 'N/A'}) has an ROI of {v['roi']}%. Since you have surplus liquidity of {inr(v['free_liquid'])}, prepaying {inr(v['prepay_amount'])} is highly recommended.",
            "status": "warning",
            "action_type": "prepay",
            "suggested_amount": v["prepay_amount"],
            # See the comment at this rule_key's assignment in
            # _decide_loan_prepayments — deliberately not prepayment_allocation_pct.
            "rule_key": v["rule_key"],
            # The liability this recommendation is about — lets the frontend
            # navigate straight to it instead of substring-matching the loan's
            # name out of `message` (fragile: a loan whose name is a substring
            # of another loan's name, e.g. "Car" vs "Car Loan - Second", could
            # resolve to the wrong liability). See Architecture/15-Roadmap.md.
            "related_entity_id": v["loan_id"],
        }
    else:
        return {
            "category": "Loans",
            "title": f"Debt Reduction Opportunity: {v['loan_name']}",
            "message": f"You have an active loan {v['loan_name']} at {v['roi']}% ROI. Once your emergency fund is stable, focus your monthly cash surplus on prepaying this.",
            "status": "info",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": v["rule_key"],
            "related_entity_id": v["loan_id"],
        }


def _recommend_loan_prepayments(verdicts: list) -> list:
    return [_recommend_one_loan_prepayment(v) for v in verdicts]


def _decide_debt_free_liquidity(total_liquid: float, total_loans_outstanding: float, policy: dict):
    if total_loans_outstanding != 0:
        return None
    target = policy["debt_free_liquidity_target"]
    if total_liquid < target:
        return {"tier": "below_target", "current": total_liquid, "target": target,
                "gap": target - total_liquid, "rule_key": "debt_free_liquidity_target"}
    else:
        return {"tier": "achieved", "current": total_liquid, "target": target,
                "gap": 0.0, "rule_key": "debt_free_liquidity_target"}


def _recommend_debt_free_liquidity(v):
    if v is None:
        return None
    if v["tier"] == "below_target":
        return {
            "category": "Liquidity",
            "title": "Build Post-Debt Liquidity",
            "message": f"You are debt-free! The rule recommends maintaining {inr(v['target'])} liquidity. You need {inr(v['gap'])} more.",
            "status": "warning",
            "action_type": "save",
            "suggested_amount": v["gap"],
            "rule_key": v["rule_key"],
        }
    else:
        return {
            "category": "Liquidity",
            "title": "Optimal Liquidity Achieved",
            "message": f"Debt-free and holding {inr(v['current'])} in liquid funds. You are in a premium financial position.",
            "status": "success",
            "action_type": "info",
            "suggested_amount": 0.0,
            "rule_key": v["rule_key"],
        }


def _decide_villa_fund(goals: list):
    # Not policy-driven — no financial_rules key backs it (rule_key stays
    # None below), so this takes no `policy` parameter.
    villa_goal = next((g for g in goals if g["category_name"] == "Villa Fund"), None)
    if not villa_goal:
        return None
    gap = villa_goal["target_amount"] - villa_goal["current_amount"]
    if gap <= 0:
        return None
    return {"goal_id": villa_goal["id"], "gap": gap, "expected_completion": villa_goal["expected_completion"], "rule_key": None}


def _recommend_villa_fund(v):
    if v is None:
        return None
    return {
        "category": "Villa Fund",
        "title": "Villa Fund Shortfall",
        "message": f"Villa fund is short by {inr(v['gap'])}. Expected completion: {v['expected_completion'] or 'N/A'}.",
        "status": "warning",
        "action_type": "save",
        "suggested_amount": v["gap"],
        "rule_key": v["rule_key"],
        # See the comment on the Loans check's related_entity_id — this
        # check's rule_key is always None, so an AI-explain request has no
        # other way to disambiguate this recommendation than by entity id.
        "related_entity_id": v["goal_id"],
    }


def _decide_goal_funding_violations(violations: list) -> list:
    # Not policy-driven either (rule_key stays None) — no `policy` parameter.
    return [
        {"goal_id": v["goal_id"], "goal_name": v["goal_name"], "category_name": v["category_name"],
         "asset_name": v["asset_name"], "rule_key": None}
        for v in violations
    ]


def _recommend_one_goal_funding_violation(v: dict) -> dict:
    return {
        "category": "Goal Funding",
        "title": f"{v['goal_name']} uses a kind of asset it shouldn't",
        "message": f"{v['goal_name']} is set never to use {v['category_name']}, but {v['asset_name']} ({v['category_name']}) counts towards it. "
                   f"Change the goal's restrictions, or the holding's \"Counts towards goal\".",
        "status": "warning",
        "action_type": "info",
        "suggested_amount": 0.0,
        "rule_key": v["rule_key"],
        # A goal can have more than one funding violation (multiple excluded
        # categories) — goal_id alone doesn't uniquely pick one of several,
        # but it's still strictly better than the pure positional fallback
        # this replaces for the common case of a single violation per goal.
        "related_entity_id": v["goal_id"],
    }


def _recommend_goal_funding_violations(verdicts: list) -> list:
    return [_recommend_one_goal_funding_violation(v) for v in verdicts]


def _decide_goal_low_risk_violations(rows: list) -> list:
    verdicts = []
    for row in rows:
        if not metadata(row["funding_sources_json"]).get("low_risk_only"):
            continue
        risk = effective_risk(row["category"], row["risk_level"], row["metadata_json"])
        if risk == "Low":
            continue
        fund = metadata(row["metadata_json"]).get("fund_type")
        what = f"{fund.lower()} fund" if fund and row["category"] == "Mutual Fund" else (row["category"] or "holding").lower()
        verdicts.append({
            "goal_id": row["goal_id"],
            "goal_name": row["goal_name"],
            "asset_name": row["asset_name"],
            "risk": risk,
            "what": what,
            "rule_key": None,
        })
    return verdicts


def _recommend_one_goal_low_risk_violation(v: dict) -> dict:
    return {
        "category": "Goal Funding",
        "title": f"{v['goal_name']} has a {v['risk'].lower()}-risk holding",
        "message": f"{v['goal_name']} is set to use only low-risk holdings, but {v['asset_name']} ({v['what']}, {v['risk'].lower()} risk) counts towards it. "
                   f"Move it to another goal, or untick \"Only low-risk holdings\" on the goal.",
        "status": "warning",
        "action_type": "info",
        "suggested_amount": 0.0,
        "rule_key": v["rule_key"],
        "related_entity_id": v["goal_id"],
    }


def _recommend_goal_low_risk_violations(verdicts: list) -> list:
    return [_recommend_one_goal_low_risk_violation(v) for v in verdicts]


def _decide_insurance_renewals(policies: list, policy: dict, today: date = None) -> list:
    today_dt = today or date.today()
    verdicts = []
    for ins_policy in policies:
        ren_date_str = ins_policy["renewal_date"]
        premium = float(ins_policy["premium"] or 0.0)
        if ren_date_str:
            try:
                ren_date = datetime.strptime(ren_date_str, "%Y-%m-%d").date()
                days_left = (ren_date - today_dt).days
                if 0 <= days_left <= policy["insurance_renewal_alert_days"]:
                    verdicts.append({
                        "asset_id": ins_policy["asset_id"],
                        "company": ins_policy["company"],
                        "premium": premium,
                        "days_left": days_left,
                        "renewal_date_str": ren_date_str,
                        "rule_key": "insurance_renewal_alert_days",
                    })
            except Exception:
                continue
    return verdicts


def _recommend_one_insurance_renewal(v: dict) -> dict:
    return {
        "category": "Insurance Renewal",
        "title": f"Premium Due: {v['company'] or 'Insurance'}",
        "message": f"Premium of {inr(v['premium'])} is due in {v['days_left']} days ({v['renewal_date_str']}).",
        "status": "danger",
        "action_type": "info",
        "suggested_amount": v["premium"],
        "rule_key": v["rule_key"],
        # Multiple policies can share this same rule_key (several due at once)
        # — asset_id disambiguates which one an AI-explain request is about,
        # the same problem the Loans check's related_entity_id solves.
        "related_entity_id": v["asset_id"],
    }


def _recommend_insurance_renewals(verdicts: list) -> list:
    return [_recommend_one_insurance_renewal(v) for v in verdicts]


def generate_recommendations(conn) -> list:
    cursor = conn.cursor()

    # 1. Fetch rules and resolve policy values (Policy layer)
    rules = get_rules(cursor)
    policy = {
        "min_emergency_fund": resolve_policy_value(rules, "min_emergency_fund", 1500000.0),
        "insurance_reserve_target": resolve_policy_value(rules, "insurance_reserve_target", 300000.0),
        "debt_free_liquidity_target": resolve_policy_value(rules, "debt_free_liquidity_target", 3000000.0),
        "high_interest_roi_threshold": resolve_policy_value(rules, "high_interest_roi_threshold", 7.5),
        "prepayment_min_liquid_buffer": resolve_policy_value(rules, "prepayment_min_liquid_buffer", 50000.0),
        "insurance_renewal_alert_days": resolve_policy_value(rules, "insurance_renewal_alert_days", 30.0),
        "prepayment_allocation_pct": resolve_policy_value(rules, "prepayment_allocation_pct", 50.0),
    }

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
    # purpose — see the Emergency Fund/Insurance Reserve/Villa Fund decide-
    # function comments for why this replaced matching on the user's free-text
    # name.
    cursor.execute("""
        SELECT
            g.id, g.name, g.target_amount,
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
    # 5. Fetch Goal Funding Constraint violations (Check 5b's data source —
    # unrelated to financial_rules, a separate allow/deny-list table)
    cursor.execute("""
        SELECT g.id as goal_id, g.name as goal_name, cat.name as category_name, a.name as asset_name
        FROM goal_funding_constraints gfc
        JOIN goals g ON g.id = gfc.goal_id
        JOIN goal_holdings gh ON gh.goal_id = gfc.goal_id
        JOIN assets a ON a.id = gh.asset_id AND a.category_id = gfc.excluded_category_id
        JOIN categories cat ON cat.id = gfc.excluded_category_id
    """)
    violations = cursor.fetchall()

    # Check 5c: goals set to "Only low-risk holdings" (in the goal's funding_sources_json)
    # funded by a holding whose effective risk isn't Low (backend/risk.py: a mutual
    # fund's fund type, else its risk level, else the usual risk of its kind).
    cursor.execute("""
        SELECT g.id AS goal_id, g.name AS goal_name, g.funding_sources_json, a.name AS asset_name, a.risk_level, a.metadata_json, c.name AS category
        FROM goals g
        JOIN goal_holdings gh ON gh.goal_id = g.id
        JOIN assets a ON a.id = gh.asset_id
        LEFT JOIN categories c ON c.id = a.category_id
        ORDER BY g.name, a.name
    """)
    low_risk_rows = cursor.fetchall()

    # 6. Fetch Insurance policies with a renewal date
    cursor.execute("""
        SELECT a.id as asset_id, inst.name as company, ins.renewal_date, ins.premium
        FROM assets a
        LEFT JOIN institutions inst ON a.institution_id = inst.id
        LEFT JOIN insurance_details ins ON ins.asset_id = a.id
        WHERE a.category_id = (SELECT id FROM categories WHERE name = 'Insurance')
    """)
    insurance_policies = cursor.fetchall()

    # --- Decision + Recommendation layers, in the same fixed order as before ---
    recs = []
    recs.append(_recommend_emergency_fund(_decide_emergency_fund(goals, total_liquid, policy)))
    recs.append(_recommend_insurance_reserve(_decide_insurance_reserve(goals, policy)))
    recs.extend(_recommend_loan_prepayments(_decide_loan_prepayments(loans, total_liquid, policy)))
    debt_free_rec = _recommend_debt_free_liquidity(_decide_debt_free_liquidity(total_liquid, total_loans_outstanding, policy))
    if debt_free_rec is not None:
        recs.append(debt_free_rec)
    villa_rec = _recommend_villa_fund(_decide_villa_fund(goals))
    if villa_rec is not None:
        recs.append(villa_rec)
    recs.extend(_recommend_goal_funding_violations(_decide_goal_funding_violations(violations)))
    recs.extend(_recommend_goal_low_risk_violations(_decide_goal_low_risk_violations(low_risk_rows)))
    recs.extend(_recommend_insurance_renewals(_decide_insurance_renewals(insurance_policies, policy)))

    return recs


def _card_year_real_spend(cursor, liability_id: int, window_start: date, window_end: date) -> tuple:
    """Returns (total_amount, tx_count) for real (non-exempt) Spend transactions
    logged against this credit card in [window_start, window_end]."""
    row = cursor.execute("""
        SELECT COALESCE(SUM(amount), 0.0) AS total, COUNT(*) AS cnt
        FROM transactions
        WHERE type = 'Spend'
          AND dest_ref_type = 'Liability'
          AND dest_ref_id = ?
          AND COALESCE(is_balance_exempt, 0) = 0
          AND transaction_date >= ?
          AND transaction_date <= ?
    """, (liability_id, window_start.isoformat(), window_end.isoformat())).fetchone()
    return float(row["total"] or 0.0), int(row["cnt"] or 0)


def generate_credit_card_annual_reviews(conn, liability_id: int = None) -> list:
    """
    One verdict dict per owned Credit-Card liability (or just the one matching
    liability_id if given). Uses real (non-exempt) 'Spend' transactions logged
    during the card year for fee-waiver milestone pace when any exist; falls
    back to credit_card_details.milestone_spend_current when no real Spend
    transactions are logged in that window. Reward value uses the card's
    stored points balance and annual fee.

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
        manual_current = float(c["milestone_spend_current"] or 0.0)
        renewal_str = c["renewal_date"]
        renewal_dt = None
        days_to_renewal = None
        if renewal_str:
            try:
                renewal_dt = datetime.strptime(renewal_str, "%Y-%m-%d").date()
                days_to_renewal = (renewal_dt - today_dt).days
            except Exception:
                pass

        # Use the card year ending at the upcoming renewal when known; else trailing 365 days.
        window_start = (renewal_dt - timedelta(days=365)) if (renewal_dt and days_to_renewal is not None and days_to_renewal > 0) else (today_dt - timedelta(days=365))
        real_spend_total, real_spend_count = _card_year_real_spend(cursor, c["liability_id"], window_start, today_dt)
        if real_spend_count > 0:
            current = real_spend_total
            spend_source = "transactions"
        else:
            current = manual_current
            spend_source = "manual"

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
            reason = f"Reward value ({inr(reward_val)}) covers the {inr(fee)} annual fee."
        elif on_pace is False and target > 0:
            verdict = "Downgrade"
            reason = f"Not on pace to hit the {inr(target)} fee-waiver milestone before renewal, and reward value doesn't cover the fee on its own."
        elif lounge_utilization is not None and lounge_utilization < 0.25 and fee > 3000:
            verdict = "Downgrade"
            reason = "High annual fee with low lounge utilization and reward value not covering the fee."
        else:
            verdict = "Close"
            reason = f"Reward value ({inr(reward_val)}) is below the {inr(fee)} annual fee with no offsetting milestone pace or benefit usage."

        if verdict == "Keep" and fee > 0 and net_value > fee * 2:
            verdict = "Upgrade-Candidate"
            reason += " Strong yield suggests a higher-tier variant of this card family may unlock even more value — compare in Card Library."

        caveat = (
            f"Milestone pace uses {real_spend_count} logged Spend transaction{'s' if real_spend_count != 1 else ''} "
            f"({inr(real_spend_total)}) in the card year; reward value uses the card's points balance and fee."
            if spend_source == "transactions"
            else "Based on the card's points balance, fee and the spend figures entered on the card, not on individual transactions."
        )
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
            "spend_source": spend_source,
            "real_spend_total": round(real_spend_total, 2),
            "real_spend_count": real_spend_count,
            "lounge_utilization": round(lounge_utilization, 2) if lounge_utilization is not None else None,
            "reason": reason,
            "next_review_date": renewal_dt.isoformat() if renewal_dt else None,
            "caveat": caveat,
        })
    return reviews
