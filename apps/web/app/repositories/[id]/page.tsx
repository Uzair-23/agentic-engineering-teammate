"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import {
  ApiError,
  createTask,
  getDashboardSummary,
  getRepositoryIssueDetail,
  listRepositoryIssues,
  type DashboardRepositorySummary,
  type RepositoryIssueDetail,
  type RepositoryIssueListResponse,
} from "@/lib/api";

const PAGE_SIZE = 20;

function formatCreateTaskError(err: unknown): string {
  if (err instanceof ApiError) {
    switch (err.code) {
      case "issue_closed":
        return "This issue is closed. Only open issues can be used to create a task.";
      case "issue_is_pull_request":
        return "This item is a pull request, not an issue. Select an open issue instead.";
      case "repository_unsupported":
        return `This repository is unsupported for MVP task runs: ${err.detail}`;
      case "repository_not_connected":
        return "This repository is not actively connected to a GitHub installation. Reconnect or sync on the Repositories page.";
      case "issue_not_found":
        return "This issue could not be found on GitHub.";
      case "github_rate_limited":
        return "GitHub API rate limit exceeded. Please wait and try again.";
      case "new_tasks_disabled":
        return "New task creation is temporarily paused for maintenance. Please try again later.";
      case "user_concurrency_limit_exceeded":
        return "You have reached your active task concurrency limit. Wait for a running task to finish or cancel one.";
      case "repo_concurrency_limit_exceeded":
        return "This repository already has an active task running. Wait for it to finish before starting another.";
      case "user_daily_token_limit_exceeded":
        return "Your daily token quota has been reached. Please wait before starting a new task.";
      default:
        return err.detail;
    }
  }
  return err instanceof Error ? err.message : "Failed to create task.";
}

function safeExternalHttpUrl(rawUrl: string): string | null {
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

export default function RepositoryIssuesPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const repositoryId = typeof params.id === "string" ? params.id : "";

  const [repoMeta, setRepoMeta] = useState<DashboardRepositorySummary | null>(null);
  const [page, setPage] = useState<number>(1);
  const [issuesData, setIssuesData] =
    useState<RepositoryIssueListResponse | null>(null);
  const [issuesLoading, setIssuesLoading] = useState<boolean>(true);
  const [issuesError, setIssuesError] = useState<string | null>(null);

  const [selectedIssueNumber, setSelectedIssueNumber] = useState<number | null>(
    null,
  );
  const [detail, setDetail] = useState<RepositoryIssueDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const [creatingTask, setCreatingTask] = useState<boolean>(false);
  const [createError, setCreateError] = useState<string | null>(null);

  useEffect(() => {
    if (!repositoryId) {
      return;
    }
    let active = true;
    void getDashboardSummary()
      .then((summary) => {
        if (!active) {
          return;
        }
        const match =
          summary.repositories.find((r) => r.id === repositoryId) ?? null;
        setRepoMeta(match);
      })
      .catch(() => {
        if (active) {
          setRepoMeta(null);
        }
      });
    return () => {
      active = false;
    };
  }, [repositoryId]);

  useEffect(() => {
    if (!repositoryId) {
      return;
    }
    let active = true;

    async function loadIssues() {
      try {
        const result = await listRepositoryIssues(
          repositoryId,
          "open",
          page,
          PAGE_SIZE,
        );
        if (!active) {
          return;
        }
        setIssuesData(result);
        setIssuesError(null);
      } catch (err) {
        if (!active) {
          return;
        }
        setIssuesData(null);
        setIssuesError(
          err instanceof Error ? err.message : "Failed to load open issues.",
        );
      } finally {
        if (active) {
          setIssuesLoading(false);
        }
      }
    }

    void loadIssues();
    return () => {
      active = false;
    };
  }, [repositoryId, page]);

  useEffect(() => {
    if (!repositoryId || selectedIssueNumber === null) {
      return;
    }
    const targetIssueNumber = selectedIssueNumber;
    let active = true;

    async function loadDetail() {
      try {
        const result = await getRepositoryIssueDetail(
          repositoryId,
          targetIssueNumber,
        );
        if (!active) {
          return;
        }
        setDetail(result);
        setDetailError(null);
      } catch (err) {
        if (!active) {
          return;
        }
        setDetail(null);
        setDetailError(
          err instanceof Error ? err.message : "Failed to load issue details.",
        );
      } finally {
        if (active) {
          setDetailLoading(false);
        }
      }
    }

    void loadDetail();
    return () => {
      active = false;
    };
  }, [repositoryId, selectedIssueNumber]);

  function handlePageChange(nextPage: number) {
    setIssuesLoading(true);
    setPage(nextPage);
  }

  function handleSelectIssue(issueNumber: number) {
    setSelectedIssueNumber(issueNumber);
    setDetailLoading(true);
    setDetailError(null);
    setCreateError(null);
  }

  async function handleCreateTask() {
    if (!repositoryId || detail === null || creatingTask) {
      return;
    }
    setCreatingTask(true);
    setCreateError(null);
    const idempotencyKey = crypto.randomUUID();
    try {
      const task = await createTask(repositoryId, detail.number, idempotencyKey);
      router.push(`/tasks/${task.id}`);
    } catch (err) {
      setCreateError(formatCreateTaskError(err));
      setCreatingTask(false);
    }
  }

  const safeUrl = detail ? safeExternalHttpUrl(detail.url) : null;
  const anyCommentTruncated =
    detail?.comments.some((comment) => comment.truncated) ?? false;
  const showTruncatedNotice = Boolean(
    detail &&
      (detail.body_truncated ||
        detail.comments_truncated ||
        anyCommentTruncated),
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <Link
            href="/repositories"
            className="text-sm font-medium text-slate-600 dark:text-zinc-400 hover:text-slate-900 dark:hover:text-zinc-100"
          >
            &larr; Back to Repositories
          </Link>
          <h1 className="mt-2 text-2xl font-semibold tracking-tight">
            {repoMeta ? `${repoMeta.owner}/${repoMeta.name}` : "Open Issues"}
          </h1>
          <p className="mt-1 font-mono text-xs text-slate-500 dark:text-zinc-400">
            Repository: {repositoryId || "—"}
          </p>
          {repoMeta && (
            <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
              <span
                className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-medium ${
                  repoMeta.supported
                    ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
                    : "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200"
                }`}
              >
                <span aria-hidden="true">{repoMeta.supported ? "✓" : "!"}</span>
                <span>
                  {repoMeta.supported
                    ? `Supported (${repoMeta.language ?? "Python"})`
                    : `Unsupported (${repoMeta.language ?? "Unknown"})`}
                </span>
              </span>
              <span className="text-slate-600 dark:text-zinc-400">
                Default branch: {repoMeta.default_branch}
              </span>
              <span className="text-slate-600 dark:text-zinc-400">
                Open tasks: {repoMeta.open_task_count}
              </span>
              {repoMeta.unsupported_reason && (
                <span className="text-amber-800 dark:text-amber-300">
                  Reason: {repoMeta.unsupported_reason}
                </span>
              )}
            </div>
          )}
        </div>
      </div>

      {!repositoryId ? (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
          Missing repository ID in URL.
        </div>
      ) : (
        <div className="grid gap-6 lg:grid-cols-12">
          <section className="space-y-4 lg:col-span-5">
            {issuesLoading ? (
              <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
                Loading open issues...
              </div>
            ) : issuesError ? (
              <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
                <p className="font-medium">Unable to load issues</p>
                <p className="mt-1">{issuesError}</p>
              </div>
            ) : !issuesData || issuesData.items.length === 0 ? (
              <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center">
                <p className="text-sm font-medium text-slate-800 dark:text-zinc-200">
                  No open issues found
                </p>
                <p className="mt-1 text-xs text-slate-500 dark:text-zinc-400">
                  This repository currently has no open issues (pull requests are
                  excluded).
                </p>
              </div>
            ) : (
              <div className="space-y-3">
                <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950">
                  <ul className="divide-y divide-slate-200 dark:divide-zinc-800">
                    {issuesData.items.map((issue) => {
                      const isSelected = selectedIssueNumber === issue.number;
                      return (
                        <li key={issue.number}>
                          <button
                            type="button"
                            onClick={() => handleSelectIssue(issue.number)}
                            className={`w-full px-4 py-3.5 text-left transition-colors hover:bg-slate-50 dark:hover:bg-zinc-900/60 ${
                              isSelected
                                ? "bg-slate-50 dark:bg-zinc-900"
                                : ""
                            }`}
                          >
                            <div className="flex items-start justify-between gap-2">
                              <span className="text-sm font-medium text-slate-900 dark:text-zinc-100">
                                #{issue.number} {issue.title}
                              </span>
                              <span className="shrink-0 rounded bg-slate-100 dark:bg-zinc-800 px-2 py-0.5 text-xs text-slate-600 dark:text-zinc-300">
                                {issue.comments_count} comments
                              </span>
                            </div>
                            {issue.labels.length > 0 && (
                              <div className="mt-2 flex flex-wrap gap-1.5">
                                {issue.labels.map((label) => (
                                  <span
                                    key={label.name}
                                    className="rounded-full bg-slate-100 dark:bg-zinc-800 px-2 py-0.5 text-xs text-slate-700 dark:text-zinc-300"
                                  >
                                    {label.name}
                                  </span>
                                ))}
                              </div>
                            )}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                </div>

                {(page > 1 || issuesData.has_next) && (
                  <div className="flex items-center justify-between text-sm">
                    <button
                      type="button"
                      disabled={page <= 1}
                      onClick={() => handlePageChange(Math.max(1, page - 1))}
                      className="rounded-md border border-slate-300 dark:border-zinc-700 px-3 py-1.5 font-medium disabled:opacity-40"
                    >
                      Previous
                    </button>
                    <span className="text-xs text-slate-500 dark:text-zinc-400">
                      Page {issuesData.page}
                    </span>
                    <button
                      type="button"
                      disabled={!issuesData.has_next}
                      onClick={() => handlePageChange(page + 1)}
                      className="rounded-md border border-slate-300 dark:border-zinc-700 px-3 py-1.5 font-medium disabled:opacity-40"
                    >
                      Next
                    </button>
                  </div>
                )}
              </div>
            )}
          </section>

          <section className="lg:col-span-7">
            {selectedIssueNumber === null ? (
              <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center text-sm text-slate-600 dark:text-zinc-400">
                Select an open issue from the list to inspect its plain-text
                details and create a task.
              </div>
            ) : detailLoading ? (
              <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
                Loading issue #{selectedIssueNumber}...
              </div>
            ) : detailError ? (
              <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
                <p className="font-medium">Unable to load issue details</p>
                <p className="mt-1">{detailError}</p>
              </div>
            ) : !detail ? (
              <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center text-sm text-slate-600 dark:text-zinc-400">
                Issue details unavailable.
              </div>
            ) : (
              <div className="space-y-5 rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6">
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div className="space-y-1">
                    <h2 className="text-lg font-semibold text-slate-900 dark:text-zinc-100">
                      #{detail.number} {detail.title}
                    </h2>
                    <div className="flex flex-wrap items-center gap-3 text-xs text-slate-500 dark:text-zinc-400">
                      <span>State: {detail.state}</span>
                      <span>Author: {detail.author ?? "Unknown"}</span>
                      <span>
                        Updated: {new Date(detail.updated_at).toLocaleString()}
                      </span>
                      {safeUrl && (
                        <a
                          href={safeUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="underline hover:text-slate-900 dark:hover:text-zinc-100"
                        >
                          View on GitHub
                        </a>
                      )}
                    </div>
                  </div>

                  <button
                    type="button"
                    onClick={() => void handleCreateTask()}
                    disabled={creatingTask}
                    className="rounded-md bg-slate-900 dark:bg-zinc-100 px-4 py-2 text-sm font-medium text-white dark:text-zinc-900 hover:opacity-90 disabled:opacity-50"
                  >
                    {creatingTask ? "Creating task..." : "Create task"}
                  </button>
                </div>

                {createError && (
                  <div className="rounded-md border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 px-4 py-3 text-sm text-rose-800 dark:text-rose-200">
                    <p className="font-medium">Unable to create task</p>
                    <p className="mt-0.5">{createError}</p>
                  </div>
                )}

                <div className="rounded-md border border-slate-200 dark:border-zinc-800 bg-slate-50 dark:bg-zinc-900/50 px-3.5 py-2 text-xs text-slate-600 dark:text-zinc-400">
                  Issue text and comments below come from untrusted external input
                  and are rendered strictly as plain text.
                </div>

                {showTruncatedNotice && (
                  <div className="rounded-md border border-amber-200 dark:border-amber-900 bg-amber-50 dark:bg-amber-950/40 px-4 py-2.5 text-xs text-amber-900 dark:text-amber-200">
                    Content truncated to fit configured ingestion limits
                    {detail.body_truncated ? " (issue body truncated)" : ""}
                    {detail.comments_truncated
                      ? ` (showing first ${detail.comments.length} of ${detail.comments_count} comments)`
                      : ""}
                    {anyCommentTruncated ? " (one or more comments truncated)" : ""}.
                  </div>
                )}

                {detail.labels.length > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {detail.labels.map((label) => (
                      <span
                        key={label.name}
                        className="rounded-full bg-slate-100 dark:bg-zinc-800 px-2.5 py-0.5 text-xs font-medium text-slate-700 dark:text-zinc-300"
                      >
                        {label.name}
                      </span>
                    ))}
                  </div>
                )}

                <div>
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                    Description (Plain Text)
                  </h3>
                  {detail.body ? (
                    <pre className="mt-2 max-h-96 overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-slate-200 dark:border-zinc-800 bg-slate-50 dark:bg-zinc-900 p-4 font-mono text-xs text-slate-800 dark:text-zinc-200">
                      {detail.body}
                    </pre>
                  ) : (
                    <p className="mt-2 text-sm text-slate-500 dark:text-zinc-400">
                      No issue description provided.
                    </p>
                  )}
                </div>

                <div>
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                    Comments ({detail.comments.length}
                    {detail.comments_truncated
                      ? ` of ${detail.comments_count}`
                      : ""}
                    )
                  </h3>
                  {detail.comments.length === 0 ? (
                    <p className="mt-2 text-sm text-slate-500 dark:text-zinc-400">
                      No comments on this issue.
                    </p>
                  ) : (
                    <ul className="mt-2 space-y-3">
                      {detail.comments.map((comment) => (
                        <li
                          key={comment.id}
                          className="rounded-md border border-slate-200 dark:border-zinc-800 p-3.5 text-sm"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-zinc-400">
                            <span className="font-medium text-slate-700 dark:text-zinc-300">
                              {comment.author ?? "Unknown"}
                            </span>
                            <div className="flex items-center gap-2">
                              {comment.truncated && (
                                <span className="rounded bg-amber-100 dark:bg-amber-950 px-1.5 py-0.5 text-amber-800 dark:text-amber-200">
                                  Truncated
                                </span>
                              )}
                              <span>
                                {new Date(comment.created_at).toLocaleString()}
                              </span>
                            </div>
                          </div>
                          <p className="mt-2 whitespace-pre-wrap break-words font-mono text-xs text-slate-800 dark:text-zinc-200">
                            {comment.body}
                          </p>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
