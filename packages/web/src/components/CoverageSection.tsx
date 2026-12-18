import { useEffect, useState } from "react";
import { api, type Coverage, type CoverageSummary } from "../lib/api";
import { hasRecordedIngestion } from "../lib/ingestion";
import { retry } from "../lib/retry";

const COVERAGE_LABEL: Record<Coverage, string> = {
  full:    "Scraper implemented",
  stub:    "Scaffolded",
  planned: "Planned",
};

const COVERAGE_DESC: Record<Coverage, string> = {
  full:    "Bill records and the last scrape time determine ingestion status.",
  stub:    "The scraper has a file structure and status vocabulary.",
  planned: "On the roadmap. No scraper yet.",
};

export function CoverageSection() {
  const [data, setData] = useState<CoverageSummary | null>(null);
  useEffect(() => { retry(() => api.coverage()).then(setData).catch(() => setData(null)); }, []);

  return data ? <CoverageDetails summary={data} /> : null;
}

export function CoverageDetails({ summary }: { summary: CoverageSummary }) {
  const { totals, states } = summary;
  const groups: Coverage[] = ["full", "stub", "planned"];

  return (
    <section className="coverage">
      <p className="page-eyebrow">§ coverage</p>
      <h2 className="coverage-h">State scraper coverage</h2>
      <p className="hint">
        The state refresh workflow scrapes bills and syncs them to the database.
      </p>

      <div className="coverage-totals">
        {groups.map((g) => (
          <div key={g} className={`coverage-total coverage-total--${g}`}>
            <div className="coverage-total-n">{totals[g]}</div>
            <div className="coverage-total-label">{COVERAGE_LABEL[g]}</div>
            <div className="coverage-total-desc">{COVERAGE_DESC[g]}</div>
          </div>
        ))}
      </div>

      <div className="coverage-states">
        {groups.map((g) => {
          const list = states.filter((s) => s.coverage === g);
          if (list.length === 0) return null;
          return (
            <div key={g} className="coverage-group">
              <h3 className={`coverage-group-h coverage-group-h--${g}`}>
                {COVERAGE_LABEL[g]}
                <span className="coverage-group-count">{list.length}</span>
              </h3>
              <ul className={`coverage-list coverage-list--${g}`}>
                {list.map((s) => {
                  const ingested = hasRecordedIngestion(s);
                  return (
                    <li key={s.code} className="coverage-state">
                      <span className="coverage-state-code">{s.code.replace("us-", "").toUpperCase()}</span>
                      <div className="coverage-state-name">
                        {s.name}
                        {(ingested || g === "full") && (
                          <div className="coverage-state-ingestion">
                            {ingested ? "Ingestion recorded" : "No ingestion recorded"}
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          );
        })}
      </div>
    </section>
  );
}
