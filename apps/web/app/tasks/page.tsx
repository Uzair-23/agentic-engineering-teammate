"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { StatusBadge } from "@/components/status-badge";
import { listTasks, type PaginatedResponse, type Task } from "@/lib/api";

const PAGE_SIZE = 20;

export default function TasksPage() {
  const [data, setData] = useState<PaginatedResponse<Task> | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState<number>(0);

  useEffect(() => {
    let active = true;

    async function load() {
      try {
        const result = await listTasks(PAGE_SIZE, offset);
        if (!active) {
          return;
        }
        setData(result);
        setError(null);
      } catch (err) {
        if (!active) {
          return;
        }
        setError(err instanceof Error ? err.message : "Failed to load tasks.");
        setData(null);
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
  }, [offset]);

  function handlePageChange(nextOffset: number) {
    setLoading(true);
    setOffset(nextOffset);
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Tasks</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-zinc-400">
            Engineering tasks recorded in the backend, ordered newest first.
          </p>
        </div>
        {data && (
          <span className="text-xs font-medium text-slate-500 dark:text-zinc-400">
            Total: {data.total}
          </span>
        )}
      </div>

      {loading ? (
        <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
          Loading tasks...
        </div>
      ) : error ? (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
          <p className="font-medium">Unable to load tasks</p>
          <p className="mt-1">{error}</p>
        </div>
      ) : !data || data.items.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center">
          <p className="text-sm font-medium text-slate-800 dark:text-zinc-200">
            No tasks found
          </p>
          <p className="mt-1 text-xs text-slate-500 dark:text-zinc-400">
            Create a task via POST /api/v1/tasks to see it listed here.
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950">
            <ul className="divide-y divide-slate-200 dark:divide-zinc-800">
              {data.items.map((task) => (
                <li key={task.id}>
                  <Link
                    href={`/tasks/${task.id}`}
                    className="flex flex-wrap items-center justify-between gap-4 px-5 py-4 hover:bg-slate-50 dark:hover:bg-zinc-900/60"
                  >
                    <div className="space-y-1">
                      <div className="flex items-center gap-2.5">
                        <span className="font-mono text-sm font-semibold text-slate-900 dark:text-zinc-100">
                          Issue #{task.issue_number}
                        </span>
                        <StatusBadge status={task.status} />
                      </div>
                      <p className="font-mono text-xs text-slate-500 dark:text-zinc-400">
                        {task.id}
                      </p>
                    </div>
                    <div className="text-right text-xs text-slate-500 dark:text-zinc-400">
                      <p>Stage: {task.current_stage ?? "—"}</p>
                      <p className="mt-0.5">
                        {new Date(task.created_at).toLocaleString()}
                      </p>
                    </div>
                  </Link>
                </li>
              ))}
            </ul>
          </div>

          {data.total > PAGE_SIZE && (
            <div className="flex items-center justify-between text-sm">
              <button
                type="button"
                disabled={offset === 0}
                onClick={() => handlePageChange(Math.max(0, offset - PAGE_SIZE))}
                className="rounded-md border border-slate-300 dark:border-zinc-700 px-3 py-1.5 font-medium disabled:opacity-40"
              >
                Previous
              </button>
              <span className="text-xs text-slate-500 dark:text-zinc-400">
                Showing {offset + 1}–{Math.min(offset + data.items.length, data.total)} of{" "}
                {data.total}
              </span>
              <button
                type="button"
                disabled={offset + PAGE_SIZE >= data.total}
                onClick={() => handlePageChange(offset + PAGE_SIZE)}
                className="rounded-md border border-slate-300 dark:border-zinc-700 px-3 py-1.5 font-medium disabled:opacity-40"
              >
                Next
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
