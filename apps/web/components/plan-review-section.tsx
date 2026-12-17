"use client";

import { useEffect, useState } from "react";
import type {
  ApiPlanDecision,
  PlanFileChangeType,
  PlanStepType,
  PlanVersionRead,
  Task,
  TaskPlanRead,
} from "@/lib/api";
import {
  PLAN_MAX_REVISIONS,
  PLAN_REVISION_COMMENT_MAX_CHARS,
  derivePlanDisplayState,
  formatExpiryCountdown,
  formatPlanVersionLabel,
  getPollIntervalMs,
  validateRevisionComment,
} from "@/lib/plan-helpers";

const STEP_BADGE_STYLES: Record<PlanStepType, string> = {
  inspect: "border-sky-500/40 bg-sky-950/40 text-sky-300",
  modify: "border-amber-500/40 bg-amber-950/40 text-amber-200",
  create: "border-emerald-500/40 bg-emerald-950/40 text-emerald-300",
  test: "border-indigo-500/40 bg-indigo-950/40 text-indigo-300",
};

const FILE_CHANGE_STYLES: Record<PlanFileChangeType, string> = {
  modify: "border-amber-500/40 bg-amber-950/40 text-amber-200",
  create: "border-emerald-500/40 bg-emerald-950/40 text-emerald-300",
};

interface PlanReviewSectionProps {
  task: Task;
  planData: TaskPlanRead | null;
  planLoading: boolean;
  planError: string | null;
  planChecked: boolean;
  submittingAction: ApiPlanDecision | null;
  decisionError: string | null;
  onRetryLoad: () => void;
  onSubmitDecision: (
    decision: ApiPlanDecision,
    version: PlanVersionRead,
    comment: string | null,
  ) => Promise<void>;
}

function formatDecisionLabel(decision: string | null | undefined, status: string | null | undefined): string {
  if (decision === "approved") {
    return "Approved";
  }
  if (decision === "rejected") {
    return "Rejected";
  }
  if (decision === "revision_requested") {
    return "Revision requested";
  }
  if (status === "expired") {
    return "Expired";
  }
  return "Pending";
}

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const parsed = Date.parse(iso);
  if (Number.isNaN(parsed)) {
    return iso;
  }
  return new Date(parsed).toLocaleString();
}

export function PlanReviewSection({
  task,
  planData,
  planLoading,
  planError,
  planChecked,
  submittingAction,
  decisionError,
  onRetryLoad,
  onSubmitDecision,
}: PlanReviewSectionProps) {
  const [rejectReason, setRejectReason] = useState<string>("");
  const [revisionComment, setRevisionComment] = useState<string>("");
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const latest = planData?.latest ?? null;
  const displayState = derivePlanDisplayState(task, latest, nowMs);

  useEffect(() => {
    if (task.status !== "AWAITING_PLAN_APPROVAL") {
      return;
    }
    const interval = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(interval);
  }, [task.status]);

  const countdown = formatExpiryCountdown(latest?.expires_at, nowMs);
  const revisionValidation = validateRevisionComment(revisionComment);
  const revisionLimitReached = (latest?.revision_round ?? 0) >= PLAN_MAX_REVISIONS;
  const isSubmitting = submittingAction !== null;

  const isActivelyPlanning =
    getPollIntervalMs(task) !== null &&
    (task.current_stage === "investigation_complete" ||
      task.current_stage === "create_plan" ||
      task.current_stage === "repair_plan" ||
      task.current_stage === "validate_plan" ||
      task.current_stage === "plan_validated" ||
      task.current_stage === "planning_revision");

  const shouldRenderSection =
    planData !== null ||
    planLoading ||
    planError !== null ||
    isActivelyPlanning ||
    task.status === "AWAITING_PLAN_APPROVAL" ||
    task.status === "PLANNING_APPROVED" ||
    task.failure_reason === "PLAN_INVALID" ||
    task.failure_reason === "PLAN_REJECTED" ||
    task.failure_reason === "APPROVAL_EXPIRED";

  if (!shouldRenderSection && (planChecked || !planLoading)) {
    return null;
  }

  return (
    <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-lg font-semibold text-zinc-100">
            Implementation Plan
          </h2>
          {latest && (
            <span className="rounded-full border border-zinc-700 bg-zinc-800 px-2.5 py-0.5 text-xs font-medium text-zinc-200">
              {formatPlanVersionLabel(latest.version, latest.revision_round)}
            </span>
          )}
          {displayState === "awaiting_approval" && (
            <span className="rounded-full border border-amber-500/50 bg-amber-950/50 px-2.5 py-0.5 text-xs font-medium text-amber-200">
              Awaiting approval · {countdown.label}
            </span>
          )}
          {displayState === "approved" && (
            <span className="rounded-full border border-emerald-500/40 bg-emerald-950/40 px-2.5 py-0.5 text-xs font-medium text-emerald-300">
              Approved
            </span>
          )}
          {displayState === "rejected" && (
            <span className="rounded-full border border-rose-500/40 bg-rose-950/40 px-2.5 py-0.5 text-xs font-medium text-rose-200">
              Rejected
            </span>
          )}
          {displayState === "expired" && (
            <span className="rounded-full border border-amber-500/50 bg-amber-950/50 px-2.5 py-0.5 text-xs font-medium text-amber-200">
              Expired
            </span>
          )}
          {displayState === "revising" && (
            <span className="rounded-full border border-sky-500/40 bg-sky-950/40 px-2.5 py-0.5 text-xs font-medium text-sky-300">
              Revising plan...
            </span>
          )}
        </div>

        <a
          href="#investigation-report"
          className="text-xs font-medium text-sky-400 hover:underline"
        >
          View investigation evidence &darr;
        </a>
      </div>

      {displayState === "approved" && (
        <div className="mb-4 rounded-lg border border-emerald-500/40 bg-emerald-950/30 p-4 text-sm font-medium text-emerald-200">
          Plan approved. Coding starts in a later phase.
        </div>
      )}

      {displayState === "rejected" && (
        <div className="mb-4 rounded-lg border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
          <p className="font-semibold">Plan rejected</p>
          <p className="mt-1 text-xs text-rose-100/90">
            {latest?.approval?.comment
              ? `Reason: ${latest.approval.comment}`
              : "This plan was rejected and no workspace changes were made."}
          </p>
        </div>
      )}

      {displayState === "expired" && (
        <div className="mb-4 rounded-lg border border-amber-500/50 bg-amber-950/30 p-4 text-sm text-amber-200">
          <p className="font-semibold">Approval window expired</p>
          <p className="mt-1 text-xs text-amber-100/90">
            The approval deadline elapsed without a decision. Submit a new task run
            if you still want to work on this issue.
          </p>
        </div>
      )}

      {displayState === "revising" && (
        <div className="mb-4 rounded-lg border border-sky-500/40 bg-sky-950/30 p-4 text-sm text-sky-200">
          <p className="font-semibold">Revision in progress</p>
          <p className="mt-1 text-xs text-sky-100/90">
            Generating and validating a new plan version based on your feedback...
          </p>
        </div>
      )}

      {displayState === "invalid" && latest && (
        <div className="mb-4 rounded-lg border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
          <p className="font-semibold">Generated plan failed validation</p>
          {latest.validation.blocking_errors.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5 text-xs">
              {latest.validation.blocking_errors.map((err, idx) => (
                <li key={idx}>{err}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      {planLoading && !planData ? (
        <div className="rounded border border-zinc-800 bg-zinc-950/60 p-6 text-sm text-zinc-400">
          Loading implementation plan...
        </div>
      ) : planError ? (
        <div className="rounded border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
          <p>{planError}</p>
          <button
            type="button"
            onClick={onRetryLoad}
            className="mt-3 rounded border border-zinc-700 bg-zinc-900 px-3 py-1 text-xs font-medium text-zinc-100 hover:bg-zinc-800"
          >
            Retry plan load
          </button>
        </div>
      ) : !latest ? (
        <div className="rounded border border-zinc-800 bg-zinc-950/60 p-6 text-sm text-zinc-400">
          {getPollIntervalMs(task) !== null
            ? "Planning is in progress. The plan will appear automatically once validation completes."
            : "No implementation plan has been generated for this task."}
        </div>
      ) : (
        <div className="space-y-6">
          {latest.warnings.length > 0 && (
            <div className="rounded-lg border-2 border-amber-500/60 bg-amber-950/40 p-4">
              <h3 className="text-sm font-semibold uppercase tracking-wide text-amber-200">
                Validation Warnings ({latest.warnings.length})
              </h3>
              <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-amber-100">
                {latest.warnings.map((warning, idx) => (
                  <li key={idx}>{warning}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                Objective
              </h3>
              <p className="mt-2 whitespace-pre-wrap text-sm font-medium text-zinc-100">
                {latest.plan.objective}
              </p>
            </div>
            <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                Summary
              </h3>
              <p className="mt-2 whitespace-pre-wrap text-sm text-zinc-200">
                {latest.plan.summary}
              </p>
            </div>
          </div>

          <div>
            <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
              Steps ({latest.plan.steps.length})
            </h3>
            <ol className="mt-2 space-y-2">
              {latest.plan.steps.map((step, idx) => (
                <li
                  key={`${step.id}-${idx}`}
                  className="rounded border border-zinc-800 bg-zinc-950/60 p-3 text-sm"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs text-zinc-400">
                      {idx + 1}. {step.id}
                    </span>
                    <span
                      className={`rounded-full border px-2 py-0.5 text-xs font-medium uppercase ${STEP_BADGE_STYLES[step.type]}`}
                    >
                      {step.type}
                    </span>
                  </div>
                  <p className="mt-1.5 whitespace-pre-wrap text-zinc-200">
                    {step.description}
                  </p>
                  {step.files.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {step.files.map((filePath, fIdx) => (
                        <code
                          key={`${filePath}-${fIdx}`}
                          className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-xs text-zinc-300"
                        >
                          {filePath}
                        </code>
                      ))}
                    </div>
                  )}
                </li>
              ))}
            </ol>
          </div>

          <div className="grid gap-6 lg:grid-cols-2">
            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                Files to Change ({latest.plan.files_to_change.length})
              </h3>
              {latest.plan.files_to_change.length === 0 ? (
                <p className="mt-2 text-sm text-zinc-400">
                  No file changes listed.
                </p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {latest.plan.files_to_change.map((item, idx) => (
                    <li
                      key={`${item.path}-${idx}`}
                      className="rounded border border-zinc-800 bg-zinc-950/60 p-3 text-sm"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <code className="font-mono text-xs text-sky-300">
                          {item.path}
                        </code>
                        <span
                          className={`rounded-full border px-2 py-0.5 text-xs font-medium uppercase ${FILE_CHANGE_STYLES[item.change]}`}
                        >
                          {item.change}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-zinc-300">{item.reason}</p>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                Planned Tests ({latest.plan.tests.length})
              </h3>
              {latest.plan.tests.length === 0 ? (
                <p className="mt-2 text-sm text-amber-200">
                  No test files specified in this plan.
                </p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {latest.plan.tests.map((testItem, idx) => (
                    <li
                      key={`${testItem.path}-${idx}`}
                      className="rounded border border-zinc-800 bg-zinc-950/60 p-3 text-sm"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <code className="font-mono text-xs text-indigo-300">
                          {testItem.path}
                        </code>
                        <span className="rounded-full border border-indigo-500/40 bg-indigo-950/40 px-2 py-0.5 text-xs font-medium uppercase text-indigo-200">
                          {testItem.action}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-zinc-300">
                        {testItem.description}
                      </p>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>

          <div>
            <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
              Test Commands ({latest.plan.test_commands.length})
            </h3>
            {latest.plan.test_commands.length === 0 ? (
              <p className="mt-2 text-sm text-zinc-400">
                No test commands specified.
              </p>
            ) : (
              <div className="mt-2 space-y-2">
                {latest.plan.test_commands.map((cmd, idx) => (
                  <pre
                    key={idx}
                    className="overflow-x-auto rounded border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-zinc-100"
                  >
                    <code>{cmd}</code>
                  </pre>
                ))}
              </div>
            )}
          </div>

          <div className="grid gap-6 lg:grid-cols-2">
            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                Risks &amp; Mitigations ({latest.plan.risks.length})
              </h3>
              {latest.plan.risks.length === 0 ? (
                <p className="mt-2 text-sm text-zinc-400">No risks listed.</p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {latest.plan.risks.map((risk, idx) => (
                    <li
                      key={idx}
                      className="rounded border border-zinc-800 bg-zinc-950/60 p-3 text-sm"
                    >
                      <p className="font-medium text-zinc-100">
                        {risk.description}
                      </p>
                      <p className="mt-1 text-xs text-zinc-300">
                        Mitigation: {risk.mitigation}
                      </p>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                Assumptions ({latest.plan.assumptions.length})
              </h3>
              {latest.plan.assumptions.length === 0 ? (
                <p className="mt-2 text-sm text-zinc-400">
                  No assumptions listed.
                </p>
              ) : (
                <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-zinc-200">
                  {latest.plan.assumptions.map((assumption, idx) => (
                    <li key={idx}>{assumption}</li>
                  ))}
                </ul>
              )}
            </div>
          </div>

          {task.status === "AWAITING_PLAN_APPROVAL" && (
            <div className="rounded-lg border border-zinc-700 bg-zinc-950/70 p-5">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-base font-semibold text-zinc-100">
                  Plan Approval Decision
                </h3>
                <span className="font-mono text-xs text-zinc-400">
                  v{latest.version} · {latest.content_hash.slice(0, 12)} ·{" "}
                  {countdown.label}
                </span>
              </div>

              {decisionError && (
                <div className="mb-4 rounded border border-rose-500/50 bg-rose-950/40 p-3 text-sm text-rose-200">
                  {decisionError}
                </div>
              )}

              <div className="space-y-4">
                <div className="flex flex-wrap items-center gap-3">
                  <button
                    type="button"
                    disabled={isSubmitting || countdown.expired}
                    onClick={() => void onSubmitDecision("approve", latest, null)}
                    className="rounded border border-emerald-500/60 bg-emerald-900/50 px-4 py-2 text-sm font-semibold text-emerald-100 hover:bg-emerald-800/60 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {submittingAction === "approve"
                      ? "Approving..."
                      : "Approve plan"}
                  </button>
                </div>

                <div className="grid gap-4 md:grid-cols-2">
                  <div className="rounded border border-zinc-800 bg-zinc-900/50 p-4">
                    <label
                      htmlFor="plan-revision-comment"
                      className="block text-xs font-semibold uppercase tracking-wide text-zinc-300"
                    >
                      Request Revision (required comment)
                    </label>
                    <textarea
                      id="plan-revision-comment"
                      rows={3}
                      value={revisionComment}
                      disabled={isSubmitting || revisionLimitReached || countdown.expired}
                      onChange={(e) => setRevisionComment(e.target.value)}
                      placeholder="Describe what should change in the revised plan..."
                      className="mt-2 w-full rounded border border-zinc-700 bg-zinc-950 p-2 text-sm text-zinc-100 placeholder-zinc-500 focus:border-sky-500 focus:outline-none disabled:opacity-50"
                    />
                    <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
                      <span
                        className={`font-mono text-xs ${
                          revisionComment.trim().length >
                          PLAN_REVISION_COMMENT_MAX_CHARS
                            ? "text-rose-300"
                            : "text-zinc-400"
                        }`}
                      >
                        {revisionValidation.length} /{" "}
                        {PLAN_REVISION_COMMENT_MAX_CHARS} characters
                      </span>
                      <button
                        type="button"
                        disabled={
                          isSubmitting ||
                          revisionLimitReached ||
                          countdown.expired ||
                          !revisionValidation.valid
                        }
                        onClick={() =>
                          void onSubmitDecision(
                            "revise",
                            latest,
                            revisionValidation.trimmed,
                          )
                        }
                        className="rounded border border-sky-500/60 bg-sky-900/40 px-3 py-1.5 text-xs font-semibold text-sky-100 hover:bg-sky-800/60 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {submittingAction === "revise"
                          ? "Requesting revision..."
                          : revisionLimitReached
                            ? "Revision limit reached (2/2)"
                            : "Request revision"}
                      </button>
                    </div>
                  </div>

                  <div className="rounded border border-zinc-800 bg-zinc-900/50 p-4">
                    <label
                      htmlFor="plan-reject-reason"
                      className="block text-xs font-semibold uppercase tracking-wide text-zinc-300"
                    >
                      Reject Plan (optional reason)
                    </label>
                    <textarea
                      id="plan-reject-reason"
                      rows={3}
                      value={rejectReason}
                      disabled={isSubmitting || countdown.expired}
                      onChange={(e) => setRejectReason(e.target.value)}
                      placeholder="Optional reason for rejecting this plan..."
                      className="mt-2 w-full rounded border border-zinc-700 bg-zinc-950 p-2 text-sm text-zinc-100 placeholder-zinc-500 focus:border-rose-500 focus:outline-none disabled:opacity-50"
                    />
                    <div className="mt-2 flex justify-end">
                      <button
                        type="button"
                        disabled={isSubmitting || countdown.expired}
                        onClick={() =>
                          void onSubmitDecision(
                            "reject",
                            latest,
                            rejectReason.trim() || null,
                          )
                        }
                        className="rounded border border-rose-500/60 bg-rose-950/60 px-3 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-900/60 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {submittingAction === "reject"
                          ? "Rejecting..."
                          : "Reject plan"}
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          )}

          {planData && planData.history.length > 0 && (
            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                Plan Version &amp; Decision History ({planData.history.length})
              </h3>
              <ol className="mt-2 space-y-2">
                {planData.history.map((entry) => {
                  const appr = entry.approval;
                  const label = formatDecisionLabel(
                    appr?.decision,
                    appr?.status,
                  );
                  return (
                    <li
                      key={entry.artifact_id}
                      className="rounded border border-zinc-800 bg-zinc-950/50 p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-semibold text-zinc-100">
                            {formatPlanVersionLabel(
                              entry.version,
                              entry.revision_round,
                            )}
                          </span>
                          <span className="rounded border border-zinc-700 bg-zinc-800 px-2 py-0.5 text-zinc-200">
                            {label}
                          </span>
                          <code className="font-mono text-zinc-400">
                            {entry.content_hash.slice(0, 12)}
                          </code>
                        </div>
                        <span className="text-zinc-400">
                          Created: {formatTimestamp(entry.created_at)}
                        </span>
                      </div>
                      {appr?.comment && (
                        <p className="mt-1.5 whitespace-pre-wrap text-zinc-200">
                          Comment: {appr.comment}
                        </p>
                      )}
                      <div className="mt-1 flex flex-wrap gap-4 text-zinc-400">
                        <span>Decided: {formatTimestamp(appr?.decided_at)}</span>
                        <span>Expires: {formatTimestamp(appr?.expires_at)}</span>
                        {appr?.applied_at && (
                          <span>Applied: {formatTimestamp(appr.applied_at)}</span>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ol>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
