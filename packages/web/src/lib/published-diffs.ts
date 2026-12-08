import type { BillDiffs } from "./api";

const SCOPE_UNVERIFIED = "Stored amendment scope could not be verified from the bill text.";

export function canReadPublishedVariants(diffs: BillDiffs): boolean {
  // Diff snapshots and variant rows are published separately. A partial sync
  // can leave a legacy variant alongside a checked diff that requires review.
  return diffs.scope_checked === true && !diffs.sections.some((section) => section.scope_review);
}

export function readPublishedDiffs(diffs: BillDiffs | null | undefined): BillDiffs {
  if (!diffs) return { sections: [] };
  // Sync runs the source-text verifier. Older snapshots bypassed it, and
  // their stored citation and operation labels alone cannot establish scope.
  if (diffs.scope_checked === true && !diffs.sections.some((section) => section.scope_review)) {
    return diffs;
  }
  return {
    ...diffs,
    sections: diffs.sections.map((section) => {
      if (diffs.scope_checked === true && !section.scope_review) return section;
      return {
        ...section,
        encoding: null,
        has_rulespec: false,
        encoding_backlog: false,
        applied_text: section.current_text,
        diff: [],
        applied_ops: [],
        unapplied_ops: [...section.applied_ops, ...section.unapplied_ops].map((op) => ({
          ...op,
          note: op.note || section.scope_review || SCOPE_UNVERIFIED,
        })),
      };
    }),
  };
}
