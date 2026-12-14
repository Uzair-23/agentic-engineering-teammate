"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useMemo, useState } from "react";
import {
  ApiError,
  getGitHubInstallUrl,
  listRepositories,
  type Repository,
  syncGitHubInstallation,
} from "@/lib/api";

const MAX_SUPPORTED_SIZE_KB = 50 * 1024;

const CALLBACK_ERROR_MESSAGES: Record<string, string> = {
  installation_pending:
    "GitHub App installation is pending organization admin approval.",
  invalid_installation_id:
    "GitHub returned an invalid or missing installation ID.",
  user_not_found:
    "The user bound to the installation state could not be found.",
  installation_not_found:
    "The GitHub App installation could not be verified on GitHub.",
  installation_already_linked:
    "This GitHub App installation is already connected to another user.",
  github_rate_limited:
    "GitHub rate limits prevented completing the connection. Try again shortly.",
  github_permission_denied:
    "GitHub denied permission to verify the installation.",
  github_unauthorized:
    "GitHub App authentication failed while verifying the installation.",
  github_upstream_error:
    "GitHub returned an upstream error during connection. Try again shortly.",
  database_error:
    "A database error occurred while saving the GitHub connection.",
};

function getUnsupportedReason(repo: Repository): string | null {
  const reasons: string[] = [];
  if (repo.archived) {
    reasons.push("Archived repository");
  }
  if (repo.language !== null && repo.language.trim() !== "") {
    if (repo.language.trim().toLowerCase() !== "python") {
      reasons.push(`Unsupported language: ${repo.language} (Python only in MVP)`);
    }
  }
  if (repo.size_kb > MAX_SUPPORTED_SIZE_KB) {
    const mb = (repo.size_kb / 1024).toFixed(1);
    reasons.push(`Exceeds 50 MB size limit (${mb} MB)`);
  }
  return reasons.length > 0 ? reasons.join("; ") : null;
}

function formatRepoSize(sizeKb: number): string {
  if (sizeKb < 1024) {
    return `${sizeKb} KB`;
  }
  return `${(sizeKb / 1024).toFixed(1)} MB`;
}

function RepositoriesContent() {
  const searchParams = useSearchParams();
  const connectedParam = searchParams.get("connected");
  const errorParam = searchParams.get("error");

  const [repositories, setRepositories] = useState<Repository[]>([]);
  const [total, setTotal] = useState<number>(0);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshTick, setRefreshTick] = useState<number>(0);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [connecting, setConnecting] = useState<boolean>(false);
  const [syncing, setSyncing] = useState<boolean>(false);
  const [actionMessage, setActionMessage] = useState<{
    kind: "success" | "error";
    text: string;
  } | null>(null);

  useEffect(() => {
    let active = true;

    async function loadRepos() {
      try {
        const result = await listRepositories(100, 0);
        if (!active) {
          return;
        }
        setRepositories(result.items);
        setTotal(result.total);
        setLoadError(null);
      } catch (err) {
        if (!active) {
          return;
        }
        setRepositories([]);
        setTotal(0);
        setLoadError(
          err instanceof Error ? err.message : "Failed to load repositories.",
        );
      } finally {
        if (active) {
          setLoading(false);
        }
      }
    }

    void loadRepos();
    return () => {
      active = false;
    };
  }, [refreshTick]);

  const installationIds = useMemo(() => {
    const ids = new Set<string>();
    for (const repo of repositories) {
      ids.add(repo.installation_id);
    }
    return Array.from(ids);
  }, [repositories]);

  const isConnected = installationIds.length > 0 || connectedParam === "1";

  async function handleConnectGitHub() {
    setConnecting(true);
    setActionMessage(null);
    try {
      const { install_url } = await getGitHubInstallUrl();
      window.location.assign(install_url);
    } catch (err) {
      const text =
        err instanceof ApiError && err.status === 404
          ? "GitHub integration is disabled on the API server (GITHUB_INTEGRATION_ENABLED=false)."
          : err instanceof Error
            ? err.message
            : "Failed to start GitHub connection.";
      setActionMessage({ kind: "error", text });
      setConnecting(false);
    }
  }

  async function handleSyncAll() {
    if (installationIds.length === 0) {
      return;
    }
    setSyncing(true);
    setActionMessage(null);
    try {
      let totalSynced = 0;
      let totalDeactivated = 0;
      for (const instId of installationIds) {
        const result = await syncGitHubInstallation(instId);
        totalSynced += result.synced_count;
        totalDeactivated += result.deactivated_count;
      }
      setLoading(true);
      setRefreshTick((prev) => prev + 1);
      setActionMessage({
        kind: "success",
        text: `Synced ${totalSynced} active repositories (${totalDeactivated} deactivated).`,
      });
    } catch (err) {
      const text =
        err instanceof ApiError && err.status === 404
          ? "GitHub sync is unavailable (integration disabled or installation removed)."
          : err instanceof Error
            ? err.message
            : "Failed to synchronize repositories.";
      setActionMessage({ kind: "error", text });
    } finally {
      setSyncing(false);
    }
  }

  const callbackErrorText = errorParam
    ? (CALLBACK_ERROR_MESSAGES[errorParam] ??
      `GitHub connection failed (${errorParam}).`)
    : null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="flex items-center gap-3">
            <h1 className="text-2xl font-semibold tracking-tight">
              Repositories
            </h1>
            <span
              className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                isConnected
                  ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
                  : "bg-slate-100 text-slate-700 dark:bg-zinc-800 dark:text-zinc-300"
              }`}
            >
              {isConnected ? "GitHub Connected" : "Not Connected"}
            </span>
          </div>
          <p className="mt-1 text-sm text-slate-600 dark:text-zinc-400">
            Connect a GitHub App installation, sync accessible repositories, and
            browse open issues to start tasks.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={() => void handleSyncAll()}
            disabled={syncing || loading || installationIds.length === 0}
            className="rounded-md border border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-900 px-3 py-1.5 text-sm font-medium hover:bg-slate-50 dark:hover:bg-zinc-800 disabled:opacity-50"
          >
            {syncing ? "Syncing..." : "Sync"}
          </button>
          <button
            type="button"
            onClick={() => void handleConnectGitHub()}
            disabled={connecting}
            className="rounded-md bg-slate-900 dark:bg-zinc-100 px-3.5 py-1.5 text-sm font-medium text-white dark:text-zinc-900 hover:opacity-90 disabled:opacity-50"
          >
            {connecting ? "Redirecting..." : "Connect GitHub"}
          </button>
        </div>
      </div>

      {connectedParam === "1" && (
        <div className="rounded-lg border border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/40 px-4 py-3 text-sm text-emerald-900 dark:text-emerald-200">
          GitHub App connected and repositories synchronized.
        </div>
      )}

      {callbackErrorText && (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 px-4 py-3 text-sm text-rose-800 dark:text-rose-200">
          <p className="font-medium">GitHub connection failed</p>
          <p className="mt-0.5">{callbackErrorText}</p>
        </div>
      )}

      {actionMessage && (
        <div
          className={`rounded-lg border px-4 py-3 text-sm ${
            actionMessage.kind === "success"
              ? "border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/40 text-emerald-900 dark:text-emerald-200"
              : "border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-200"
          }`}
        >
          {actionMessage.text}
        </div>
      )}

      {loading ? (
        <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
          Loading connected repositories...
        </div>
      ) : loadError ? (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/40 p-6 text-sm text-rose-800 dark:text-rose-200">
          <p className="font-medium">Unable to load repositories</p>
          <p className="mt-1">{loadError}</p>
        </div>
      ) : repositories.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 p-8 text-center">
          <p className="text-sm font-medium text-slate-800 dark:text-zinc-200">
            No active repositories connected
          </p>
          <p className="mt-1 text-xs text-slate-500 dark:text-zinc-400">
            Click &ldquo;Connect GitHub&rdquo; to install the GitHub App and
            grant read access to your Python repositories.
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-zinc-400">
            <span>
              Showing {repositories.length} of {total} active repositories
            </span>
          </div>
          <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950">
            <ul className="divide-y divide-slate-200 dark:divide-zinc-800">
              {repositories.map((repo) => {
                const unsupportedReason = getUnsupportedReason(repo);
                return (
                  <li key={repo.id}>
                    <Link
                      href={`/repositories/${repo.id}`}
                      className="flex flex-wrap items-center justify-between gap-4 px-5 py-4 hover:bg-slate-50 dark:hover:bg-zinc-900/60"
                    >
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-mono text-sm font-semibold text-slate-900 dark:text-zinc-100">
                            {repo.owner}/{repo.name}
                          </span>
                          {repo.is_private && (
                            <span className="rounded-full bg-slate-100 dark:bg-zinc-800 px-2 py-0.5 text-xs font-medium text-slate-700 dark:text-zinc-300">
                              Private
                            </span>
                          )}
                          {unsupportedReason && (
                            <span className="rounded-full bg-amber-100 dark:bg-amber-950 px-2.5 py-0.5 text-xs font-medium text-amber-900 dark:text-amber-200">
                              Unsupported
                            </span>
                          )}
                        </div>
                        {unsupportedReason && (
                          <p className="text-xs text-amber-800 dark:text-amber-300">
                            {unsupportedReason}
                          </p>
                        )}
                      </div>

                      <div className="flex flex-wrap items-center gap-4 text-xs text-slate-600 dark:text-zinc-400">
                        <span>
                          Language:{" "}
                          <strong className="font-medium text-slate-800 dark:text-zinc-200">
                            {repo.language ?? "Unknown"}
                          </strong>
                        </span>
                        <span>
                          Branch:{" "}
                          <code className="font-mono text-slate-800 dark:text-zinc-200">
                            {repo.default_branch}
                          </code>
                        </span>
                        <span>Size: {formatRepoSize(repo.size_kb)}</span>
                      </div>
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        </div>
      )}
    </div>
  );
}

export default function RepositoriesPage() {
  return (
    <Suspense
      fallback={
        <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
          Loading repositories...
        </div>
      }
    >
      <RepositoriesContent />
    </Suspense>
  );
}
