import { useEffect, useState } from "react";
import { paths, useApi, type RunObservations, type RunSummary, type RunsList } from "../api";
import { exact, when } from "../format";
import { href } from "../router";
import { Card, CodeBlock, EmptyState, Load, PageTitle, RunStatusBadge } from "../components/ui";

export const seconds = (ms: number | null | undefined) =>
  ms === null || ms === undefined ? "-" : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;

const plural = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`;

/** What stands out in a run, in words (never colour alone). */
export function runMarks(r: RunSummary): string[] {
  const m: string[] = [];
  if (r.failed_steps) m.push(`${r.failed_steps} failed`);
  if (r.max_repeat >= 3) m.push(`same call ×${r.max_repeat}`);
  if (r.flagged) m.push("answer flagged");
  return m;
}

const needsLook = (r: RunSummary) => r.status !== "ok" || runMarks(r).length > 0;

function Row({ r }: { r: RunSummary }) {
  const marks = runMarks(r);
  return (
    <a href={href({ name: "run", id: String(r.id) })}
       className="grid grid-cols-[auto_1fr_auto] md:grid-cols-[96px_84px_minmax(0,1fr)_92px_72px_minmax(0,180px)] gap-x-4 gap-y-1.5 items-center
                  px-4 md:px-5 py-3.5 md:py-0 md:h-14 border-b border-line last:border-b-0 text-sm text-text no-underline
                  hover:bg-raised transition-colors duration-150 focus-visible:outline-offset-[-2px]">
      <span className="num text-muted" title={exact(r.created_at)}>{when(r.created_at)}</span>
      <span className="justify-self-start md:justify-self-auto"><RunStatusBadge status={r.status} /></span>
      <span className="col-span-3 md:col-span-1 row-start-2 md:row-start-auto min-w-0 truncate">{r.question || <span className="text-muted">-</span>}</span>
      <span className="num text-muted justify-self-end md:justify-self-start whitespace-nowrap">{plural(r.steps_count, "step")}</span>
      <span className="num text-muted hidden md:inline">{seconds(r.duration_ms)}</span>
      <span className={`col-span-3 md:col-span-1 min-w-0 truncate text-xs ${marks.length ? "text-bad" : "text-subtle"}`}>
        {marks.length ? marks.join(" · ") : r.tools.join(", ") || "no tools"}
      </span>
    </a>
  );
}

/** The last 24 hours as counts, in the same words as `shiftlens runs`. Nothing here is a verdict:
 *  no colour, no "needs a look"; a tool's rates appear only once 10 runs used it (owner's rule). */
function ToolCounts({ o }: { o: RunObservations }) {
  if (o.lines.length === 0) return null;
  const [head, ...rest] = o.lines;
  const note = rest.pop();
  return (
    <Card title="What the tools did" className="mt-6">
      <p className="text-sm text-muted m-0 mb-3">{head}</p>
      <ul className="m-0 p-0 list-none space-y-1.5 text-sm text-text">
        {rest.map(l => <li key={l} className="num min-w-0 break-words">{l}</li>)}
      </ul>
      <p className="text-xs text-subtle m-0 mt-4">{note}</p>
    </Card>
  );
}

const EXAMPLE = `import shiftlens
shiftlens.auto(prompt_version="v1")   # tool calls become runs by themselves

# or, for exact control:
with shiftlens.run(question) as run:
    ...                                # your agent
    run.answer(text)`;

export default function Runs() {
  const list = useApi<RunsList>(paths.runs());
  const [onlyProblems, setOnlyProblems] = useState(false);
  useEffect(() => {                                   // quiet refresh every minute
    const t = setInterval(() => list.reload(true), 60_000);
    return () => clearInterval(t);
  }, [list.reload]);

  return (
    <>
      <PageTitle sub={list.data?.company}>Agent runs</PageTitle>
      <Load q={list}>
        {d => {
          if (d.runs.length === 0) return (
            <EmptyState title="No agent runs yet">
              A run is one question, the tool steps taken for it, and the final answer. The SDK records one when
              your bot's model asks for a tool, or inside <code className="font-mono text-[.92em]">shiftlens.run(...)</code>.
              Tool arguments and results are never recorded.
              <div className="mt-4"><CodeBlock code={EXAMPLE} label="python" /></div>
            </EmptyState>
          );
          const shown = onlyProblems ? d.runs.filter(needsLook) : d.runs;
          const problems = d.runs.filter(needsLook).length;
          return (
            <>
              {d.agent_checks && <p className="text-sm text-muted m-0 mb-3">{d.agent_checks.text}</p>}
              <div className="flex flex-wrap items-center gap-x-4 gap-y-2 mb-4 text-sm text-muted">
                <span>{plural(d.runs.length, "run")}, newest first{problems ? `; ${problems} need a look` : ""}.</span>
                <label className="inline-flex items-center gap-2 cursor-pointer ml-auto">
                  <input type="checkbox" checked={onlyProblems} onChange={e => setOnlyProblems(e.target.checked)} className="size-4 accent-[var(--t-accent)]" />
                  Only runs with a failed step, an error, a repeated call or a flagged answer
                </label>
              </div>
              {shown.length === 0 ? (
                <EmptyState title="Nothing needs a look">Every run in the list finished with its tools working and its answer not flagged.</EmptyState>
              ) : (
                <div className="panel overflow-hidden" role="list" aria-label="Agent runs, newest first">
                  <div className="hidden md:grid grid-cols-[96px_84px_minmax(0,1fr)_92px_72px_minmax(0,180px)] gap-4 items-center px-5 h-10 text-xs text-subtle border-b border-line" aria-hidden>
                    <span>Started</span><span>Status</span><span>Question</span><span>Steps</span><span>Time</span><span>Tools / problems</span>
                  </div>
                  {shown.map(r => <div role="listitem" key={r.id}><Row r={r} /></div>)}
                </div>
              )}
              {d.observations && <ToolCounts o={d.observations} />}
            </>
          );
        }}
      </Load>
    </>
  );
}
