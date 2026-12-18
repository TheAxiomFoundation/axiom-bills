import type { Jurisdiction } from "./api";

export function hasRecordedIngestion(jurisdiction: Pick<Jurisdiction, "bill_count" | "last_scraped_at">): boolean {
  return jurisdiction.bill_count > 0 && jurisdiction.last_scraped_at !== null;
}
