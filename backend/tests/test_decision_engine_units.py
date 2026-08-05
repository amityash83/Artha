"""
Direct unit tests for backend/decision_engine.py's `_decide_X` functions —
the Decision layer introduced by the Policy/Decision/Recommendation split
(see Architecture/15-Roadmap.md's Backlog "Decision Engine layering" entry).

These are plain dict-in/dict-out tests with NO database connection at all,
demonstrating the testability the layering unlocks: before this refactor,
the only way to exercise this logic was through generate_recommendations()
end-to-end via a real SQLite connection (see test_decision_engine.py, which
remains the behavioral regression suite for the full pipeline).

Three representative picks covering the three distinct verdict shapes:
- _decide_emergency_fund: plain threshold check, returns a single dict.
- _decide_loan_prepayments: per-item list, heaviest arithmetic.
- _decide_debt_free_liquidity: the None-sentinel gating pattern.
"""
import backend.decision_engine as decision_engine

DEFAULT_POLICY = {
    "min_emergency_fund": 1500000.0,
    "insurance_reserve_target": 300000.0,
    "debt_free_liquidity_target": 3000000.0,
    "high_interest_roi_threshold": 7.5,
    "prepayment_min_liquid_buffer": 50000.0,
    "insurance_renewal_alert_days": 30.0,
    "prepayment_allocation_pct": 50.0,
}


def test_decide_emergency_fund_deficit_with_no_goal_falls_back_to_total_liquid():
    v = decision_engine._decide_emergency_fund(goals=[], total_liquid=500000.0, policy=DEFAULT_POLICY)
    assert v["tier"] == "deficit"
    assert v["gap"] == 1000000.0
    assert v["rule_key"] == "min_emergency_fund"


def test_decide_emergency_fund_building_when_above_min_but_below_own_goal_target():
    goals = [{"category_name": "Emergency Fund", "current_amount": 1600000.0, "target_amount": 2000000.0}]
    v = decision_engine._decide_emergency_fund(goals, total_liquid=0.0, policy=DEFAULT_POLICY)
    assert v["tier"] == "building"
    assert v["gap"] == 400000.0


def test_decide_emergency_fund_healthy_when_goal_fully_funded():
    goals = [{"category_name": "Emergency Fund", "current_amount": 2000000.0, "target_amount": 2000000.0}]
    v = decision_engine._decide_emergency_fund(goals, total_liquid=0.0, policy=DEFAULT_POLICY)
    assert v["tier"] == "healthy"
    assert v["gap"] == 0.0


def test_decide_loan_prepayments_returns_prepay_tier_with_correct_arithmetic():
    loans = [{"id": 1, "name": "Home Loan", "lender": "Bank A", "roi": 9.0, "outstanding": 5000000.0}]
    v = decision_engine._decide_loan_prepayments(loans, total_liquid=20000000.0, policy=DEFAULT_POLICY)
    assert len(v) == 1
    assert v[0]["tier"] == "prepay"
    assert v[0]["loan_id"] == 1
    # free_liquid = 20,000,000 - 1,500,000 = 18,500,000; prepay_amount = min(18,500,000 * 0.5, 5,000,000)
    assert v[0]["free_liquid"] == 18500000.0
    assert v[0]["prepay_amount"] == 5000000.0  # capped by outstanding, not the 50% share
    assert v[0]["rule_key"] == "high_interest_roi_threshold"


def test_decide_loan_prepayments_returns_hold_tier_when_liquidity_buffer_not_met():
    loans = [{"id": 2, "name": "Car Loan", "lender": "Bank B", "roi": 9.0, "outstanding": 500000.0}]
    v = decision_engine._decide_loan_prepayments(loans, total_liquid=1500000.0, policy=DEFAULT_POLICY)
    assert len(v) == 1
    # free_liquid = 1,500,000 - 1,500,000 = 0, not > prepayment_min_liquid_buffer (50,000)
    assert v[0]["tier"] == "hold"
    assert v[0]["loan_id"] == 2
    assert "prepay_amount" not in v[0]


def test_decide_loan_prepayments_excludes_loans_below_roi_threshold():
    loans = [{"name": "Cheap Loan", "lender": "Bank C", "roi": 5.0, "outstanding": 500000.0}]
    v = decision_engine._decide_loan_prepayments(loans, total_liquid=20000000.0, policy=DEFAULT_POLICY)
    assert v == []


def test_decide_loan_prepayments_excludes_fully_paid_loans():
    loans = [{"name": "Paid Off Loan", "lender": "Bank D", "roi": 9.0, "outstanding": 0.0}]
    v = decision_engine._decide_loan_prepayments(loans, total_liquid=20000000.0, policy=DEFAULT_POLICY)
    assert v == []


def test_decide_debt_free_liquidity_returns_none_when_loans_outstanding():
    v = decision_engine._decide_debt_free_liquidity(total_liquid=10000000.0, total_loans_outstanding=1.0, policy=DEFAULT_POLICY)
    assert v is None


def test_decide_debt_free_liquidity_below_target_when_no_loans():
    v = decision_engine._decide_debt_free_liquidity(total_liquid=1000000.0, total_loans_outstanding=0.0, policy=DEFAULT_POLICY)
    assert v is not None
    assert v["tier"] == "below_target"
    assert v["gap"] == 2000000.0


def test_decide_debt_free_liquidity_achieved_when_no_loans():
    v = decision_engine._decide_debt_free_liquidity(total_liquid=5000000.0, total_loans_outstanding=0.0, policy=DEFAULT_POLICY)
    assert v is not None
    assert v["tier"] == "achieved"
    assert v["gap"] == 0.0
