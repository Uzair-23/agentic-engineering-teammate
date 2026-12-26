"use client";

import { FailureExplanation } from "@/components/failure-explanation";
import type {
  AgentEvent,
  FailureReasonInfo,
  Task,
  ToolExecutionRead,
} from "@/lib/api";

function findLastSuccessfulStage(events: AgentEvent[]): string | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const ev = events[i];
    if (ev.event_type === "node_transition") {
      const payload = ev.payload ?? {};
      const status = payload.status;
      if (status === "ok" || status === "completed") {
        const stage = payload.to_stage ?? payload.node;
        if (typeof stage === "string" && stage.length > 0) {
          return stage;
        }
      }
    }
  }
  return null;
}

export function TaskFailurePanel({
  task,
  events,
  executions,
  catalog,
}: {
  task: Task;
  events: AgentEvent[];
  executions: ToolExecutionRead[];
  catalog?: Record<string, FailureReasonInfo>;
}) {
  if (task.status !== "FAILED" && task.status !== "CANCELLED") {
    return null;
  }

  const lastGoodStage = findLastSuccessfulStage(events);
  const recentEvents = events.slice(-5);
  const failingExec =
    [...executions]
      .reverse()
      .find((ex) => (ex.exit_code !== null && ex.exit_code !== 0) || ex.stderr) ??
    executions[executions.length - 1] ??
    null;

  const logExcerpt = failingExec
    ? (failingExec.stderr || failingExec.stdout || "").slice(-1200)
    : null;

  return (
    <section
      aria-label="Failure and termination summary"
      className="space-y-4 rounded-lg border border-rose-500/40 bg-rose-950/20 p-4 sm:p-6"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold text-rose-100">
          {task.status === "CANCELLED"
            ? "Task Stopped / Cancelled"
            : "Task Failed"}
        </h2>
        <span className="font-mono text-xs text-rose-200">
          Stopped at: {task.current_stage ?? "unknown"}
          {lastGoodStage ? ` (last successful: ${lastGoodStage})` : ""}
        </span>
      </div>

      {task.failure_reason && (
        <FailureExplanation code={task.failure_reason} catalog={catalog} />
      )}

      {recentEvents.length > 0 && (
        <div className="space-y-1.5">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-rose-200/80">
            Last events before stop
          </h3>
          <ul className="space-y-1 text-xs">
            {recentEvents.map((ev) => (
              <li
                key={ev.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded bg-zinc-950/70 px-2.5 py-1.5 font-mono text-zinc-200"
              >
                <span>{ev.event_type}</span>
                <span className="text-zinc-400">
                  {new Date(ev.created_at).toLocaleTimeString()}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {logExcerpt && (
        <div className="space-y-1.5">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-rose-200/80">
            Relevant log excerpt ({failingExec?.tool_name})
          </h3>
          <pre className="max-h-48 overflow-auto rounded border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-rose-200 whitespace-pre-wrap break-words">
            {logExcerpt}
          </pre>
        </div>
      )}
    </section>
  );
}
