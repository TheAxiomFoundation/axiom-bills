import { createClient } from "@supabase/supabase-js";
import { supabaseHeaders } from "./supabase-headers.mjs";

const url = import.meta.env.VITE_SUPABASE_URL as string | undefined;
const anonKey = import.meta.env.VITE_SUPABASE_ANON_KEY as string | undefined;

if (!url || !anonKey) {
  throw new Error(
    "VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY must be set in env",
  );
}

const projectHeaders = supabaseHeaders(anonKey);

// The bills schema is exposed via PostgREST's `db.schema` setting on
// the Supabase project. We point the client at it explicitly so all
// `.from()` calls hit `bills.*` without per-call profile headers.
export const supabase = createClient(url, anonKey, {
  db: { schema: "bills" },
  auth: { persistSession: false },
  // supabase-js can add the project key as a fallback bearer token.
  // Strip only that fallback, leaving signed-in users' tokens intact.
  global: projectHeaders.Authorization ? {} : {
    fetch(input, init) {
      const headers = new Headers(
        init?.headers ?? (input instanceof Request ? input.headers : undefined),
      );
      if (headers.get("Authorization") !== `Bearer ${projectHeaders.apikey}`) {
        return fetch(input, init);
      }
      headers.delete("Authorization");
      return fetch(input, { ...init, headers });
    },
  },
});
