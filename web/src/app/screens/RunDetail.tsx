import type { ReactNode } from "react";
import { paths, useApi, type RunDetail as Run } from "../api";
import { exact, num, when, words } from "../format";
import { href } from "../router";
import { Card, Load, LinkButton, PageTitle, RunStatusBadge, StepBadge } from "../components/ui";
import { runMarks, seconds } from "./Runs";

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-subtle">{label}</dt>
      <dd className="m-0 mt-1 num text-text truncate">{children}</dd>
    </div>
  );
}

function Steps({ run }: { run: Run }) {
  if (run.steps.length === 0) return <p className="text-muted m-0">No tool steps: the model answered directly.</p>;
  const longest = Math.max(1, ...run.steps.map(s => s.ms ?? 0));
  const first = new Map<string, number>();
  return (
    <ol className="m-0 p-0 list-none" aria-label="Tool steps, in order">
      {run.steps.map((s, i) => {
        const key = `${s.tool}\u0000${s.args_hash ?? ""}`;
        const same = s.args_hash && first.has(key) ? first.get(key) : undefined;
        if (!first.has(key)) first.set(key, i + 1);
        return (
          <li key={i} className="grid grid-cols-[32px_minmax(0,1fr)_auto] sm:grid-cols-[32px_minmax(0,1fr)_84px_minmax(0,160px)_72px] gap-x-4 gap-y-1 items-center py-3 border-b border-line last:border-b-0">
            <span className="num text-subtle text-sm">{i + 1}</span>
            <span className="min-w-0">
              <span className="font-mono text-sm text-text break-all">{s.tool}</span>
              {same !== undefined && <span className="block text-xs text-warn mt-0.5">same call as step {same}</span>}
            </span>
            <span className="justify-self-end sm:justify-self-start"><StepBadge ok={s.ok} /></span>
            <span className="col-start-2 sm:col-start-auto flex items-center gap-3 min-w-0">
              <span className="h-1.5 rounded-full bg-[var(--t-accent)] opacity-70 shrink-0" aria-hidden
                    style={{ width: s.ms === null ? 0 : `${Math.max(4, Math.round((s.ms / longest) * 100))}px` }} />
              <span className="num text-muted text-sm whitespace-nowrap">{seconds(s.ms)}</span>
            </span>
            <span className="col-start-2 sm:col-start-auto text-xs text-subtle" title={s.status_source === "exact"
              ? "Your code or the framework said whether this step worked."
              : "Worked out by ShiftLens from the tool's result (for example, a result starting with \"error\")."}>
              {s.status_source}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

export default function RunDetail({ id }: { id: string }) {
  const q = useApi<{ company: string; run: Run }>(paths.run(id));
  return (
    <>
      <div className="mb-6"><LinkButton variant="ghost" href={href({ name: "runs" })} className="-ml-3">← All runs</LinkButton></div>
      <Load q={q}>
        {({ company, run }) => {
          const marks = runMarks(run);
          const checks: string[] = [];
          if (run.flagged) checks.push(`flagged as unusual${run.distance !== null ? ` (distance ${num(run.distance)})` : ""}`);
          if (run.quality_flags.length) checks.push(`quality: ${run.quality_flags.map(words).join(", ")}`);
          return (
            <>
              <PageTitle sub={<span title={exact(run.created_at)}>{company} · {when(run.created_at)}</span>}>
                Run #{run.id}
              </PageTitle>
              <div className="grid gap-6">
                <Card title="Question and answer">
                  <p className="m-0 text-text whitespace-pre-wrap break-words">{run.question || "-"}</p>
                  <div className="border-t border-line my-4" />
                  <p className="m-0 text-muted whitespace-pre-wrap break-words max-h-[320px] overflow-auto">
                    {run.answer || <span className="text-subtle">(no answer)</span>}
                  </p>
                </Card>
                <Card title="The run">
                  <dl className="m-0 grid grid-cols-2 sm:grid-cols-4 gap-x-6 gap-y-4">
                    <Fact label="Status"><RunStatusBadge status={run.status} /></Fact>
                    <Fact label="Model calls">{run.model_calls}</Fact>
                    <Fact label="Time">{seconds(run.duration_ms)}</Fact>
                    <Fact label="Steps">{run.steps_count}{run.failed_steps ? `, ${run.failed_steps} failed` : ""}</Fact>
                    {run.prompt_version && <Fact label="Prompt">{run.prompt_version}</Fact>}
                    {run.model_version && <Fact label="Model">{run.model_version}</Fact>}
                    {run.tools_version && <Fact label="Tools">{run.tools_version}</Fact>}
                  </dl>
                  <p className="text-sm m-0 mt-5">
                    <span className="text-subtle">Answer check: </span>
                    <span className={checks.length ? "text-bad" : "text-muted"}>{checks.length ? checks.join("; ") : "not flagged"}</span>
                    {marks.some(m => m.startsWith("same call")) && (
                      <span className="block text-warn mt-1">The same tool was called with the same arguments {run.max_repeat} times.</span>
                    )}
                  </p>
                </Card>
                <Card title="Steps">
                  <Steps run={run} />
                  <p className="text-xs text-subtle mt-4 mb-0">
                    exact: your code or the framework said so; guessed: worked out from the tool's result. Tool arguments
                    and results are never recorded; "same call" compares a keyed hash of the arguments.
                  </p>
                </Card>
              </div>
            </>
          );
        }}
      </Load>
    </>
  );
}
