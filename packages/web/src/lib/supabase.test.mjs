import { afterEach, expect, it, vi } from "vitest";

const url = "https://example.invalid";
const keys = [
  ["legacy", "header.payload.sig", { Authorization: "Bearer header.payload.sig" }],
  ["publishable", "sb_publishable_test", {}],
];

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.resetModules();
});

async function browserClient(key) {
  vi.stubEnv("VITE_SUPABASE_URL", url);
  vi.stubEnv("VITE_SUPABASE_ANON_KEY", key);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  return (await import("./supabase.ts")).supabase;
}

it.each(keys)("sends the %s project key through supabase-js", async (_, key, auth) => {
  const client = await browserClient(key);
  await client.from("bills").select("id");
  const headers = new Headers(fetch.mock.calls[0][1].headers);
  expect(headers.get("apikey")).toBe(key);
  expect(headers.get("Authorization")).toBe(auth.Authorization ?? null);
  expect(headers.get("Accept-Profile")).toBe("bills");

  // Compare all other headers to the unmodified SDK on the same query.
  const { createClient } = await import("@supabase/supabase-js");
  const original = createClient(url, key, {
    db: { schema: "bills" },
    auth: { persistSession: false },
  });
  await original.from("bills").select("id");
  const expected = new Headers(fetch.mock.calls[1][1].headers);
  if (!auth.Authorization) expected.delete("Authorization");
  expect([...headers]).toEqual([...expected]);
});

it.each(keys)("preserves user authorization with a %s project key", async (_, key) => {
  const client = await browserClient(key);
  const token = "Bearer user.payload.sig";
  await client.from("bills").select("id").setHeader("Authorization", token);
  const headers = new Headers(fetch.mock.calls[0][1].headers);
  expect(headers.get("apikey")).toBe(key);
  expect(headers.get("Authorization")).toBe(token);
});

it.each(keys)("uses the %s project key for both slicer queries", async (_, key, auth) => {
  vi.stubEnv("SUPABASE_URL", url);
  vi.stubEnv("SUPABASE_ANON_KEY", key);
  vi.spyOn(console, "log").mockImplementation(() => {});
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json([{ bill_id: "test", baseline_yaml: "test" }]))
    .mockResolvedValueOnce(Response.json([])));
  await import("../../scripts/validate-slicer-at-scale.mjs");
  expect(fetch.mock.calls.map(([input, init]) => [new URL(input).pathname, init.headers]))
    .toEqual([
      ["/rest/v1/rule_variants", { apikey: key, ...auth, "Accept-Profile": "bills" }],
      ["/rest/v1/bills", { apikey: key, ...auth, "Accept-Profile": "bills" }],
    ]);
});

it.each(keys)("redacts the %s project key from error messages", async (_, key) => {
  vi.stubEnv("VITE_SUPABASE_ANON_KEY", key);
  const { errorMessage } = await import("./errors.ts");
  expect(errorMessage({ message: `Invalid key ${key}` })).toBe("Invalid key [redacted]");
});
