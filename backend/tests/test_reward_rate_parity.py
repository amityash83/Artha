"""
Cross-language parity check between backend/calculations.py's
resolve_reward_rate() and its TypeScript port, src/lib/rewardRate.ts
(used by the live Calculator tab in CreditCards.tsx for instant,
client-side per-keystroke feedback with no network round-trip).

This exists because the two implementations silently drifted out of sync
during this session's pooled-reward-cap work — a fix had to be hand-ported
a second time after being missed on the first pass. Rather than trust that
every future change to one side remembers to update the other, this test
runs the SAME fixture set (backend/tests/fixtures/reward_rate_parity_cases.json)
through both and fails if they ever disagree.

Requires Node.js and a `tsc` binary on PATH (both already required to build
the frontend at all - see package.json's `build:frontend` / npm scripts).
Skipped automatically if either is unavailable, so this doesn't break a
Python-only CI leg or a machine set up for backend-only work.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

from backend.calculations import resolve_reward_rate

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FIXTURES_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "reward_rate_parity_cases.json")
TS_SOURCE = os.path.join(REPO_ROOT, "frontend", "src", "lib", "rewardRate.ts")
HARNESS_SCRIPT = os.path.join(REPO_ROOT, "scripts", "reward_rate_parity_harness.js")


def _tool_available(name: str) -> bool:
    return shutil.which(name) is not None


requires_node_toolchain = pytest.mark.skipif(
    not (_tool_available("node") and (_tool_available("npx") or _tool_available("tsc"))),
    reason="node/npx not available on PATH - skipping cross-language parity check",
)


@pytest.fixture(scope="module")
def ts_results():
    """Compiles src/lib/rewardRate.ts standalone (bypassing the project's
    noEmit tsconfig, exactly like tsconfig.json's Vite/esbuild build never
    does for this file - see the module docstring) and runs every fixture
    case through it via the Node harness script, returning the parsed JSON
    results list."""
    with open(FIXTURES_PATH, encoding="utf-8") as f:
        cases = json.load(f)

    with tempfile.TemporaryDirectory() as tmp_out:
        compile_cmd = [
            "npx", "tsc", TS_SOURCE,
            "--module", "commonjs", "--target", "es2020",
            "--outDir", tmp_out, "--skipLibCheck",
        ]
        compile_result = subprocess.run(
            compile_cmd, cwd=REPO_ROOT, capture_output=True, text=True,
            shell=(sys.platform == "win32"),
        )
        if compile_result.returncode != 0:
            pytest.fail(
                f"Failed to compile {TS_SOURCE} for the parity check:\n"
                f"{compile_result.stdout}\n{compile_result.stderr}"
            )

        run_result = subprocess.run(
            ["node", HARNESS_SCRIPT, tmp_out],
            cwd=REPO_ROOT, capture_output=True, text=True,
        )
        if run_result.returncode != 0:
            pytest.fail(f"reward_rate_parity_harness.js failed:\n{run_result.stdout}\n{run_result.stderr}")

        ts_by_name = {r["name"]: r for r in json.loads(run_result.stdout)}

    assert set(ts_by_name.keys()) == {c["name"] for c in cases}, (
        "TS harness returned a different set of case names than the fixture file - "
        "did the harness or fixture file change without the other?"
    )
    return ts_by_name


@requires_node_toolchain
def test_python_and_typescript_resolve_reward_rate_agree_on_every_fixture(ts_results):
    with open(FIXTURES_PATH, encoding="utf-8") as f:
        cases = json.load(f)

    assert len(cases) >= 10, "fixture file looks truncated - expected at least 10 parity cases"

    mismatches = []
    for case in cases:
        py_result = resolve_reward_rate(
            case["category_rules"],
            case["milestone_rules"],
            current_spend=case["current_spend"],
            hypothetical_amount=case["hypothetical_amount"],
            base_points=case["base_points"],
            base_spend=case["base_spend"],
            category=case["category"],
            category_spend_map=case.get("category_spend_map"),
        )
        ts_result = ts_results[case["name"]]

        for key in ("points", "excluded", "milestone_triggered", "capped"):
            if py_result[key] != ts_result[key]:
                mismatches.append(
                    f"{case['name']}: Python {key}={py_result[key]!r} != TypeScript {key}={ts_result[key]!r}"
                )

    assert not mismatches, "Python/TypeScript resolve_reward_rate disagreement(s):\n" + "\n".join(mismatches)
