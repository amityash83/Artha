// Pure reward-rate resolution logic for a hypothetical credit-card
// transaction, extracted out of CreditCards.tsx's calculatorRecommendations
// so it has exactly one home in the frontend instead of being inline inside
// a large useMemo callback.
//
// This is the TypeScript twin of backend/calculations.py's
// resolve_reward_rate() — the two are intentionally kept as close a port of
// each other as the two languages allow, since Artha's live Calculator tab
// runs this client-side (for instant per-keystroke feedback with no network
// round-trip), while Compare Cards' spend-free card-vs-card projection runs
// the Python original server-side. Cross-language drift between these two
// implementations is exactly the failure mode backend/tests/test_reward_
// rate_parity.py exists to catch (it runs the same fixture set through both
// and fails if they ever disagree) — if you change the logic here, mirror
// the change in resolve_reward_rate() too, or the parity test will fail.
//
// See resolve_reward_rate()'s docstring in backend/calculations.py for the
// full rationale behind the cap-clamping and groupLabel pooling behavior;
// it isn't repeated here to avoid the two explanations drifting apart too.

export interface CapRuleLike {
  capPoints?: number;
  period?: string;
  groupLabel?: string;
}

export interface CategoryMultiplierRuleLike {
  category: string;
  multiplier: number;
  isExcluded?: boolean;
  monthlyCapPoints?: number;
  caps?: CapRuleLike[];
}

export interface MilestoneThresholdRuleLike {
  spendThreshold: number;
  bonusPointsRate: number;
  pointsPerSpend: number;
}

export interface ResolveRewardRateResult {
  points: number;
  excluded: boolean;
  milestoneTriggered: boolean;
  capped: boolean;
}

export function resolveRewardRate(
  categoryRules: CategoryMultiplierRuleLike[],
  milestoneRules: MilestoneThresholdRuleLike[],
  currentSpend: number,
  hypotheticalAmount: number,
  basePoints: number,
  baseSpend: number,
  category?: string | null,
  categorySpendMap?: Record<string, number> | null
): ResolveRewardRateResult {
  const matchingRule = category
    ? categoryRules.find(r => r.category.toLowerCase() === category.toLowerCase())
    : undefined;

  if (matchingRule && matchingRule.isExcluded) {
    return { points: 0, excluded: true, milestoneTriggered: false, capped: false };
  }

  const multiplier = matchingRule ? Number(matchingRule.multiplier) : 1.0;

  const projectedSpendTotal = currentSpend + hypotheticalAmount;
  const triggered = milestoneRules
    .filter(r => projectedSpendTotal >= r.spendThreshold)
    .sort((a, b) => b.spendThreshold - a.spendThreshold)[0];

  const milestoneTriggered = !!triggered;
  const rate = triggered ? triggered.bonusPointsRate : basePoints;
  let spendBlock = triggered ? triggered.pointsPerSpend : baseSpend;
  spendBlock = spendBlock > 0 ? spendBlock : 1.0;

  let rawPoints = (hypotheticalAmount / spendBlock) * rate * multiplier;

  let capped = false;
  if (matchingRule) {
    const candidateCaps: number[] = [];
    if (matchingRule.monthlyCapPoints !== undefined) candidateCaps.push(Number(matchingRule.monthlyCapPoints));

    const pooledCaps: CapRuleLike[] = [];
    (matchingRule.caps || []).forEach(capRule => {
      if (capRule.capPoints === undefined) return;
      // A pooled cap still applies as its own ordinary ceiling on this
      // category — pooling below only ADDS an extra, usually-tighter
      // candidate; it never replaces this one.
      candidateCaps.push(Number(capRule.capPoints));
      if (capRule.groupLabel) pooledCaps.push(capRule);
    });

    // Enforce each pooled cap's combined ceiling across every sibling
    // category sharing the same groupLabel, using real per-category spend
    // this cycle. Sibling "already earned" points are estimated at THIS
    // call's resolved card-wide rate/spend-block, since milestone step-up
    // is a card-wide threshold, not per-category — there's no separate
    // historical rate to reconstruct.
    if (pooledCaps.length > 0 && categorySpendMap) {
      pooledCaps.forEach(poolCap => {
        const groupLabel = poolCap.groupLabel;
        const poolCeiling = Number(poolCap.capPoints);
        let consumed = 0;
        categoryRules.forEach(sibling => {
          if (sibling.isExcluded) return;
          const sharesGroup = (sibling.caps || []).some(
            sc => sc.groupLabel === groupLabel && sc.capPoints !== undefined
          );
          if (!sharesGroup) return;
          const siblingSpend = categorySpendMap[sibling.category] || 0;
          if (siblingSpend <= 0) return;
          let siblingPoints = (siblingSpend / spendBlock) * rate * Number(sibling.multiplier);
          const siblingIndividualCaps: number[] = [];
          (sibling.caps || []).forEach(sc => {
            if (sc.capPoints !== undefined && sc.groupLabel !== groupLabel) siblingIndividualCaps.push(Number(sc.capPoints));
          });
          if (sibling.monthlyCapPoints !== undefined) siblingIndividualCaps.push(Number(sibling.monthlyCapPoints));
          if (siblingIndividualCaps.length > 0) siblingPoints = Math.min(siblingPoints, Math.min(...siblingIndividualCaps));
          consumed += siblingPoints;
        });
        candidateCaps.push(Math.max(0, poolCeiling - consumed));
      });
    }

    if (candidateCaps.length > 0) {
      const effectiveCap = Math.min(...candidateCaps);
      if (rawPoints > effectiveCap) {
        rawPoints = effectiveCap;
        capped = true;
      }
    }
  }

  return { points: Math.round(rawPoints), excluded: false, milestoneTriggered, capped };
}
