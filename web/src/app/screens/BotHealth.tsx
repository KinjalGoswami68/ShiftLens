import { useEffect, useState, type FormEvent } from "react";
import { ApiError, getKey, isDemo, paths, request, useApi, type BotHealth as Health } from "../api";
import { ago, exact, num, when } from "../format";
import { href } from "../router";
import { Button, Card, ErrorNotice, Load, PageTitle, StatTile, StateBadge } from "../components/ui";

const STATE_TEXT = {
  learning: "Collecting answers to learn what normal looks like. Nothing is flagged yet (needs 30 answers).",
  provisional: "Answers are flagged on this dashboard, but no alerts or investigations yet, until the threshold is stable and traffic spans 2 hours.",
  ready: "Detection is on: incidents open, investigations run and alerts are sent.",
};

type Dest = "slack" | "discord" | "webhook";
const DOCS_WEBHOOK = "https://github.com/KinjalGoswami68/ShiftLens/blob/main/docs/API.md#plain-webhook";
const DEST: Record<Dest, { name: string; placeholder: string; help: string }> = {
  slack: { name: "Slack", placeholder: "https://hooks.slack.com/services/…",
    help: "Incoming-webhook URL (Slack: Apps → Incoming Webhooks)." },
  discord: { name: "Discord", placeholder: "https://discord.com/api/webhooks/…",
    help: "Webhook URL (Discord: channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL)." },
  webhook: { name: "Webhook", placeholder: "https://your-server.example.com/shiftlens",
    help: "Any https URL on a public address (port 443). ShiftLens POSTs signed JSON to it." },
};

/** Where this bot's alerts go: one destination (Slack or Discord), a test message before saving,
 *  "Send test alert" afterwards. The URL is never shown again (last 4 characters only). */
function AlertsCard({ alerts, onChange }: { alerts: NonNullable<Health["alerts"]>; onChange: () => void }) {
  const current = alerts.destination;
  const [dest, setDest] = useState<Dest>(current ?? "slack");
  const [editing, setEditing] = useState(!current);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState<"" | "save" | "test">("");
  const [err, setErr] = useState<ApiError | null>(null);
  const [note, setNote] = useState("");
  const [secret, setSecret] = useState("");
  useEffect(() => { setEditing(!current); }, [current]);
  const run = async (what: "save" | "test", fn: () => Promise<unknown>, done: string) => {
    setBusy(what); setErr(null); setNote(""); if (what === "save") setSecret("");
    try {
      const r = await fn() as { signing_secret?: string } | null;
      if (r?.signing_secret) setSecret(r.signing_secret);
      setNote(done); setUrl(""); onChange();
    }
    catch (e) { setErr(e instanceof ApiError ? e : new ApiError(0, String(e))); }
    finally { setBusy(""); }
  };
  const save = (destination: Dest | null, u: string | null) => run("save",
    () => request("/bot/alerts", { method: "POST", body: { destination, url: u }, key: getKey() }),
    destination ? `Connected. A test message was posted to ${DEST[destination].name}.` : "Alerts removed. Incidents stay on this dashboard.");
  const test = () => run("test", () => request("/bot/alerts/test", { method: "POST", key: getKey() }),
    `Test alert sent to ${current ? DEST[current].name : ""}.`);
  const submit = (e: FormEvent) => { e.preventDefault(); void save(dest, url.trim()); };
  return (
    <Card title="Where alerts go">
      {current && !editing ? (
        <div className="flex flex-wrap items-center gap-3">
          <span className="inline-flex items-center gap-2 text-sm"><i className="size-1.5 rounded-full bg-ok" aria-hidden />
            {DEST[current].name} <span className="num text-muted">({current === "webhook" ? "URL" : "webhook"} …{alerts.ends_with})</span></span>
          <span className="ml-auto flex flex-wrap gap-2">
            <Button variant="primary" disabled={!!busy} onClick={() => void test()}>{busy === "test" ? "Sending…" : "Send test alert"}</Button>
            <Button variant="ghost" disabled={!!busy} onClick={() => { setEditing(true); setNote(""); }}>Change</Button>
            <Button variant="ghost" disabled={!!busy} onClick={() => void save(null, null)}>Remove</Button>
          </span>
        </div>
      ) : (
        <form onSubmit={submit} className="flex flex-col gap-3">
          <fieldset className="m-0 p-0 border-0 flex flex-wrap gap-2">
            <legend className="text-sm text-muted mb-1.5">Send incidents, the daily digest and reports to</legend>
            {(Object.keys(DEST) as Dest[]).filter(d => alerts.available.includes(d)).map(d => (
              <label key={d} className={`inline-flex items-center gap-2 h-10 px-4 rounded-full border text-sm cursor-pointer ${dest === d ? "border-text" : "border-control text-muted"}`}>
                <input type="radio" name="dest" value={d} checked={dest === d} onChange={() => setDest(d)} className="accent-current" />
                {DEST[d].name}
              </label>
            ))}
          </fieldset>
          <div className="flex flex-col sm:flex-row gap-3 sm:items-end">
            <label className="flex-1 min-w-0">
              <span className="block text-sm text-muted mb-1.5">{DEST[dest].help}{dest === "webhook" && <>
                {" "}<a href={DOCS_WEBHOOK} target="_blank" rel="noopener" className="underline underline-offset-2">JSON format and signature</a>.</>}</span>
              <input value={url} onChange={e => setUrl(e.target.value)} type="url" autoComplete="off" spellCheck={false}
                     placeholder={DEST[dest].placeholder} className="w-full h-11 px-4 rounded-[10px] bg-raised border border-control text-text font-mono text-sm placeholder:text-subtle" />
            </label>
            <Button variant="primary" type="submit" disabled={!!busy || !url.trim()}>{busy === "save" ? "Testing…" : "Connect"}</Button>
            {current && <Button variant="ghost" type="button" disabled={!!busy} onClick={() => setEditing(false)}>Cancel</Button>}
          </div>
        </form>
      )}
      <p className="text-xs text-subtle mt-3 mb-0">
        One destination per bot, at most 3 messages per incident. We send a test message before saving. The URL is stored
        encrypted and never shown again or logged. Without a destination, incidents stay on this dashboard.
      </p>
      {note && <p role="status" className="text-sm text-ok mt-3 mb-0">{note}</p>}
      {secret && (
        <div className="mt-3 rounded-[10px] border border-line-strong bg-raised p-3">
          <p className="m-0 text-sm"><b>Signing secret, shown once.</b> Store it on your server and check the
            {" "}<span className="num">X-ShiftLens-Signature</span> header with it. Connecting again makes a new one.</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="num text-sm break-all select-all">{secret}</code>
            <Button variant="ghost" onClick={() => { void navigator.clipboard?.writeText(secret).catch(() => {}); }}>Copy</Button>
            <Button variant="ghost" onClick={() => setSecret("")}>I have stored it</Button>
          </div>
        </div>
      )}
      {err && <div className="mt-3"><ErrorNotice error={err} /></div>}
    </Card>
  );
}

function ReviewCard({ r }: { r: NonNullable<Health["baseline_review"]> }) {
  return (
    <Card title="Baseline review">
      <p className="m-0 text-sm text-muted">
        When it became ready it learned what normal looks like from <span className="num text-text">{r.answers}</span> answers
        ({r.spot_checks.checked} spot-checked). {r.verdict === "looks fine" ? "Nothing unusual in them." : "Before that becomes the reference, check these:"}
      </p>
      {r.issues.length > 0 && (
        <ul className="mt-3 mb-0 pl-5 space-y-2 list-disc marker:text-subtle">
          {r.issues.map(i => (
            <li key={i.category}>{i.text}{" "}
              <span className="inline-flex flex-wrap gap-1 align-middle">{i.examples.map(x => <span key={x} className="num text-xs rounded-sm px-1.5 py-px border border-line-strong bg-raised">{x}</span>)}</span>
            </li>
          ))}
        </ul>
      )}
      <PartlyNote n={r.spot_checks.partly_supported} />
      <p className="text-xs text-subtle mt-3 mb-0">{when(r.created_at)}</p>
    </Card>
  );
}

/** Spot-checks judged "partly supported" by the context: a neutral note, never a problem. */
function PartlyNote({ n }: { n?: number }) {
  if (!n) return null;
  return (
    <p className="text-sm text-muted mt-3 mb-0">
      {n} spot-checked answer{n > 1 ? "s were" : " was"} partly supported by the context: {n > 1 ? "they add" : "it adds"} details
      your documents don't state. Not counted as a problem.
    </p>
  );
}

interface Digest { day: string; lines: string[]; summary: string; slack_sent: boolean; spot_partly?: number }

function DigestCard() {
  const q = useApi<{ digests: Digest[] }>(isDemo() ? "/demo/volt/digests" : "/bot/digests");
  const d = q.data?.digests?.[0];
  if (!d) return null;
  return (
    <Card title="Daily digest">
      <ul className="m-0 p-0 list-none space-y-1.5 text-sm">
        {d.lines.map((l, i) => <li key={i} className={i === 0 ? "font-medium text-text" : "text-muted"}>{l.replace(/\*/g, "")}</li>)}
      </ul>
      <PartlyNote n={d.spot_partly} />
      <p className="text-xs text-subtle mt-3 mb-0">Sent every evening{d.slack_sent ? " · also posted to Slack" : ""}.</p>
    </Card>
  );
}

/** Sampled spot-checks vs full-coverage checks (Munito, optional), counted separately. */
function ChecksCard({ c }: { c: NonNullable<Health["checks"]> }) {
  const s = c.sampled, f = c.full_coverage;
  if (!s.checked && !f.on && !f.checked) return null;
  const col = (title: string, sub: string, x: { checked: number; likely_problems: number; partly_supported: number }) => (
    <div>
      <div className="text-sm text-text">{title}</div>
      <div className="text-xs text-subtle mb-2">{sub}</div>
      <p className="m-0 text-sm text-muted">
        <span className="num text-text">{x.checked}</span> checked ·{" "}
        <span className={`num ${x.likely_problems ? "text-bad" : "text-text"}`}>{x.likely_problems}</span> likely problem{x.likely_problems === 1 ? "" : "s"}
        {x.partly_supported > 0 && <> · <span className="num">{x.partly_supported}</span> partly supported (a note, not a problem)</>}
      </p>
    </div>
  );
  return (
    <Card title={`Answer checks, last ${c.hours} h`}>
      <div className="grid gap-5 sm:grid-cols-2">
        {col("Sampled", "A fixed sample of answers, checked on Groq", s)}
        {f.on || f.checked
          ? col("Full coverage", "Answers with context the sample did not pick, checked on Munito", f)
          : <div><div className="text-sm text-text">Full coverage</div><div className="text-xs text-subtle">Off</div></div>}
      </div>
    </Card>
  );
}

/** The weekly report (Munito, optional): a short summary written from the week's numbers. */
function WeeklyCard({ w }: { w: NonNullable<Health["weekly"]> }) {
  const byModel = !w.written_by.startsWith("numbers only");
  return (
    <Card title={`Weekly report${w.period ? `, ${w.period}` : ""}`}>
      <p className="m-0 max-w-[75ch]">{w.summary}</p>
      <p className="text-xs text-subtle mt-3 mb-0">
        {byModel ? "Written by an LLM from this bot's numbers; every number in it is checked against them." : "From this bot's numbers."}
        {w.slack_sent ? " Also posted to this bot's Slack." : ""}
      </p>
    </Card>
  );
}

export default function BotHealth() {
  const q = useApi<Health>(paths.health());
  useEffect(() => { const t = setInterval(() => q.reload(true), 60_000); return () => clearInterval(t); }, [q.reload]);

  return (
    <>
      <PageTitle sub={q.data?.company}>Bot health</PageTitle>
      <Load q={q} rows={2}>
        {h => (
          <div className="space-y-4">
            <Card title="State">
              <div className="flex flex-wrap items-center gap-3">
                <StateBadge state={h.learning_state} />
                {h.ready_at && <span className="text-sm text-muted" title={exact(h.ready_at)}>ready since {when(h.ready_at)}</span>}
                {h.open_incidents > 0 && (
                  <a href={href({ name: "incidents" })} className="text-sm text-bad">{h.open_incidents} open incident{h.open_incidents > 1 ? "s" : ""}</a>
                )}
              </div>
              <p className="text-muted mt-3 mb-0 max-w-[70ch]">{STATE_TEXT[h.learning_state]}</p>
            </Card>
            {h.baseline_review && <ReviewCard r={h.baseline_review} />}
            <DigestCard />
            {h.checks && <ChecksCard c={h.checks} />}
            {h.weekly && <WeeklyCard w={h.weekly} />}
            {!isDemo() && h.alerts && <AlertsCard alerts={h.alerts} onChange={() => q.reload(true)} />}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              <StatTile label="Threshold (distance from normal)"
                value={h.threshold === null ? "-" : <>{num(h.threshold)} <span className="text-md text-muted">± {num(h.threshold_margin)}</span></>}
                context={h.threshold === null ? "set after 30 answers" : `± ${h.threshold_margin_pct}% · 90% interval`} />
              <StatTile label="Answers seen" value={h.answers_total.toLocaleString("en-IN")}
                context={`${h.answers_24h.toLocaleString("en-IN")} in the last 24 h`} />
              <StatTile label="Flagged, last 24 h"
                value={h.answers_24h ? `${h.flagged_24h} of ${h.answers_24h}` : "-"}
                tone={h.flagged_24h > 0 ? "bad" : undefined}
                context={`${h.nonanswers_24h} refusals or empty answers` +
                  (h.errors_24h ? ` · ${h.errors_24h} failed call${h.errors_24h === 1 ? "" : "s"}` : "")} />
              <StatTile label="Last answer received" value={ago(h.last_answer_at)}
                context={<span title={exact(h.last_answer_at)}>{when(h.last_answer_at)}</span>} />
            </div>
          </div>
        )}
      </Load>
    </>
  );
}
