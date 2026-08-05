"""
POST /api/calculations/cash-flow/simulate used to hardcode its own copy of
debt/savings thresholds (>40%/<20%) and a 70/30 bonus-allocation split that
didn't match the configurable debt_burden_critical_threshold(50)/
target_savings_rate(35) rules CashFlowPlanning.tsx's ratio meters and
decision_engine.py's Loan Prepayment check already read from financial_rules
- a third, inconsistent copy of the same concept (Architecture/15-Roadmap.md's
Backlog). These tests confirm it now reads the same rules instead, and that
overriding them via financial_rules actually changes the endpoint's output.
"""
from fastapi.testclient import TestClient


def _base_payload(**overrides):
    payload = {
        "net_salary": 200000.0,
        "other_income": 0.0,
        "household_expenses": 50000.0,
        "emi": 0.0,
        "insurance_premium": 0.0,
        "investments": 0.0,
        "one_time_expenses": 0.0,
    }
    payload.update(overrides)
    return payload


def test_debt_ratio_warning_uses_configurable_threshold_not_old_hardcoded_forty(test_db_path):
    from backend.main import app

    with TestClient(app) as client:
        # sim_emi/sim_income = 90,000/200,000 = 45% - above the OLD hardcoded
        # 40% threshold, but below the current default configurable
        # debt_burden_critical_threshold (50%). Proves the 40% cutoff is gone.
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload(emi=90000.0))

    assert r.status_code == 200
    data = r.json()
    assert data["simulated"]["debt_ratio"] == 45.0
    assert not any("Debt burden ratio exceeds" in rec for rec in data["recommendations"])


def test_debt_ratio_warning_fires_above_default_fifty_percent_threshold(test_db_path):
    from backend.main import app

    with TestClient(app) as client:
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload(emi=110000.0))

    assert r.status_code == 200
    data = r.json()
    assert data["simulated"]["debt_ratio"] == 55.0
    assert any("Debt burden ratio exceeds 50%" in rec for rec in data["recommendations"])


def test_debt_ratio_threshold_override_actually_changes_the_warning(test_db_path):
    import backend.db as db
    from backend.main import app

    db.init_db()
    conn = db.get_db_connection()
    conn.execute("UPDATE financial_rules SET value = 30.0 WHERE rule_key = 'debt_burden_critical_threshold'")
    conn.commit()
    conn.close()

    with TestClient(app) as client:
        # 45% debt ratio - below the default 50% but above the overridden 30%.
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload(emi=90000.0))

    assert r.status_code == 200
    data = r.json()
    assert any("Debt burden ratio exceeds 30%" in rec for rec in data["recommendations"])


def test_savings_rate_notice_uses_configurable_target_not_old_hardcoded_twenty(test_db_path):
    from backend.main import app

    with TestClient(app) as client:
        # surplus = 200,000 - 50,000 - 0 - 0 - 0 = 150,000; savings_rate = 75% -
        # well above both the old 20% and the current 35% target, so no notice
        # either way. Use a lower-surplus case instead to actually exercise the
        # boundary: household_expenses raised so savings_rate lands at 25% -
        # above the OLD 20% hardcoded threshold, below the current 35% target.
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload(household_expenses=150000.0))

    assert r.status_code == 200
    data = r.json()
    assert data["simulated"]["savings_rate"] == 25.0
    assert any("Savings rate is below your 35% target" in rec for rec in data["recommendations"])


def test_healthy_cash_flow_gets_no_warning_or_notice(test_db_path):
    from backend.main import app

    with TestClient(app) as client:
        # debt_ratio 0%, savings_rate 75% - comfortably on the healthy side of
        # both configurable thresholds.
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload())

    assert r.status_code == 200
    data = r.json()
    assert data["recommendations"] == ["Your cash flow parameters are healthy. Consider mapping extra savings to long-term goals."]


def test_windfall_bonus_recommendation_uses_configurable_split_not_old_hardcoded_seventy_thirty(test_db_path):
    import backend.db as db
    from backend.main import app

    db.init_db()
    conn = db.get_db_connection()
    conn.execute("UPDATE financial_rules SET value = 60.0 WHERE rule_key = 'windfall_prepayment_allocation_pct'")
    conn.commit()
    conn.close()

    with TestClient(app) as client:
        r = client.post("/api/calculations/cash-flow/simulate", json=_base_payload(one_time_bonus=100000.0))

    assert r.status_code == 200
    data = r.json()
    assert any("allocating 60% of the" in rec and "keeping 40%" in rec for rec in data["recommendations"])
