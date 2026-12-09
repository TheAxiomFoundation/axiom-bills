// Frontend data layer — talks to Supabase directly via @supabase/supabase-js.
// The shapes below are the same the FastAPI service used to return so
// page components don't change. All the formatting (matched_encodings,
// matched_corpus, sponsors-as-objects, action+version coalescing) is
// derived client-side from the Supabase rows.

import { supabase } from "./supabase";
import type { RulespecGraph } from "./graph/rulespec-graph";
import { canReadPublishedVariants, readPublishedDiffs } from "./published-diffs";
import type { BillReconciliationRow, TopicDiff } from "./reconcile/schema";
import { sanitizeLayerDiff } from "./reconcile/schema";

export type { BillReconciliationRow } from "./reconcile/schema";

export type Coverage = "full" | "stub" | "planned";

export type Jurisdiction = {
  code: string;
  name: string;
  level: "federal" | "state";
  coverage: Coverage;
  source_url: string;
  bill_count: number;
  enacted_count: number;
  last_scraped_at: string | null;
};

export type CoverageSummary = {
  totals: { full: number; stub: number; planned: number };
  states: Jurisdiction[];
};

export type BillKind =
  | "substantive" | "placeholder" | "ceremonial"
  | "appropriations" | "procedural" | "vehicle" | "unknown";

export const ALL_KINDS: BillKind[] = [
  "substantive", "placeholder", "ceremonial",
  "appropriations", "procedural", "vehicle", "unknown",
];

export type Relevance =
  | "any" | "touches_corpus" | "touches_rulespec" | "needs_new_encoding";

export type NormalizedStatus =
  | "introduced" | "in_committee" | "passed_chamber" | "passed_both"
  | "enrolled" | "signed" | "enacted" | "vetoed" | "veto_overridden"
  | "failed" | "unknown";

export type MatchedEncoding = {
  repo: string;
  kind: "statute" | "regulation" | "policy";
  citation: string;
  file_path: string;
  github_url: string;
};

export type MatchedCorpus = {
  citation: string;
  citation_path: string;
  heading: string | null;
  // Null when a refresh kept this section from an earlier run because
  // the corpus no longer serves it: there is no Axiom page to link to.
  axiom_url: string | null;
};

export type BillRow = {
  id: string;
  number: string;
  title: string | null;
  chamber: string;
  kind: BillKind;
  current_status: NormalizedStatus;
  current_status_at: string | null;
  latest_action_at: string | null;
  first_seen_at: string;
  source_url: string;
  session_name: string;
  matched_encodings: MatchedEncoding[];
  matched_corpus: MatchedCorpus[];
};

export type KindCounts = Record<BillKind, number>;

export type BillVersionFormat = { format: string; source_url: string; label: string };

export type BillAction = {
  occurred_at: string;
  chamber: string | null;
  action_text: string;
  normalized_status: NormalizedStatus | null;
  source_url: string | null;
  versions: BillVersionFormat[];
};

export type BillVersion = {
  label: string;
  source_url: string;
  format: string;
  fetched_at: string | null;
};

export type UnclaimedVersion = {
  stage: string;
  stage_label: string;
  formats: BillVersionFormat[];
};

export type BillDetail = BillRow & {
  jurisdiction: string;
  jurisdiction_name: string;
  kind: BillKind;
  // Materialized relevance flags (same columns the list filters use):
  // the bill amends encoded rulespec files / adds provisions to an
  // encoded program area that no rule file covers yet.
  touches_rulespec: boolean;
  needs_new_encoding: boolean;
  summary: string | null;
  subjects: string[];
  sponsors: { name: string; role?: string; party?: string; district?: string }[];
  actions: BillAction[];
  versions: BillVersion[];
  unclaimed_versions: UnclaimedVersion[];
  texts: { version_label: string; format: string; text: string; fetched_at: string }[];
};

export type ExtractedCitation = {
  raw: string;
  citation: string;
  source: "title" | "summary" | "text" | "action";
};

export type AxiomEncoding = {
  jurisdiction: string;
  repo: string;
  kind: "statute" | "regulation" | "policy";
  citation: string;
  file_path: string;
};

export type DiffBlock = { kind: "equal" | "add" | "remove"; text: string };

export type AmendmentOp = {
  kind: "strike-insert" | "add-end" | "replace-all" | "strike";
  needle: string;
  payload: string;
  raw: string;
  // Present on unapplied ops: why the applier declined (scope not
  // located, needle not found, ambiguous match, …).
  note?: string;
};

export type BillDiffSection = {
  citation: string;
  in_corpus: boolean;
  exact_corpus_match: boolean;
  sliced_subsection: boolean;
  matched_corpus_path: string | null;
  heading: string | null;
  citation_path?: string;
  current_text: string | null;
  applied_text: string | null;
  diff: DiffBlock[];
  applied_ops: AmendmentOp[];
  unapplied_ops: AmendmentOp[];
  has_rulespec: boolean;
  encoding: {
    repo: string;
    kind: "statute" | "regulation" | "policy";
    citation: string;
    file_path: string;
    github_url: string;
  } | null;
  // Ops target an encoded program area but affect no existing rule file
  // — the new provision belongs to the encoder backlog.
  encoding_backlog?: boolean;
  axiom_url: string | null;
  source_url: string | null;
  // Set when the live corpus no longer answered for this section and the
  // refresh kept what an earlier run had matched. The text is from
  // `corpus_text_as_of`, not from today's corpus. That is when the text
  // was fetched from the corpus when `corpus_text_as_of_exact` is true.
  // When it is false the date is only a bound: the text comes from a
  // refresh that started on or before it.
  corpus_stale?: boolean;
  corpus_text_as_of?: string | null;
  corpus_text_as_of_exact?: boolean;
  // The bill's instructions parse differently now than when the text was
  // kept, so the stored diff was dropped and no operation is applied.
  corpus_diff_dropped?: boolean;
  // When `current_text` was fetched from the corpus.
  corpus_fetched_at?: string | null;
  scope_review?: string;
  // Set by readPublishedDiffs when it withholds this section's encoding
  // from an unverified snapshot, so the section keeps main's tab.
  rulespec_withheld?: boolean;
};

export type BillDiffs = { sections: BillDiffSection[]; scope_checked?: boolean };

export type VariantTier = "substitution" | "list" | "structural" | "no_op";

export type RuleVariant = {
  id: string;
  file_path: string;
  tier: VariantTier;
  patched_rule_names: string[];
  baseline_yaml: string | null;
  patched_yaml: string | null;
  diff_summary: string | null;
  note: string | null;
  effective_from: string | null;
  proposed_by: "auto" | "llm" | null;
  proposed_model: string | null;
  encoding: {
    repo: string;
    citation: string;
    github_url: string;
  } | null;
};

export type RecentRow = {
  id: string;
  jurisdiction: string;
  jurisdiction_name: string;
  jurisdiction_level: "federal" | "state";
  number: string;
  title: string | null;
  current_status: NormalizedStatus;
  current_status_at: string | null;
  source_url: string;
};

// ─── Internal helpers ───────────────────────────────────────────────

function buildMatchedForBill(diffs: BillDiffs | null) {
  // matched_encodings: an encoding counts as "touched" when the bill
  // has a PARSED amendment op (applied or unapplied) against a section
  // whose citation matches. A bill that merely cites §X in a findings/
  // definitions clause doesn't force a re-encode; but an instruction
  // the applier couldn't verify against corpus text is still a real
  // amendment and must not vanish from the trigger.
  const matched_encodings: MatchedEncoding[] = [];
  const seenE = new Set<string>();
  if (diffs) {
    for (const sec of diffs.sections) {
      if (!sec.encoding) continue;
      if (sec.applied_ops.length === 0 && sec.unapplied_ops.length === 0) continue;
      if (seenE.has(sec.encoding.file_path)) continue;
      seenE.add(sec.encoding.file_path);
      matched_encodings.push(sec.encoding);
    }
  }

  // matched_corpus: corpus rows the bill amends (parsed ops, applied or
  // not). Pure cross-references still don't count.
  const matched_corpus: MatchedCorpus[] = [];
  const seenC = new Set<string>();
  if (diffs) {
    for (const sec of diffs.sections) {
      if (!sec.in_corpus || !sec.citation_path) continue;
      if (sec.applied_ops.length === 0 && sec.unapplied_ops.length === 0) continue;
      if (seenC.has(sec.citation_path)) continue;
      seenC.add(sec.citation_path);
      matched_corpus.push({
        citation: sec.citation,
        citation_path: sec.citation_path,
        heading: sec.heading,
        axiom_url: sec.axiom_url,
      });
    }
  }

  return { matched_encodings, matched_corpus };
}

// ─── Top-level API ──────────────────────────────────────────────────

async function jurisdictions(): Promise<Jurisdiction[]> {
  // Single query against the bills.jurisdiction_summary view, which
  // pre-aggregates bill_count, enacted_count and last_scraped_at in SQL.
  const { data, error } = await supabase
    .from("jurisdiction_summary")
    .select("code, name, level, coverage, source_url, bill_count, enacted_count, last_scraped_at")
    .order("code");
  if (error) throw error;
  return (data ?? []).map((j) => ({
    code: j.code, name: j.name, level: j.level as "federal" | "state",
    coverage: j.coverage as Coverage, source_url: j.source_url,
    bill_count: j.bill_count ?? 0,
    enacted_count: j.enacted_count ?? 0,
    last_scraped_at: j.last_scraped_at ?? null,
  }));
}

async function coverage(): Promise<CoverageSummary> {
  const states = (await jurisdictions())
    .filter((j) => j.level === "state")
    .sort((a, b) => a.name.localeCompare(b.name));
  const totals = { full: 0, stub: 0, planned: 0 };
  for (const state of states) totals[state.coverage] += 1;
  return { totals, states };
}

async function kindCounts(code: string): Promise<KindCounts> {
  const out = {} as KindCounts;
  // Build a fresh query per kind: supabase-js builders are mutable, so
  // sharing one and calling .eq("kind", k) seven times stacks seven
  // mutually-exclusive filters onto the same request (= zero counts).
  await Promise.all(ALL_KINDS.map(async (k) => {
    const { count } = await supabase
      .from("bills")
      .select("id", { count: "exact", head: true })
      .eq("jurisdiction", code)
      .eq("kind", k);
    out[k] = count ?? 0;
  }));
  return out;
}

// Best-effort matched summary for a page of bills, computed server-side by
// the bills.bill_list_summary view (never ships diffs over the wire). If the
// view isn't present yet, or the call fails, we degrade gracefully: the list
// still renders, just without the Corpus/RuleSpec chips. Bounded to the ids
// actually on screen so the jsonb work stays cheap.
type MatchedSummary = { matched_encodings: MatchedEncoding[]; matched_corpus: MatchedCorpus[] };

async function fetchMatchedSummary(ids: string[]): Promise<Map<string, MatchedSummary>> {
  const out = new Map<string, MatchedSummary>();
  if (ids.length === 0) return out;
  try {
    const { data, error } = await supabase
      .from("bill_list_summary")
      .select("id, matched_encodings, matched_corpus")
      .in("id", ids);
    if (error || !data) return out;
    for (const r of data as any[]) {
      const matched_corpus = (r.matched_corpus ?? []) as MatchedCorpus[];
      out.set(r.id, {
        matched_encodings: (r.matched_encodings ?? []) as MatchedEncoding[],
        matched_corpus,
      });
    }
  } catch {
    // Network/transient/view-missing — list renders without matched chips.
  }
  return out;
}

export const BILLS_PAGE_SIZE = 500;

async function bills(
  code: string,
  opts: {
    status?: NormalizedStatus; kind?: BillKind[]; relevance?: Relevance;
    offset?: number;
  } = {},
): Promise<{
  bills: BillRow[]; applied_kinds: BillKind[]; applied_relevance: Relevance;
  has_more: boolean;
}> {
  // The list query stays deliberately lean: it must NOT select the heavy
  // `diffs` JSONB or embed every action. Pulling diffs for up to 500 rows
  // blew past Supabase's statement timeout on large jurisdictions (federal)
  // and returned a 500. The derived matched_* data comes from a cheap
  // server-side summary instead (see fetchMatchedSummary).
  let q = supabase
    .from("bills")
    .select(`
      id, number, title, chamber, kind, current_status, current_status_at,
      first_seen_at, source_url, session_id,
      sessions:session_id (name)
    `)
    .eq("jurisdiction", code);

  if (opts.status) q = q.eq("current_status", opts.status);
  const kinds = opts.kind && opts.kind.length ? opts.kind : ALL_KINDS;
  q = q.in("kind", kinds);
  // Relevance filters server-side on the materialized flags. Filtering
  // client-side over the 500-row window silently returned nothing when
  // the matching bills' last actions fell outside the newest 500.
  if (opts.relevance === "touches_corpus") q = q.eq("touches_corpus", true);
  if (opts.relevance === "touches_rulespec") q = q.eq("touches_rulespec", true);
  if (opts.relevance === "needs_new_encoding") q = q.eq("needs_new_encoding", true);
  q = q.order("current_status_at", { ascending: false, nullsFirst: false });
  // Stable secondary key so pagination windows don't overlap when many
  // bills share the same current_status_at.
  q = q.order("id", { ascending: true });

  const offset = opts.offset ?? 0;
  const { data: rows, error } = await q.range(offset, offset + BILLS_PAGE_SIZE - 1);
  if (error) throw error;

  const matched = await fetchMatchedSummary((rows ?? []).map((r: any) => r.id));

  const relevance: Relevance = opts.relevance ?? "any";
  const billsOut: BillRow[] = [];
  for (const r of rows ?? []) {
    // Relevance is already filtered server-side on the materialized
    // flags; don't re-filter on the best-effort matched summary here —
    // if that fetch fails, every row would vanish.
    const m = matched.get(r.id) ?? { matched_encodings: [], matched_corpus: [] };
    billsOut.push({
      id: r.id, number: r.number, title: r.title, chamber: r.chamber,
      kind: r.kind as BillKind,
      current_status: r.current_status as NormalizedStatus,
      current_status_at: r.current_status_at,
      latest_action_at: r.current_status_at ?? null,
      first_seen_at: r.first_seen_at,
      source_url: r.source_url,
      session_name: (r as any).sessions?.name ?? "",
      matched_encodings: m.matched_encodings,
      matched_corpus: m.matched_corpus,
    });
  }
  return {
    bills: billsOut,
    applied_kinds: kinds,
    applied_relevance: relevance,
    has_more: (rows ?? []).length === BILLS_PAGE_SIZE,
  };
}

async function bill(id: string): Promise<BillDetail> {
  const { data: r, error } = await supabase
    .from("bills")
    .select(`
      *,
      sessions:session_id (name),
      jurisdictions:jurisdiction (name),
      bill_actions (occurred_at, chamber, action_text, normalized_status, source_url),
      bill_versions (label, source_url, format, fetched_at),
      bill_texts (version_label, format, text, fetched_at),
      bill_citations (citation)
    `)
    .eq("id", id)
    .maybeSingle();
  if (error) throw error;
  if (!r) throw new Error("bill not found");

  const actions: BillAction[] = (r.bill_actions ?? [])
    .sort((a: any, b: any) => a.occurred_at < b.occurred_at ? -1 : 1)
    .map((a: any) => ({
      occurred_at: a.occurred_at,
      chamber: a.chamber,
      action_text: a.action_text,
      normalized_status: a.normalized_status,
      source_url: a.source_url,
      versions: [],
    }));

  const versions: BillVersion[] = (r.bill_versions ?? []).map((v: any) => ({
    label: v.label, source_url: v.source_url, format: v.format,
    fetched_at: v.fetched_at,
  }));

  const texts = (r.bill_texts ?? []).map((t: any) => ({
    version_label: t.version_label, format: t.format,
    text: t.text, fetched_at: t.fetched_at,
  }));

  const latest_action_at = actions.length ? actions[actions.length - 1].occurred_at : null;

  const { matched_encodings, matched_corpus } = buildMatchedForBill(
    readPublishedDiffs(r.diffs as BillDiffs | null),
  );

  return {
    id: r.id, number: r.number, title: r.title, chamber: r.chamber,
    kind: r.kind, current_status: r.current_status,
    current_status_at: r.current_status_at,
    latest_action_at,
    first_seen_at: r.first_seen_at,
    source_url: r.source_url,
    session_name: (r as any).sessions?.name ?? "",
    jurisdiction: r.jurisdiction,
    jurisdiction_name: (r as any).jurisdictions?.name ?? r.jurisdiction,
    touches_rulespec: Boolean(r.touches_rulespec),
    needs_new_encoding: Boolean(r.needs_new_encoding),
    summary: r.summary,
    subjects: r.subjects ?? [],
    sponsors: r.sponsors ?? [],
    actions, versions, unclaimed_versions: [], texts,
    matched_encodings, matched_corpus,
  };
}

async function billVariants(id: string, diffs: BillDiffs): Promise<RuleVariant[]> {
  if (!canReadPublishedVariants(diffs)) return [];
  const { data, error } = await supabase
    .from("rule_variants")
    .select(`
      id, file_path, tier, patched_rule_names, baseline_yaml, patched_yaml,
      diff_summary, note, effective_from, proposed_by, proposed_model,
      axiom_encodings:encoding_id (repo, citation)
    `)
    .eq("bill_id", id)
    .order("tier")
    .order("file_path");
  if (error) throw error;
  return (data ?? []).map((v: any) => ({
    id: v.id,
    file_path: v.file_path,
    tier: v.tier,
    patched_rule_names: v.patched_rule_names ?? [],
    baseline_yaml: v.baseline_yaml,
    patched_yaml: v.patched_yaml,
    diff_summary: v.diff_summary,
    note: v.note,
    effective_from: v.effective_from,
    proposed_by: v.proposed_by ?? null,
    proposed_model: v.proposed_model ?? null,
    encoding: v.axiom_encodings ? {
      repo: v.axiom_encodings.repo,
      citation: v.axiom_encodings.citation,
      github_url: `https://github.com/TheAxiomFoundation/${v.axiom_encodings.repo}/blob/main/${v.file_path}`,
    } : null,
  }));
}

async function billDiffs(id: string): Promise<BillDiffs> {
  const { data, error } = await supabase
    .from("bills")
    .select("diffs")
    .eq("id", id)
    .maybeSingle();
  if (error) throw error;
  return readPublishedDiffs(data?.diffs as BillDiffs | null);
}

async function encodingGraph(repo: string): Promise<RulespecGraph | null> {
  // One precomputed section-dependency graph per rulespec repo
  // (bills.encoding_graphs, written by the scrapers' precompute-graph).
  // Missing row = graph not generated yet; callers render a fallback.
  const { data, error } = await supabase
    .from("encoding_graphs")
    .select("graph")
    .eq("repo", repo)
    .maybeSingle();
  if (error) throw error;
  return (data?.graph as RulespecGraph | null) ?? null;
}

export type EncodeQueueRow = {
  id: string;
  citation: string;
  corpus_citation_path: string | null;
  reason: "needs_new_encoding" | "stale_variant" | "enacted_touch";
  status: "pending" | "ran" | "failed" | "dismissed";
  enqueued_at: string | null;
};

async function encodeQueue(billId: string): Promise<EncodeQueueRow[]> {
  // Re-encode trigger queue rows for one bill (bills.encode_queue,
  // written by the scrapers' `trigger-encodes` scan; anon read). The
  // bill page only surfaces pending rows as a small chip.
  const { data, error } = await supabase
    .from("encode_queue")
    .select("id, citation, corpus_citation_path, reason, status, enqueued_at")
    .eq("bill_id", billId)
    .order("citation");
  if (error) throw error;
  return (data ?? []).map((r: any) => ({
    id: r.id,
    citation: r.citation,
    corpus_citation_path: r.corpus_citation_path ?? null,
    reason: r.reason,
    status: r.status,
    enqueued_at: r.enqueued_at ?? null,
  }));
}

async function billReconciliations(id: string): Promise<BillReconciliationRow[]> {
  // Agentic per-section verdicts (bills.bill_reconciliations, written by
  // the scrapers' `reconcile` pass). The payload JSONB is the verdict
  // pair: { topic, section, billVsLaw, modelVsLaw }. Every layer is
  // validated against the schema vocabularies here at the fetch boundary
  // (see sanitizeLayerDiff): rows missing a layer or carrying an unknown
  // status are skipped, softer enums are coerced — a malformed row must
  // not take the whole triage view down, nor poison its scoring.
  const { data, error } = await supabase
    .from("bill_reconciliations")
    .select("id, bill_id, section_citation, payload, fingerprint, model, computed_at")
    .eq("bill_id", id)
    .order("section_citation");
  if (error) throw error;
  const out: BillReconciliationRow[] = [];
  for (const r of data ?? []) {
    const p = r.payload as Partial<TopicDiff> | null;
    const billVsLaw = p ? sanitizeLayerDiff(p.billVsLaw) : null;
    const modelVsLaw = p ? sanitizeLayerDiff(p.modelVsLaw) : null;
    if (!p || !billVsLaw || !modelVsLaw) continue;
    out.push({
      id: r.id,
      bill_id: r.bill_id,
      section_citation: r.section_citation,
      payload: {
        topic: p.topic || r.section_citation,
        section: p.section || r.section_citation,
        billVsLaw,
        modelVsLaw,
      },
      fingerprint: r.fingerprint ?? null,
      model: r.model ?? null,
      computed_at: r.computed_at ?? null,
    });
  }
  return out;
}

async function recent(
  status: NormalizedStatus = "enacted",
  _kind?: BillKind[],
): Promise<RecentRow[]> {
  const { data, error } = await supabase
    .from("bills")
    .select(`
      id, jurisdiction, number, title, current_status, current_status_at,
      source_url,
      jurisdictions:jurisdiction (name, level)
    `)
    .eq("current_status", status)
    .order("current_status_at", { ascending: false, nullsFirst: false })
    .limit(50);
  if (error) throw error;
  return (data ?? []).map((r: any) => ({
    id: r.id,
    jurisdiction: r.jurisdiction,
    jurisdiction_name: r.jurisdictions?.name ?? r.jurisdiction,
    jurisdiction_level: r.jurisdictions?.level ?? "state",
    number: r.number, title: r.title,
    current_status: r.current_status,
    current_status_at: r.current_status_at,
    source_url: r.source_url,
  }));
}

export const api = {
  jurisdictions,
  coverage,
  kindCounts,
  bills,
  bill,
  billDiffs,
  billVariants,
  billReconciliations,
  encodeQueue,
  encodingGraph,
  recent,
};
