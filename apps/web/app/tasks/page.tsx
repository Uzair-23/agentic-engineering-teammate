"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState } from "react";
import { FailureExplanation } from "@/components/failure-explanation";
import { LiveStatusPill } from "@/components/live-status-pill";
import { StatusBadge } from "@/components/status-badge";
import {
  getUserStreamUrl,
  listRepositories,
  listTasks,
  type PaginatedResponse,
  type Repository,
  type Task,
  type TaskStatusGroup,
} from "@/lib/api";
import { useEventStream } from "@/lib/use-event-stream";

const PAGE_SIZE = 20;

const STATUS_GROUP_OPTIONS: { value: "" | TaskStatusGroup; label: string }[] = [
  { value: "", label: "All statuses" },
  { value: "waiting_for_me", label: "Waiting for me" },
  { value: "running", label: "Running" },
  { value: "finished", label: "Finished" },
  { value: "failed", label: "Failed" },
];

function isValidStatusGroup(value: string | null): value is TaskStatusGroup {
  return (
    value === "waiting_for_me" ||
    value === "running" ||
    value === "finished" ||
    value === "failed"
  );
}

function TasksPageInner() {
  const searchParams = useSearchParams();
  const initialGroupParam = searchParams.get("status_group");
  const initialGroup: "" | TaskStatusGroup = isValidStatusGroup(initialGroupParam)
    ? initialGroupParam
    : "";

  const [statusGroup, setStatusGroup] = useState<"" | TaskStatusGroup>(initialGroup);
  const [repositoryId, setRepositoryId] = useState<string>("");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  const [currentCursor, setCurrentCursor] = useState<string | undefined>(undefined);

  const [repos, setRepos] = useState<Repository[]>([]);
  const [data, setData] = useState<PaginatedResponse<Task> | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void listRepositories(100, 0)
      .then((res) => setRepos(res.items))
      .catch(() => setRepos([]));
  }, []);

  const loadTasks = useCallback(async () => {
    try {
      const result = await listTasks(PAGE_SIZE, 0, {
        ...(statusGroup ? { status_group: statusGroup } : {}),
        ...(repositoryId ? { repository_id: repositoryId } : {}),
        ...(searchQuery.trim() ? { q: searchQuery.trim() } : {}),
        ...(currentCursor ? { cursor: currentCursor } : {}),
      });
      setData(result);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load tasks.");
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [statusGroup, repositoryId, searchQuery, currentCursor]);

  useEffect(() => {
    let active = true;
    async function init() {
      try {
        const result = await listTasks(PAGE_SIZE, 0, {
          ...(statusGroup ? { status_group: statusGroup } : {}),
          ...(repositoryId ? { repository_id: repositoryId } : {}),
          ...(searchQuery.trim() ? { q: searchQuery.trim() } : {}),
          ...(currentCursor ? { cursor: currentCursor } : {}),
        });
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
    void init();
    return () => {
      active = false;
    };
  }, [statusGroup, repositoryId, searchQuery, currentCursor]);

  const stream = useEventStream({
    url: (() => {
      try {
        return getUserStreamUrl();
      } catch {
        return null;
      }
    })(),
    onUserSummary: () => {
      void loadTasks();
    },
    onPoll: loadTasks,
  });

  function resetPagination() {
    setLoading(true);
    setCursorStack([]);
    setCurrentCursor(undefined);
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Tasks</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-zinc-400">
            Filter by attention state, repository, or issue title with live updates.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <LiveStatusPill mode={stream.mode} />
          {data && (
            <span className="text-xs font-medium text-slate-500 dark:text-zinc-400">
              Total: {data.total}
            </span>
          )}
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-950">
        <div className="flex flex-col gap-1">
          <label htmlFor="status-group-filter" className="text-xs font-medium">
            Status group
          </label>
          <select
            id="status-group-filter"
            value={statusGroup}
            onChange={(e) => {
              const val = e.target.value;
              setStatusGroup(isValidStatusGroup(val) ? val : "");
              resetPagination();
            }}
            className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-sm dark:border-zinc-700 dark:bg-zinc-900"
          >
            {STATUS_GROUP_OPTIONS.map((opt) => (
              <option key={opt.value || "all"} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor="repo-filter" className="text-xs font-medium">
            Repository
          </label>
          <select
            id="repo-filter"
            value={repositoryId}
            onChange={(e) => {
              setRepositoryId(e.target.value);
              resetPagination();
            }}
            className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-sm dark:border-zinc-700 dark:bg-zinc-900"
          >
            <option value="">All repositories</option>
            {repos.map((r) => (
              <option key={r.id} value={r.id}>
                {r.owner}/{r.name}
              </option>
            ))}
          </select>
        </div>

        <div className="flex min-w-[200px] flex-1 flex-col gap-1">
          <label htmlFor="task-search" className="text-xs font-medium">
            Search issue title
          </label>
          <input
            id="task-search"
            type="search"
            value={searchQuery}
            onChange={(e) => {
              setSearchQuery(e.target.value);
              resetPagination();
            }}
            placeholder="Search issues..."
            className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-sm dark:border-zinc-700 dark:bg-zinc-900"
          />
        </div>
      </div>

      {loading ? (
        <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
          Loading tasks...
        </div>
      ) : error ? (
        <div className="rounded-lg border border-rose-200 bg-rose-50 p-6 text-sm text-rose-800 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-200">
          <p className="font-medium">Unable to load tasks</p>
          <p className="mt-1">{error}</p>
        </div>
      ) : !data || data.items.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-300 bg-white p-8 text-center dark:border-zinc-700 dark:bg-zinc-950">
          <p className="text-sm font-medium text-slate-800 dark:text-zinc-200">
            No matching tasks found
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          <ul className="space-y-3">
            {data.items.map((task) => (
              <li
                key={task.id}
                className="space-y-2 rounded-lg border border-slate-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-950"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <Link
                    href={`/tasks/${task.id}`}
                    className="text-sm font-semibold text-slate-900 hover:underline dark:text-zinc-100"
                  >
                    #{task.issue_number} {task.issue_title ?? "Untitled issue"}
                  </Link>
                  <StatusBadge status={task.status} />
                </div>
                <div className="flex flex-wrap items-center gap-3 text-xs text-slate-500 dark:text-zinc-400">
                  <span>Stage: {task.current_stage ?? "pending"}</span>
                  <span>Updated: {new Date(task.updated_at).toLocaleString()}</span>
                </div>
                {task.status === "FAILED" && task.failure_reason && (
                  <FailureExplanation code={task.failure_reason} />
                )}
              </li>
            ))}
          </ul>

          <div className="flex items-center justify-between pt-2">
            <button
              type="button"
              disabled={cursorStack.length === 0}
              onClick={() => {
                setLoading(true);
                const prevStack = [...cursorStack];
                const prevCursor = prevStack.pop();
                setCursorStack(prevStack);
                setCurrentCursor(prevCursor);
              }}
              className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium disabled:opacity-40 dark:border-zinc-700"
            >
              Previous
            </button>
            <button
              type="button"
              disabled={!data.next_cursor}
              onClick={() => {
                if (!data.next_cursor) {
                  return;
                }
                setLoading(true);
                setCursorStack((prev) => [...prev, currentCursor ?? ""]);
                setCurrentCursor(data.next_cursor);
              }}
              className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium disabled:opacity-40 dark:border-zinc-700"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export default function TasksPage() {
  return (
    <Suspense
      fallback={
        <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
          Loading tasks...
        </div>
      }
    >
      <TasksPageInner />
    </Suspense>
  );
}
