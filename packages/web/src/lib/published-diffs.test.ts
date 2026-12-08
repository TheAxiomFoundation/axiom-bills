import { describe, expect, it } from "vitest";
import type { BillDiffSection, BillDiffs } from "./api";
import { canReadPublishedVariants, readPublishedDiffs } from "./published-diffs";

const section: BillDiffSection = {
  citation: "26 USC 32",
  in_corpus: true,
  exact_corpus_match: true,
  sliced_subsection: false,
  matched_corpus_path: "us/statute/26/32",
  heading: "Example credit",
  current_text: "The credit is $600.",
  applied_text: "The credit is $750.",
  diff: [{ kind: "remove", text: "$600" }, { kind: "add", text: "$750" }],
  applied_ops: [{
    kind: "strike-insert", needle: "$600", payload: "$750",
    raw: "by striking $600 and inserting $750",
  }],
  unapplied_ops: [],
  has_rulespec: false,
  encoding: null,
  axiom_url: null,
  source_url: null,
};

describe("readPublishedDiffs", () => {
  it("shows corpus facts and unapplied instructions for a legacy snapshot", () => {
    const legacy = { sections: [section] };
    const [result] = readPublishedDiffs(legacy).sections;
    expect(canReadPublishedVariants(legacy)).toBe(false);
    expect(result.matched_corpus_path).toBe(section.matched_corpus_path);
    expect(result.current_text).toBe(section.current_text);
    expect(result.applied_text).toBe(section.current_text);
    expect(result.diff).toEqual([]);
    expect(result.applied_ops).toEqual([]);
    expect(result.unapplied_ops).toEqual([{
      ...section.applied_ops[0],
      note: expect.stringContaining("scope could not be verified"),
    }]);
  });

  it("shows an applied edit after publication verification", () => {
    const checked = { sections: [section], scope_checked: true };
    expect(readPublishedDiffs(checked)).toBe(checked);
    expect(canReadPublishedVariants(checked)).toBe(true);
  });

  it("keeps review instructions and corpus facts without an encoding attribution", () => {
    const reason = "note edits are review-only until note scope is grammar-proven";
    const checked: BillDiffs = {
      scope_checked: true,
      sections: [{
        ...section,
        has_rulespec: true,
        encoding: {
          repo: "rulespec-us", kind: "statute", citation: "26 USC 32",
          file_path: "statutes/26/32.yaml", github_url: "https://example.test/synthetic",
        },
        scope_review: reason,
      }],
    };
    const [result] = readPublishedDiffs(checked).sections;
    expect(result.encoding).toBeNull();
    expect(result.current_text).toBe(section.current_text);
    expect(result.unapplied_ops[0].note).toBe(reason);
    expect(canReadPublishedVariants({ ...checked, sections: [...checked.sections, section] }))
      .toBe(false);
  });
});
