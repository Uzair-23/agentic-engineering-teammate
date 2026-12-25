"use client";

import { useMemo, useState } from "react";
import type { Task, TaskDiffRead, ToolExecutionRead } from "@/lib/api";
import {
  describeCodingFailure,
  formatDurationMs,
  splitUnifiedDiffByFile,
} from "@/lib/coding-helpers";

interface CodingReviewSectionProps {
  task: Task;
  diffData: TaskDiffRead | null;
  diffLoading: boolean;
  diffError: string | null;
  diffChecked: boolean;
  executions: ToolExecutionRead[];
  executionsLoading: boolean;
  executionsError: string | null;
  onRetry: () => void;
}

export function CodingReviewSection({
  task,
  diffData,
  diffLoading,
  diffError,
  diffChecked,
  executions,
  executionsLoading,
  executionsError,
  onRetry,
}: CodingReviewSectionProps) {
  const [copiedDiff, setCopiedDiff] = useState<boolean>(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [collapsedFiles, setCollapsedFiles] = useState<Record<string, boolean>>({});
  const [logsExpanded, setLogsExpanded] = useState<boolean>(false);

  const fileDiffs = useMemo(
    () => (diffData ? splitUnifiedDiffByFile(diffData.diff_text) : []),
    [diffData],
  );
  const statsByPath = useMemo(() => {
    const map = new Map<string, { insertions: number; deletions: number; status: string }>();
    if (diffData) {
      for (const fileStat of diffData.files) {
        map.set(fileStat.path, {
          insertions: fileStat.insertions,
          deletions: fileStat.deletions,
          status: fileStat.status,
        });
      }
    }
    return map;
  }, [diffData]);

  const failureAlert = describeCodingFailure(task.failure_reason);
  const codingReady = task.current_stage === "coding_complete";
  const codingActiveOrPresent =
    codingReady ||
    task.status === "PLANNING_APPROVED" ||
    task.status === "CODING" ||
    task.coding_summary !== undefined && task.coding_summary !== null ||
    diffData !== null ||
    executions.length > 0 ||
    failureAlert !== null;

  if (!codingActiveOrPresent && !diffLoading && !executionsLoading) {
    return null;
  }

  async function handleCopyDiff() {
    if (!diffData) {
      return;
    }
    setCopyError(null);
    try {
      await navigator.clipboard.writeText(diffData.diff_text);
      setCopiedDiff(true);
      setTimeout(() => setCopiedDiff(false), 2000);
    } catch {
      setCopyError("Clipboard copy failed. Select and copy plain diff text below.");
    }
  }

  function toggleFile(path: string) {
    setCollapsedFiles((prev) => ({
      ...prev,
      [path]: !prev[path],
    }));
  }

  const staticReport = diffData?.static_check_report ?? null;
  const staticChecksPassed =
    staticReport?.passed ?? task.coding_summary?.static_checks_passed ?? null;

  return (
    <section
      id="coding-output"
      className="space-y-4 rounded-lg border border-zinc-800 bg-zinc-900/60 p-6"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-zinc-100">
            Sandbox Code Changes &amp; Static Checks
          </h2>
          {diffData && (
            <p className="mt-1 text-xs text-zinc-400">
              Branch <code className="font-mono text-zinc-200">{diffData.branch_name}</code>{" "}
              from{" "}
              <code className="font-mono text-zinc-300">
                {diffData.base_sha.slice(0, 12)}
              </code>{" "}
              · Hash{" "}
              <code className="font-mono text-zinc-300">
                {diffData.content_hash.slice(0, 12)}
              </code>
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          {diffData && (
            <>
              <span className="rounded border border-zinc-700 bg-zinc-950 px-2.5 py-1 font-mono text-zinc-200">
                {diffData.files_changed} file{diffData.files_changed === 1 ? "" : "s"} ·{" "}
                <span className="text-emerald-300">+{diffData.lines_added}</span> /{" "}
                <span className="text-rose-300">-{diffData.lines_removed}</span>
              </span>
              <button
                type="button"
                onClick={() => void handleCopyDiff()}
                className="rounded border border-zinc-700 bg-zinc-950 px-3 py-1 font-medium text-zinc-100 hover:bg-zinc-800"
              >
                {copiedDiff ? "Copied diff" : "Copy diff"}
              </button>
            </>
          )}
        </div>
      </div>

      {copyError && (
        <div className="rounded border border-amber-500/40 bg-amber-950/30 p-2.5 text-xs text-amber-200">
          {copyError}
        </div>
      )}

      {codingReady && (
        <div className="rounded border border-emerald-500/40 bg-emerald-950/30 p-3 text-sm font-medium text-emerald-200">
          Code changes ready. Testing comes in a later phase.
        </div>
      )}

      {failureAlert && (
        <div
          className={`rounded-lg border-2 p-4 text-sm ${
            failureAlert.severity === "critical"
              ? "border-rose-500/70 bg-rose-950/40 text-rose-100"
              : "border-amber-500/60 bg-amber-950/40 text-amber-100"
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold">{failureAlert.title}</span>
            <code className="rounded bg-zinc-950/70 px-2 py-0.5 font-mono text-xs">
              {failureAlert.code}
            </code>
          </div>
          <p className="mt-1 text-xs opacity-90">{failureAlert.description}</p>
        </div>
      )}

      {/* Static check results */}
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-zinc-100">Static Checks</h3>
          {staticChecksPassed === true ? (
            <span className="rounded-full border border-emerald-500/40 bg-emerald-950/40 px-2.5 py-0.5 text-xs font-medium text-emerald-300">
              Passed
            </span>
          ) : staticChecksPassed === false ? (
            <span className="rounded-full border border-amber-500/50 bg-amber-950/40 px-2.5 py-0.5 text-xs font-medium text-amber-200">
              Checks reported issues
            </span>
          ) : (
            <span className="rounded-full border border-zinc-700 bg-zinc-900 px-2.5 py-0.5 text-xs text-zinc-400">
              Pending
            </span>
          )}
        </div>

        {staticReport && staticReport.checks.length > 0 ? (
          <div className="mt-3 space-y-2">
            {staticReport.checks.map((check, idx) => (
              <div
                key={`${check.command}-${idx}`}
                className={`rounded border p-3 text-xs ${
                  check.exit_code === 0
                    ? "border-zinc-800 bg-zinc-900/50"
                    : "border-amber-500/50 bg-amber-950/20"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <code className="font-mono text-zinc-100">{check.command}</code>
                  <div className="flex items-center gap-2 font-mono text-[11px]">
                    <span className="text-zinc-400">
                      {formatDurationMs(check.duration_ms)}
                    </span>
                    <span
                      className={
                        check.exit_code === 0 ? "text-emerald-300" : "text-rose-300"
                      }
                    >
                      exit {check.exit_code}
                    </span>
                  </div>
                </div>
                {(check.stdout || check.stderr) && (
                  <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded border border-zinc-800 bg-zinc-950 p-2 font-mono text-[11px] text-zinc-200">
                    {check.stdout}
                    {check.stdout && check.stderr ? "\n" : ""}
                    {check.stderr}
                  </pre>
                )}
                {check.truncated && (
                  <p className="mt-1 text-[11px] text-amber-300">
                    Check output truncated to configured sandbox limit.
                  </p>
                )}
              </div>
            ))}
          </div>
        ) : (
          <p className="mt-2 text-xs text-zinc-400">
            {diffLoading
              ? "Loading static check results..."
              : staticReport && staticReport.changed_python_files.length === 0
                ? "No Python files changed; static checks skipped."
                : "No static check results recorded yet."}
          </p>
        )}
      </div>

      {/* Per-file collapsible plain-text diff viewer */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-zinc-100">Diff</h3>
          {diffData?.truncated && (
            <span className="text-xs text-amber-300">
              Diff output truncated at size limit
            </span>
          )}
        </div>

        {diffLoading && !diffData ? (
          <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
            Loading diff...
          </div>
        ) : diffError ? (
          <div className="rounded border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
            <p>{diffError}</p>
            <button
              type="button"
              onClick={onRetry}
              className="mt-2 rounded border border-zinc-700 bg-zinc-900 px-3 py-1 text-xs font-medium text-zinc-100 hover:bg-zinc-800"
            >
              Retry
            </button>
          </div>
        ) : !diffData || fileDiffs.length === 0 ? (
          <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
            {diffChecked
              ? "No code diff has been produced yet."
              : "Waiting for sandbox coding output..."}
          </div>
        ) : (
          <div className="space-y-3">
            {fileDiffs.map((fileDiff) => {
              const collapsed = collapsedFiles[fileDiff.path] === true;
              const stat = statsByPath.get(fileDiff.path);
              return (
                <div
                  key={fileDiff.path}
                  id={`diff-file-${encodeURIComponent(fileDiff.path)}`}
                  className="overflow-hidden rounded-lg border border-zinc-800 bg-zinc-950"
                >
                  <button
                    type="button"
                    onClick={() => toggleFile(fileDiff.path)}
                    className="flex w-full flex-wrap items-center justify-between gap-2 bg-zinc-900/90 px-4 py-2 text-left text-xs hover:bg-zinc-900"
                  >
                    <span className="flex items-center gap-2 font-mono font-medium text-zinc-100">
                      <span className="text-zinc-400">{collapsed ? "+" : "-"}</span>
                      {fileDiff.path}
                    </span>
                    <span className="flex items-center gap-2 font-mono">
                      {stat && (
                        <>
                          <span className="text-zinc-400">{stat.status}</span>
                          <span className="text-emerald-300">+{stat.insertions}</span>
                          <span className="text-rose-300">-{stat.deletions}</span>
                        </>
                      )}
                    </span>
                  </button>
                  {!collapsed && (
                    <div className="overflow-x-auto border-t border-zinc-800 p-3 font-mono text-xs">
                      {fileDiff.lines.map((line, idx) => {
                        const rowClass =
                          line.kind === "add"
                            ? "bg-emerald-950/50 text-emerald-200"
                            : line.kind === "remove"
                              ? "bg-rose-950/50 text-rose-200"
                              : line.kind === "hunk"
                                ? "bg-sky-950/30 text-sky-300"
                                : line.kind === "header"
                                  ? "text-zinc-400"
                                  : "text-zinc-200";
                        return (
                          <div
                            key={idx}
                            className={`whitespace-pre-wrap break-words px-2 py-0.5 ${rowClass}`}
                          >
                            {line.text || " "}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Collapsible execution log */}
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/60">
        <button
          type="button"
          onClick={() => setLogsExpanded((prev) => !prev)}
          className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-sm font-semibold text-zinc-100 hover:bg-zinc-900/50"
        >
          <span>Sandbox Execution Log ({executions.length})</span>
          <span className="text-xs font-normal text-zinc-400">
            {logsExpanded ? "Collapse" : "Expand"}
          </span>
        </button>

        {logsExpanded && (
          <div className="border-t border-zinc-800 p-4">
            {executionsLoading && executions.length === 0 ? (
              <p className="text-xs text-zinc-400">Loading execution log...</p>
            ) : executionsError ? (
              <div className="text-xs text-rose-300">
                <p>{executionsError}</p>
                <button
                  type="button"
                  onClick={onRetry}
                  className="mt-2 rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1 text-zinc-100 hover:bg-zinc-800"
                >
                  Retry
                </button>
              </div>
            ) : executions.length === 0 ? (
              <p className="text-xs text-zinc-400">No tool executions recorded yet.</p>
            ) : (
              <div className="space-y-2">
                {executions.map((entry) => (
                  <div
                    key={entry.id}
                    className="rounded border border-zinc-800 bg-zinc-900/40 p-3 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <code className="font-mono font-semibold text-zinc-100">
                          {entry.command ?? entry.operation ?? entry.tool_name}
                        </code>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            entry.status === "succeeded"
                              ? "bg-emerald-950/60 text-emerald-300"
                              : "bg-rose-950/60 text-rose-300"
                          }`}
                        >
                          {entry.status}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-zinc-400">
                        {entry.exit_code !== null && <span>exit {entry.exit_code}</span>}
                        <span>{formatDurationMs(entry.duration_ms)}</span>
                      </div>
                    </div>

                    {entry.target_paths.length > 0 && (
                      <p className="mt-1 font-mono text-[11px] text-zinc-400">
                        Paths: {entry.target_paths.join(", ")}
                      </p>
                    )}

                    {(entry.stdout || entry.stderr) && (
                      <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded border border-zinc-800 bg-zinc-950 p-2 font-mono text-[11px] text-zinc-200">
                        {entry.stdout}
                        {entry.stdout && entry.stderr ? "\n" : ""}
                        {entry.stderr}
                      </pre>
                    )}

                    {entry.output_truncated && (
                      <p className="mt-1 text-[11px] text-amber-300">
                        Output truncated to audit cap.
                      </p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
