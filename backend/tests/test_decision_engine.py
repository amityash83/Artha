"""
generate_recommendations()'s emergency-fund/insurance-reserve/villa-fund
checks used to match goals by substring-searching the goal's free-text name
("emergency" in name.lower(), etc.) - a fragile approach documented as a
known gap in Architecture/14-Decision-Engine.md. They now match by
goals.category_id (joined to categories.name) instead, seeded/backfilled in
backend/db.py. These tests confirm the new matching actually works and the
old name-based matching genuinely no longer applies.
"""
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
