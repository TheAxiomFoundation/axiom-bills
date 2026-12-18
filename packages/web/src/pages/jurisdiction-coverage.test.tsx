import { renderToStaticMarkup } from "react-dom/server";
import { StaticRouter } from "react-router-dom/server.js";
import { expect, it, vi } from "vitest";
import { CoverageDetails } from "../components/CoverageSection";
import type { Jurisdiction } from "../lib/api";
import { JurisdictionCard } from "./Home";

vi.mock("../lib/api", () => ({ api: {} }));

const scrapeTime = "2026-11-30T00:00:00Z";
const cases = [
  { billCount: 0, lastScrapedAt: null, recorded: false },
  { billCount: 1, lastScrapedAt: null, recorded: false },
  { billCount: 0, lastScrapedAt: scrapeTime, recorded: false },
  { billCount: 1, lastScrapedAt: scrapeTime, recorded: true },
];

it.each(cases)(
  "shows recorded ingestion only with bills and a scrape time ($billCount, $lastScrapedAt)",
  ({ billCount, lastScrapedAt, recorded }) => {
    const state: Jurisdiction = {
      code: "us-ar",
      name: "Arkansas",
      level: "state",
      coverage: "full",
      source_url: "https://example.org/arkansas",
      bill_count: billCount,
      enacted_count: 0,
      last_scraped_at: lastScrapedAt,
    };
    const home = renderToStaticMarkup(
      <StaticRouter location="/">
        <JurisdictionCard j={state} />
      </StaticRouter>,
    );
    const coverage = renderToStaticMarkup(
      <CoverageDetails summary={{ totals: { full: 1, stub: 0, planned: 0 }, states: [state] }} />,
    );

    expect(home).toContain(">Arkansas<");
    expect(home).toContain(recorded ? ">Ingestion recorded<" : ">Scraper implemented<");
    expect(home).not.toContain(">live<");
    expect(coverage).toContain(">Scraper implemented<");
    expect(coverage).toContain(recorded ? ">Ingestion recorded<" : ">No ingestion recorded<");
    expect(coverage).not.toMatch(/\blive\b|Pipeline B/i);
  },
);
