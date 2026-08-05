// Runs backend/tests/fixtures/reward_rate_parity_cases.json through the
// TypeScript resolveRewardRate() (src/lib/rewardRate.ts) and prints the
// results as JSON to stdout, one object per fixture case in the same order.
//
// Invoked by backend/tests/test_reward_rate_parity.py, which runs the SAME
// fixture file through Python's resolve_reward_rate() and asserts the two
// sets of results agree — see that file for the full rationale. This script
// has no purpose outside that parity check; it's test infrastructure, not
// part of the shipped app.
//
// Usage: node scripts/reward_rate_parity_harness.js <compiled_js_dir>
// <compiled_js_dir> must contain rewardRate.js, produced by transpiling
// src/lib/rewardRate.ts with plain `tsc` (bypassing the project tsconfig,
// which has noEmit set) — the calling Python test handles that step.

const fs = require('fs');
const path = require('path');

const compiledDir = process.argv[2];
if (!compiledDir) {
  console.error('Usage: node reward_rate_parity_harness.js <compiled_js_dir>');
  process.exit(1);
}

const { resolveRewardRate } = require(path.join(compiledDir, 'rewardRate.js'));

const fixturesPath = path.join(__dirname, '..', 'backend', 'tests', 'fixtures', 'reward_rate_parity_cases.json');
const cases = JSON.parse(fs.readFileSync(fixturesPath, 'utf-8'));

const results = cases.map(c => {
  const r = resolveRewardRate(
    c.category_rules,
    c.milestone_rules,
    c.current_spend,
    c.hypothetical_amount,
    c.base_points,
    c.base_spend,
    c.category,
    c.category_spend_map
  );
  // Remap to the same snake_case keys Python's resolve_reward_rate returns,
  // so the calling test can compare both sides' JSON directly with no
  // per-key translation of its own.
  return {
    name: c.name,
    points: r.points,
    excluded: r.excluded,
    milestone_triggered: r.milestoneTriggered,
    capped: r.capped,
  };
});

process.stdout.write(JSON.stringify(results));
