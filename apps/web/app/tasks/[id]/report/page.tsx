"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { getTaskReport, type TaskFinalReportRead } from "@/lib/api";
import { formatReportAsMarkdown, safeHttpUrl } from "@/lib/final-review-helpers";

export default function TaskReportPage() {
  const params = useParams<{ id: string }>();
  const taskId = params?.id ?? "";

  const [report, setReport] = useState<TaskFinalReportRead | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<boolean>(false);
  const [reloadNonce, setReloadNonce] = useState<number>(0);

  const handleRetry = useCallback(() => {
    setLoading(true);
    setError(null);
    setReloadNonce((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!taskId) {
      return;
    }
    let cancelled = false;
    async function fetchReport() {
      try {
        const data = await getTaskReport(taskId);
        if (!cancelled) {
          setReport(data);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(
            err instanceof Error ? err.message : "Failed to load task report",
          );
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }
    void fetchReport();
    return () => {
      cancelled = true;
    };
  }, [taskId, reloadNonce]);

  async function handleCopyMarkdown() {
    if (!report) {
      return;
    }
    const md = formatReportAsMarkdown(report);
    await navigator.clipboard.writeText(md);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="h-24 animate-pulse rounded-lg border border-zinc-800 bg-zinc-900/60 p-6" />
        <div className="h-64 animate-pulse rounded-lg border border-zinc-800 bg-zinc-900/60 p-6" />
      </div>
    );
  }

  if (error || !report) {
    return (
      <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 p-6 text-rose-200">
        <h1 className="text-base font-semibold">Unable to load report</h1>
        <p className="mt-1 text-sm">{error ?? "Report not found"}</p>
        <div className="mt-4 flex gap-3">
          <button
            type="button"
            onClick={handleRetry}
            className="rounded border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-sm font-medium text-zinc-100 hover:bg-zinc-800"
          >
            Retry
          </button>
          <Link
            href={`/tasks/${encodeURIComponent(taskId)}`}
            className="rounded border border-zinc-700 px-3 py-1.5 text-sm font-medium text-zinc-300 hover:bg-zinc-900"
          >
            Back to task
          </Link>
        </div>
      </div>
    );
  }

  const issueHref = safeHttpUrl(report.task.issue_url);
  const prHref = report.pull_request?.pr_url
    ? safeHttpUrl(report.pull_request.pr_url)
    : null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Link
          href={`/tasks/${encodeURIComponent(taskId)}`}
          className="text-sm font-medium text-zinc-400 hover:text-zinc-100"
        >
          &larr; Back to task
        </Link>
        <button
          type="button"
          onClick={() => void handleCopyMarkdown()}
          className="rounded border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-100 hover:bg-zinc-800"
        >
          {copied ? "Copied!" : "Copy as Markdown"}
        </button>
      </div>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h1 className="text-xl font-semibold text-zinc-100">
          Final Report: #{report.task.issue_number}{" "}
          {report.task.issue_title ?? ""}
        </h1>
        <div className="mt-2 flex flex-wrap gap-4 text-xs text-zinc-400">
          <span>
            Repository: {report.repository.owner}/{report.repository.name}
          </span>
          <span>Status: {report.task.status}</span>
          {issueHref && (
            <a
              href={issueHref}
              target="_blank"
              rel="noopener noreferrer"
              className="text-sky-400 hover:underline"
            >
              View GitHub Issue
            </a>
          )}
        </div>
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">Investigation</h2>
        {report.investigation ? (
          <div className="mt-3 space-y-2 text-sm text-zinc-300">
            <p>
              <span className="text-zinc-400">Outcome: </span>
              {report.investigation.outcome}
            </p>
            <p className="whitespace-pre-wrap">
              {report.investigation.issue_summary}
            </p>
          </div>
        ) : (
          <p className="mt-2 text-sm text-zinc-400">
            No investigation report recorded.
          </p>
        )}
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">
          Implementation Plan
        </h2>
        {report.plan ? (
          <div className="mt-3 space-y-2 text-sm text-zinc-300">
            <p>
              <span className="text-zinc-400">Version: </span>v
              {report.plan.version}
            </p>
            <p>
              <span className="text-zinc-400">Objective: </span>
              {report.plan.plan.objective}
            </p>
            <p className="whitespace-pre-wrap">{report.plan.plan.summary}</p>
            {(report.plan.approved_by_login || report.plan.approved_at) && (
              <p className="text-xs text-emerald-300">
                Approved by{" "}
                {report.plan.approved_by_login ??
                  report.plan.approved_by_id ??
                  "unknown"}{" "}
                at {report.plan.approved_at ?? "unknown"}
              </p>
            )}
          </div>
        ) : (
          <p className="mt-2 text-sm text-zinc-400">
            No implementation plan recorded.
          </p>
        )}
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">Changes</h2>
        {report.changes ? (
          <div className="mt-3 space-y-2 text-sm text-zinc-300">
            <p>
              {report.changes.files_changed} file(s) changed (+
              {report.changes.insertions}/-{report.changes.deletions})
            </p>
            <ul className="space-y-1 font-mono text-xs">
              {report.changes.files.map((f) => (
                <li key={f.path}>
                  {f.path} (+{f.insertions}/-{f.deletions})
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="mt-2 text-sm text-zinc-400">No diff recorded.</p>
        )}
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">Tests</h2>
        {report.test_runs.length > 0 ? (
          <ul className="mt-3 space-y-2 text-xs text-zinc-300">
            {report.test_runs.map((tr, idx) => (
              <li
                key={idx}
                className="rounded border border-zinc-800 bg-zinc-950/60 p-3 font-mono"
              >
                [{tr.phase}] {tr.command} — exit {tr.exit_code} (
                {tr.classification}): {tr.counts.passed} passed,{" "}
                {tr.counts.failed} failed, {tr.counts.errors} errors,{" "}
                {tr.counts.skipped} skipped
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-2 text-sm text-zinc-400">No test runs recorded.</p>
        )}
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">
          Review &amp; Pull Request
        </h2>
        <div className="mt-3 space-y-2 text-sm text-zinc-300">
          {report.verification ? (
            <p>
              <span className="text-zinc-400">Verification verdict: </span>
              {report.verification.outcome}
            </p>
          ) : (
            <p className="text-zinc-400">No verification report recorded.</p>
          )}
          {report.verification?.review_report && (
            <p className="whitespace-pre-wrap">
              {report.verification.review_report.summary}
            </p>
          )}
          {report.pull_request ? (
            <div className="pt-2">
              <p>
                <span className="text-zinc-400">Pull request: </span>#
                {report.pull_request.pr_number ?? "—"} (
                {report.pull_request.pr_state ??
                  report.pull_request.publish_state}
                )
              </p>
              {prHref && (
                <a
                  href={prHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-xs text-sky-400 hover:underline"
                >
                  {prHref}
                </a>
              )}
            </div>
          ) : (
            <p className="text-zinc-400">No pull request created.</p>
          )}
        </div>
      </section>

      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
        <h2 className="text-base font-semibold text-zinc-100">Totals</h2>
        <div className="mt-3 flex flex-wrap gap-6 text-sm text-zinc-300">
          <span>
            Total tokens: {report.totals.total_tokens.toLocaleString()} (in:{" "}
            {report.totals.input_tokens.toLocaleString()}, out:{" "}
            {report.totals.output_tokens.toLocaleString()}, reasoning:{" "}
            {report.totals.reasoning_tokens.toLocaleString()})
          </span>
          <span>
            Duration:{" "}
            {report.totals.duration_seconds !== null
              ? `${report.totals.duration_seconds.toFixed(1)}s`
              : "N/A"}
          </span>
        </div>
      </section>

      {(report.failures.length > 0 || report.warnings.length > 0) && (
        <section className="rounded-lg border border-amber-500/40 bg-amber-950/20 p-6">
          <h2 className="text-base font-semibold text-amber-200">
            Failures &amp; Warnings
          </h2>
          {report.failures.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-rose-200">
              {report.failures.map((f, idx) => (
                <li key={idx}>{f}</li>
              ))}
            </ul>
          )}
          {report.warnings.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-amber-100">
              {report.warnings.map((w, idx) => (
                <li key={idx}>{w}</li>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
