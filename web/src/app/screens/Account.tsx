import { useCallback, useEffect, useState, type FormEvent } from "react";
import type { Session } from "@supabase/supabase-js";
import { ApiError, request, type LearningState } from "../api";
import { authConfigured, currentSession, signInWithGitHub, signOut } from "../auth";
import { when } from "../format";
import { Button, Card, CodeBlock, EmptyState, ErrorNotice, PageTitle, StateBadge, WakingUp, WarnNote } from "../components/ui";

// #/account (phase 18): sign in with GitHub, see your bots, attach an existing bot by its key,
// make a new key or switch the key off. The full dashboard per bot comes in phase C.

interface Bot { id: number; name: string; state: LearningState; key_prefix: string | null; key_active: boolean;
                created_at: string; open_incidents: number }
interface Me { user: { id: string; provider: string }; bots: Bot[] }
interface AccountEvent { action: string; bot_id: number | null; at: string }

const ACTION: Record<string, string> = { signed_in: "Signed in", bot_claimed: "Bot added to this account",
  key_rotated: "New key made", key_revoked: "Key switched off", bot_deleted: "Bot deleted" };

function SignInCard() {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  if (!authConfigured()) return <WarnNote>Sign-in with GitHub is not set up on this build.</WarnNote>;
  const go = async () => {
    setBusy(true); setErr(null);
    try { await signInWithGitHub(); } catch { setErr("Could not start the sign-in. Try again."); setBusy(false); }
  };
  return (
    <Card>
      <p className="mt-0 mb-5 text-muted">Sign in to see the bots on your account. ShiftLens uses your GitHub account only to know
        it is you: no password is created or stored.</p>
      <Button variant="primary" onClick={go} disabled={busy}>{busy ? "Opening GitHub…" : "Continue with GitHub"}</Button>
      {err && <p role="alert" className="text-bad text-sm mt-3 mb-0">{err}</p>}
      <p className="text-sm text-subtle mt-4 mb-0">Sign-in runs on Supabase Auth, which keeps your GitHub email address and name.
        The <a href={`${import.meta.env.BASE_URL}privacy/`} className="text-accent">privacy page</a> says who can see what.</p>
    </Card>
  );
}

function NewKey({ bot, apiKey, onDone }: { bot: Bot; apiKey: string; onDone: () => void }) {
  return (
    <Card title={`New key for ${bot.name}`}>
      <WarnNote>Copy it now: it is shown once and only a fingerprint of it is stored. The old key has stopped working.</WarnNote>
      <div className="mt-4"><CodeBlock code={apiKey} label="API key" file="api_key" /></div>
      <Button className="mt-4" onClick={onDone}>I have saved it</Button>
    </Card>
  );
}

export default function Account() {
  const [session, setSession] = useState<Session | null | undefined>(undefined);
  const [me, setMe] = useState<Me | null>(null);
  const [events, setEvents] = useState<AccountEvent[]>([]);
  const [err, setErr] = useState<ApiError | null>(null);
  const [slow, setSlow] = useState(false);
  const [shown, setShown] = useState<{ bot: Bot; key: string } | null>(null);
  const [claimKey, setClaimKey] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const token = session?.access_token ?? null;

  useEffect(() => { currentSession().then(setSession, () => setSession(null)); }, []);

  const load = useCallback(async () => {
    if (!token) return;
    setErr(null);
    try {
      const [m, e] = await Promise.all([
        request<Me>("/me", { token, onSlow: () => setSlow(true) }),
        request<{ events: AccountEvent[] }>("/me/events", { token })]);
      setMe(m); setEvents(e.events);
    } catch (x) { setErr(x as ApiError); } finally { setSlow(false); }
  }, [token]);
  useEffect(() => { void load(); }, [load]);

  const act = async (path: string, method: "POST" | "DELETE" = "POST", body?: unknown) => {
    setErr(null); setMsg(null);
    try { return await request<Record<string, unknown>>(path, { token, method, body }); }
    catch (x) { setErr(x as ApiError); return null; }
  };
  const rotate = async (b: Bot) => {
    if (!window.confirm(`Make a new key for ${b.name}? The current key stops working at once.`)) return;
    const r = await act(`/me/bots/${b.id}/key/rotate`);
    if (r) { setShown({ bot: b, key: String(r.api_key) }); void load(); }
  };
  const revoke = async (b: Bot) => {
    if (!window.confirm(`Switch off the key of ${b.name}? Your bot stops sending answers until you make a new key.`)) return;
    if (await act(`/me/bots/${b.id}/key/revoke`)) {
      setShown(s => (s && s.bot.id === b.id ? null : s));          // that key no longer works: stop showing it
      setMsg(`The key of ${b.name} is off.`); void load();
    }
  };
  const claim = async (e: FormEvent) => {
    e.preventDefault();
    const r = await act("/me/bots/claim", "POST", { api_key: claimKey.trim() });
    if (r) { setClaimKey(""); setMsg(r.result === "claimed" ? "The bot is on your account now. Its key keeps working." : "That bot is already on your account."); void load(); }
  };
  const out = async () => { await signOut(); setSession(null); setMe(null); setEvents([]); };

  if (session === undefined) return <PageTitle>Account</PageTitle>;
  if (!session) return <><PageTitle sub="Your bots, in one place.">Account</PageTitle><SignInCard /></>;

  return (
    <>
      <PageTitle sub="Only you can see the bots on this account.">Account</PageTitle>
      <div className="grid gap-6">
        {slow && <WakingUp />}
        {err && <ErrorNotice error={err} onRetry={() => void load()} />}
        {msg && <p role="status" className="m-0 text-sm text-ok">{msg}</p>}
        {shown && <NewKey bot={shown.bot} apiKey={shown.key} onDone={() => setShown(null)} />}

        {me && (me.bots.length === 0
          ? <EmptyState title="No bots on this account yet">Add a bot you already registered by pasting its key below.
              (Creating bots from here comes with the dashboard.)</EmptyState>
          : <Card title="Your bots">
              <ul className="m-0 p-0 list-none grid gap-3">
                {me.bots.map(b => (
                  <li key={b.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 py-2 border-b border-line last:border-0">
                    <span className="font-medium min-w-0 break-words">{b.name}</span>
                    <StateBadge state={b.state} />
                    <span className="text-sm text-muted">{b.open_incidents} open incident{b.open_incidents === 1 ? "" : "s"}</span>
                    <span className="text-sm text-muted font-mono">{b.key_active ? `key ${b.key_prefix}…` : "key off"}</span>
                    <span className="ml-auto flex gap-2">
                      <Button onClick={() => void rotate(b)}>New key</Button>
                      {b.key_active && <Button variant="ghost" onClick={() => void revoke(b)}>Switch key off</Button>}
                    </span>
                  </li>
                ))}
              </ul>
            </Card>)}

        <Card title="Add a bot you already have">
          <form onSubmit={claim} className="flex flex-col sm:flex-row gap-3 sm:items-end">
            <label className="flex-1 min-w-0">
              <span className="block text-sm text-muted mb-1.5">Its API key (checked once, not stored)</span>
              <input value={claimKey} onChange={e => setClaimKey(e.target.value)} required autoComplete="off" spellCheck={false}
                     placeholder="sk-…" className="w-full h-11 px-4 rounded-[10px] bg-raised border border-control text-text font-mono text-sm placeholder:text-subtle" />
            </label>
            <Button variant="primary" type="submit" disabled={!claimKey.trim()}>Add bot</Button>
          </form>
        </Card>

        <Card title="Recent activity" action={<Button variant="ghost" onClick={() => void out()}>Sign out</Button>}>
          {events.length === 0 ? <p className="m-0 text-sm text-muted">Nothing yet.</p> : (
            <ul className="m-0 p-0 list-none grid gap-1.5 text-sm">
              {events.slice(0, 20).map((e, i) => (
                <li key={i} className="flex gap-3"><span className="text-subtle whitespace-nowrap">{when(e.at)}</span>
                  <span>{ACTION[e.action] ?? e.action}{e.bot_id ? ` (bot ${e.bot_id})` : ""}</span></li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </>
  );
}
