"""
generate_recommendations()'s emergency-fund/insurance-reserve/villa-fund
checks used to match goals by substring-searching the goal's free-text name
("emergency" in name.lower(), etc.) - a fragile approach documented as a
known gap in Architecture/14-Decision-Engine.md. They now match by
goals.category_id (joined to categories.name) instead, seeded/backfilled in
backend/db.py. These tests confirm the new matching actually works and the
old name-based matching genuinely no longer applies.

Also covers Checks 4 (Debt-Free Liquidity), 5b (Goal Funding Constraint
violations), and 6 (Insurance Renewal) - previously untested black-box
regression coverage added as a safety net before the Policy/Decision/
Recommendation layering refactor (see Architecture/15-Roadmap.md's Backlog).
"""
from datetime import date, timedelta

import backend.db as db
import backend.decision_engine as decision_engine


def _category_id(cursor, name):
    cursor.execute("SELECT id FROM categories WHERE name = ?", (name,))
    return cursor.fetchone()["id"]


def test_emergency_fund_goal_matched_by_category_not_name(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    emergency_cat_id = _category_id(cur, "Emergency Fund")
    # Deliberately a name that would NOT match the old "emergency" substring.
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)",
        ("Rainy Day Stash", 1500000.0, 1500000.0, emergency_cat_id),
    )
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    emergency_recs = [r for r in recs if r["category"] == "Emergency Fund"]
    assert len(emergency_recs) == 1
    # Fully funded at exactly the rule's default target -> "Healthy" status.
    assert emergency_recs[0]["status"] == "success"
    assert emergency_recs[0]["title"] == "Emergency Fund Healthy"


def test_goal_named_emergency_fund_without_category_gets_no_special_treatment(test_db_path):
    # Proves the old substring-matching behavior is genuinely gone: a goal
    # named exactly "Emergency Fund" but with no category_id set must be
    # treated as "no emergency goal configured" (falling back to total liquid
    # funds vs. the rule default), not specially matched by name.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount) VALUES (?, ?, ?)",
        ("Emergency Fund", 999999.0, 999999.0),
    )
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    emergency_recs = [r for r in recs if r["category"] == "Emergency Fund"]
    assert len(emergency_recs) == 1
    # No accounts exist in this fresh DB, so total_liquid=0 falls well below
    # the default min_emergency_fund target - the fallback path, not the
    # goal's own (unused) 999999 current_amount.
    assert emergency_recs[0]["status"] == "danger"
    assert emergency_recs[0]["title"] == "Emergency Fund Deficit"


def test_villa_fund_shortfall_matched_by_category_not_name(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    villa_cat_id = _category_id(cur, "Villa Fund")
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)",
        ("Dream Home Corpus", 5000000.0, 2000000.0, villa_cat_id),
    )
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    villa_recs = [r for r in recs if r["category"] == "Villa Fund"]
    assert len(villa_recs) == 1
    assert villa_recs[0]["title"] == "Villa Fund Shortfall"
    assert villa_recs[0]["suggested_amount"] == 3000000.0


def test_insurance_reserve_goal_matched_by_category_not_name(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    ins_cat_id = _category_id(cur, "Insurance Reserve")
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)",
        ("Health Buffer", 300000.0, 300000.0, ins_cat_id),
    )
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    insurance_recs = [r for r in recs if r["category"] == "Insurance"]
    assert len(insurance_recs) == 1
    assert insurance_recs[0]["status"] == "success"
    assert insurance_recs[0]["title"] == "Insurance Reserve Safe"


def _high_interest_loan_scenario(cursor, liquid_balance, loan_outstanding, roi=10.0):
    # A liquid account well above the default emergency fund target, plus a
    # single high-ROI loan - the minimal shape generate_recommendations'
    # "Check 3: Loan Prepayment Recommendations" branch needs to fire.
    cursor.execute("INSERT INTO institutions (name) VALUES ('Test Bank')")
    inst_id = cursor.lastrowid
    cursor.execute("INSERT INTO accounts (name, institution_id, owner_id) VALUES ('Savings', ?, 1)", (inst_id,))
    account_id = cursor.lastrowid
    cursor.execute("""
        INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
        VALUES ('None', NULL, 'Account', ?, 'Credit', ?, '2026-01-01', 'seed balance')
    """, (account_id, liquid_balance))
    loan_cat_id = _category_id(cursor, "Personal Loan")
    cursor.execute(
        "INSERT INTO liabilities (name, category_id, outstanding, interest_rate, emi, owner_id) VALUES ('Test Loan', ?, ?, ?, 10000, 1)",
        (loan_cat_id, loan_outstanding, roi),
    )
    return cursor.lastrowid


def test_prepayment_suggestion_uses_configurable_allocation_percentage(test_db_path):
    # Replaces decision_engine.py's old hardcoded `free_liquid * 0.5` - a
    # financial_rules override must actually change the suggested amount, not
    # just exist unused.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _high_interest_loan_scenario(cur, liquid_balance=20000000.0, loan_outstanding=10000000.0)
    cur.execute("UPDATE financial_rules SET value = 25.0 WHERE rule_key = 'prepayment_allocation_pct'")
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    loan_recs = [r for r in recs if r["category"] == "Loans" and r["action_type"] == "prepay"]
    assert len(loan_recs) == 1
    # free_liquid = 20,000,000 - 1,500,000 (default emergency target) = 18,500,000
    # prepay_val = min(18,500,000 * 0.25, 10,000,000) = 4,625,000
    assert loan_recs[0]["suggested_amount"] == 4625000.0
    # rule_key stays high_interest_roi_threshold (the rec's pre-existing
    # explainability link, with a matching knowledge article) even though the
    # SUGGESTED AMOUNT is now driven by prepayment_allocation_pct - see the
    # comment at its call site in decision_engine.py.
    assert loan_recs[0]["rule_key"] == "high_interest_roi_threshold"


def test_prepayment_suggestion_default_matches_prior_hardcoded_fifty_percent(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _high_interest_loan_scenario(cur, liquid_balance=20000000.0, loan_outstanding=10000000.0)
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    loan_recs = [r for r in recs if r["category"] == "Loans" and r["action_type"] == "prepay"]
    assert len(loan_recs) == 1
    # free_liquid = 18,500,000; prepay_val = min(18,500,000 * 0.5, 10,000,000) = 9,250,000
    assert loan_recs[0]["suggested_amount"] == 9250000.0


def test_prepayment_recommendation_carries_the_actual_liability_id(test_db_path):
    # Previously the frontend had to substring-match the loan's name out of
    # `message` to know which liability a prepay recommendation was about -
    # fragile if one loan's name is a substring of another's. Confirms
    # related_entity_id carries the real liability id directly, and that two
    # loans with a name-substring relationship each get their OWN correct id
    # (not whichever one happens to match first).
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    car_id = _high_interest_loan_scenario(cur, liquid_balance=20000000.0, loan_outstanding=500000.0)
    cur.execute("UPDATE liabilities SET name = 'Car' WHERE id = ?", (car_id,))
    loan_cat_id = _category_id(cur, "Personal Loan")
    cur.execute(
        "INSERT INTO liabilities (name, category_id, outstanding, interest_rate, emi, owner_id) VALUES ('Car Loan - Second', ?, 300000, 12.0, 5000, 1)",
        (loan_cat_id,),
    )
    car_loan_second_id = cur.lastrowid
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    loan_recs = {r["title"]: r for r in recs if r["category"] == "Loans" and r["action_type"] == "prepay"}
    assert loan_recs["Prepayment Recommended: Car"]["related_entity_id"] == car_id
    assert loan_recs["Prepayment Recommended: Car Loan - Second"]["related_entity_id"] == car_loan_second_id


def _seed_liquid_account(cursor, balance):
    cursor.execute("INSERT INTO institutions (name) VALUES ('Test Bank')")
    inst_id = cursor.lastrowid
    cursor.execute("INSERT INTO accounts (name, institution_id, owner_id) VALUES ('Savings', ?, 1)", (inst_id,))
    account_id = cursor.lastrowid
    cursor.execute("""
        INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
        VALUES ('None', NULL, 'Account', ?, 'Credit', ?, '2026-01-01', 'seed balance')
    """, (account_id, balance))


def test_debt_free_liquidity_below_target_when_no_loans(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _seed_liquid_account(cur, 500000.0)  # well below the default 3,000,000 target
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    liquidity_recs = [r for r in recs if r["category"] == "Liquidity"]
    assert len(liquidity_recs) == 1
    assert liquidity_recs[0]["title"] == "Build Post-Debt Liquidity"
    assert liquidity_recs[0]["status"] == "warning"
    assert liquidity_recs[0]["suggested_amount"] == 2500000.0


def test_debt_free_liquidity_achieved_when_no_loans(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _seed_liquid_account(cur, 5000000.0)  # above the default 3,000,000 target
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    liquidity_recs = [r for r in recs if r["category"] == "Liquidity"]
    assert len(liquidity_recs) == 1
    assert liquidity_recs[0]["title"] == "Optimal Liquidity Achieved"
    assert liquidity_recs[0]["status"] == "success"
    assert liquidity_recs[0]["suggested_amount"] == 0.0


def test_debt_free_liquidity_absent_when_loan_outstanding(test_db_path):
    # The whole check is gated on total_loans_outstanding == 0 - proves that
    # gate actually suppresses the check rather than just changing its verdict.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _seed_liquid_account(cur, 5000000.0)
    loan_cat_id = _category_id(cur, "Personal Loan")
    cur.execute(
        "INSERT INTO liabilities (name, category_id, outstanding, interest_rate, emi, owner_id) VALUES ('Test Loan', ?, 1.0, 1.0, 1000, 1)",
        (loan_cat_id,),
    )
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    assert [r for r in recs if r["category"] == "Liquidity"] == []


def test_goal_funding_violation_flagged(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    excluded_cat_id = _category_id(cur, "Stock")
    cur.execute("INSERT INTO goals (name, target_amount) VALUES ('Villa Corpus', 5000000)")
    goal_id = cur.lastrowid
    cur.execute(
        "INSERT INTO assets (name, category_id, owner_id, current_value) VALUES ('Some Stock', ?, 1, 100000)",
        (excluded_cat_id,),
    )
    asset_id = cur.lastrowid
    cur.execute("INSERT INTO goal_holdings (goal_id, asset_id) VALUES (?, ?)", (goal_id, asset_id))
    cur.execute("INSERT INTO goal_funding_constraints (goal_id, excluded_category_id) VALUES (?, ?)", (goal_id, excluded_cat_id))
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    violation_recs = [r for r in recs if r["category"] == "Goal Funding"]
    assert len(violation_recs) == 1
    assert violation_recs[0]["title"] == "Villa Corpus uses a kind of asset it shouldn't"
    assert violation_recs[0]["status"] == "warning"
    assert violation_recs[0]["rule_key"] is None


def test_goal_funding_no_violation_when_constraint_not_breached(test_db_path):
    # Same shape, but the goal's holding is in a DIFFERENT category than the
    # one it excludes - the constraint exists but isn't actually violated.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    excluded_cat_id = _category_id(cur, "Stock")
    allowed_cat_id = _category_id(cur, "Gold")
    cur.execute("INSERT INTO goals (name, target_amount) VALUES ('Villa Corpus 2', 5000000)")
    goal_id = cur.lastrowid
    cur.execute(
        "INSERT INTO assets (name, category_id, owner_id, current_value) VALUES ('Some Gold', ?, 1, 100000)",
        (allowed_cat_id,),
    )
    asset_id = cur.lastrowid
    cur.execute("INSERT INTO goal_holdings (goal_id, asset_id) VALUES (?, ?)", (goal_id, asset_id))
    cur.execute("INSERT INTO goal_funding_constraints (goal_id, excluded_category_id) VALUES (?, ?)", (goal_id, excluded_cat_id))
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    assert [r for r in recs if r["category"] == "Goal Funding"] == []


def _seed_insurance_policy(cursor, renewal_date_str, premium=12000.0):
    cursor.execute("INSERT INTO institutions (name) VALUES ('Test Insurer')")
    inst_id = cursor.lastrowid
    ins_cat_id = _category_id(cursor, "Insurance")
    cursor.execute(
        "INSERT INTO assets (name, category_id, institution_id, owner_id, current_value) VALUES ('Test Policy', ?, ?, 1, 0)",
        (ins_cat_id, inst_id),
    )
    asset_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO insurance_details (asset_id, renewal_date, premium) VALUES (?, ?, ?)",
        (asset_id, renewal_date_str, premium),
    )
    return asset_id


def test_insurance_renewal_within_window_flagged(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    renewal_date = (date.today() + timedelta(days=10)).strftime("%Y-%m-%d")
    _seed_insurance_policy(cur, renewal_date, premium=12000.0)
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    renewal_recs = [r for r in recs if r["category"] == "Insurance Renewal"]
    assert len(renewal_recs) == 1
    assert renewal_recs[0]["title"] == "Premium Due: Test Insurer"
    assert renewal_recs[0]["status"] == "danger"
    assert renewal_recs[0]["suggested_amount"] == 12000.0


def test_insurance_renewal_outside_window_not_flagged(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    renewal_date = (date.today() + timedelta(days=90)).strftime("%Y-%m-%d")  # past the default 30-day window
    _seed_insurance_policy(cur, renewal_date)
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    assert [r for r in recs if r["category"] == "Insurance Renewal"] == []


def test_insurance_renewal_past_date_not_flagged(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    renewal_date = (date.today() - timedelta(days=5)).strftime("%Y-%m-%d")  # already lapsed
    _seed_insurance_policy(cur, renewal_date)
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    assert [r for r in recs if r["category"] == "Insurance Renewal"] == []


def test_insurance_renewal_recommendation_carries_the_actual_asset_id(test_db_path):
    # Multiple policies can be due at once, all sharing rule_key
    # 'insurance_renewal_alert_days' - related_entity_id is what lets an
    # AI-explain request disambiguate which specific policy was clicked.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    renewal_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
    asset_id = _seed_insurance_policy(cur, renewal_date)
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    renewal_recs = [r for r in recs if r["category"] == "Insurance Renewal"]
    assert len(renewal_recs) == 1
    assert renewal_recs[0]["related_entity_id"] == asset_id


def test_villa_fund_recommendation_carries_the_actual_goal_id(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    villa_cat_id = _category_id(cur, "Villa Fund")
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)",
        ("Dream Home Corpus", 5000000.0, 2000000.0, villa_cat_id),
    )
    goal_id = cur.lastrowid
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    villa_recs = [r for r in recs if r["category"] == "Villa Fund"]
    assert len(villa_recs) == 1
    assert villa_recs[0]["related_entity_id"] == goal_id


def test_goal_funding_violation_carries_the_actual_goal_id(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    excluded_cat_id = _category_id(cur, "Stock")
    cur.execute("INSERT INTO goals (name, target_amount) VALUES ('Villa Corpus', 5000000)")
    goal_id = cur.lastrowid
    cur.execute(
        "INSERT INTO assets (name, category_id, owner_id, current_value) VALUES ('Some Stock', ?, 1, 100000)",
        (excluded_cat_id,),
    )
    asset_id = cur.lastrowid
    cur.execute("INSERT INTO goal_holdings (goal_id, asset_id) VALUES (?, ?)", (goal_id, asset_id))
    cur.execute("INSERT INTO goal_funding_constraints (goal_id, excluded_category_id) VALUES (?, ?)", (goal_id, excluded_cat_id))
    conn.commit()

    recs = decision_engine.generate_recommendations(conn)
    conn.close()

    violation_recs = [r for r in recs if r["category"] == "Goal Funding"]
    assert len(violation_recs) == 1
    assert violation_recs[0]["related_entity_id"] == goal_id


# --- Additional coverage from upstream (annual reviews, routes, emi_profiles, formatting, calendar) ---
"""Recommendation engine (decision_engine.py): every check, the rule fallbacks, and the
credit-card annual review verdicts. Previously only exercised by hand."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.decision_engine import generate_credit_card_annual_reviews, generate_recommendations

L = 100000  # one lakh, to keep amounts readable


@pytest.fixture
def conn(initialized_db):
    c = initialized_db
    c.execute("INSERT INTO people (id, name, role) VALUES (1, 'Asha', 'Primary Owner')")
    c.execute("INSERT OR IGNORE INTO institutions (id, name) VALUES (900, 'Test Bank')")
    c.commit()
    return c


def cat(c, name):
    return c.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()["id"]


def liquid(c, amount, name="Savings"):
    """An account whose derived balance is `amount` (one opening credit in the ledger)."""
    aid = c.execute("INSERT INTO accounts (name, institution_id, owner_id) VALUES (?, 900, 1)", (name,)).lastrowid
    c.execute("""INSERT INTO transactions (source_ref_type, dest_ref_type, dest_ref_id, type, amount, transaction_date)
                 VALUES ('None', 'Account', ?, 'Credit', ?, '2026-04-01')""", (aid, amount))
    c.commit()


def loan(c, name, outstanding, roi, category="Home Loan"):
    c.execute("INSERT INTO liabilities (name, category_id, owner_id, outstanding, interest_rate, emi, lender_institution_id) VALUES (?, ?, 1, ?, ?, 40000, 900)",
              (name, cat(c, category), outstanding, roi))
    c.commit()


def goal(c, name, target, current, category_name=None):
    cat_id = cat(c, category_name) if category_name else None
    c.execute("INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)", (name, target, current, cat_id))
    c.commit()


def set_rule(c, key, value=None, enabled=True):
    if value is not None:
        c.execute("UPDATE financial_rules SET value = ? WHERE rule_key = ?", (value, key))
    c.execute("UPDATE financial_rules SET is_enabled = ? WHERE rule_key = ?", (1 if enabled else 0, key))
    c.commit()


def by_category(recs, category):
    return [r for r in recs if r["category"] == category]


# --- emergency fund ----------------------------------------------------------------

def test_emergency_fund_from_liquid_balance_when_no_goal(conn):
    liquid(conn, 5 * L)
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["status"] == "danger" and r["suggested_amount"] == 10 * L  # default rule 15L
    liquid(conn, 12 * L, "FD sweep")
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["title"] == "Emergency Fund Healthy"


def test_emergency_goal_below_rule_is_danger_and_below_its_own_target_is_building(conn):
    goal(conn, "Emergency corpus", 20 * L, 12 * L, category_name="Emergency Fund")
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["status"] == "danger" and r["suggested_amount"] == 3 * L
    conn.execute("UPDATE goals SET current_amount = ? WHERE name = 'Emergency corpus'", (16 * L,))
    conn.commit()
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["title"] == "Emergency Fund Building" and r["suggested_amount"] == 4 * L


def test_rule_value_is_used_when_enabled(conn):
    liquid(conn, 6 * L)
    set_rule(conn, "min_emergency_fund", 5 * L)
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["title"] == "Emergency Fund Healthy"


def test_disabled_rule_falls_back_to_the_built_in_default(conn):
    # Documented behaviour (CLAUDE.md "Financial rules"): switching a rule off doesn't skip
    # the check, it reverts to the hard-coded default (15L here), not the stored 5L.
    liquid(conn, 6 * L)
    set_rule(conn, "min_emergency_fund", 5 * L, enabled=False)
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert r["status"] == "danger" and r["suggested_amount"] == 9 * L


# --- insurance reserve -----------------------------------------------------------------

def test_insurance_reserve_needs_a_goal(conn):
    (r,) = by_category(generate_recommendations(conn), "Insurance")
    assert r["status"] == "danger" and r["suggested_amount"] == 3 * L
    goal(conn, "Insurance reserve", 3 * L, 3.5 * L, category_name="Insurance Reserve")
    (r,) = by_category(generate_recommendations(conn), "Insurance")
    assert r["title"] == "Insurance Reserve Safe"


# --- loans and liquidity -----------------------------------------------------------------

def test_prepay_high_interest_loan_with_surplus(conn):
    liquid(conn, 25 * L)
    loan(conn, "Car loan", 4 * L, 9.0)
    (r,) = by_category(generate_recommendations(conn), "Loans")
    # Surplus = 25L - 15L emergency = 10L; half of it (5L) capped at the 4L outstanding.
    assert r["action_type"] == "prepay" and r["suggested_amount"] == 4 * L


def test_high_interest_loan_without_surplus_is_info_only(conn):
    liquid(conn, 15.2 * L)  # surplus 20,000, below the 50,000 prepayment buffer
    loan(conn, "Car loan", 4 * L, 9.0)
    (r,) = by_category(generate_recommendations(conn), "Loans")
    assert r["action_type"] == "info" and r["title"].startswith("Debt Reduction Opportunity")


def test_low_interest_loan_gets_no_prepayment_advice(conn):
    liquid(conn, 40 * L)
    loan(conn, "Home loan", 30 * L, 7.0)
    recs = generate_recommendations(conn)
    assert by_category(recs, "Loans") == [] and by_category(recs, "Liquidity") == []


def test_debt_free_liquidity_target(conn):
    liquid(conn, 20 * L)
    (r,) = by_category(generate_recommendations(conn), "Liquidity")
    assert r["status"] == "warning" and r["suggested_amount"] == 10 * L  # default 30L
    liquid(conn, 15 * L, "Second account")
    (r,) = by_category(generate_recommendations(conn), "Liquidity")
    assert r["title"] == "Optimal Liquidity Achieved"


# --- goals and insurance renewals --------------------------------------------------------

def test_goal_funding_constraint_violation(conn):
    goal(conn, "Child education", 50 * L, 0)
    gid = conn.execute("SELECT id FROM goals WHERE name = 'Child education'").fetchone()["id"]
    aid = conn.execute("INSERT INTO assets (name, category_id, owner_id, current_value) VALUES ('Small cap fund', ?, 1, ?)",
                       (cat(conn, "Mutual Fund"), 2 * L)).lastrowid
    conn.execute("INSERT INTO goal_holdings (goal_id, asset_id, allocation_weight) VALUES (?, ?, 1.0)", (gid, aid))
    conn.execute("INSERT INTO goal_funding_constraints (goal_id, excluded_category_id) VALUES (?, ?)", (gid, cat(conn, "Mutual Fund")))
    conn.commit()
    (r,) = by_category(generate_recommendations(conn), "Goal Funding")
    assert "Child education" in r["title"] and "Small cap fund" in r["message"]


def _policy(c, days_from_today, premium=25000):
    aid = c.execute("INSERT INTO assets (name, category_id, owner_id, institution_id) VALUES ('Health cover', ?, 1, 900)",
                    (cat(c, "Insurance"),)).lastrowid
    c.execute("INSERT INTO insurance_details (asset_id, policy_type, premium, renewal_date) VALUES (?, 'Health', ?, ?)",
              (aid, premium, (date.today() + timedelta(days=days_from_today)).isoformat()))
    c.commit()


def test_premium_reminder_inside_the_alert_window_only(conn):
    _policy(conn, 10)
    _policy(conn, 60)
    (r,) = by_category(generate_recommendations(conn), "Insurance Renewal")
    assert r["suggested_amount"] == 25000 and "10 days" in r["message"]


# --- credit card annual review ------------------------------------------------------------

def card(c, name, **details):
    lid = c.execute("INSERT INTO liabilities (name, category_id, owner_id, lender_institution_id, outstanding) VALUES (?, ?, 1, 900, 0)",
                    (name, cat(c, "Credit Card"))).lastrowid
    cols = {"liability_id": lid, "point_value": 1.0, **details}
    c.execute(f"INSERT INTO credit_card_details ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))
    c.commit()
    return lid


def verdict(c, lid):
    (r,) = generate_credit_card_annual_reviews(c, lid)
    return r["verdict"], r


def test_card_verdicts(conn):
    soon = (date.today() + timedelta(days=60)).isoformat()  # ~84% of the card year gone
    assert verdict(conn, card(conn, "Free card", annual_fee=0))[0] == "Keep"
    assert verdict(conn, card(conn, "Pays for itself", annual_fee=1000, reward_points=1500))[0] == "Keep"
    assert verdict(conn, card(conn, "Strong", annual_fee=1000, reward_points=5000))[0] == "Upgrade-Candidate"
    behind = card(conn, "Behind on waiver", annual_fee=5000, reward_points=100, milestone_spend_target=500000,
                  milestone_spend_current=50000, renewal_date=soon)
    v, r = verdict(conn, behind)
    assert v == "Downgrade" and r["milestone_on_pace"] is False
    assert verdict(conn, card(conn, "Unused lounges", annual_fee=5000, reward_points=100, lounge_visits_limit=8, lounge_visits_used=1))[0] == "Downgrade"
    assert verdict(conn, card(conn, "Not worth it", annual_fee=499, reward_points=0))[0] == "Close"
    assert len(generate_credit_card_annual_reviews(conn)) == 6


# --- every parameter-free GET route answers on a fresh database -----------------------------

GET_ROUTES = ["/api/init", "/api/ai/settings", "/api/backup/details", "/api/backup/list", "/api/calendar", "/api/card-variants",
              "/api/cash-flows", "/api/credit-cards/annual-review", "/api/knowledge-articles", "/api/settings/database",
              "/api/settings/emi-profiles", "/api/snapshots", "/api/tax-profiles", "/api/tax/input-metadata", "/api/tax/prefill",
              "/api/tax/rule-sets", "/api/tax/scenarios"]


def test_get_routes_answer_on_a_fresh_database(test_db_path):
    from backend.main import app
    with TestClient(app) as client:
        failures = {r: client.get(r).status_code for r in GET_ROUTES}
        failures.update({"/api/tax/harvesting": client.get("/api/tax/harvesting", params={"person_id": 1}).status_code})
    assert {r: s for r, s in failures.items() if s != 200} == {}


def test_recommendations_reach_the_dashboard(conn):
    from backend.main import app
    liquid(conn, 5 * L)
    with TestClient(app) as client:
        data = client.get("/api/init").json()
    recs = data.get("recommendations") or data.get("decisions") or []
    assert any(r["category"] == "Emergency Fund" for r in recs), json.dumps(list(data))[:300]


def test_emi_profiles_save_update_list_delete(test_db_path):
    # The table was missing from init_db(); every save failed with "no such table".
    from backend.main import app
    body = {"name": "Home loan", "loan_amount": 5000000, "roi": 8.5, "tenure_value": 20, "tenure_unit": "years",
            "start_date": "2026-04-01", "prepayments": [{"date": "2027-04-01", "amount": 200000}]}
    with TestClient(app) as client:
        assert client.post("/api/settings/emi-profiles", json=body).status_code == 200
        assert client.post("/api/settings/emi-profiles", json={**body, "roi": 8.0}).status_code == 200  # same name: update
        (p,) = client.get("/api/settings/emi-profiles").json()
        assert p["roi"] == 8.0 and p["prepayments"][0]["amount"] == 200000
        assert client.delete(f"/api/settings/emi-profiles/{p['id']}").status_code == 200
        assert client.get("/api/settings/emi-profiles").json() == []


def test_messages_use_indian_digit_grouping(conn):
    liquid(conn, 5 * L)
    (r,) = by_category(generate_recommendations(conn), "Emergency Fund")
    assert "₹15,00,000" in r["message"] and "₹10,00,000" in r["message"] and "1,500,000" not in r["message"]


def test_calendar_lists_each_card_once(conn):
    from backend.main import app
    lid = card(conn, "Infinia", annual_fee=12500, statement_date=18, due_date=4, statement_balance=50000)
    conn.execute("UPDATE liabilities SET outstanding = 730000 WHERE id = ?", (lid,))
    conn.commit()
    with TestClient(app) as client:
        events = [e for e in client.get("/api/calendar").json() if e["type"] == "Credit Card"]
    assert [e["amount"] for e in events] == [50000, 680000]  # billed, then the next bill (estimate)
    assert events[0]["title"].endswith("bill due") and "estimate" in events[1]["title"]
    assert events[0]["date"] <= events[1]["date"]  # equal when the next statement comes before the next due date


def test_card_annual_review_uses_real_spend_transactions_when_present(conn):
    soon = (date.today() + timedelta(days=60)).isoformat()  # ~84% of card year elapsed
    lid = card(conn, "Spend-tracked card", annual_fee=5000, reward_points=100,
               milestone_spend_target=500000, milestone_spend_current=50000, renewal_date=soon)
    # Manual milestone_spend_current (50k) would be behind pace (Downgrade).
    # Logging 450k of real non-exempt Spend in the card year puts it on pace (90% >= 84%).
    conn.execute("""
        INSERT INTO transactions (source_ref_type, dest_ref_type, dest_ref_id, type, amount, transaction_date, is_balance_exempt)
        VALUES ('None', 'Liability', ?, 'Spend', 450000, ?, 0)
    """, (lid, (date.today() - timedelta(days=10)).isoformat()))
    conn.commit()
    v, r = verdict(conn, lid)
    assert r["spend_source"] == "transactions"
    assert r["real_spend_count"] == 1
    assert r["real_spend_total"] == 450000.0
    assert r["milestone_on_pace"] is True
    assert v == "Close"  # on pace, so no longer Downgrade for missing the waiver milestone
    assert "logged Spend transaction" in r["caveat"]


def test_card_annual_review_excludes_exempt_and_old_spend_transactions(conn):
    soon = (date.today() + timedelta(days=60)).isoformat()
    lid = card(conn, "Manual fallback card", annual_fee=5000, reward_points=100,
               milestone_spend_target=500000, milestone_spend_current=50000, renewal_date=soon)
    # Balance-exempt adjustment marker and a transaction from over a year before renewal must be ignored.
    conn.execute("""
        INSERT INTO transactions (source_ref_type, dest_ref_type, dest_ref_id, type, amount, transaction_date, is_balance_exempt)
        VALUES ('None', 'Liability', ?, 'Spend', 900000, ?, 1)
    """, (lid, date.today().isoformat()))
    conn.execute("""
        INSERT INTO transactions (source_ref_type, dest_ref_type, dest_ref_id, type, amount, transaction_date, is_balance_exempt)
        VALUES ('None', 'Liability', ?, 'Spend', 900000, ?, 0)
    """, (lid, (date.today() - timedelta(days=400)).isoformat()))
    conn.commit()
    v, r = verdict(conn, lid)
    assert r["spend_source"] == "manual"
    assert r["real_spend_count"] == 0
    assert r["real_spend_total"] == 0.0
    assert r["milestone_on_pace"] is False
    assert v == "Downgrade"
