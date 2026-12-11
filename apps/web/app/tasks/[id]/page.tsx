"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { StatusBadge } from "@/components/status-badge";
import {
  type AgentEvent,
  getTask,
  listTaskEvents,
  type Task,
} from "@/lib/api";

export default function TaskDetailPage() {
  const params = useParams<{ id: string }>();
  const taskId = typeof params.id === "string" ? params.id : "";

  const [task, setTask] = useState<Task | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!taskId) {
      return;
    }

    let active = true;

    async function load() {
      try {
        const [taskData, eventsData] = await Promise.all([
          getTask(taskId),
          listTaskEvents(taskId),
        ]);
        if (!active) {
          return;
        }
        setTask(taskData);
        setEvents(eventsData.items);
        setError(null);
      } catch (err) {
        if (!active) {
          return;
        }
        setTask(null);
        setEvents([]);
        setError(
          err instanceof Error ? err.message : "Failed to load task details.",
        );
      } finally {
        if (active) {
          setLoading(false);
        }
      }
    }

    void load();
    return () => {
      active = false;
    };
  }, [taskId]);

  const waitingForApproval =
    task?.status === "AWAITING_PLAN_APPROVAL" ||
    task?.status === "AWAITING_HUMAN_REVIEW";

  return (
    <div className="space-y-6">
      <div>
        <Link
          href="/tasks"
          className="text-sm font-medium text-slate-600 dark:text-zinc-400 hover:text-slate-900 dark:hover:text-zinc-100"
        >
          &larr; Back to Tasks
        </Link>
      </div>

      {!taskId ? (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
          Missing task ID in URL.
        </div>
      ) : loading ? (
        <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
          Loading task details and events...
        </div>
      ) : error ? (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
          <p className="font-medium">Unable to load task</p>
          <p className="mt-1">{error}</p>
        </div>
      ) : !task ? (
        <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center text-sm text-slate-600 dark:text-zinc-400">
          Task not found.
        </div>
      ) : (
        <div className="space-y-6">
          <section className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div>
                <h1 className="text-xl font-semibold tracking-tight">
                  Issue #{task.issue_number}
                </h1>
                <p className="mt-1 font-mono text-xs text-slate-500 dark:text-zinc-400">
                  {task.id}
                </p>
              </div>
              <StatusBadge status={task.status} />
            </div>

            {waitingForApproval && (
              <div className="mt-4 rounded-md border border-amber-200 dark:border-amber-900 bg-amber-50 dark:bg-amber-950/40 px-4 py-3 text-sm text-amber-900 dark:text-amber-200">
                This task is currently waiting for human approval ({task.status}).
              </div>
            )}

            {task.failure_reason && (
              <div className="mt-4 rounded-md border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 px-4 py-3 text-sm text-rose-800 dark:text-rose-200">
                <span className="font-medium">Failure reason:</span>{" "}
                {task.failure_reason}
              </div>
            )}

            <dl className="mt-5 grid gap-4 text-sm sm:grid-cols-2">
              <div>
                <dt className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                  Current Stage
                </dt>
                <dd className="mt-1 font-mono text-xs">
                  {task.current_stage ?? "—"}
                </dd>
              </div>
              <div>
                <dt className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                  Repository ID
                </dt>
                <dd className="mt-1 font-mono text-xs">{task.repository_id}</dd>
              </div>
              <div>
                <dt className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                  Idempotency Key
                </dt>
                <dd className="mt-1 font-mono text-xs">{task.idempotency_key}</dd>
              </div>
              <div>
                <dt className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                  Created At
                </dt>
                <dd className="mt-1 text-xs">
                  {new Date(task.created_at).toLocaleString()}
                </dd>
              </div>
            </dl>
          </section>

          <section className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6">
            <h2 className="text-base font-semibold">Event Timeline</h2>
            {events.length === 0 ? (
              <p className="mt-3 text-sm text-slate-500 dark:text-zinc-400">
                No events recorded for this task yet.
              </p>
            ) : (
              <ol className="mt-4 space-y-3">
                {events.map((event) => (
                  <li
                    key={event.id}
                    className="rounded-md border border-slate-200 dark:border-zinc-800 p-4 text-sm"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs font-semibold text-slate-900 dark:text-zinc-100">
                          {event.event_type}
                        </span>
                        <span className="rounded bg-slate-100 dark:bg-zinc-800 px-2 py-0.5 text-xs text-slate-700 dark:text-zinc-300">
                          {event.agent}
                        </span>
                      </div>
                      <span className="text-xs text-slate-500 dark:text-zinc-400">
                        {new Date(event.created_at).toLocaleString()}
                      </span>
                    </div>
                    <pre className="mt-2 overflow-x-auto rounded bg-slate-50 dark:bg-zinc-900 p-2.5 font-mono text-xs text-slate-700 dark:text-zinc-300">
                      {JSON.stringify(event.payload, null, 2)}
                    </pre>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
