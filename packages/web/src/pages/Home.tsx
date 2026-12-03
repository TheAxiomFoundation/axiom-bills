import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, type Jurisdiction } from "../lib/api";
import { errorMessage } from "../lib/errors";
import { hasRecordedIngestion } from "../lib/ingestion";
import { retry } from "../lib/retry";

export function Home() {
  const [data, setData] = useState<Jurisdiction[] | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    retry(() => api.jurisdictions()).then(setData).catch((e) => setErr(errorMessage(e)));
  }, []);

  if (err) return <p className="error">Couldn’t load jurisdictions: {err}</p>;
  if (!data) return <p>Loading…</p>;

  const federal = data.filter((j) => j.level === "federal");
  const coveredStates = data.filter(
    (j) => j.level === "state" && j.coverage !== "planned",
  );

  return (
    <div>
      <p className="page-eyebrow">§ 01 · jurisdictions</p>
      <h1>Where law happens.</h1>
      <p className="hint">
        Explore tracked bills and enacted legislation by jurisdiction.
      </p>

      <h2>Federal</h2>
      <div className="grid">
        {federal.map((j) => <JurisdictionCard key={j.code} j={j} />)}
      </div>

      <h2>States with scraper coverage</h2>
      <div className="grid">
        {coveredStates.map((j) => <JurisdictionCard key={j.code} j={j} />)}
      </div>

      <p className="hint" style={{ marginTop: 28 }}>
        See <Link to="/coverage">Coverage</Link> for implementation and ingestion status across all states.
      </p>
    </div>
  );
}

export function JurisdictionCard({ j }: { j: Jurisdiction }) {
  const implementation = j.coverage === "full" ? "Scraper implemented" : j.coverage;
  const status = hasRecordedIngestion(j) ? "Ingestion recorded" : implementation;

  return (
    <Link to={`/j/${j.code}`} className={`card card--${j.coverage}`}>
      <div className="card-eyebrow">
        <span className="kicker-mark">§</span>
        <span>{j.level}</span>
        <span className={`coverage-pill coverage-pill--${j.coverage}`}>
          {status}
        </span>
      </div>
      <h3>{j.name}</h3>
      <div className="card-stats">
        <span><strong>{j.bill_count.toLocaleString()}</strong> bills tracked</span>
        <span><strong>{j.enacted_count.toLocaleString()}</strong> enacted</span>
      </div>
      <code>{j.code}</code>
    </Link>
  );
}
