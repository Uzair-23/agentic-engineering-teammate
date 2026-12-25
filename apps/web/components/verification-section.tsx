"use client";

import type {
  Task,
  TaskVerificationRead,
  TestFailure,
  TestRunResult,
} from "@/lib/api";
import {
  formatVerificationReason,
  getFailureBadgeLabel,
} from "@/lib/verification-helpers";

interface VerificationSectionProps {
  task: Task;
  data: TaskVerificationRead | null;
  loading: boolean;
  error: string | null;
  checked: boolean;
  onRetry: () => void;
}

function FailureBadge({
  failure,
  run,
}: {
  failure: TestFailure;
  run: TestRunResult;
}) {
  const label = getFailureBadgeLabel(failure, run);
  const style =
    label === "environment"
      ? "bg-amber-100 text-amber-800"
      : label === "flaky"
        ? "bg-sky-100 text-sky-800"
        : label === "pre-existing"
          ? "bg-zinc-200 text-zinc-800"
          : "bg-rose-100 text-rose-800";
  return (
    <span
      className={`inline-block rounded px-2 py-0.5 text-xs font-medium ${style}`}
    >
      {label}
    </span>
  );
}

export function VerificationSection({
  task,
  data,
  loading,
  error,
  checked,
  onRetry,
}: VerificationSectionProps) {
  const shouldShow =
    loading ||
    error !== null ||
    data !== null ||
    task.verification_summary !== undefined && task.verification_summary !== null ||
    task.status === "TESTING" ||
    task.status === "REVIEWING" ||
    task.status === "AWAITING_HUMAN_REVIEW";

  if (!shouldShow) {
    return null;
  }

  const totalTokens =
    task.verification_summary?.total_tokens ?? task.run_summary?.tokens ?? 0;

  return (
    <section className="rounded-lg border border-zinc-200 bg-white p-5 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-zinc-900">
            Verification &amp; Review
          </h2>
          <p className="text-xs text-zinc-500">
            Total task tokens: {totalTokens.toLocaleString()}
          </p>
        </div>

        {data ? (
          <div
            className={`rounded-full px-3 py-1 text-sm font-semibold ${
              data.verification.outcome === "ready_for_review"
                ? "bg-emerald-100 text-emerald-800"
                : "bg-amber-100 text-amber-900"
            }`}
          >
            {data.verification.outcome === "ready_for_review"
              ? "Ready for human review"
              : "Needs human review"}
          </div>
        ) : null}
      </div>

      {loading && !data ? (
        <p className="mt-4 text-sm text-zinc-600">
          Loading verification results...
        </p>
      ) : null}

      {error ? (
        <div className="mt-4 rounded border border-rose-200 bg-rose-50 p-3 text-sm text-rose-800">
          <p>{error}</p>
          <button
            type="button"
            onClick={onRetry}
            className="mt-2 rounded bg-rose-700 px-3 py-1 text-xs font-medium text-white hover:bg-rose-800"
          >
            Retry
          </button>
        </div>
      ) : null}

      {!loading && !error && checked && !data ? (
        <p className="mt-4 text-sm text-zinc-600">
          Verification has not completed yet.
        </p>
      ) : null}

      {data ? (
        <div className="mt-5 space-y-6">
          {data.verification.reasons.length > 0 ? (
            <div className="rounded border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
              <p className="font-medium">Attention required:</p>
              <ul className="mt-1 list-disc pl-5">
                {data.verification.reasons.map((reason) => (
                  <li key={reason}>{formatVerificationReason(reason)}</li>
                ))}
              </ul>
            </div>
          ) : null}

          <div>
            <h3 className="text-sm font-semibold text-zinc-900">Test Results</h3>
            {data.verification.test_runs.length === 0 ? (
              <p className="mt-2 text-sm text-zinc-500">
                No test runs recorded.
              </p>
            ) : (
              <div className="mt-2 space-y-3">
                {data.verification.test_runs.map((run, idx) => (
                  <div
                    key={`${run.phase}-${idx}`}
                    className="rounded border border-zinc-200 p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                      <span className="font-semibold uppercase text-zinc-800">
                        {run.phase} ({run.classification.replaceAll("_", " ")})
                      </span>
                      <span className="text-zinc-600">
                        passed: {run.counts.passed} | failed: {run.counts.failed}{" "}
                        | errors: {run.counts.errors} | skipped:{" "}
                        {run.counts.skipped} | {run.duration_s.toFixed(2)}s
                      </span>
                    </div>
                    {run.failures.length > 0 ? (
                      <div className="mt-2 space-y-2">
                        {run.failures.map((f, fIdx) => (
                          <div
                            key={`${f.test_id}-${fIdx}`}
                            className="rounded bg-zinc-50 p-2 text-xs"
                          >
                            <div className="flex flex-wrap items-center gap-2">
                              <FailureBadge failure={f} run={run} />
                              <code className="font-mono text-zinc-900">
                                {f.test_id}
                              </code>
                            </div>
                            {f.message ? (
                              <pre className="mt-1 max-h-24 overflow-auto whitespace-pre-wrap break-words rounded bg-zinc-100 p-1.5 font-mono text-[11px] text-zinc-800">
                                {f.message.slice(0, 500)}
                              </pre>
                            ) : null}
                            {f.excerpt ? (
                              <pre className="mt-1 max-h-36 overflow-auto whitespace-pre-wrap break-words rounded bg-zinc-900 p-2 font-mono text-[11px] text-zinc-100">
                                {f.excerpt.slice(0, 800)}
                              </pre>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            )}
          </div>

          <div>
            <h3 className="text-sm font-semibold text-zinc-900">
              Repair Attempts ({data.verification.repair_attempts.length})
            </h3>
            {data.verification.repair_attempts.length === 0 ? (
              <p className="mt-2 text-sm text-zinc-500">
                No automated repair attempts were needed.
              </p>
            ) : (
              <div className="mt-2 space-y-2">
                {data.verification.repair_attempts.map((att) => (
                  <div
                    key={att.attempt}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-zinc-200 px-3 py-2 text-xs"
                  >
                    <span className="font-semibold text-zinc-900">
                      Attempt #{att.attempt} — {att.result}
                    </span>
                    <span className="text-zinc-600">
                      failures: {att.failures_before} -&gt; {att.failures_after}{" "}
                      | diff:{" "}
                      {att.code_diff_artifact_id
                        ? att.code_diff_artifact_id.slice(0, 8)
                        : "none"}{" "}
                      | tokens: {att.tokens_used} | {att.duration_s.toFixed(2)}s
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div>
            <h3 className="text-sm font-semibold text-zinc-900">Diff Review</h3>
            {!data.verification.review_report ? (
              <p className="mt-2 text-sm text-zinc-500">
                No diff review report generated.
              </p>
            ) : (
              <div className="mt-2 space-y-3 rounded border border-zinc-200 p-3 text-sm">
                {data.verification.review_report.review_incomplete ? (
                  <div className="rounded border border-amber-200 bg-amber-50 p-2 text-xs font-medium text-amber-900">
                    Review incomplete: the diff exceeded the request token
                    budget and was trimmed.
                  </div>
                ) : null}

                <div className="flex flex-wrap gap-4 text-xs text-zinc-700">
                  <span>
                    Matches plan:{" "}
                    <strong>
                      {data.verification.review_report.matches_plan
                        ? "Yes"
                        : "No"}
                    </strong>
                  </span>
                  <span>
                    Test coverage:{" "}
                    <strong>
                      {
                        data.verification.review_report.test_coverage
                          .covers_reported_behavior
                      }
                    </strong>
                  </span>
                </div>

                <p className="text-xs text-zinc-700">
                  {data.verification.review_report.summary}
                </p>
                <p className="text-xs text-zinc-600">
                  Coverage reasoning:{" "}
                  {data.verification.review_report.test_coverage.reasoning}
                </p>

                {data.verification.review_report.unrelated_changes.length > 0 ? (
                  <div>
                    <p className="text-xs font-semibold text-zinc-800">
                      Unrelated changes:
                    </p>
                    <ul className="mt-1 list-disc pl-5 text-xs text-zinc-700">
                      {data.verification.review_report.unrelated_changes.map(
                        (u, idx) => (
                          <li key={`${u.file}-${idx}`}>
                            <code>{u.file}</code>: {u.reason}
                          </li>
                        ),
                      )}
                    </ul>
                  </div>
                ) : null}

                {(data.verification.review_report.correctness_risks.length >
                  0 ||
                  data.verification.review_report.security_risks.length > 0) ? (
                  <div>
                    <p className="text-xs font-semibold text-zinc-800">
                      Risks:
                    </p>
                    <ul className="mt-1 space-y-1 text-xs">
                      {[
                        ...data.verification.review_report.correctness_risks,
                        ...data.verification.review_report.security_risks,
                      ].map((r, idx) => (
                        <li key={idx} className="text-zinc-700">
                          <span className="font-semibold uppercase">
                            [{r.severity}]
                          </span>{" "}
                          {!r.verified ? (
                            <span className="text-amber-700">(unverified) </span>
                          ) : null}
                          {r.description}
                          {r.file ? (
                            <>
                              {" "}
                              (
                              <a
                                href={`#diff-file-${encodeURIComponent(r.file)}`}
                                className="text-blue-700 underline"
                              >
                                {r.file}
                                {r.line_range ? `:${r.line_range}` : ""}
                              </a>
                              )
                            </>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}

                {data.verification.review_report.missing_evidence.length > 0 ? (
                  <div>
                    <p className="text-xs font-semibold text-zinc-800">
                      Missing evidence:
                    </p>
                    <ul className="mt-1 list-disc pl-5 text-xs text-zinc-700">
                      {data.verification.review_report.missing_evidence.map(
                        (m, idx) => (
                          <li key={idx}>{m}</li>
                        ),
                      )}
                    </ul>
                  </div>
                ) : null}
              </div>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}
