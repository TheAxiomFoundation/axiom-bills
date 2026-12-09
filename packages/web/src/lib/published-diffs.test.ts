import { describe, expect, it } from "vitest";
import mainEraJson from "./__fixtures__/main-era-payloads.json";
import reviewedMalformed from "./__fixtures__/reviewed-malformed-amendment.json";
import type { BillDiffSection, BillDiffs } from "./api";
import { diffTabStatus } from "./diff-status";
import {
  canReadPublishedVariants,
  diffTabCandidates,
  diffTabTouched,
  readPublishedDiffs,
} from "./published-diffs";

// Payloads main's compute_one_bill wrote for synthetic bills. The scraper
// test test_scope_gate_regressions.py recomputes them from main and checks
// this file when the reviewed main commit is available.
const mainEra = mainEraJson as unknown as Record<string, { text: string; payload: BillDiffs }>;

// The tab rule in BillDiffs.tsx on main.
function mainTabs(sections: BillDiffSection[]) {
  const candidates = sections.filter((s) => s.in_corpus || s.encoding);
  const touched = candidates.filter(
    (s) => s.applied_ops.length > 0 || s.unapplied_ops.length > 0 || s.encoding != null,
  );
  return {
    all: candidates.map((s) => s.citation),
    shown: (touched.length > 0 ? touched : candidates).map((s) => s.citation),
  };
}

function tabs(sections: BillDiffSection[]) {
  const candidates = diffTabCandidates(sections);
  const touched = candidates.filter(diffTabTouched);
  return {
    all: candidates.map((s) => s.citation),
    shown: (touched.length > 0 ? touched : candidates).map((s) => s.citation),
  };
}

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

  it("shows the refused instruction and withholds variants after a malformed amendment", () => {
    // Case 11's instruction and tab fields from the checked sync publication.
    const published = readPublishedDiffs({
      ...reviewedMalformed,
      sections: reviewedMalformed.sections.map((fields) => ({
        ...section,
        ...fields,
      })) as BillDiffSection[],
    });

    expect(tabs(published.sections).shown).toEqual(["26 USC 32(a)", "26 USC 32"]);
    expect(canReadPublishedVariants(published)).toBe(false);
    const [, refused] = published.sections;
    expect(diffTabStatus(refused)).toEqual({ tone: "unapplied", label: "not applied" });
    expect(refused.applied_ops).toEqual([]);
    expect(refused.unapplied_ops).toEqual([{
      kind: "strike-insert",
      target: "26 USC 32",
      needle: "Reserved",
      payload: "Kept",
      raw: 'by striking "Reserved" and inserting "Kept"',
      note: "malformed subdivision in amendment header",
    }]);
  });

  it("keeps main's tab eligibility for reviewed sections without corpus text", () => {
    const withoutCorpus = {
      ...section,
      in_corpus: false,
      scope_review: "malformed subdivision in amendment header",
    };
    const [withoutMatch, withheldEncoding] = readPublishedDiffs({
      scope_checked: true,
      sections: [withoutCorpus, { ...withoutCorpus, rulespec_withheld: true }],
    }).sections;

    expect(diffTabCandidates([withoutMatch])).toEqual([]);
    expect(diffTabCandidates([withheldEncoding])).toEqual([withheldEncoding]);
  });
});

describe("main-era payloads from main's compute_one_bill", () => {
  for (const [name, { payload }] of Object.entries(mainEra)) {
    it(`${name}: shows main's tabs with no applied delta or RuleSpec link`, () => {
      const shown = readPublishedDiffs(payload);
      expect(tabs(shown.sections)).toEqual(mainTabs(payload.sections));
      expect(canReadPublishedVariants(payload)).toBe(false);
      for (const section of shown.sections) {
        expect(section.applied_ops).toEqual([]);
        expect(section.diff).toEqual([]);
        expect(section.applied_text).toBe(section.current_text);
        expect(section.encoding).toBeNull();
      }
    });
  }

  it("keeps main's empty state for a section the corpus lacks", () => {
    const { payload } = mainEra.not_in_corpus;
    const [stored] = payload.sections;
    expect(stored.in_corpus).toBe(false);
    expect(stored.encoding).toBeNull();
    const shown = readPublishedDiffs(payload);
    expect(tabs(shown.sections).all).toEqual([]);
    // Main's serializer left this instruction without a note; so does the site.
    expect(shown.sections[0].unapplied_ops).toEqual(stored.unapplied_ops);
  });

  it("annotates only sections whose applied delta was withheld", () => {
    const { payload } = mainEra.code_order;
    const shown = readPublishedDiffs(payload);
    for (const [index, section] of shown.sections.entries()) {
      const stored = payload.sections[index];
      expect(stored.applied_ops.length).toBeGreaterThan(0);
      expect(section.unapplied_ops).toEqual(
        [...stored.applied_ops, ...stored.unapplied_ops].map((op) => ({
          ...op,
          note: op.note || expect.stringContaining("scope could not be verified"),
        })),
      );
    }
  });
});

describe("older payload shapes", () => {
  it("does not throw for a section without operation arrays", () => {
    const legacy = { sections: [{ citation: "26 USC 1", in_corpus: true }] } as unknown as BillDiffs;
    expect(() => readPublishedDiffs(legacy)).not.toThrow();
    const [section] = readPublishedDiffs(legacy).sections;
    expect(section.citation).toBe("26 USC 1");
    expect(diffTabTouched(section)).toBe(false);
  });
});
