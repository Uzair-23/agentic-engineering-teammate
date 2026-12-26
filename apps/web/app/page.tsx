"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { FailureExplanation } from "@/components/failure-explanation";
import { LiveStatusPill } from "@/components/live-status-pill";
import { StatusBadge } from "@/components/status-badge";
import {
  getDashboardSummary,
  getLlmUsage24h,
  getUserStreamUrl,
  type AttentionKind,
  type DashboardSummaryResponse,
  type LlmUsage24hResponse,
  type TaskStatus,
} from "@/lib/api";
import { useEventStream } from "@/lib/use-event-stream";

const RUNNING_STATUSES = new Set<TaskStatus>([
  "CREATED",
  "QUEUED",
  "ANALYZING",
  "PLANNING_APPROVED",
  "CODING",
  "TESTING",
  "REVIEWING",
]);

function formatAttentionLabel(kind: AttentionKind): string {
  switch (kind) {
    case "plan_approval":
      return "Plan approval required";
    case "final_review":
      return "Final review required";
    case "retryable_pr_failure":
      return "PR creation retry available";
    case "needs_clarification":
      return "Clarification requested";
  }
}

function formatTimeRemaining(expiresAt: string | null): string | null {
  if (!expiresAt) {
    return null;
  }
  const diffMs = new Date(expiresAt).getTime() - Date.now();
  if (Number.isNaN(diffMs)) {
    return null;
  }
  if (diffMs <= 0) {
    return "Expired";
  }
  const totalMinutes = Math.floor(diffMs / 60_000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours > 0) {
    return `${hours}h ${minutes}m left`;
  }
  return `${minutes}m left`;
}

function safeHttpUrl(rawUrl: string | null | undefined): string | null {
  if (!rawUrl) {
    return null;
  }
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export default function DashboardPage() {
  const [summary, setSummary] = useState<DashboardSummaryResponse | null>(null);
  const [llmUsage, setLlmUsage] = useState<LlmUsage24hResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    try {
      const [dash, usage] = await Promise.all([
        getDashboardSummary(),
        getLlmUsage24h(),
      ]);
      setSummary(dash);
      setLlmUsage(usage);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load dashboard.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    async function init() {
      try {
        const [dash, usage] = await Promise.all([
          getDashboardSummary(),
          getLlmUsage24h(),
        ]);
        if (!active) {
          return;
        }
        setSummary(dash);
        setLlmUsage(usage);
        setError(null);
      } catch (err) {
        if (active) {
          setError(err instanceof Error ? err.message : "Failed to load dashboard.");
        }
      } finally {
        if (active) {
          setLoading(false);
        }
      }
    }
    void init();
    return () => {
      active = false;
    };
  }, []);

  const stream = useEventStream({
    url: (() => {
      try {
        return getUserStreamUrl();
      } catch {
        return null;
      }
    })(),
    onUserSummary: () => {
      void loadAll();
    },
    onCatchUp: async () => {
      await loadAll();
    },
    onPoll: loadAll,
  });

  if (loading && !summary) {
    return (
      <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
        Loading dashboard...
      </div>
    );
  }

  if (error && !summary) {
    return (
      <div className="rounded-lg border border-rose-200 bg-rose-50 p-6 text-sm text-rose-800 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-200">
        <p className="font-medium">Unable to load dashboard</p>
        <p className="mt-1">{error}</p>
      </div>
    );
  }

  if (!summary) {
    return null;
  }

  const runningTasks = summary.recent_tasks.filter(
    (t) =>
      RUNNING_STATUSES.has(t.status) ||
      (t.status === "CREATING_PR" && t.current_stage !== "pr_retry_available"),
  );

  const metrics = summary.metrics_30d;

  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Dashboard</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-zinc-400">
            Live overview of tasks needing your decision, repositories, pull requests, and 30-day metrics.
          </p>
        </div>
        <LiveStatusPill mode={stream.mode} />
      </div>

      {/* 1. Needs your attention */}
      <section aria-labelledby="attention-heading" className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 id="attention-heading" className="text-lg font-semibold">
            Needs your attention ({summary.attention_tasks.length})
          </h2>
          <Link
            href="/tasks?status_group=waiting_for_me"
            className="text-xs font-medium text-sky-700 hover:underline dark:text-sky-400"
          >
            View all waiting tasks
          </Link>
        </div>

        {summary.attention_tasks.length === 0 ? (
          <div className="rounded-lg border border-slate-200 bg-white p-5 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
            No tasks currently waiting for your approval or clarification.
          </div>
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {summary.attention_tasks.map((item) => {
              const remaining = formatTimeRemaining(item.expires_at);
              return (
                <div
                  key={item.task_id}
                  className="flex flex-col justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50/40 p-4 dark:border-amber-900/70 dark:bg-amber-950/20"
                >
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs font-semibold uppercase tracking-wide text-amber-900 dark:text-amber-300">
                        {formatAttentionLabel(item.attention_kind)}
                      </span>
                      {remaining && (
                        <span className="rounded bg-white/80 px-2 py-0.5 text-xs font-medium text-slate-700 dark:bg-zinc-900 dark:text-zinc-300">
                          {remaining}
                        </span>
                      )}
                    </div>
                    <Link
                      href={`/tasks/${item.task_id}`}
                      className="block text-sm font-semibold text-slate-900 hover:underline dark:text-zinc-100"
                    >
                      #{item.issue_number} {item.issue_title ?? "Untitled issue"}
                    </Link>
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusBadge status={item.status} />
                      {item.current_stage && (
                        <span className="text-xs text-slate-600 dark:text-zinc-400">
                          Stage: {item.current_stage}
                        </span>
                      )}
                    </div>
                    {item.failure_reason && (
                      <FailureExplanation code={item.failure_reason} />
                    )}
                  </div>
                  <div>
                    <Link
                      href={`/tasks/${item.task_id}`}
                      className="inline-flex items-center rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 dark:bg-zinc-100 dark:text-zinc-900 dark:hover:bg-zinc-200"
                    >
                      Open task
                    </Link>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 2. Connected repositories */}
      <section aria-labelledby="repos-heading" className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 id="repos-heading" className="text-lg font-semibold">
            Connected repositories ({summary.repositories.length})
          </h2>
          <Link
            href="/repositories"
            className="text-xs font-medium text-sky-700 hover:underline dark:text-sky-400"
          >
            Manage repositories
          </Link>
        </div>
        {summary.repositories.length === 0 ? (
          <div className="rounded-lg border border-slate-200 bg-white p-5 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
            No connected repositories found.
          </div>
        ) : (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {summary.repositories.slice(0, 6).map((repo) => (
              <Link
                key={repo.id}
                href={`/repositories/${repo.id}`}
                className="flex flex-col justify-between gap-2 rounded-lg border border-slate-200 bg-white p-4 transition-colors hover:border-slate-300 dark:border-zinc-800 dark:bg-zinc-950 dark:hover:border-zinc-700"
              >
                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-sm font-semibold text-slate-900 dark:text-zinc-100">
                      {repo.owner}/{repo.name}
                    </span>
                    <span
                      className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium ${
                        repo.supported
                          ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
                          : "bg-zinc-200 text-zinc-800 dark:bg-zinc-800 dark:text-zinc-300"
                      }`}
                    >
                      <span aria-hidden="true">{repo.supported ? "✓" : "!"}</span>
                      <span>{repo.supported ? "Supported" : "Unsupported"}</span>
                    </span>
                  </div>
                  <p className="text-xs text-slate-600 dark:text-zinc-400">
                    Language: {repo.language ?? "Unknown"} · Open tasks: {repo.open_task_count}
                  </p>
                  {repo.unsupported_reason && (
                    <p className="text-xs text-amber-800 dark:text-amber-300">
                      {repo.unsupported_reason}
                    </p>
                  )}
                </div>
                <p className="text-[11px] text-slate-500 dark:text-zinc-400">
                  Last sync:{" "}
                  {repo.synced_at
                    ? new Date(repo.synced_at).toLocaleString()
                    : "Never"}
                </p>
              </Link>
            ))}
          </div>
        )}
      </section>

      {/* 3. Running tasks & Recent tasks */}
      <div className="grid gap-6 lg:grid-cols-2">
        <section aria-labelledby="running-heading" className="space-y-3">
          <h2 id="running-heading" className="text-lg font-semibold">
            Running tasks ({runningTasks.length})
          </h2>
          {runningTasks.length === 0 ? (
            <div className="rounded-lg border border-slate-200 bg-white p-5 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
              No tasks currently executing.
            </div>
          ) : (
            <ul className="space-y-2">
              {runningTasks.map((task) => (
                <li
                  key={task.id}
                  className="rounded-lg border border-slate-200 bg-white p-3.5 dark:border-zinc-800 dark:bg-zinc-950"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <Link
                      href={`/tasks/${task.id}`}
                      className="text-sm font-medium text-slate-900 hover:underline dark:text-zinc-100"
                    >
                      #{task.issue_number} {task.issue_title ?? "Untitled issue"}
                    </Link>
                    <StatusBadge status={task.status} />
                  </div>
                  <p className="mt-1 text-xs text-slate-500 dark:text-zinc-400">
                    Stage: {task.current_stage ?? "pending"}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section aria-labelledby="recent-tasks-heading" className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 id="recent-tasks-heading" className="text-lg font-semibold">
              Recent tasks
            </h2>
            <Link
              href="/tasks"
              className="text-xs font-medium text-sky-700 hover:underline dark:text-sky-400"
            >
              All tasks
            </Link>
          </div>
          <ul className="space-y-2">
            {summary.recent_tasks.slice(0, 6).map((task) => (
              <li
                key={task.id}
                className="space-y-2 rounded-lg border border-slate-200 bg-white p-3.5 dark:border-zinc-800 dark:bg-zinc-950"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <Link
                    href={`/tasks/${task.id}`}
                    className="text-sm font-medium text-slate-900 hover:underline dark:text-zinc-100"
                  >
                    #{task.issue_number} {task.issue_title ?? "Untitled issue"}
                  </Link>
                  <StatusBadge status={task.status} />
                </div>
                {task.status === "FAILED" && task.failure_reason && (
                  <FailureExplanation code={task.failure_reason} />
                )}
              </li>
            ))}
          </ul>
        </section>
      </div>

      {/* 4. Recent pull requests */}
      <section aria-labelledby="prs-heading" className="space-y-3">
        <h2 id="prs-heading" className="text-lg font-semibold">
          Recent pull requests ({summary.recent_pull_requests.length})
        </h2>
        {summary.recent_pull_requests.length === 0 ? (
          <div className="rounded-lg border border-slate-200 bg-white p-5 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
            No pull requests recorded yet.
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-zinc-800 dark:bg-zinc-950">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-zinc-800 dark:text-zinc-400">
                <tr>
                  <th className="px-4 py-2.5">Branch</th>
                  <th className="px-4 py-2.5">PR State</th>
                  <th className="px-4 py-2.5">Publish State</th>
                  <th className="px-4 py-2.5">Task</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 dark:divide-zinc-800">
                {summary.recent_pull_requests.map((pr) => {
                  const safeUrl = safeHttpUrl(pr.pr_url);
                  return (
                    <tr key={pr.id}>
                      <td className="px-4 py-2.5 font-mono text-xs">
                        {safeUrl ? (
                          <a
                            href={safeUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-sky-700 hover:underline dark:text-sky-400"
                          >
                            #{pr.pr_number} ({pr.branch_name})
                          </a>
                        ) : (
                          <span>{pr.branch_name}</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-xs">
                        {pr.pr_state ?? "not created"}
                      </td>
                      <td className="px-4 py-2.5 text-xs">{pr.publish_state}</td>
                      <td className="px-4 py-2.5 text-xs">
                        <Link
                          href={`/tasks/${pr.task_id}`}
                          className="text-sky-700 hover:underline dark:text-sky-400"
                        >
                          View task
                        </Link>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 5. 30-day summaries with explicit denominators & 6. Model usage card */}
      <div className="grid gap-6 lg:grid-cols-2">
        <section
          aria-labelledby="metrics-heading"
          className="space-y-3 rounded-lg border border-slate-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-950"
        >
          <h2 id="metrics-heading" className="text-lg font-semibold">
            30-day success &amp; failure summary
          </h2>
          <dl className="grid grid-cols-2 gap-3 text-sm">
            <div className="rounded-md bg-slate-50 p-3 dark:bg-zinc-900">
              <dt className="text-xs text-slate-500 dark:text-zinc-400">
                Completed / Started
              </dt>
              <dd className="mt-1 text-base font-semibold">
                {metrics.tasks_completed} / {metrics.tasks_started}
              </dd>
            </div>
            <div className="rounded-md bg-slate-50 p-3 dark:bg-zinc-900">
              <dt className="text-xs text-slate-500 dark:text-zinc-400">
                Plans Approved / Started
              </dt>
              <dd className="mt-1 text-base font-semibold">
                {metrics.plans_approved} / {metrics.tasks_started}
              </dd>
            </div>
            <div className="rounded-md bg-slate-50 p-3 dark:bg-zinc-900">
              <dt className="text-xs text-slate-500 dark:text-zinc-400">
                PRs Created / Plans Approved
              </dt>
              <dd className="mt-1 text-base font-semibold">
                {metrics.prs_created} / {metrics.plans_approved}
              </dd>
            </div>
            <div className="rounded-md bg-slate-50 p-3 dark:bg-zinc-900">
              <dt className="text-xs text-slate-500 dark:text-zinc-400">
                Failed / Started
              </dt>
              <dd className="mt-1 text-base font-semibold">
                {metrics.tasks_failed} / {metrics.tasks_started}
              </dd>
            </div>
          </dl>

          {metrics.failures_by_reason.length > 0 && (
            <div className="pt-2">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                Failures by reason (denominator: {metrics.tasks_failed} failed)
              </h3>
              <ul className="mt-2 space-y-1 text-xs">
                {metrics.failures_by_reason.map((item) => (
                  <li
                    key={item.failure_reason ?? "unknown"}
                    className="flex items-center justify-between"
                  >
                    <span className="font-mono">
                      {item.failure_reason ?? "unknown"}
                    </span>
                    <span className="font-semibold">
                      {item.count} / {metrics.tasks_failed}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>

        <section
          aria-labelledby="usage-heading"
          className="space-y-3 rounded-lg border border-slate-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-950"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="usage-heading" className="text-lg font-semibold">
              Model usage (last 24h)
            </h2>
            <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-zinc-800 dark:text-zinc-300">
              Local estimate
            </span>
          </div>
          {!llmUsage || llmUsage.models.length === 0 ? (
            <p className="text-sm text-slate-600 dark:text-zinc-400">
              No model calls recorded in the last 24 hours.
            </p>
          ) : (
            <div className="space-y-3">
              {llmUsage.models.map((m) => (
                <div
                  key={m.model}
                  className="rounded-md border border-slate-200 p-3 text-xs dark:border-zinc-800"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-mono font-semibold">{m.model}</span>
                    {m.role && (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] dark:bg-zinc-800">
                        {m.role}
                      </span>
                    )}
                  </div>
                  <div className="mt-2 grid grid-cols-2 gap-2">
                    <div>
                      <span className="text-slate-500 dark:text-zinc-400">
                        Requests (24h):{" "}
                      </span>
                      <span className="font-semibold">
                        {m.requests_24h}
                        {m.limits ? ` / ${m.limits.rpd} RPD` : ""}
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500 dark:text-zinc-400">
                        Tokens (24h):{" "}
                      </span>
                      <span className="font-semibold">
                        {m.total_tokens_24h.toLocaleString()}
                        {m.limits
                          ? ` / ${m.limits.tpd.toLocaleString()} TPD`
                          : ""}
                      </span>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
