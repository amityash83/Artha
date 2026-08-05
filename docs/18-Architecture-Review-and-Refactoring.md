# 18-Architecture-Review-and-Refactoring.md

> **Review note (added after cross-checking against the shipped
> codebase):** this document was written against the `docs/` vision
> suite, not the actual implementation, and some of its assumptions
> about the current system are now out of date — flagged inline below
> where that matters. The still-valid ideas (Decision Engine layering,
> a shared formula library, config-over-code) are tracked as a Backlog
> item in `Architecture/15-Roadmap.md` so they don't stay orphaned here.

## Purpose

This document captures architectural improvements identified after
reviewing the current Artha documentation suite.

The objective is **not** to redesign Artha, but to make the architecture
more generic, reusable and maintainable.

------------------------------------------------------------------------

# Overall Assessment

Current Architecture: **9.5 / 10**

Strengths

-   Excellent document separation
-   Strong Domain Driven Design
-   Good normalization
-   Clear distinction between Business Objects and Database
-   Good AI vision
-   Comprehensive documentation

The remaining work is mainly architectural refinement.

------------------------------------------------------------------------

# 1. Introduce a Decision Engine

> **Done, in a scoped form.** `backend/decision_engine.py`'s
> `generate_recommendations()` is now split into Policy (one
> `resolve_policy_value()` helper resolving `financial_rules` thresholds),
> Decision (`_decide_X()` per check, returning structured verdicts with no
> strings), and Recommendation (`_recommend_X()` per check, pure string
> formatting) layers — all within the same file, not separate
> modules/services, and without a Monthly Snapshot layer (see §3's note:
> that would be a real reversal of the live-derived-balance design, not a
> formalization of it). Zero external behavior change — same recommendation
> dicts, same wording, same order — verified by 24 new tests plus a
> domain-review pass. See `Architecture/15-Roadmap.md`'s Backlog for the
> full writeup and the three related findings deliberately left out of
> scope (a duplicate check in `Dashboard.tsx`, a third inconsistent
> hardcoded-threshold copy in `simulate_cash_flow`, and two pre-existing
> consumer-side fragilities in how recommendations are addressed).

Current flow

Financial Policies ↓ Recommendation Engine

Recommended flow

Monthly Snapshot ↓ Policy Engine ↓ Decision Engine ↓ Recommendation
Engine ↓ Dashboard

## Responsibilities

### Policy Engine

-   Reads user configuration
-   Calculates targets
-   Calculates priorities
-   Evaluates completion

Output:

-   Current Targets
-   Active Policies
-   Goal Status

------------------------------------------------------------------------

### Decision Engine

Consumes

-   Snapshot
-   Policies
-   Goals

Produces

-   Surplus
-   Funding Priority
-   Allocation Plan
-   Recommendation Requests

The Recommendation Engine should never perform financial calculations.

------------------------------------------------------------------------

# 2. Recommendation Engine becomes Stateless

Current

Recommendation Engine contains calculations.

Recommended

Recommendation Engine should only convert Decision Engine output into
user-readable advice.

Input

-   Recommendation Request

Output

-   Recommendation Card
-   Alert
-   Action
-   Explanation

------------------------------------------------------------------------

# 3. Introduce Financial Snapshot

> **Out of date.** In the shipped implementation, Artha's own
> double-entry `transactions` ledger is the live source of truth —
> account balances, credit card outstanding, and cycle spend are all
> derived fresh from it on every read, with no stored/cached snapshot
> anywhere. MMEx only appears as a one-time CSV importer for backfilling
> historical opening balances, not an ongoing sync relationship. A
> Monthly Snapshot layer would be a real reversal of that design, not a
> formalization of something already implicit — worth pursuing only if
> a concrete problem (performance at scale, an offline-snapshot need)
> motivates it, not as a default refinement.

MMEx remains the source of truth.

Artha should never continuously synchronize.

Monthly Snapshot becomes the planning dataset.

Snapshot contains

-   Income
-   Expenses
-   Assets
-   Liabilities
-   Investments
-   Loans
-   Credit Cards
-   Insurance
-   Goals

Everything else derives from this.

------------------------------------------------------------------------

# 4. Separate Platform from Personal Strategy

Platform Documentation

-   Financial Concepts
-   Business Object Model
-   Relationship Model
-   Domain Model
-   Database
-   API

Personal Strategy

-   Financial Policies
-   User Configuration
-   Recommendation Rules

The platform should never contain Amit-specific assumptions.

------------------------------------------------------------------------

# 5. Create Formula Library

Move mathematical formulas into dedicated documents.

Example

docs/formulas/

-   Loan.md
-   NetWorth.md
-   GoalProgress.md
-   Rewards.md
-   CAGR.md
-   XIRR.md
-   AssetAllocation.md

Architecture documents should reference formulas instead of embedding
them repeatedly.

------------------------------------------------------------------------

# 6. Modular Recommendation Evaluators

Instead of one Recommendation Engine, implement evaluators.

-   Cash Evaluator
-   Loan Evaluator
-   Investment Evaluator
-   Insurance Evaluator
-   Credit Card Evaluator
-   Goal Evaluator
-   Tax Evaluator

Each evaluator returns

-   Priority
-   Recommendation
-   Reason
-   Supporting Data
-   Confidence

------------------------------------------------------------------------

# 7. Generic Goal Interface

> **Partially already true.** The shipped `goals` table is already one
> shared table used identically for every goal type (Emergency Fund,
> Retirement, Villa, etc.) — the gap is narrower than "introduce a
> generic interface": it's missing explicit `completion_rule`/
> `funding_rule`/`enabled` fields (funding today is a `funding_sources_
> json` blob + a `goal_holdings` mapping table), and — per
> `Architecture/14-Decision-Engine.md`'s Known Gaps — goal-specific
> *checks* in `decision_engine.py` match by substring search on the
> goal's name (`"emergency" in name.lower()`) rather than a structured
> type field, which is the more concrete, already-documented version of
> this problem.

Every goal should expose

-   Current Value
-   Target Value
-   Target Type
-   Completion Rule
-   Funding Rule
-   Priority
-   Enabled

Examples

Emergency Fund

Liquid Fund

Loan Closure

Villa Reserve

Retirement

Education

The Allocation Engine should treat every goal identically.

------------------------------------------------------------------------

# 8. Configuration instead of Code

Avoid

if liquidFund \< 300000

Instead

target = PolicyEngine.getTarget("Liquid Fund")

Every threshold must come from configuration.

------------------------------------------------------------------------

# 9. AI Separation

Split current AI document into

15-AI-Architecture.md

Contains

-   RAG
-   Embeddings
-   Local Models
-   Context
-   Prompt Construction

16-AI-Agents.md

Contains

-   Wealth Coach
-   Loan Advisor
-   Reward Advisor
-   Retirement Planner
-   Portfolio Advisor

Infrastructure and Agents should remain independent.

------------------------------------------------------------------------

# 10. Long-term Vision

Artha is not an accounting application.

MMEx performs accounting.

Artha performs

-   Planning
-   Simulation
-   Recommendation
-   Optimization
-   Forecasting
-   Decision Support

This boundary should remain unchanged.

------------------------------------------------------------------------

# Suggested Documentation Structure

> **Don't renumber yet.** This proposes a third numbering scheme on top
> of two that already exist in this repo: `docs/`'s current 00–17, and
> `Architecture/`'s independent, actively-maintained 00–16 (which
> already has its own Decision Engine doc at `14`, AI Architecture at
> `07`, and Roadmap at `15` — different content, different numbers).
> Resolve which tree is canonical (see the note at the top of
> `docs/README.md`) before renumbering either one.

00. Financial Concepts
01. Business Object Model
02. Relationship Model
03. Domain Model
04. System Business Rules
05. Financial Policies
06. User Configuration
07. Decision Engine
08. Recommendation Engine
09. Workflows
10. Database
11. API
12. User Experience
13. Screen Specifications
14. UI Design System
15. Form Engine
16. AI Architecture
17. AI Agents
18. Automation
19. Formula Library
20. Architecture Review
21. Roadmap

------------------------------------------------------------------------

# Final Recommendation

The existing architecture is already strong enough to build a
production-quality application.

Future development should focus on keeping the application data-driven.

Whenever a new feature is introduced, ask:

1.  Is this a domain concept?
2.  Is this configuration?
3.  Is this a policy?
4.  Is this a decision?
5.  Is this a recommendation?
6.  Is this presentation?

If these six questions are consistently applied, the architecture will
remain clean and extensible for years.
