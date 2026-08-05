"""
backend/ai/context.py's build_explain_context() used to resolve a recommendation
purely by rule_key (first match wins) or, failing that, a positional
recommendation_index into a freshly-recomputed generate_recommendations() call
from a separate request. Both are ambiguous/fragile once more than one active
recommendation can share the same rule_key (two loans both due for
prepayment, two insurance policies both due for renewal) or has no rule_key at
all (Villa Fund, Goal Funding violations) - clicking "explain" on the second
card could silently resolve to the first one's explanation instead.

These tests confirm the new (category, related_entity_id) resolution path
disambiguates correctly, and that the older rule_key/recommendation_index
paths still work unchanged for callers that don't send it.
"""
import backend.db as db
from backend.ai.context import build_explain_context


def _category_id(cursor, name):
    cursor.execute("SELECT id FROM categories WHERE name = ?", (name,))
    return cursor.fetchone()["id"]


def _seed_liquid_account(cursor, balance):
    cursor.execute("INSERT INTO institutions (name) VALUES ('Test Bank')")
    inst_id = cursor.lastrowid
    cursor.execute("INSERT INTO accounts (name, institution_id, owner_id) VALUES ('Savings', ?, 1)", (inst_id,))
    account_id = cursor.lastrowid
    cursor.execute("""
        INSERT INTO transactions (source_ref_type, source_ref_id, dest_ref_type, dest_ref_id, type, amount, transaction_date, notes)
        VALUES ('None', NULL, 'Account', ?, 'Credit', ?, '2026-01-01', 'seed balance')
    """, (account_id, balance))


def _seed_loan(cursor, name, outstanding, roi=10.0):
    loan_cat_id = _category_id(cursor, "Personal Loan")
    cursor.execute(
        "INSERT INTO liabilities (name, category_id, outstanding, interest_rate, emi, owner_id) VALUES (?, ?, ?, ?, 10000, 1)",
        (name, loan_cat_id, outstanding, roi),
    )
    return cursor.lastrowid


def test_two_loans_sharing_rule_key_disambiguated_by_related_entity_id(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _seed_liquid_account(cur, 20000000.0)
    first_id = _seed_loan(cur, "Home Loan", 5000000.0)
    second_id = _seed_loan(cur, "Car Loan", 800000.0)
    conn.commit()

    _, prompt_first = build_explain_context(conn, rule_key="high_interest_roi_threshold",
                                             category="Loans", related_entity_id=first_id)
    _, prompt_second = build_explain_context(conn, rule_key="high_interest_roi_threshold",
                                              category="Loans", related_entity_id=second_id)
    conn.close()

    assert "Home Loan" in prompt_first
    assert "Car Loan" not in prompt_first
    assert "Car Loan" in prompt_second
    assert "Home Loan" not in prompt_second


def test_rule_key_alone_still_falls_back_to_first_match_when_no_entity_id_given(test_db_path):
    # Preserves the original behavior for callers that don't send
    # category/related_entity_id at all (e.g. an older cached frontend build,
    # or a check that never produces more than one active rec).
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    _seed_liquid_account(cur, 20000000.0)
    _seed_loan(cur, "First Loan", 5000000.0)
    _seed_loan(cur, "Second Loan", 800000.0)
    conn.commit()

    _, prompt = build_explain_context(conn, rule_key="high_interest_roi_threshold")
    conn.close()

    assert "First Loan" in prompt


def test_villa_fund_resolved_by_related_entity_id_despite_no_rule_key(test_db_path):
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

    _, prompt = build_explain_context(conn, category="Villa Fund", related_entity_id=goal_id)
    conn.close()

    assert "Villa Fund Shortfall" in prompt


def test_recommendation_index_still_works_when_neither_rule_key_nor_entity_id_given(test_db_path):
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    villa_cat_id = _category_id(cur, "Villa Fund")
    cur.execute(
        "INSERT INTO goals (name, target_amount, current_amount, category_id) VALUES (?, ?, ?, ?)",
        ("Dream Home Corpus", 5000000.0, 2000000.0, villa_cat_id),
    )
    conn.commit()

    from backend.decision_engine import generate_recommendations
    recs = generate_recommendations(conn)
    villa_idx = next(i for i, r in enumerate(recs) if r["category"] == "Villa Fund")

    _, prompt = build_explain_context(conn, recommendation_index=villa_idx)
    conn.close()

    assert "Villa Fund Shortfall" in prompt


def test_mismatched_category_and_entity_id_does_not_false_match(test_db_path):
    # related_entity_id alone isn't globally unique (a goal id and a
    # liability id can coincide) - category must also match, or this must
    # fall through to the other resolution paths rather than false-positive.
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

    # Wrong category paired with a real goal_id - must not match the Villa
    # Fund rec just because the id happens to line up.
    _, prompt = build_explain_context(conn, category="Loans", related_entity_id=goal_id)
    conn.close()

    assert "Villa Fund Shortfall" not in prompt
