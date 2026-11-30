// Sign-in with GitHub through Supabase Auth (phase 18).
// - PKCE code flow: GitHub -> Supabase -> back to /app/?code=... once; the code is single-use and
//   exchanged for a session right away, then removed from the address bar. Tokens never appear
//   in a web address.
// - The session (access + refresh token) is kept by the Supabase client in this browser's
//   localStorage under "shiftlens.auth"; the access token goes to our API only in the
//   Authorization header.
// - The Supabase client (~50 KB gzip) is loaded only on the account page or when coming back
//   from a sign-in, never on the landing page or the demo.
import type { Session, SupabaseClient } from "@supabase/supabase-js";
import { SUPABASE_PUBLISHABLE_KEY, SUPABASE_URL } from "../config";

export const authConfigured = () => !!(SUPABASE_URL && SUPABASE_PUBLISHABLE_KEY);

let client: Promise<SupabaseClient> | null = null;

export function supabase(): Promise<SupabaseClient> {
  if (!client) {
    client = import("@supabase/supabase-js").then(({ createClient }) =>
      createClient(SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY, {
        auth: { flowType: "pkce", persistSession: true, autoRefreshToken: true, detectSessionInUrl: true,
                storageKey: "shiftlens.auth" },
      }));
  }
  return client;
}

const RETURN = "shiftlens.after_sign_in";
const appRoot = () => `${window.location.origin}${import.meta.env.BASE_URL}app/`;

/** Coming back from GitHub: /app/?code=... (or ?error=...). */
export const isAuthReturn = () => /[?&](code|error)=/.test(window.location.search);

export async function signInWithGitHub(returnHash = "#/account") {
  try { sessionStorage.setItem(RETURN, returnHash); } catch { /* private mode */ }
  const sb = await supabase();
  const { error } = await sb.auth.signInWithOAuth({ provider: "github", options: { redirectTo: appRoot() } });
  if (error) throw error;
}

/** Finish a sign-in after the redirect: exchange the code (the client does it on load), clean
 *  the address bar, go to where the user started. Returns the session or null. */
let finishing: Promise<Session | null> | null = null;

export function finishSignIn(): Promise<Session | null> {
  // once per page load: React runs start-up effects twice in development, and the code is single-use
  if (!finishing) finishing = doFinishSignIn();
  return finishing;
}

async function doFinishSignIn(): Promise<Session | null> {
  const sb = await supabase();
  const { data } = await sb.auth.getSession();
  let target = "#/account";
  try { target = sessionStorage.getItem(RETURN) || target; sessionStorage.removeItem(RETURN); } catch { /* ignore */ }
  window.history.replaceState(null, "", `${window.location.pathname}${target}`);   // drops ?code=...
  // replaceState fires no hashchange, so tell the router the screen changed (else it stays on the
  // screen of the old address and a click on a link to the same hash does nothing)
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  return data.session;
}

export async function currentSession(): Promise<Session | null> {
  if (!authConfigured()) return null;
  const sb = await supabase();
  return (await sb.auth.getSession()).data.session;
}

/** This browser only. ("Sign out everywhere" comes with the account page in phase C.) */
export async function signOut() {
  const sb = await supabase();
  await sb.auth.signOut({ scope: "local" });
}
