import backend.db as db


def _table_count(conn, table):
    cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) as c FROM {table}")
    return cur.fetchone()["c"]


def test_init_db_is_idempotent_for_seeded_tables(test_db_path):
    # Turns this session's manual "run init_db() twice, confirm no dupes"
    # verification ritual into an automated check.
    db.init_db()
    conn1 = db.get_db_connection()
    first_counts = {
        table: _table_count(conn1, table)
        for table in ("categories", "financial_rules", "card_variants", "knowledge_articles", "institutions")
    }
    conn1.close()

    # Second run against the same file must not error and must not duplicate rows
    db.init_db()
    conn2 = db.get_db_connection()
    second_counts = {
        table: _table_count(conn2, table)
        for table in ("categories", "financial_rules", "card_variants", "knowledge_articles", "institutions")
    }
    conn2.close()

    assert first_counts == second_counts
    for table, count in first_counts.items():
        assert count > 0, f"{table} should have seeded rows"


def test_init_db_creates_expected_core_tables(initialized_db):
    conn = initialized_db
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    table_names = {row["name"] for row in cur.fetchall()}
    expected = {
        "accounts", "assets", "liabilities", "income", "expenses",
        "goals", "transactions", "categories", "financial_rules",
        "credit_card_details", "insurance_details", "holding_lots",
        "tax_profiles", "card_variants", "knowledge_articles", "ai_settings",
    }
    assert expected.issubset(table_names)


def test_init_db_seeds_exactly_expected_institution_count(initialized_db):
    conn = initialized_db
    assert _table_count(conn, "institutions") == 8


def test_init_db_does_not_seed_a_default_person(initialized_db):
    # people has no unconditional seed row on a genuinely fresh DB — the
    # 'Amit' backfill inserts in db.py only fire inside legacy-migration
    # guards keyed on PRAGMA table_info checks (e.g. accounts missing
    # owner_id), which never apply to a table created fresh via
    # CREATE TABLE IF NOT EXISTS.
    conn = initialized_db
    assert _table_count(conn, "people") == 0


def test_init_db_transactions_allows_spend_and_liability_ref_type(initialized_db):
    # Regression: transactions.type/source_ref_type/dest_ref_type CHECK
    # constraints must accept 'Spend' and 'Liability' after the CHECK-rebuild
    # migration (SQLite can't ALTER a CHECK in place, so this is a full
    # table-rebuild migration — confirm it actually ran and didn't just warn).
    conn = initialized_db
    cur = conn.cursor()
    cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='transactions'")
    schema_sql = cur.fetchone()["sql"]
    assert "'Spend'" in schema_sql
    assert "'Liability'" in schema_sql

    cur.execute("PRAGMA table_info('transactions')")
    cols = [row["name"] for row in cur.fetchall()]
    assert "category_id" in cols


def test_init_db_seeds_reward_engine_expense_categories(initialized_db):
    # The card reward engine's category vocabulary (General/Dining/Travel/
    # Grocery/Utility/Fuel/Rent/Online Shopping) must all exist as real
    # Expense categories so a Spend transaction's category_id and a card's
    # category_rules_json match the same taxonomy.
    conn = initialized_db
    cur = conn.cursor()
    cur.execute("SELECT name FROM categories WHERE entity_type = 'Expense'")
    names = {row["name"] for row in cur.fetchall()}
    expected = {"General", "Dining", "Travel", "Grocery", "Utility", "Fuel", "Rent", "Online Shopping"}
    assert expected.issubset(names)


def test_init_db_converts_manual_statement_spend_to_dated_transaction_once(test_db_path):
    # A card with a pre-existing manually-entered current_statement_spend must
    # get exactly one dated 'Spend' transaction on migration, and running
    # init_db() again must not create a duplicate (idempotency).
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id FROM categories WHERE name = 'Credit Card'")
    cc_cat_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO liabilities (name, category_id, outstanding, owner_id) VALUES ('Legacy Card', ?, 25000, 1)",
        (cc_cat_id,),
    )
    liability_id = cur.lastrowid
    cur.execute(
        "INSERT INTO credit_card_details (liability_id, current_statement_spend) VALUES (?, 12000)",
        (liability_id,),
    )
    conn.commit()
    conn.close()

    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT outstanding FROM liabilities WHERE id = ?", (liability_id,)
    )
    # outstanding must be untouched by the conversion — it already reflected
    # this spend before the ledger existed.
    assert cur.fetchone()["outstanding"] == 25000.0
    cur.execute(
        "SELECT COUNT(*) as c FROM transactions WHERE dest_ref_type = 'Liability' AND dest_ref_id = ? "
        "AND notes = 'Manual statement spend adjustment'",
        (liability_id,),
    )
    assert cur.fetchone()["c"] == 1
    conn.close()

    db.init_db()  # second run must not duplicate the baseline transaction
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) as c FROM transactions WHERE dest_ref_type = 'Liability' AND dest_ref_id = ? "
        "AND notes = 'Manual statement spend adjustment'",
        (liability_id,),
    )
    assert cur.fetchone()["c"] == 1
    conn.close()


def test_init_db_seeds_goal_categories(initialized_db):
    # decision_engine.py's emergency/insurance/villa checks now match goals by
    # category_name rather than substring-searching the free-text name — these
    # three must exist as real Goal categories for that to work at all.
    conn = initialized_db
    cur = conn.cursor()
    cur.execute("SELECT name FROM categories WHERE entity_type = 'Goal'")
    names = {row["name"] for row in cur.fetchall()}
    assert names == {"Emergency Fund", "Insurance Reserve", "Villa Fund"}


def test_init_db_backfills_category_id_for_legacy_name_matched_goals(test_db_path):
    # A goal created before goals.category_id existed relied entirely on
    # substring-matching its name. The one-time backfill must assign the
    # matching new Goal category so it keeps being specially tracked, without
    # ever touching a goal whose category was already explicitly set.
    db.init_db()
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO goals (name, target_amount) VALUES ('My Emergency Fund', 500000)")
    legacy_emergency_id = cur.lastrowid
    cur.execute("INSERT INTO goals (name, target_amount) VALUES ('Villa Down Payment', 2000000)")
    legacy_villa_id = cur.lastrowid
    # A goal whose name would match "insurance" but already has an explicit
    # (different) category set - the backfill must never overwrite this.
    cur.execute("SELECT id FROM categories WHERE name = 'Villa Fund'")
    villa_cat_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO goals (name, target_amount, category_id) VALUES ('Insurance-adjacent Villa Goal', 100000, ?)",
        (villa_cat_id,),
    )
    already_categorized_id = cur.lastrowid
    conn.commit()
    conn.close()

    db.init_db()  # runs the backfill
    conn = db.get_db_connection()
    cur = conn.cursor()

    cur.execute("SELECT c.name FROM goals g JOIN categories c ON g.category_id = c.id WHERE g.id = ?", (legacy_emergency_id,))
    assert cur.fetchone()["name"] == "Emergency Fund"

    cur.execute("SELECT c.name FROM goals g JOIN categories c ON g.category_id = c.id WHERE g.id = ?", (legacy_villa_id,))
    assert cur.fetchone()["name"] == "Villa Fund"

    # Already had an explicit category (Villa Fund) despite a name that would
    # also match "insurance" - must stay exactly as the user set it.
    cur.execute("SELECT c.name FROM goals g JOIN categories c ON g.category_id = c.id WHERE g.id = ?", (already_categorized_id,))
    assert cur.fetchone()["name"] == "Villa Fund"
    conn.close()

    db.init_db()  # second run must not change anything further
    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT category_id FROM goals WHERE id = ?", (legacy_emergency_id,))
    emergency_cat_id = cur.fetchone()["category_id"]
    conn.close()
    assert emergency_cat_id is not None


def test_init_db_seeds_ratio_health_meter_rules(initialized_db):
    # CashFlowPlanning.tsx's ratio meters (Investment Rate, Expense Ratio,
    # Debt Burden, Liquidity Buffer) all read their healthy/critical
    # thresholds from financial_rules now, falling back to these same
    # defaults if a rule is somehow absent - both sides must agree.
    conn = initialized_db
    cur = conn.cursor()
    expected = {
        "investment_rate_healthy_threshold": 20.0,
        "investment_rate_critical_threshold": 10.0,
        "expense_ratio_healthy_threshold": 40.0,
        "expense_ratio_critical_threshold": 60.0,
        "debt_burden_healthy_threshold": 35.0,
        "debt_burden_critical_threshold": 50.0,
        "liquidity_buffer_healthy_months": 6.0,
        "liquidity_buffer_critical_months": 3.0,
    }
    for rule_key, expected_value in expected.items():
        cur.execute("SELECT value, is_enabled FROM financial_rules WHERE rule_key = ?", (rule_key,))
        row = cur.fetchone()
        assert row is not None, f"{rule_key} was not seeded"
        assert row["value"] == expected_value
        assert row["is_enabled"] == 1


def test_init_db_seeds_windfall_prepayment_allocation_rule(initialized_db):
    # simulate_cash_flow's bonus-allocation recommendation reads this instead
    # of its old hardcoded 70/30 split.
    conn = initialized_db
    cur = conn.cursor()
    cur.execute("SELECT value, is_enabled FROM financial_rules WHERE rule_key = 'windfall_prepayment_allocation_pct'")
    row = cur.fetchone()
    assert row is not None
    assert row["value"] == 70.0
    assert row["is_enabled"] == 1
