import json

from backend.decision_engine import generate_recommendations

SYSTEM_PROMPT_BASE = (
    "You are a financial explanation assistant inside Artha, a personal finance app. "
    "All numbers given to you below are already computed by the app's deterministic engine — "
    "never recompute, correct, or second-guess them; only explain them in plain language. "
    "Never invent numbers not given to you. Be concise (2-4 short paragraphs max). "
    "This is educational explanation only, not financial or tax advice."
)


def build_explain_context(conn, rule_key=None, recommendation_index=None, context_note="",
                           category=None, related_entity_id=None):
    """
    Builds a prompt that explains an already-computed recommendation or rule in
    plain language. Never asks the model to compute anything — only to explain
    numbers/messages generate_recommendations() (or financial_rules) already produced.

    Resolution order, most to least specific:
    1. (category, related_entity_id) — unambiguous even when multiple active
       recommendations share the same rule_key (e.g. two loans both qualify
       for prepayment, or two insurance policies are due at once — a bare
       rule_key match below would always silently pick the FIRST one) or have
       no rule_key at all (Villa Fund, Goal Funding violations). category is
       required alongside related_entity_id since entity ids aren't globally
       unique across tables (a goal id and a liability id can coincide).
    2. rule_key alone — the original behavior, kept as a fallback for checks
       that never produce more than one active recommendation at a time
       (Emergency Fund, Insurance Reserve, Debt-Free Liquidity), where this
       was never actually ambiguous.
    3. recommendation_index — a last-resort positional fallback, fragile
       across two separate requests recomputing generate_recommendations()
       independently; superseded by (1) wherever the frontend now sends
       category+related_entity_id.
    """
    cursor = conn.cursor()
    recs = generate_recommendations(conn)
    target = None
    if related_entity_id is not None and category:
        target = next(
            (r for r in recs if r.get("category") == category and r.get("related_entity_id") == related_entity_id),
            None,
        )
    if not target and rule_key:
        target = next((r for r in recs if r.get("rule_key") == rule_key), None)
    if not target and recommendation_index is not None and 0 <= recommendation_index < len(recs):
        target = recs[recommendation_index]

    if not target and rule_key:
        cursor.execute("SELECT * FROM financial_rules WHERE rule_key = ?", (rule_key,))
        rule_row = cursor.fetchone()
        target = dict(rule_row) if rule_row else None

    if not target:
        target = {"message": "No specific figure was provided for this explanation."}

    user_prompt = (
        "Explain this financial recommendation or rule to the user in plain language:\n\n"
        f"{json.dumps(target, default=str)}\n\n"
        + (f"Additional context: {context_note}\n\n" if context_note else "")
        + "Explain what it means and why it matters. Do not suggest a different number than given."
    )
    return SYSTEM_PROMPT_BASE, user_prompt


# Cheap keyword -> data-section heuristic. No embeddings/vector DB — proportionate
# for a personal SQLite app with a handful of entities per user, not a multi-tenant
# RAG system. Falls back to a small default set if nothing matches.
KEYWORD_MAP = {
    "goal": ["goals"], "afford": ["goals", "summary"], "loan": ["liabilities"],
    "emi": ["liabilities"], "debt": ["liabilities"], "card": ["liabilities", "card_variants"],
    "credit card": ["liabilities", "card_variants"], "tax": ["tax_profiles"],
    "invest": ["assets"], "mutual fund": ["assets"], "stock": ["assets"],
    "insurance": ["assets"], "property": ["assets"], "rent": ["assets"],
    "emergency fund": ["accounts", "goals"], "net worth": ["summary"],
    "income": ["income"], "expense": ["expenses"], "budget": ["expenses", "categories"],
}


def _relevant_sections(question: str) -> set:
    q = question.lower()
    matched = set()
    for kw, sections in KEYWORD_MAP.items():
        if kw in q:
            matched.update(sections)
    if not matched:
        matched = {"summary", "goals"}
    return matched


def build_ask_context(conn, question: str):
    """
    Builds a prompt for a free-form question. Pulls only the field-projected,
    length-capped slices of data a simple keyword match suggests are relevant,
    plus a small always-included baseline — never dumps the full /api/init payload.
    """
    cursor = conn.cursor()
    sections = _relevant_sections(question)
    ctx = {}

    cursor.execute("SELECT month, net_worth FROM snapshots ORDER BY month DESC LIMIT 1")
    row = cursor.fetchone()
    ctx["latest_net_worth_snapshot"] = dict(row) if row else {}
    ctx["active_recommendations"] = [
        {k: v for k, v in r.items() if k in ("category", "title", "message")}
        for r in generate_recommendations(conn)[:5]
    ]

    if "goals" in sections:
        # current_amount derived from linked holdings when any exist (matching /api/init),
        # else the manually-entered stored value.
        cursor.execute("""
            SELECT
                name, target_amount,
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
                monthly_contribution, target_date
            FROM goals g
        """)
        ctx["goals"] = [dict(r) for r in cursor.fetchall()]
    if "liabilities" in sections:
        cursor.execute("SELECT name, outstanding, interest_rate, emi FROM liabilities LIMIT 20")
        ctx["liabilities"] = [dict(r) for r in cursor.fetchall()]
    if "accounts" in sections:
        cursor.execute("""
            SELECT a.name, (
                SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t
                WHERE t.dest_ref_type = 'Account' AND t.dest_ref_id = a.id
            ) - (
                SELECT COALESCE(SUM(t.amount), 0.0) FROM transactions t
                WHERE t.source_ref_type = 'Account' AND t.source_ref_id = a.id
            ) AS current_balance
            FROM accounts a LIMIT 20
        """)
        ctx["accounts"] = [dict(r) for r in cursor.fetchall()]
    if "assets" in sections:
        cursor.execute("""
            SELECT a.name, c.name as category_name, a.current_value
            FROM assets a LEFT JOIN categories c ON a.category_id = c.id LIMIT 30
        """)
        ctx["assets"] = [dict(r) for r in cursor.fetchall()]
    if "tax_profiles" in sections:
        # The Tax Planner's saved plans (one per person and year, slot p<person>-<FY>): the
        # figures the person entered, without the month grid. The older Quick estimate
        # figures (tax_profiles) only if no plan exists yet.
        plans = []
        names = {r["id"]: r["name"] for r in cursor.execute("SELECT id, name FROM people").fetchall()}
        for row in cursor.execute("""SELECT slot, content_json FROM tax_planner_drafts WHERE slot GLOB 'p[0-9]*-[0-9][0-9][0-9][0-9]-[0-9][0-9]'
                                     ORDER BY substr(slot, -7) DESC LIMIT 2""").fetchall():
            try:
                content = json.loads(row["content_json"] or "{}")
            except ValueError:
                continue
            person_id = int(row["slot"][1:].split("-", 1)[0])
            inputs = {k: v for k, v in (content.get("inputs") or {}).items() if k not in ("monthly", "salary_monthly")}
            plans.append({"person": names.get(person_id), "financial_year": row["slot"][-7:], "inputs": inputs})
        if plans:
            ctx["tax_plans"] = plans
        else:
            cursor.execute("SELECT * FROM tax_profiles ORDER BY financial_year DESC LIMIT 1")
            row = cursor.fetchone()
            ctx["latest_tax_profile"] = dict(row) if row else {}
    if "card_variants" in sections:
        cursor.execute("SELECT name, issuer, annual_fee, point_value FROM card_variants LIMIT 10")
        ctx["card_library_sample"] = [dict(r) for r in cursor.fetchall()]
    if "expenses" in sections:
        cursor.execute("""
            SELECT c.name as category_name, SUM(e.amount) as total
            FROM expenses e LEFT JOIN categories c ON e.category_id = c.id
            GROUP BY e.category_id LIMIT 20
        """)
        ctx["expenses_by_category"] = [dict(r) for r in cursor.fetchall()]
    if "income" in sections:
        cursor.execute("SELECT source, amount, frequency FROM income LIMIT 20")
        ctx["income"] = [dict(r) for r in cursor.fetchall()]

    user_prompt = (
        f"User question: {question}\n\n"
        f"Relevant financial data (already computed by the app, do not recompute):\n"
        f"{json.dumps(ctx, default=str)}\n\n"
        "Answer using only this data. If something needed to answer isn't in the data provided, say so rather than guessing."
    )
    return SYSTEM_PROMPT_BASE, user_prompt
