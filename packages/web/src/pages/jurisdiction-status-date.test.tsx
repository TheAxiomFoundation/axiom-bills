import { renderToStaticMarkup } from "react-dom/server";
import { StaticRouter } from "react-router-dom/server.js";
import { expect, it, vi } from "vitest";
import type { BillRow } from "../lib/api";
import { fmtDate } from "../lib/format";
import { JurisdictionBillsTable } from "./JurisdictionPage";

vi.mock("../lib/api", () => ({ api: {} }));

const bill: BillRow = {
  id: "test-bill",
  number: "HB 1",
  title: "Test bill",
  chamber: "house",
  kind: "substantive",
  current_status: "passed_chamber",
  current_status_at: "2026-03-12T12:00:00Z",
  latest_action_at: "2026-05-20T12:00:00Z",
  first_seen_at: "2026-02-03T12:00:00Z",
  source_url: "https://example.org/bills/1",
  session_name: "2026",
  matched_encodings: [],
  matched_corpus: [],
};

function renderTable(row: BillRow) {
  return renderToStaticMarkup(
    <StaticRouter location="/">
      <JurisdictionBillsTable bills={[row]} />
    </StaticRouter>,
  );
}

it("shows the March status date even after a May action", () => {
  const html = renderTable(bill);
  expect(html).toContain("<th>Status date</th>");
  expect(html).not.toContain("Last action");
  expect(html).toContain(`<td>${fmtDate(bill.current_status_at)}</td>`);
  expect(html).not.toContain(fmtDate(bill.latest_action_at));
  expect(html).not.toContain(fmtDate(bill.first_seen_at));
});

it("shows a dash when the bill has a first-seen date but no status date", () => {
  const html = renderTable({ ...bill, current_status_at: null, latest_action_at: null });
  expect(html).toContain("<td>\u2014</td>");
  expect(html).not.toContain(fmtDate(bill.first_seen_at));
});
