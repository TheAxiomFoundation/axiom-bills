import type { BillDiffSection, BillDiffs } from "./api";

const SCOPE_UNVERIFIED = "Stored amendment scope could not be verified from the bill text.";

export function canReadPublishedVariants(diffs: BillDiffs): boolean {
  // Diff snapshots and variant rows are published separately. A partial sync
  // can leave a legacy variant alongside a checked diff that requires review.
  return diffs.scope_checked === true && !(diffs.sections ?? []).some((section) => section.scope_review);
}

function hasAppliedDelta(section: BillDiffSection): boolean {
  return (section.applied_ops?.length ?? 0) > 0 || (section.diff?.length ?? 0) > 0;
}

export function readPublishedDiffs(diffs: BillDiffs | null | undefined): BillDiffs {
  if (!diffs) return { sections: [] };
  const sections = diffs.sections ?? [];
  // Sync runs the source-text verifier. Older snapshots bypassed it, and
  // their stored citation and operation labels alone cannot establish scope.
  if (diffs.scope_checked === true && !sections.some((section) => section.scope_review)) {
    return diffs;
  }
  return {
    ...diffs,
    sections: sections.map((section) => {
      if (diffs.scope_checked === true && !section.scope_review) return section;
      const withoutRuleSpec: BillDiffSection = {
        ...section,
        encoding: null,
        has_rulespec: false,
        encoding_backlog: false,
        ...(section.encoding ? { rulespec_withheld: true } : {}),
      };
      // Only a withheld delta or a recorded review reason changes what the
      // section says. Anything else keeps its stored instructions as-is.
      if (!section.scope_review && !hasAppliedDelta(section)) return withoutRuleSpec;
      const reason = section.scope_review || SCOPE_UNVERIFIED;
      return {
        ...withoutRuleSpec,
        applied_text: section.current_text,
        diff: [],
        applied_ops: [],
        unapplied_ops: [...(section.applied_ops ?? []), ...(section.unapplied_ops ?? [])].map((op) => ({
          ...op,
          note: op.note || reason,
        })),
      };
    }),
  };
}

// Tabs only for sections where we have *something* to show: corpus text,
// an encoding (shown or withheld), or a review reason the sync verifier
// recorded. Unchecked snapshots never carry a review reason, so they get
// exactly main's tabs, without applied deltas or RuleSpec links.
export function diffTabCandidates(sections: BillDiffSection[]): BillDiffSection[] {
  return sections.filter((s) => s.in_corpus || s.encoding || s.rulespec_withheld || s.scope_review);
}

// A "touched" section has amendment language we detected (applied or
// unapplied ops) or an encoding match, shown or withheld.
export function diffTabTouched(s: BillDiffSection): boolean {
  return (s.applied_ops?.length ?? 0) > 0
    || (s.unapplied_ops?.length ?? 0) > 0
    || s.encoding != null
    || s.rulespec_withheld === true;
}
